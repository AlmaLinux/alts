# -*- mode:python; coding:utf-8; -*-
# author: Vasily Kleschov <vkleschov@cloudlinux.com>
# created: 2021-05-13

"""AlmaLinux Test System docker environment runner."""

import json
import os
import re
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import (
    Callable,
    Dict,
    List,
    Optional,
    Union,
    Tuple,
)

from filelock import FileLock
from plumbum import local

from alts.shared.exceptions import (
    PackageIntegrityTestsError,
    ProvisionError,
    ThirdPartyTestError,
)
from alts.shared.uploaders.base import BaseLogsUploader
from alts.worker import CONFIG
from alts.worker.executors.ansible import AnsibleExecutor
from alts.worker.executors.bats import BatsExecutor
from alts.worker.executors.command import CommandExecutor
from alts.worker.executors.shell import ShellExecutor
from alts.worker.runners.base import (
    TESTS_SECTION_NAME,
    BaseRunner,
    command_decorator,
)

__all__ = ['DockerImageNotConfigured', 'DockerRunner']

# writable-cgroups appeared in Docker 28.0.0 (moby PR #48828)
INIT_CONTAINER_MIN_DOCKER_VERSION = (28, 0)
CGROUP_V2_CONTROLLERS_FILE = '/sys/fs/cgroup/cgroup.controllers'
IMAGE_PULL_TIMEOUT = 1800  # 30 minutes in seconds
IMAGE_INDEX_TYPES = {
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
}
IMAGE_RESOLUTION_LOCK = '/tmp/alts_docker_image_resolution.lock'


def same_platform(first: str, second: str) -> bool:
    """linux/arm64 is linux/arm64/v8, images often omit the variant."""
    def normalize(platform: str) -> str:
        return platform[:-len('/v8')] if platform.endswith(
            'arm64/v8'
        ) else platform

    return normalize(first) == normalize(second)


class DockerImageNotConfigured(ValueError):
    """The worker config has no image for the platform of the task."""


ARCH_PLATFORM_MAPPING = {
    'i386': 'linux/386',
    'i486': 'linux/386',
    'i586': 'linux/386',
    'i686': 'linux/386',
    'amd64': 'linux/amd64',
    'x86_64': 'linux/amd64',
    'x86_64_v2': 'linux/amd64/v2',
    'arm64': 'linux/arm64/v8',
    'aarch64': 'linux/arm64/v8',
    'ppc64le': 'linux/ppc64le',
    's390x': 'linux/s390x',
}


class DockerRunner(BaseRunner):
    """Docker environment runner for testing tasks."""

    TYPE = 'docker'
    TF_MAIN_FILE = 'docker.tf'
    TEMPFILE_PREFIX = 'docker_test_runner_'

    def __init__(
        self,
        task_id: str,
        task_is_aborted: Callable,
        dist_name: str,
        dist_version: Union[str, int],
        repositories: Optional[List[dict]] = None,
        dist_arch: str = 'x86_64',
        test_configuration: Optional[dict] = None,
        test_flavor: Optional[Dict[str, str]] = None,
        vm_alive: bool = False,
        artifacts_uploader: Optional[BaseLogsUploader] = None,
        package_channel: Optional[str] = None,
        verbose: bool = False,
        package_tests: Optional[dict] = None,
    ):
        """
        Docker environment class initialization.

        Parameters
        ----------
        task_id : str
            Test System task identifier.
        dist_name : str
            Distribution name.
        dist_version : str, int
            Distribution version.
        repositories : list of dict
            List of packages' repositories/
        dist_arch : str
            Distribution architecture.
        """
        super().__init__(
            task_id,
            task_is_aborted,
            dist_name,
            dist_version,
            repositories=repositories,
            dist_arch=dist_arch,
            test_configuration=test_configuration,
            test_flavor=test_flavor,
            vm_alive=vm_alive,
            artifacts_uploader=artifacts_uploader,
            package_channel=package_channel,
            verbose=verbose,
            package_tests=package_tests,
        )
        self._ansible_connection_type = 'docker'
        self._docker_image: Optional[str] = None

    def get_docker_image_keys(self) -> List[str]:
        """
        Keys of docker_images in the config for the task, the first
        found wins: with the architecture, then without it; the full
        distribution version, then its major part.
        """
        versions = [self.dist_version]
        major_version = self.dist_version.split('.')[0]
        if major_version != self.dist_version:
            versions.append(major_version)
        keys = [
            f'{self.dist_name}-{version}-{self.dist_arch}'
            for version in versions
        ]
        keys.extend(f'{self.dist_name}-{version}' for version in versions)
        return keys

    @property
    def docker_image(self) -> str:
        """
        The init image of the task from docker_images of the config, the
        only source of the images. Raises DockerImageNotConfigured if the
        platform isn't there.
        """
        if self._docker_image:
            return self._docker_image
        keys = self.get_docker_image_keys()
        image = next(
            (
                CONFIG.docker_images[key]
                for key in keys
                if key in CONFIG.docker_images
            ),
            None,
        )
        if not image:
            raise DockerImageNotConfigured(
                f'There is no docker image for {self.dist_name} '
                f'{self.dist_version} {self.dist_arch} in docker_images '
                f'of the worker config, looked for: {", ".join(keys)}'
            )
        self._docker_image = image
        return image

    @property
    def init_container(self) -> bool:
        """
        Docker environments always run in init images with systemd as
        PID 1 (D-21, ALTS-11).
        """
        return True

    @property
    def dnf_cache_in_tmpfs(self) -> bool:
        """
        libdnf of EL10 is built for i686 without 64-bit file offsets: its
        readdir() fails on inode numbers above 2^32, which a big XFS file
        system of the worker has. Downloaded metadata don't get into the
        cache then, and dnf stops with "Cannot open .../repomd.xml: No
        such file or directory". Inode numbers of tmpfs are small.
        """
        return (
            ARCH_PLATFORM_MAPPING.get(self.dist_arch) == 'linux/386'
            and self.dist_version.startswith('10')
        )

    def _render_tf_main_file(self):
        """
        Renders Terraform file for creating a template.

        Raises
        ------
        ValueError
            Raised if cannot map distribution architecture
            with image architecture.
        """
        docker_tf_file = os.path.join(self._work_dir, self.TF_MAIN_FILE)
        image_platform = ARCH_PLATFORM_MAPPING.get(self.dist_arch)
        self._logger.debug('Using Docker image %s for %s', self.docker_image, image_platform)
        if not image_platform:
            raise ValueError(f'Unsupported Docker architecture: {self.dist_arch}')
        external_network = os.environ.get('EXTERNAL_NETWORK', None)
        http_proxy = os.environ.get('http_proxy', None)
        https_proxy = os.environ.get('https_proxy', None)
        no_proxy = os.environ.get('no_proxy', None)

        self._render_template(
            f'{self.TF_MAIN_FILE}.tmpl',
            docker_tf_file,
            container_name=self.env_name,
            external_network=external_network,
            image_platform=image_platform,
            dnf_cache_in_tmpfs=self.dnf_cache_in_tmpfs,
            http_proxy=http_proxy,
            https_proxy=https_proxy,
            no_proxy=no_proxy,
        )

    @staticmethod
    def get_docker_server_version() -> Tuple[int, str, str]:
        exit_code, stdout, stderr = local['docker'].run(
            ['version', '--format', '{{.Server.Version}}'],
            retcode=None,
        )
        return exit_code, stdout.strip(), stderr.strip()

    @staticmethod
    def parse_docker_version(version: str) -> Optional[Tuple[int, int]]:
        match = re.fullmatch(
            r'v?([0-9]+)\.([0-9]+)(?:\.[0-9]+)?(?:[-+~][0-9A-Za-z.+~_-]+)?',
            version,
        )
        if not match:
            return None
        return int(match.group(1)), int(match.group(2))

    def check_init_container_support(self) -> Optional[str]:
        """
        An init container needs cgroup v2 on the worker and Docker
        >= 28.0.0 with --security-opt writable-cgroups (ALTS-16).
        Returns the error or None.
        """
        if not os.path.exists(CGROUP_V2_CONTROLLERS_FILE):
            return (
                'Init containers need cgroup v2 on the worker: '
                f'{CGROUP_V2_CONTROLLERS_FILE} does not exist, '
                '/sys/fs/cgroup is not cgroup2fs'
            )
        exit_code, version, stderr = self.get_docker_server_version()
        if exit_code != 0:
            detail = stderr or version or f'docker version exited {exit_code}'
            return f'Cannot get the Docker server version: {detail}'
        parsed = self.parse_docker_version(version)
        if parsed is None:
            return f'Cannot get the Docker server version: {version}'
        if parsed < INIT_CONTAINER_MIN_DOCKER_VERSION:
            required = '.'.join(map(str, INIT_CONTAINER_MIN_DOCKER_VERSION))
            return (
                f'Init containers need Docker >= {required} on the worker '
                f'(--security-opt writable-cgroups), it is {version}'
            )
        return None

    @staticmethod
    def run_docker(
        *args: str,
        timeout: Optional[int] = None,
    ) -> Tuple[int, str, str]:
        return local['docker'].run(args=args, retcode=None, timeout=timeout)

    def _resolve_image_id(self, platform: str) -> Tuple[Optional[str], str]:
        image = self.docker_image

        def inspect(*options, allow_index=False):
            exit_code, stdout, stderr = self.run_docker(
                'image', 'inspect', *options, '--format', '{{json .}}', image,
            )
            if exit_code != 0:
                return None, (stderr or stdout).strip() or f'inspect exited {exit_code}'

            try:
                info = json.loads(stdout)
                image_id = info['Id']
                os_name, arch = info['Os'], info['Architecture']
                descriptor = info.get('Descriptor') or {}
                media_type = descriptor.get('mediaType') or ''
                descriptor_platform = descriptor.get('platform') or {}
                variant = info.get('Variant') or ''
                descriptor_variant = descriptor_platform.get('variant') or ''
                if not all(isinstance(value, str) for value in (
                    image_id, os_name, arch, media_type, variant, descriptor_variant,
                )):
                    raise ValueError
            except (ValueError, TypeError, KeyError, AttributeError):
                return None, 'invalid Docker image inspect response'

            if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
                return None, 'Docker image inspect did not return an immutable image ID'
            if allow_index and media_type in IMAGE_INDEX_TYPES:
                return image_id, ''

            if (
                descriptor_platform.get('os', os_name) != os_name
                or descriptor_platform.get('architecture', arch) != arch
                or (variant and descriptor_variant and variant != descriptor_variant)
            ):
                return None, 'conflicting platform metadata in Docker image inspect'

            actual = f'{os_name}/{arch}'
            if variant or descriptor_variant:
                actual += '/' + (variant or descriptor_variant)
            if same_platform(actual, platform):
                return image_id, ''
            return None, f'image platform is {actual}, expected {platform}'

        # Classic Docker moves the tag when another architecture is pulled.
        # Resolve the immutable ID while holding the same lock as other ALTS
        # pulls. Terraform uses the ID and can run after releasing the lock.
        with FileLock(IMAGE_RESOLUTION_LOCK, timeout=IMAGE_PULL_TIMEOUT):
            image_id, error = inspect('--platform', platform)
            if not image_id:
                self._logger.info('Pulling %s for %s', image, platform)
                exit_code, stdout, stderr = self.run_docker(
                    'pull', '--platform', platform, image,
                    timeout=IMAGE_PULL_TIMEOUT,
                )
                if exit_code != 0:
                    return None, f'Cannot pull {image} for {platform}: {stderr or stdout}'
                image_id, error = inspect('--platform', platform)
            if image_id:
                # The Terraform provider takes an image only if its ID is in
                # ImageList, otherwise it pulls the ID and fails. The classic
                # store lists the platform image ID; the containerd store
                # returns the platform manifest digest here, but lists the
                # index ID.
                exit_code, stdout, stderr = self.run_docker(
                    'image', 'ls', '--no-trunc', '--format', '{{.ID}}',
                )
                if exit_code != 0:
                    detail = (stderr or stdout).strip() or f'image ls exited {exit_code}'
                    return None, f'Cannot list Docker images: {detail}'
                use_index = image_id not in stdout.split()
                if use_index:
                    self._logger.info(
                        'Image %s for %s is %s, not in the Docker image list '
                        '(containerd image store), using the image index ID',
                        image, platform, image_id,
                    )
            else:
                # Docker 28.0 lacks platform-aware inspect. On the classic store
                # inspect sees the image just pulled.
                use_index = (
                    'unknown flag: --platform' in error
                    or ('--platform' in error and 'requires API version' in error)
                )
            if use_index:
                # On the containerd store inspect returns the index ID, and
                # ContainerCreate selects the platform of docker_container.
                image_id, error = inspect(allow_index=True)
            if image_id:
                return image_id, ''
            return None, f'Cannot resolve {image} for {platform}: {error}'

    def _start_env(self):
        error = self.check_init_container_support()
        if error:
            self._logger.error(error)
            return 1, '', error
        image_id, error = self._resolve_image_id(ARCH_PLATFORM_MAPPING[self.dist_arch])
        if not image_id:
            self._logger.error(error)
            return 1, '', error
        # Retain the same input for Terraform destroy.
        Path(self._work_dir, 'docker.auto.tfvars').write_text(
            f'image_id = "{image_id}"\n',
        )
        return super()._start_env()

    def _render_tf_variables_file(self):
        pass

    def exec_command(
        self,
        *args,
        workdir: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> Tuple[int, str, str]:
        """
        Executes a command inside docker container.

        Parameters
        ----------
        args : tuple
            Arguments to create a command and its arguments to execute
            inside the container.
        workdir : str, optional
            Working directory

        Returns
        -------
        tuple
            Executed command exit code, standard output and standard error.
        """
        cmd = ['exec']
        if workdir:
            cmd.extend(['--workdir', workdir])
        cmd.extend([str(self.env_name), *args])
        self._logger.debug(
            'Running "docker %s" command',
            ' '.join(cmd),
        )
        return local['docker'].with_cwd(self._work_dir).run(
            args=tuple(cmd),
            retcode=None,
            timeout=timeout,
        )

    def copy_to_env(
        self,
        local_path: str,
        remote_path: str,
    ) -> Tuple[int, str, str]:
        return local['docker'].run(
            ['cp', local_path, f'{self.env_name}:{remote_path}'],
            retcode=None,
        )

    def copy_from_env(
        self,
        remote_path: str,
        local_path: str,
    ) -> Tuple[int, str, str]:
        # Stream the archive from Docker, which also works for stopped
        # containers. Restore only directories and regular files, with
        # local permissions. A test's read-only backup or special files
        # must not prevent us from reading the tmt results and logs.
        # A hard link becomes a copy of the regular file it links to.
        destination = Path(local_path)
        files = {}
        links = []
        try:
            with tempfile.TemporaryFile() as archive:
                with local['docker'].popen(
                    ['cp', f'{self.env_name}:{remote_path}/.', '-'], stdout=archive,
                ) as copied:
                    _, stderr_bytes = copied.communicate()
                stderr = stderr_bytes.decode(errors='replace')
                if copied.returncode:
                    return copied.returncode, '', stderr

                archive.seek(0)
                with tarfile.open(fileobj=archive, mode='r:') as contents:
                    destination.mkdir()
                    for member in contents:
                        relative = Path(member.name)
                        if relative.is_absolute() or '..' in relative.parts:
                            continue
                        target = destination / relative
                        if member.isdir():
                            target.mkdir(parents=True, exist_ok=True)
                        elif member.isreg():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            with contents.extractfile(member) as source:
                                with target.open('wb') as output:
                                    shutil.copyfileobj(source, output)
                            files[relative] = target
                        elif member.islnk():
                            links.append((target, Path(member.linkname)))
                # After the loop: the file a link names may come later
                for target, linked in links:
                    if linked in files:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(files[linked], target)
        except (OSError, tarfile.TarError) as exc:
            return 1, '', str(exc)
        return 0, '', stderr

    def is_env_running(self) -> bool:
        exit_code, stdout, _ = local['docker'].run(
            ['inspect', '--format', '{{.State.Running}}', str(self.env_name)],
            retcode=None,
        )
        return exit_code == 0 and stdout.strip() == 'true'

    @staticmethod
    def copy(copy_args: List[str]):
        """
        Copies file/dir into docker container.
        """
        local['docker'].run(
            ['cp', *copy_args],
            retcode=None,
        )

    @command_decorator(
        'initial_provision',
        'Cannot run initial provision',
        exception_class=ProvisionError,
    )
    def initial_provision(self, verbose=False):
        """
        Creates initial provision inside docker container.

        Parameters
        ----------
        verbose : bool
            True if additional output information is needed, False otherwise.

        Returns
        -------
        tuple
            Executed command exit code, standard output and standard error.
        Raises
        ------
        ProvisionError
            Raised if error occurred with package manager updating
            or installing.
        """
        # Installing python3 package before running Ansible
        # This is needed because Debian/Ubuntu docker images
        # may not have python as pre-installed package
        if self._dist_name in CONFIG.debian_flavors:
            # Debian 9 has its repos in archive now + the archive
            # does not contain updates repository, so hacking sources.list
            if self.dist_name == 'debian' and self.dist_version.startswith('9'):
                self.exec_command(
                    'sed',
                    '-E',
                    '-i',
                    r's/.*(stretch-updates).*//',
                    '/etc/apt/sources.list',
                )
                self.exec_command(
                    'sed',
                    '-E',
                    '-i',
                    r's/(deb|security)\.debian\.org/archive\.debian\.org/',
                    '/etc/apt/sources.list',
                )
            self._logger.info('Installing python3 package...')
            exit_code, stdout, stderr = self.exec_command(
                self.pkg_manager, 'update',
            )
            if exit_code != 0:
                return exit_code, stdout, stderr
            cmd_args = (self.pkg_manager, 'install', '-y', 'python3')
            exit_code, stdout, stderr = self.exec_command(*cmd_args)
            if exit_code != 0:
                return exit_code, stdout, stderr
            self._logger.info('Installation is completed')
        if self.dist_name in CONFIG.rhel_flavors and self.dist_version == '6':
            self._logger.info('Removing old repositories')
            self.exec_command(
                'find', '/etc/yum.repos.d', '-type', 'f', '-exec',
                'rm', '-f', '{}', '+',
            )
        return super().initial_provision(verbose=verbose)

    @command_decorator(
        'package_integrity_tests',
        'Package integrity tests failed',
        exception_class=PackageIntegrityTestsError,
        additional_section_name=TESTS_SECTION_NAME,
    )
    def run_package_integrity_tests(
        self,
        package_name: str,
        package_version: Optional[str] = None,
    ):
        """
        Run basic integrity tests for the package

        Parameters
        ----------
        package_name:       str
            Package name
        package_version:    str
            Package version

        Returns
        -------
        tuple
            Exit code, stdout and stderr from executed command

        """
        tests_dir_basename = os.path.basename(self._integrity_tests_dir)
        remote_tests_path = os.path.join(
            CONFIG.tests_base_dir,
            tests_dir_basename,
        )
        cmd_args = ['py.test', '--tap-stream', '--package-name', package_name]
        if package_version:
            full_pkg_name = f'{package_name}-{package_version}'
            cmd_args.extend(['--package-version', package_version])
        else:
            full_pkg_name = package_name
        cmd_args.append('tests')
        self._logger.info(
            'Running package integrity tests for %s on %s...',
            full_pkg_name,
            self.env_name,
        )
        return self.exec_command(*cmd_args, workdir=remote_tests_path)

    @command_decorator(
        '',
        'Third party tests failed',
        exception_class=ThirdPartyTestError,
    )
    def run_third_party_test(
        self,
        executor: Union[AnsibleExecutor, BatsExecutor, CommandExecutor, ShellExecutor],
        cmd_args: List[str],
        docker_args: Optional[List[str]] = None,
        workdir: str = '',
        artifacts_key: str = '',
        additional_section_name: str = '',
        env_vars: Optional[List[str]] = None,
    ):
        return executor.run_docker_command(
            cmd_args=cmd_args,
            docker_args=docker_args,
            env_vars=env_vars,
        ).model_dump().values()

    @command_decorator(
        '',
        'Third party tests failed',
        exception_class=ThirdPartyTestError,
    )
    def run_third_party_test(
        self,
        executor: Union[AnsibleExecutor, BatsExecutor, CommandExecutor, ShellExecutor],
        cmd_args: List[str],
        docker_args: Optional[List[str]] = None,
        workdir: str = '',
        artifacts_key: str = '',
        additional_section_name: str = '',
        env_vars: Optional[List[str]] = None,
    ):
        return executor.run_docker_command(
            cmd_args=cmd_args,
            docker_args=docker_args,
            env_vars=env_vars,
        ).model_dump().values()

    def clone_third_party_repo(
        self,
        repo_url: str,
        git_ref: str,
    ) -> Optional[Path]:
        test_repo_path = super().clone_third_party_repo(repo_url, git_ref)
        if not test_repo_path:
            return
        self._logger.info('Copying tests to container')
        self._logger.debug('Repo path: %s', test_repo_path)
        self.exec_command('mkdir', '-p', CONFIG.tests_base_dir)
        self.copy([
            str(test_repo_path),
            f'{self.env_name}:{CONFIG.tests_base_dir}/{test_repo_path.name}',
        ])
        return test_repo_path

    def _stop_env(self):
        _, container_id, _ = local['terraform'].with_env(TF_LOG='TRACE').with_cwd(
            self._work_dir).run(
            args=('output', '-raw', '-no-color', 'container_id'),
            retcode=None,
            timeout=CONFIG.provision_timeout,
        )
        exit_code, out, err = super()._stop_env()
        if exit_code != 0:
            return self.exec_command('rm', '-f', container_id)
        return exit_code, out, err
