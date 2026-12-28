import datetime
import fnmatch
import gzip
import logging
import os
import random
import re
import shlex
import shutil
import signal
import tempfile
import time
import traceback
import urllib.parse
from functools import wraps
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    Type,
    Union,
)

import yaml

from billiard.exceptions import SoftTimeLimitExceeded
from filelock import FileLock
from mako.lookup import TemplateLookup
from plumbum import ProcessExecutionError, ProcessTimedOut, local
from sentry_sdk import capture_message

from alts.shared.constants import COMMAND_TIMEOUT_EXIT_CODE
from alts.shared.exceptions import (
    AbortedTestTask,
    InstallPackageError,
    PackageIntegrityTestsError,
    ProvisionError,
    PublishArtifactsError,
    StartEnvironmentError,
    StopEnvironmentError,
    TerraformInitializationError,
    ThirdPartyTestError,
    TmtTestsError,
    UninstallPackageError,
    WorkDirPreparationError,
)
from alts.shared.models import PackageTests
from alts.shared.types import ImmutableDict
from alts.shared.uploaders.base import BaseLogsUploader, UploadError
from alts.shared.uploaders.pulp import PulpLogsUploader
from alts.shared.utils.asyncssh import AsyncSSHClient, LongRunSSHClient
from alts.shared.utils.git_utils import (
    clone_gerrit_repo,
    clone_git_repo,
    fetch_git_commit,
    git_reset_hard,
    prepare_gerrit_command,
)
from alts.shared.utils.log_utils import (
    RedactingFormatter,
    prepare_secrets,
    redact_secrets,
)
from alts.worker import CONFIG, RESOURCES_DIR
from alts.worker.executors.ansible import AnsibleExecutor
from alts.worker.executors.bats import BatsExecutor
from alts.worker.executors.command import CommandExecutor
from alts.worker.executors.shell import ShellExecutor
from alts.worker.tmt import (
    TEST_ARTIFACTS_DIR,
    TMT_SECTION_NAME,
    TMT_STAGE_NAME,
    DiscoveredTest,
    TmtDirs,
    TmtResult,
    TmtSkipRules,
    build_tmt_command,
    build_tmt_context,
    count_outcomes,
    exclude_from_discover,
    extract_step_errors,
    find_conflicting_variants,
    find_internal_plans,
    format_result_summary,
    get_output_log,
    get_tmt_test_key,
    make_result_keys,
    parse_exported_plans,
    parse_discovered_tests,
    parse_os_release,
    parse_step_status,
    plan_discover_phases,
    plan_name_regex,
    plan_had_no_tests,
    result_phase,
    read_discovered_tests,
    write_plan_discover,
    read_output_tail,
    read_plan_results,
    tmt_exit_matches_results,
)

__all__ = [
    'BaseRunner',
    'GenericVMRunner',
    'command_decorator',
    'TESTS_SECTION_NAME',
    'TESTS_SECTIONS_NAMES',
]


TESTS_SECTION_NAME = 'tests'
THIRD_PARTY_SECTION_NAME = 'third_party'
TESTS_SECTIONS_NAMES = (
    TESTS_SECTION_NAME,
    THIRD_PARTY_SECTION_NAME,
    TMT_SECTION_NAME,
)
TF_INIT_LOCK_PATH = '/tmp/tf_init_lock'
BASE_SYSTEM_INFO_COMMANDS: Dict[str, Tuple[str, ...]] = {
    'List of block devices': ('lsblk',),
    'Current disk space usage': ('df', '-h'),
    'Kernel version': ('uname', '-a'),
    'Environment IP': ('ip', 'a'),
    'Environment uptime': ('uptime',),
}
FILE_TYPE_REGEXES_MAPPING = {
    r'.*(bats).*': BatsExecutor,
    r'.*(Bourne-Again shell).*': ShellExecutor,
    r'.*(python).*': CommandExecutor,
}
INTERPRETER_REGEX = re.compile(
    r'^#!(?P<python_interpreter>.*(python[2-4]?))(?P<options> .*)?'
)
EXECUTORS_MAPPING = {
    '.bash': ShellExecutor,
    '.bats': BatsExecutor,
    '.py': CommandExecutor,
    '.sh': ShellExecutor,
    '.yml': AnsibleExecutor,
    '.yaml': AnsibleExecutor,
}

DetectExecutorResult = Type[Optional[Union[
    AnsibleExecutor,
    BatsExecutor,
    CommandExecutor,
    ShellExecutor,
]]]


def get_third_party_test_key(test_file_name: str) -> str:
    """Name of a third party test in the artifacts and in the result."""
    return f'{THIRD_PARTY_SECTION_NAME}_test_{test_file_name}'


def get_log_file_base_name(name: str) -> str:
    """
    Log file name for an artifact: tmt test names contain '/' and may
    contain other characters that don't belong into a file name.
    """
    return re.sub(r'[^A-Za-z0-9._+-]+', '_', name).strip('_') or 'log'


def command_decorator(
    artifacts_key,
    error_message,
    exception_class=None,
    additional_section_name=None,
    is_abortable=True,
):
    def method_wrapper(fn):
        @wraps(fn)
        def inner_wrapper(*args, **kwargs):
            self, *args = args
            if is_abortable and not self.already_aborted:
                self._raise_if_aborted()
            if not self._work_dir or not os.path.exists(self._work_dir):
                return
            start = datetime.datetime.utcnow()
            try:
                exit_code, stdout, stderr = fn(self, *args, **kwargs)
            except SoftTimeLimitExceeded:
                exit_code = 1
                stdout = ''
                stderr = 'Task timeout has exceeded'
            finish = datetime.datetime.utcnow()
            stdout = self.redact(stdout)
            stderr = self.redact(stderr)
            add_to = self._artifacts
            key = kwargs.get('artifacts_key', artifacts_key)
            section_name = kwargs.get(
                'additional_section_name',
                additional_section_name,
            )
            if section_name:
                if section_name not in self._artifacts:
                    self._artifacts[section_name] = {}
                add_to = self._artifacts[section_name]
            add_to[key] = {
                'exit_code': exit_code,
                'stderr': stderr,
                'stdout': stdout,
            }
            self._stats[key] = {
                'start_ts': start.isoformat(),
                'finish_ts': finish.isoformat(),
                'delta': (finish - start).total_seconds(),
            }
            if exit_code != 0 and exception_class:
                self._logger.error(
                    '%s, exit code: %s, error:\n%s',
                    error_message,
                    exit_code,
                    stderr,
                )
                raise exception_class(error_message)
            self._logger.info('Operation completed successfully')
            # Return results of command execution
            return exit_code, stdout, stderr

        return inner_wrapper

    return method_wrapper


class BaseRunner(object):
    """
    This class describes a basic interface of test runner on some instance
    like Docker container, virtual machine, etc.

    """

    TYPE = 'base'
    ARCHITECTURES_MAPPING = ImmutableDict(
        aarch64=['arm64', 'aarch64'],
        x86_64=['x86_64', 'amd64', 'i686', 'i386', 'i486', 'i586'],
        x86_64_v2=['x86_64_v2'],
        ppc64le=['ppc64le'],
        s390x=['s390x'],
    )
    COST = 0
    TF_VARIABLES_FILE = None
    TF_MAIN_FILE = None
    TF_VERSIONS_FILE = 'versions.tf'
    ANSIBLE_PLAYBOOK = 'playbook.yml'
    ANSIBLE_FILES = [
        'ansible.cfg',
        ANSIBLE_PLAYBOOK,
        'roles',
        'templates',
    ]
    ANSIBLE_INVENTORY_FILE = 'hosts'
    TEMPFILE_PREFIX = 'base_test_runner_'
    INTEGRITY_TESTS_DIR = 'package_tests'
    INIT_TESTS = frozenset(['0_init', '0_init.yml'])

    already_aborted: bool = False

    def __init__(
        self,
        task_id: str,
        task_is_aborted: Callable,
        dist_name: str,
        dist_version: Union[str, int],
        repositories: Optional[List[dict]] = None,
        dist_arch: str = 'x86_64',
        artifacts_uploader: Optional[BaseLogsUploader] = None,
        package_channel: Optional[str] = None,
        test_configuration: Optional[dict] = None,
        test_flavor: Optional[Dict[str, str]] = None,
        vm_alive: bool = False,
        verbose: bool = False,
        package_tests: Optional[dict] = None,
    ):
        # Environment ID and working directory preparation
        self._task_id = task_id
        self._package_tests = package_tests or {}
        self._task_is_aborted = task_is_aborted
        self._test_configuration = test_configuration or {}
        self._test_flavor = test_flavor or {}
        self._test_env = self._test_configuration.get('test_env') or {}
        self._secrets = prepare_secrets(CONFIG.get_secret_values())
        self._logger = self.init_test_task_logger(
            task_id,
            dist_arch,
            verbose=verbose,
            secrets=self._secrets,
        )
        self._task_log_file = None
        self._task_log_handler = None
        self._work_dir = None
        self._artifacts_dir = None
        self._inventory_file_path = None
        self._integrity_tests_dir = None
        self._class_resources_dir = os.path.join(RESOURCES_DIR, self.TYPE)
        self._template_lookup = TemplateLookup(
            directories=[RESOURCES_DIR, self._class_resources_dir]
        )
        self._uploader = artifacts_uploader
        if (
            not artifacts_uploader
            and not CONFIG.logs_uploader_config.skip_artifacts_upload
        ):
            self._uploader = PulpLogsUploader(
                CONFIG.logs_uploader_config.pulp_host,
                CONFIG.logs_uploader_config.pulp_user,
                CONFIG.logs_uploader_config.pulp_password,
                concurrency=CONFIG.logs_uploader_config.uploader_concurrency,
            )

        # Basic commands and tools setup
        self._ansible_connection_type = 'ssh'

        # Package-specific variables that define needed container/VM
        self._dist_name = dist_name.lower()
        self._dist_version = str(dist_version).lower()
        self._dist_arch = dist_arch.lower()
        if self.test_flavor:
            flavor_name = self.test_flavor['name']
            flavor_version = self.test_flavor['version']
            self._env_name = re.sub(
                r'\.',
                '_',
                f'alts_{self.TYPE}_{self.dist_name}_'
                f'{self.dist_version}_{flavor_name}_{flavor_version}_'
                f'{self.dist_arch}_{task_id}',
            )
        else:
            self._env_name = re.sub(
                r'\.',
                '_',
                f'alts_{self.TYPE}_{self.dist_name}_'
                f'{self.dist_version}_{self.dist_arch}_{task_id}',
            )

        # Package installation and test stuff
        repos = repositories.copy() if repositories is not None else []
        if CONFIG.authorize_build_repositories:
            repos = self.add_credentials_to_build_repos(repos)
        self._repositories = self.prepare_repositories(repos)
        self._artifacts = {}
        self._uploaded_logs = None
        self._stats = {}
        self._verbose = verbose
        self._skipped_third_party_tests = []
        self._skipped_tmt_tests = []
        self._tmt_report = {}
        self.package_channel = package_channel
        self.vm_alive = vm_alive

    @property
    def artifacts(self):
        return self._artifacts

    def redact(self, text):
        return redact_secrets(text, self._secrets)

    @property
    def skipped_third_party_tests(self) -> List[str]:
        return self._skipped_third_party_tests

    @property
    def skipped_tmt_tests(self) -> List[str]:
        return self._skipped_tmt_tests

    @property
    def tmt_report(self) -> Dict[str, Any]:
        """tmt stage details for the result: context, plans, counts."""
        return self._tmt_report

    @property
    def tmt_is_needed(self) -> bool:
        """The task runs the tmt tests stage (a component test task)."""
        return bool(self._package_tests.get('tmt'))

    @property
    def init_container(self) -> bool:
        """The environment is a container with systemd as PID 1."""
        return False

    @property
    def uploaded_logs(self) -> Dict[str, str]:
        return self._uploaded_logs

    @property
    def pkg_manager(self):
        if self._dist_name == 'fedora' or (
            self._dist_name in CONFIG.rhel_flavors
            and self._dist_version.startswith(('8', '9', '10'))
        ):
            return 'dnf'
        if self._dist_name in CONFIG.rhel_flavors:
            return 'yum'
        if self._dist_name in CONFIG.debian_flavors:
            return 'apt-get'
        raise ValueError(f'Unknown distribution: {self._dist_name}')

    @property
    def ansible_connection_type(self) -> str:
        return self._ansible_connection_type

    @property
    def pytest_is_needed(self) -> bool:
        # tmt tasks don't run the integrity tests
        return self._test_env.get('pytest_is_needed', not self.tmt_is_needed)

    @property
    def use_deprecated_ansible(self) -> bool:
        return self._test_env.get('use_deprecated_ansible', False)

    @property
    def ansible_binary(self) -> str:
        if self.use_deprecated_ansible:
            return os.path.join(CONFIG.deprecated_ansible_venv, 'bin', 'ansible')
        return 'ansible'

    @property
    def ansible_playbook_binary(self) -> str:
        if self.use_deprecated_ansible:
            return os.path.join(
                CONFIG.deprecated_ansible_venv,
                'bin',
                'ansible-playbook'
            )
        return 'ansible-playbook'

    @property
    def vm_disk_size(self) -> int:
        return self._test_env.get(
            'vm_disk_size',
            CONFIG.opennebula_config.default_vm_disk_size,
        )

    @property
    def vm_ram_size(self) -> int:
        return self._test_env.get(
            'vm_ram_size',
            CONFIG.opennebula_config.default_vm_ram_size,
        )

    @property
    def dist_arch(self):
        return self._dist_arch

    @property
    def dist_name(self):
        return self._dist_name

    @property
    def dist_version(self):
        return self._dist_version

    @property
    def repositories(self):
        return self._repositories

    @property
    def test_flavor(self) -> Dict[str, str]:
        return self._test_flavor

    @property
    def test_configuration(self) -> dict:
        return self._test_configuration

    @property
    def env_name(self):
        return self._env_name

    @property
    def stats(self):
        return self._stats

    def exec_command(self, *args, **kwargs) -> Tuple[int, str, str]:
        raise NotImplementedError

    def prepare_repositories(self, repositories: List[dict]) -> List[dict]:
        if self.dist_name in CONFIG.rhel_flavors:
            return repositories
        for repo in repositories:
            self._logger.debug('Repository initial state: %s', repo)
            if not repo['url'].startswith('deb'):
                continue
            url_parts = repo['url'].split(' ')
            if url_parts[1].startswith('['):
                continue
            url_parts.insert(1, f'[arch={self.dist_arch}]')
            repo['url'] = ' '.join(url_parts)
            self._logger.debug('Repository modified state: %s', repo)
        return repositories

    def add_credentials_to_build_repos(self, repositories: List[dict]) -> List[dict]:
        modified_repositories = []
        for repo in repositories:
            if '-br' not in repo['name']:
                modified_repositories.append(repo)
                continue
            # Sometimes URL can start from 'deb' part, in this case we need to
            # get the actual URL from it and then add the rest of it back
            url_parts = None
            parsed_url_index = None
            repo_url = repo['url']
            if repo['url'].startswith(('deb ', 'deb-src ')):
                url_parts = repo['url'].split(' ')
                for i, part in enumerate(url_parts):
                    if part.startswith(('http', 'https')):
                        repo_url = part
                        parsed_url_index = i
                        break

            parsed = urllib.parse.urlparse(repo_url)
            self._logger.debug('Parsed repo url: %s', parsed)
            netloc = parsed.netloc
            if CONFIG.bs_token and '@' not in netloc:
                netloc = f'alts:{CONFIG.bs_token}@{parsed.netloc}'
            url = urllib.parse.urlunparse((
                parsed.scheme,
                netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            ))
            if (self.dist_name in CONFIG.debian_flavors
                    and not url_parts):
                url = f'deb {url} ./'
            elif url_parts and parsed_url_index:
                url_parts[parsed_url_index] = url
                url = ' '.join(url_parts)
            self._logger.debug('Modified repo url: %s', url)
            repo['url'] = url
            modified_repositories.append(repo)
        self._logger.info('Repositories: %s', modified_repositories)
        return modified_repositories

    def __init_task_logger(self, log_file):
        """
        Task logger initialization, configures a test task   logger to write
        output to the given log file.

        Parameters
        ----------
        log_file : str
            Task log file path.

        Returns
        -------
        logging.Handler
            Task logging handler.
        """
        handler = logging.StreamHandler(
            gzip.open(log_file, 'wt', encoding='utf-8'),
        )
        handler.setLevel(logging.DEBUG)
        formatter = RedactingFormatter(
            "%(asctime)s %(levelname)-8s]: %(message)s",
            "%H:%M:%S %d.%m.%y",
            secrets=self._secrets,
        )
        handler.setFormatter(formatter)
        self._logger.addHandler(handler)
        return handler

    def __close_task_logger(self, task_handler):
        """
        Closes the specified task log handler and removes it from the current
        test task logger.

        Parameters
        ----------
        task_handler : logging.Handler
            Task log handler.
        """
        self._logger.removeHandler(task_handler)
        task_handler.acquire()
        try:
            # StreamHandler does not close its stream. Finish the gzip file
            # before its size and checksum are read by the uploader.
            task_handler.stream.close()
        finally:
            task_handler.release()
            task_handler.close()

    # TODO: Think of better implementation
    def _create_work_dir(self):
        if not self._work_dir or not os.path.exists(self._work_dir):
            self._work_dir = Path(
                tempfile.mkdtemp(prefix=self.TEMPFILE_PREFIX)
            )
        return self._work_dir

    # TODO: Think of better implementation
    def _create_artifacts_dir(self):
        if not self._work_dir:
            self._work_dir = self._create_work_dir()
        path = os.path.join(self._work_dir, 'artifacts')
        if not os.path.exists(path):
            os.mkdir(path)
        return path

    def __del__(self):
        self.stop_env()
        self.erase_work_dir()
        self._repositories = None
        if self._logger.hasHandlers():
            for handler in self._logger.handlers:
                handler.flush()

    def _render_template(self, template_name, result_file_path, **kwargs):
        template = self._template_lookup.get_template(template_name)
        with open(result_file_path, 'wt') as f:
            content = template.render(**kwargs)
            f.write(content)

    def _create_ansible_inventory_file(self, **kwargs):
        self._inventory_file_path = os.path.join(
            self._work_dir,
            self.ANSIBLE_INVENTORY_FILE,
        )
        self._render_template(
            f'{self.ANSIBLE_INVENTORY_FILE}.tmpl',
            self._inventory_file_path,
            env_name=self.env_name,
            connection_type=self.ansible_connection_type,
            **kwargs,
        )

    def _render_tf_main_file(self):
        """
        Renders main Terraform file for the instance managing

        Returns:

        """
        raise NotImplementedError

    def _render_tf_variables_file(self):
        """
        Renders Terraform variables file

        Returns:

        """
        raise NotImplementedError

    def _detect_full_package_name(
        self,
        package_name: str,
        package_version: Optional[str] = None,
        package_epoch: Optional[int] = None,
    ) -> str:
        full_pkg_name = package_name
        delimiter = '='
        if package_version:
            delimiter = '='
            if self.pkg_manager in ('yum', 'dnf'):
                delimiter = '-'
            full_pkg_name = f'{package_name}{delimiter}{package_version}'
        if package_epoch:
            if (
                self.dist_name in CONFIG.rhel_flavors
                and self.dist_version in ('8', '9', '10')
                and package_version
            ):
                full_pkg_name = (f'{package_name}{delimiter}{package_epoch}:'
                                 f'{package_version}')
        return full_pkg_name

    def run_ansible_command(
        self, args: Union[tuple, list], retcode_none: bool = False,
        timeout: int = CONFIG.provision_timeout
    ):
        run_kwargs = {
            'args': args,
            'timeout': timeout
        }
        if retcode_none:
            run_kwargs['retcode'] = None
        cmd = local[self.ansible_playbook_binary].with_cwd(self._work_dir)
        formulated_cmd = cmd.formulate(args=run_kwargs.get('args', ()))
        exception_happened = False
        cmd_pid = None
        try:
            future = cmd.run_bg(**run_kwargs)
            cmd_pid = future.proc.pid
            future.wait()
            exit_code, stdout, stderr = future.returncode, future.stdout, future.stderr
        except ProcessExecutionError as e:
            stdout = e.stdout
            stderr = e.stderr
            exit_code = e.retcode
            exception_happened = True
        except ProcessTimedOut:
            stdout = ''
            stderr = f'Timeout occurred when running ansible command: "{formulated_cmd}"'
            exit_code = COMMAND_TIMEOUT_EXIT_CODE
            exception_happened = True
            capture_message(stderr)
        except Exception as e:
            self._logger.error(
                'Unknown error happened during %s execution: %s',
                formulated_cmd
            )
            stdout = ''
            stderr = str(e)
            exit_code = 255

        if exception_happened and cmd_pid:
            try:
                os.killpg(cmd_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        return exit_code, stdout, stderr

    # First step
    def prepare_work_dir_files(self):
        # In case if you've removed worker folder, recreate one
        if not self._work_dir or not os.path.exists(self._work_dir):
            self._work_dir = self._create_work_dir()
            self._artifacts_dir = self._create_artifacts_dir()
        try:
            # Write resources that are not templated into working directory
            for ansible_file in self.ANSIBLE_FILES:
                src_path = os.path.join(RESOURCES_DIR, ansible_file)
                dst_path = os.path.join(self._work_dir, ansible_file)
                if os.path.isdir(src_path):
                    shutil.copytree(src_path, dst_path)
                else:
                    shutil.copy(src_path, dst_path)
            shutil.copy(
                os.path.join(self._class_resources_dir, self.TF_VERSIONS_FILE),
                os.path.join(self._work_dir, self.TF_VERSIONS_FILE),
            )
            # Copy integrity tests into working directory
            self._integrity_tests_dir = os.path.join(
                self._work_dir,
                self.INTEGRITY_TESTS_DIR,
            )
            shutil.copytree(
                os.path.join(RESOURCES_DIR, self.INTEGRITY_TESTS_DIR),
                self._integrity_tests_dir,
            )

            self._create_ansible_inventory_file()
            self._render_tf_main_file()
            self._render_tf_variables_file()
        except Exception as e:
            raise WorkDirPreparationError(
                'Cannot create working directory and needed files'
            ) from e

    def get_test_executor_params(self) -> dict:
        return {
            'connection_type': self.ansible_connection_type,
            'container_name': str(self.env_name),
        }

    def __terraform_init(self):
        with FileLock(TF_INIT_LOCK_PATH, timeout=60, thread_local=False):
            return local['terraform'].with_env(TF_LOG='TRACE').with_cwd(self._work_dir).run(
                ('init', '-no-color'),
                timeout=CONFIG.provision_timeout,
            )

    # After: prepare_work_dir_files
    @command_decorator(
        'initialize_terraform',
        'Cannot initialize terraform',
        exception_class=TerraformInitializationError,
    )
    def initialize_terraform(self):
        self._logger.info(
            'Initializing Terraform environment for %s...',
            self.env_name,
        )
        self._logger.debug('Running "terraform init" command')
        attempts = 5
        recorded_exc = None
        while attempts > 0:
            try:
                return self.__terraform_init()
            except Exception as e:
                recorded_exc = e
                attempts -= 1
                time.sleep(random.randint(5, 10))
        if attempts == 0 and recorded_exc:
            return 1, '', str(recorded_exc)

    # After: initialize_terraform
    @command_decorator(
        'start_environment',
        'Cannot start environment',
        exception_class=StartEnvironmentError,
    )
    def start_env(self):
        return self._start_env()

    def _start_env(self):
        self._logger.info(
            'Starting the environment %s...',
            self.env_name,
        )
        self._logger.debug('Running "terraform apply --auto-approve" command')
        cmd_args = ['apply', '--auto-approve', '-no-color']
        if self.TF_VARIABLES_FILE:
            cmd_args.extend(['--var-file', self.TF_VARIABLES_FILE])
        return local['terraform'].with_env(TF_LOG='TRACE').with_cwd(self._work_dir).run(
            args=cmd_args,
            retcode=None,
            timeout=CONFIG.provision_timeout,
        )

    # After: start_env
    @command_decorator(
        'initial_provision',
        'Cannot run initial provision',
        exception_class=ProvisionError,
    )
    def initial_provision(self, verbose=False):
        # To pass dictionary into Ansible variables we need to pass
        # variables itself as a dictionary thus doing this weird
        # temporary dictionary
        var_dict = {
            'repositories': self._repositories,
            'integrity_tests_dir': self._integrity_tests_dir,
            'connection_type': self.ansible_connection_type,
            'pytest_is_needed': self.pytest_is_needed,
            'development_mode': CONFIG.development_mode,
            'package_proxy': CONFIG.package_proxy,
            'cleanup_yum_conf_docs_settings': (
                CONFIG.cleanup_yum_conf_docs_settings
            ),
            'ignore_ansible_install_errors': (
                CONFIG.ignore_ansible_install_errors
            ),
            'tmt_is_needed': self.tmt_is_needed,
            'init_container': self.init_container,
            'tmt_build_packages': sorted({
                spec.rsplit('-', 2)[0]
                for spec in self._package_tests.get('packages') or []
            }),
        }
        if (
            self.tmt_is_needed
            and self.dist_name == 'almalinux'
            and self.dist_version.split('.')[0] == '8'
            and CONFIG.tmt_el8_repository_url
        ):
            var_dict['tmt_el8_repository_url'] = CONFIG.tmt_el8_repository_url
            if CONFIG.tmt_el8_repository_gpgkey:
                var_dict['tmt_el8_repository_gpgkey'] = CONFIG.tmt_el8_repository_gpgkey
        dist_major_version = self.dist_version[0]
        if self.dist_name in CONFIG.rhel_flavors and dist_major_version in ('6', '7'):
            epel_release_url = CONFIG.epel_release_urls.get(dist_major_version)
            if epel_release_url:
                var_dict['epel_release_url'] = epel_release_url
        if CONFIG.centos_baseurl:
            var_dict['centos_repo_baseurl'] = CONFIG.centos_baseurl
        cmd_args = [
            '-i',
            self.ANSIBLE_INVENTORY_FILE,
            self.ANSIBLE_PLAYBOOK,
            '-e',
            f'{var_dict}',
            '-t',
            'initial_provision',
        ]
        self._logger.info('Command args: %s', cmd_args)
        if verbose:
            cmd_args.append('-vvvv')
        cmd_args_str = ' '.join(cmd_args)
        self._logger.info('Provisioning the environment %s...', self.env_name)
        self._logger.debug(
            'Running "ansible-playbook %s" command',
            cmd_args_str,
        )
        timeout = CONFIG.provision_timeout
        if self.tmt_is_needed:
            timeout = max(timeout, CONFIG.tmt_provision_timeout)
        exit_code, out, err = self.run_ansible_command(
            cmd_args, timeout=timeout
        )
        if exit_code == COMMAND_TIMEOUT_EXIT_CODE:
            return 1, '', f'Provision has timed out: {out}\n{err}'
        if exit_code != 0:
            return 1, '', f'Provision exited abnormally: {out}\n{err}'
        return exit_code, out, err

    def get_system_info_commands_list(self) -> Dict[str, tuple]:
        self._logger.debug('Returning default system info commands list')
        basic_commands = BASE_SYSTEM_INFO_COMMANDS.copy()
        if self._dist_name in CONFIG.rhel_flavors:
            basic_commands['Installed packages'] = ('rpm', '-qa')
            basic_commands['Repositories list'] = (
                 self.pkg_manager, 'repolist'
            )
            basic_commands['Repositories details'] = (
                'find', '/etc/yum.repos.d/', '-type', 'f',
                '-exec', 'cat', '{}', '+'
            )
        else:
            basic_commands['Installed packages'] = ('dpkg', '-l')
            basic_commands['Repositories list'] = ('apt-cache', 'policy')
            basic_commands['Repositories details'] = (
                'find', '/etc/apt/', '-type', 'f', '(', '-name', '*.list*',
                '-o', '-name', '*.sources*', ')', '-exec', 'cat', '{}', '+'
            )
        return basic_commands

    @command_decorator(
        'system_info',
        'System information commands block is failed',
    )
    def run_system_info_commands(self):
        self._logger.info('Starting system info section')
        errored_commands = {}
        successful_commands = {}
        error_output = ''
        executor_params = self.get_test_executor_params()
        executor_params['timeout'] = CONFIG.commands_exec_timeout
        for section, cmd in self.get_system_info_commands_list().items():
            start = datetime.datetime.utcnow()
            self._logger.info(
                'Running "%s" for env %s',
                cmd, self.env_name
            )
            try:
                binary, *args = cmd
                result = CommandExecutor(binary, **executor_params).run(args)
                output = '\n'.join([result.stdout, result.stderr])
                if result.is_successful():
                    successful_commands[section] = output
                else:
                    errored_commands[section] = output
            except Exception as e:
                errored_commands[section] = str(e)
            finish = datetime.datetime.utcnow()
            self._logger.info(
                '"%s" for env %s took %s',
                cmd, self.env_name, str(finish - start)
            )
        success_output = '\n\n'.join((
            section + '\n' + section_out
            for section, section_out in successful_commands.items()
        ))
        if errored_commands:
            error_output = '\n\n'.join((
                section + '\n' + section_out
                for section, section_out in errored_commands.items()
            ))
        final_output = f'System info commands:\n{success_output}'
        if error_output:
            final_output += (
                f'\n\nCommands that have failed to run:\n{error_output}'
            )
        self._logger.info('System info section is finished')
        return 0, final_output, ''

    def install_package_no_log(
        self,
        package_name: str,
        package_version: Optional[str] = None,
        package_epoch: Optional[int] = None,
        module_name: Optional[str] = None,
        module_stream: Optional[str] = None,
        module_version: Optional[str] = None,
        semi_verbose: bool = False,
        verbose: bool = False,
        allow_fail: bool = False,
    ) -> Tuple[int, str, str]:
        full_pkg_name = self._detect_full_package_name(
            package_name,
            package_version=package_version,
            package_epoch=package_epoch,
        )

        self._logger.info(
            'Installing %s on %s...',
            full_pkg_name,
            self.env_name,
        )
        cmd_args = [
            '-i',
            self.ANSIBLE_INVENTORY_FILE,
            self.ANSIBLE_PLAYBOOK,
            '-e',
            f'pkg_name={full_pkg_name}',
        ]
        if module_name and module_stream and module_version:
            cmd_args.extend([
                '-e',
                f'module_name={module_name}',
                '-e',
                f'module_stream={module_stream}',
                '-e',
                f'module_version={module_version}',
            ])
        cmd_args.extend(['-t', 'install_package'])
        verbosity = ''
        if semi_verbose:
            verbosity = '-vv'
        if verbose:
            verbosity = '-vvvv'
        if verbosity:
            cmd_args.append(verbosity)
        cmd_args_str = ' '.join(cmd_args)
        self._logger.debug(
            'Running "ansible-playbook %s" command',
            cmd_args_str,
        )
        exit_code, out, err = self.run_ansible_command(
            cmd_args, timeout=CONFIG.provision_timeout
        )
        if exit_code == COMMAND_TIMEOUT_EXIT_CODE:
            self._logger.error(
                'Package was not installed due to command timeout: %s',
                f'{out}\n{err}'
            )
        if allow_fail and exit_code != 0:
            exit_code = 0
        if exit_code != 0:
            self._logger.error('Cannot install package %s: %s', full_pkg_name, err)
        return exit_code, out, err

    @command_decorator(
        'install_package',
        'Cannot install package',
        exception_class=InstallPackageError,
    )
    def install_package(
        self,
        package_name: str,
        package_version: Optional[str] = None,
        package_epoch: Optional[int] = None,
        module_name: Optional[str] = None,
        module_stream: Optional[str] = None,
        module_version: Optional[str] = None,
        semi_verbose: bool = False,
        verbose: bool = False,
        allow_fail: bool = False,
    ):
        return self.install_package_no_log(
            package_name,
            package_version=package_version,
            package_epoch=package_epoch,
            module_name=module_name,
            module_stream=module_stream,
            module_version=module_version,
            semi_verbose=semi_verbose,
            verbose=verbose,
            allow_fail=allow_fail,
        )

    def detect_protected_packages(self):
        if self.dist_name not in CONFIG.rhel_flavors:
            return []
        exit_code, stdout, stderr = self.exec_command(
            'ls', f'/etc/{self.pkg_manager}/protected.d/'
        )
        if exit_code != 0:
            return []
        files = [i.strip() for i in stdout.split('\n') if i.strip()]
        protected = []
        for file_ in files:
            exit_code, stdout, stderr = self.exec_command(
                'cat', f'/etc/{self.pkg_manager}/protected.d/{file_}',
            )
            if exit_code != 0:
                continue
            file_protected = [i.strip() for i in stdout.split('\n') if i.strip()]
            if file_protected:
                protected.extend(file_protected)
        protected.append('kernel-core')
        dnf_command = (
            r'dnf', '-q', '--qf=%{NAME}', 'repoquery', '--requires', '--resolve', '--recursive',
            *protected
        )
        exit_code, stdout, stderr = self.exec_command(*dnf_command)
        if exit_code != 0:
            self._logger.warning(
                'Cannot resolve non-uninstallable packages via DNF: %s',
                dnf_command
            )
            return protected
        dnf_protected = [i.strip() for i in stdout.split('\n') if i.strip()]
        if dnf_protected:
            protected.extend(dnf_protected)
        return list(set(protected))

    def _uninstall_package(
        self,
        package_name: str,
        package_version: Optional[str] = None,
    ):
        if package_name in CONFIG.uninstall_excluded_pkgs:
            return 0, '', ''

        if package_name in self.detect_protected_packages():
            return 0, f'Package {package_name} is protected', ''

        full_pkg_name = self._detect_full_package_name(
            package_name, package_version=package_version
        )

        self._logger.info(
            'Uninstalling %s from %s...',
            full_pkg_name,
            self.env_name,
        )
        cmd_args = [
            '-i',
            self.ANSIBLE_INVENTORY_FILE,
            self.ANSIBLE_PLAYBOOK,
            '-e',
            f'pkg_name={full_pkg_name}',
        ]
        cmd_args.extend(['-t', 'uninstall_package'])
        cmd_args_str = ' '.join(cmd_args)
        self._logger.debug(
            'Running "ansible-playbook %s" command',
            cmd_args_str,
        )

        exit_code, out, err = self.run_ansible_command(
            cmd_args, timeout=CONFIG.provision_timeout
        )
        if exit_code == COMMAND_TIMEOUT_EXIT_CODE:
            self._logger.error(
                'Package was not uninstalled due to command timeout: %s',
                f'{out}\n{err}'
            )
        elif exit_code != 0:
            self._logger.error('Cannot uninstall package %s: %s', full_pkg_name, err)
        return exit_code, out, err

    def ensure_package_is_uninstalled(self, package_name: str):
        package_exists = self.check_package_existence(package_name)
        if package_exists:
            self._uninstall_package(package_name)

    @command_decorator(
        'uninstall_package',
        'Cannot uninstall package',
        exception_class=UninstallPackageError,
    )
    def uninstall_package(self, package_name: str):
        return self._uninstall_package(package_name)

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
        package_version:    optional, str
            Package version

        Returns
        -------
        tuple
            Exit code, stdout and stderr from executed command

        """
        cmd_args = [
            '--tap-stream',
            '--tap-files',
            '--tap-outdir',
            self._artifacts_dir,
            '--hosts',
            'ansible://all',
            '--ansible-inventory',
            self._inventory_file_path,
            '--package-name',
            package_name,
        ]
        if self.ansible_connection_type == 'ssh':
            cmd_args.append('--force-ansible')
        full_pkg_name = package_name
        if package_version:
            full_pkg_name = f'{package_name}-{package_version}'
            cmd_args.extend(('--package-version', package_version))
        cmd_args.append('tests')
        self._logger.info(
            'Running package integrity tests for %s on %s...',
            full_pkg_name,
            self.env_name,
        )
        return local['py.test'].with_cwd(self._integrity_tests_dir).run(
            args=cmd_args,
            retcode=None,
            timeout=CONFIG.tests_exec_timeout,
        )

    @staticmethod
    def prepare_gerrit_repo_url(url: str) -> str:
        parsed = urllib.parse.urlparse(url)
        if CONFIG.gerrit_username:
            netloc = f'{CONFIG.gerrit_username}@{parsed.netloc}'
        else:
            netloc = parsed.netloc
        return urllib.parse.urlunparse(
            (
                parsed.scheme,
                netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )

    def clone_third_party_repo(
        self,
        repo_url: str,
        git_ref: str,
    ) -> Optional[Path]:
        git_repo_path = None
        if repo_url.endswith('.git'):
            func = clone_git_repo
        elif 'gerrit' in repo_url:
            func = clone_gerrit_repo
        else:
            self._logger.debug('An unknown repository format, skipping')
            return git_repo_path
        self._logger.info('Cloning %s to %s', repo_url, self._work_dir)
        repo_name = os.path.basename(repo_url)
        if not repo_name.endswith('.git'):
            repo_name += '.git'
        repo_reference_dir = None
        if CONFIG.git_reference_directory:
            repo_reference_dir = os.path.join(
                CONFIG.git_reference_directory, repo_name)
        repo_path = None
        for attempt in range(1, 6):
            try:
                repo_path = func(
                    repo_url,
                    git_ref,
                    self._work_dir,
                    self._logger,
                    reference_directory=repo_reference_dir
                )
            except (ProcessExecutionError, ProcessTimedOut):
                pass
            if not repo_path:
                self._logger.warning(
                    'Attempt %d to clone %s locally has failed',
                    attempt, repo_url
                )
                self._logger.debug('Sleeping before making another attempt')
                time.sleep(random.randint(5, 10))
            else:
                break
        return repo_path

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
        raise NotImplementedError

    def check_package_existence(
        self,
        package_name: str,
        package_version: Optional[str] = None,
    ) -> bool:
        if self.dist_name in CONFIG.rhel_flavors:
            cmd = ('rpm', '-q', package_name)
        elif self.dist_name in CONFIG.debian_flavors:
            cmd = ('dpkg-query', '-Wf', r'${db:Status-Status} ${Package}\n',
                   package_name)
        else:
            raise ValueError(f'Unknown distribution: {self.dist_name}')
        exit_code, stdout, stderr = self.exec_command(*cmd)
        installed = exit_code == 0
        if installed and package_version:
            return package_version in stdout
        return installed

    def ensure_package_is_installed(
        self,
        package_name: str,
        package_version: Optional[str] = None,
        package_epoch: Optional[int] = None,
    ):
        package_installed = self.check_package_existence(
            package_name,
            package_version=package_version,
        )
        if not package_installed:
            self.install_package_no_log(
                package_name,
                package_version=package_version,
                package_epoch=package_epoch,
                semi_verbose=True
            )

    def get_init_script(self, tests_dir: Path) -> Optional[Path]:
        init = None
        for test in tests_dir.iterdir():
            if test.is_dir():
                # Usually ansible directory will contain 0_init.yml
                if test.name == 'ansible':
                    ansible_init = Path(test, '0_init.yml')
                    if ansible_init.exists():
                        init = ansible_init
                continue
            if test.name in self.INIT_TESTS:
                init = test
                continue
        return init

    def find_tests(self, tests_dir: str) -> List[Path]:
        self._logger.info('Looking tests on the remote in %s', tests_dir)
        if not tests_dir.endswith('/'):
            tests_dir += '/'
        _, stdout, _ = self.exec_command(
            'find', tests_dir, '-maxdepth', '1', '-type', 'f', '-o', '-type', 'l'
        )
        tests_list = [Path(i) for i in stdout.split('\n')]
        self._logger.debug('Tests list: %s', tests_list)
        tests_list.sort()
        organized_tests_list = []
        install = None
        for test in tests_list:
            if test.is_dir() or test.name in self.INIT_TESTS:
                continue
            if test.name == '0_install':
                install = test
                continue
            else:
                organized_tests_list.append(test)
        # 0_init is executed elsewhere, 0_install should be the first here
        if install:
            organized_tests_list.insert(0, install)
        return organized_tests_list

    def detect_executor(self, test_path: str) -> DetectExecutorResult:
        extension = Path(test_path).suffix
        if extension in EXECUTORS_MAPPING:
            return EXECUTORS_MAPPING[extension]
        # Try to detect file format with magic
        _, magic_out, _ = self.exec_command('file', test_path)
        if 'symbolic link' in magic_out:
            target_file = magic_out.split(' ')[-1].strip('\n`\'"')
            new_path = os.path.join(os.path.dirname(test_path), target_file)
            _, magic_out, _ = self.exec_command('file', new_path)
        if 'directory' in magic_out:
            self._logger.info("Skipping %s since it's a directory", test_path)
            return
        for regex, executor_class_ in FILE_TYPE_REGEXES_MAPPING.items():
            if re.search(regex, magic_out, re.IGNORECASE):
                return executor_class_  # noqa
        return ShellExecutor  # noqa

    def detect_python_binary(
        self,
        test_path: Union[Path, str]
    ) -> Tuple[str, str]:
        default_python = 'python3'
        if (self.dist_name in CONFIG.rhel_flavors
                and self.dist_version.startswith(('6', '7'))):
            default_python = 'python'
        with open(test_path, 'rt') as f:
            shebang = f.readline()
            result = INTERPRETER_REGEX.search(shebang)
            if not result:
                return default_python, ''
            result_dict = result.groupdict()
            if 'python_interpreter' not in result_dict:
                return default_python, ''
            interpreter = result_dict['python_interpreter']
            options = ''
            if 'options' in result_dict:
                options = result_dict['options'].strip()
            return interpreter, options

    def _skip_third_party_test(
        self,
        test_file: Path,
        skipped_tests: List[str],
    ) -> bool:
        """
        Checks if the third party test is skipped and remembers it if so.

        Parameters
        ----------
        test_file : Path
            Test file.
        skipped_tests : list
            Skipped tests, a single third party test is skipped as
            third_party_test_<test file>, where the file may be a pattern.

        Returns
        -------
        bool
        """
        key = get_third_party_test_key(test_file.name)
        if not any(fnmatch.fnmatchcase(key, test) for test in skipped_tests):
            return False
        self._logger.info('Skipping the third party test %s', test_file.name)
        if key not in self._skipped_third_party_tests:
            self._skipped_third_party_tests.append(key)
        return True

    def _run_test_file(
        self,
        test_file: Path,
        remote_workdir: str,
        local_workdir: str,
        executors_cache: dict,
        local_tests_path: Path,
    ) -> List[str]:
        executor_params = self.get_test_executor_params()
        executor_params['timeout'] = CONFIG.tests_exec_timeout
        workdir = remote_workdir
        errors = []
        executor_class = self.detect_executor(
            os.path.join(remote_workdir, test_file.name)
        )
        if not executor_class:
            self._logger.warning(
                'Cannot get executor for test %s',
                test_file
            )
            return errors
        self._logger.info('Running %s', test_file)
        self._logger.debug(
            'Executor: %s', executor_class.__name__
        )
        if executor_class == AnsibleExecutor:
            cmd_args = [test_file]
            workdir = local_workdir
            executor_params['binary_name'] = self.ansible_playbook_binary
        else:
            cmd_args = [test_file.name]
            executor_params.pop('binary_name', None)
        if executor_class == CommandExecutor:
            local_file_location = local_tests_path / test_file.name
            python, options = self.detect_python_binary(local_file_location)
            if options:
                cmd_args.insert(0, options)
            executor = CommandExecutor(python, **executor_params)
        else:
            if executor_class in executors_cache:
                executor = executors_cache[executor_class]
            else:
                executor: Union[
                    AnsibleExecutor,
                    BatsExecutor,
                    CommandExecutor,
                    ShellExecutor,
                ] = executor_class(**executor_params)
                if executor_class != CommandExecutor:
                    executors_cache[executor_class] = executor
        self._logger.debug(
            'Running the third party test %s on %s...',
            test_file.name,
            self.env_name,
        )
        try:
            key = get_third_party_test_key(test_file.name)
            self.run_third_party_test(
                executor=executor,
                cmd_args=cmd_args,
                docker_args=['--workdir', workdir],
                workdir=workdir,
                artifacts_key=key,
                additional_section_name=THIRD_PARTY_SECTION_NAME,
                env_vars=self._test_env.get('extra_env_vars', []),
            )
        except ThirdPartyTestError:
            errors.append(f'Test {test_file.name} has failed')
        except Exception:
            errors.append(
                f'Test {test_file.name} failed:\n{traceback.format_exc()}'
            )
            self._logger.exception(
                'An unknown error occurred during the test execution'
            )
        return errors

    @command_decorator(
        f'{THIRD_PARTY_SECTION_NAME}_tests_wrapper',
        'Preparation/running third party tests has failed',
        ThirdPartyTestError,
    )
    def run_third_party_tests(
        self,
        package_name: str,
        package_version: Optional[str] = None,
        package_epoch: Optional[int] = None,
        skipped_tests: Optional[List[str]] = None,
    ):
        if not self._test_configuration:
            return 0, 'Nothing to run', ''
        skipped_tests = skipped_tests or []
        errors = []
        executors_cache = {}

        executor_params = self.get_test_executor_params()
        executor_params['timeout'] = CONFIG.tests_exec_timeout
        for test in self._test_configuration['tests']:
            git_ref = test.get('git_ref', 'master')
            repo_url = test['url']
            test_dir = test['test_dir']
            tests_to_run = test.get('tests_to_run', [])
            repo_url = (
                self.prepare_gerrit_repo_url(repo_url)
                if 'gerrit' in repo_url
                else repo_url
            )
            test_repo_path = self.clone_third_party_repo(repo_url, git_ref)
            if not test_repo_path:
                errors.append(f'Cannot clone test repository {repo_url}')
                continue
            remote_workdir = os.path.join(
                CONFIG.tests_base_dir,
                test_repo_path.name,
                test_dir,
            )
            local_workdir = self._work_dir
            tests_path = Path(test_repo_path, test_dir)
            if not tests_path.exists():
                self._logger.warning('Directory %s does not exist', tests_path)
                self._logger.warning('Skipping test configuration')
                continue
            init_test = self.get_init_script(tests_path)
            if init_test and not self._skip_third_party_test(
                init_test,
                skipped_tests,
            ):
                self._run_test_file(
                    init_test,
                    remote_workdir,
                    local_workdir,
                    executors_cache,
                    tests_path,
                )
            tests_list = self.find_tests(remote_workdir)
            # Check if package has 0_init-like script
            for test_file in tests_list:
                if tests_to_run and test_file.name not in tests_to_run:
                    continue
                if self._skip_third_party_test(test_file, skipped_tests):
                    continue
                if (('0_init' not in test_file.name
                     or '0_install' not in test_file.name)):
                    self.ensure_package_is_installed(
                        package_name,
                        package_version=package_version,
                        package_epoch=package_epoch,
                    )
                test_errors = self._run_test_file(
                    test_file,
                    remote_workdir,
                    local_workdir,
                    executors_cache,
                    tests_path,
                )
                if test_errors:
                    errors.extend(test_errors)
            git_reset_hard(test_repo_path, self._logger)
        if errors:
            return 1, '', '\n'.join(errors)
        return 0, 'Third-party tests have passed', ''

    def copy_to_env(
        self,
        local_path: str,
        remote_path: str,
    ) -> Tuple[int, str, str]:
        """Copies a file or a directory into the environment."""
        raise NotImplementedError

    def copy_from_env(
        self,
        remote_path: str,
        local_path: str,
    ) -> Tuple[int, str, str]:
        """Copies a directory from the environment to a new local directory."""
        raise NotImplementedError

    def is_env_running(self) -> bool:
        return True

    def _tmt_context_args(self, context: Dict[str, str]) -> List[str]:
        args = []
        for key, value in context.items():
            args.extend(['-c', f'{key}={value}'])
        return args

    def _install_tmt_build_packages(
        self,
        packages: List[str],
        build_repo: Optional[str],
        module: Optional[str] = None,
    ) -> Tuple[int, str, str]:
        if not build_repo or not any(repo['name'] == build_repo for repo in self.repositories):
            return 1, '', 'No build repository for the requested RPMs'
        expected = set(packages)
        try:
            arches = sorted({spec.rsplit('.', 1)[1] for spec in expected})
        except IndexError:
            return 1, '', 'Expected exact name-[epoch:]version-release.arch RPM specs'

        self._logger.info('Installing the build packages for tmt tests')
        if module:
            code, out, err = self.exec_command(self.pkg_manager, 'module', 'enable', '-y', module)
            if code:
                return 1, out, f'Cannot enable module {module}: {err}'

        code, out, err = self.exec_command('mkdir', '-p', TEST_ARTIFACTS_DIR)
        if code:
            return 1, out, f'Cannot create {TEST_ARTIFACTS_DIR}: {err}'
        for attempt in range(1, 4):
            code, out, err = self.exec_command(
                self.pkg_manager, 'download', f'--repo={build_repo}',
                f'--arch={",".join(arches)}', '--destdir', TEST_ARTIFACTS_DIR,
                *packages,
            )
            if code == 0:
                break
            self._logger.warning('Attempt %d to download the build RPMs failed', attempt)
            if attempt < 3:
                time.sleep(random.randint(5, 10))
        if code:
            return 1, out, f'Cannot download the build RPMs from {build_repo}: {err}'

        # Compare both exact NEVRA and RPM header identity. A preinstalled
        # package of the same NEVRA may have come from another provider.
        query_format = (
            '%{NAME}-%|EPOCH?{%{EPOCH}:}:{}|%{VERSION}-%{RELEASE}.%{ARCH} '
            '%|SHA256HEADER?{%{SHA256HEADER}}:{%{SHA1HEADER}}|\n'
        )

        def identities(output):
            records = {}
            for line in output.splitlines():
                fields = line.split()
                if len(fields) == 2:
                    spec, digest = fields
                    if re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', digest):
                        records.setdefault(spec.replace('-0:', '-'), set()).add(digest)
            return records

        rpm_glob = f'{TEST_ARTIFACTS_DIR}/*.rpm'
        code, out, err = self.exec_command(
            'bash', '-c', f'rpm -qp --qf {shlex.quote(query_format)} {rpm_glob}',
        )
        downloaded = identities(out)
        expected = {spec.replace('-0:', '-') for spec in expected}
        if code or downloaded.keys() != expected or any(
            len(digests) != 1 for digests in downloaded.values()
        ):
            return 1, out, (
                f'Wrong build RPMs downloaded from {build_repo}. '
                f'Missing: {", ".join(sorted(expected - downloaded.keys())) or "none"}. '
                f'Unexpected: {", ".join(sorted(downloaded.keys() - expected)) or "none"}. '
                f'{err}'
            )

        install_code, install_out, install_err = self.exec_command(
            'bash', '-c', f'{self.pkg_manager} -y install {rpm_glob}',
        )
        # Some packages of a build exclude each other, e.g. brltty and
        # brltty-minimal: install the main one. The image may have the
        # variant (coreutils-single), only --allowerasing replaces it
        names = {spec: spec.rsplit('-', 2)[0] for spec in sorted(downloaded)}
        variants = {}
        while install_code:
            found = find_conflicting_variants(
                f'{install_out}\n{install_err}', names.values(),
            )
            if found.keys() <= variants.keys():
                break
            variants.update(found)
            install_code, install_out, install_err = self.exec_command(
                self.pkg_manager, '-y', 'install', '--allowerasing',
                *(
                    # The file names have no epoch
                    f'{TEST_ARTIFACTS_DIR}/{re.sub("-[0-9]+:", "-", spec)}.rpm'
                    for spec, name in names.items() if name not in variants
                ),
            )
        excluded = {
            spec: f'conflicts with {variants[name]} of the same build'
            for spec, name in names.items() if name in variants
        }
        code, out, err = self.exec_command('rpm', '-qa', '--qf', query_format)
        installed = identities(out) if code == 0 else {}
        missing = sorted(
            spec for spec, digests in downloaded.items()
            if spec not in excluded
            and not digests <= installed.get(spec, set())
        )
        self._tmt_report['installed_packages'] = sorted(
            expected - set(missing) - excluded.keys()
        )
        if excluded:
            self._tmt_report['excluded_packages'] = [
                {'name': spec, 'reason': reason}
                for spec, reason in excluded.items()
            ]
        if install_code or code or missing:
            return 1, install_out, (
                'Cannot install and verify the requested build RPMs. '
                f'Missing or different build artifact: {", ".join(missing) or "none"}. '
                f'{install_err} {err}'
            )
        log = [
            f'Installed build packages from {build_repo}: '
            f'{", ".join(self._tmt_report["installed_packages"])}'
        ]
        log.extend(
            f'Not installed: {spec}, {reason}'
            for spec, reason in excluded.items()
        )
        return 0, '\n'.join(log), ''

    def _export_tmt_plans(
        self,
        workdir: str,
        context_args: List[str],
        plans: List[str],
        log: List[str],
    ) -> Tuple[Dict[str, dict], Dict[str, dict]]:
        """
        "tmt plans export" of the plans by name, {} if it fails: as
        PyYAML reads it and verbatim (parse_exported_plans).
        """
        exit_code, stdout, stderr = self.exec_command(
            'tmt',
            *context_args,
            'plans',
            'export',
            '--how',
            'yaml',
            *[plan_name_regex(plan) for plan in plans],
            workdir=workdir,
        )
        if exit_code != 0:
            log.append(f'"tmt plans export" has failed:\n{stderr}')
            return {}, {}
        try:
            return tuple(
                {
                    plan['name']: plan
                    for plan in parse_exported_plans(stdout, verbatim=verbatim)
                    if isinstance(plan.get('name'), str)
                }
                for verbatim in (False, True)
            )
        except Exception as e:
            log.append(f'Cannot parse "tmt plans export": {e}')
            return {}, {}

    def _exclude_tmt_tests_in_plans(
        self,
        repo_path: Path,
        remote_src: str,
        plans: List[str],
        exported: Dict[str, dict],
        rules: TmtSkipRules,
        context_args: List[str],
        log: List[str],
    ) -> Dict[str, str]:
        """
        Writes <plan>/main.fmf into the copy of the tests in the
        environment: the discover phases of the plan as "tmt plans
        export" gives them, without the tests the skip rules match
        (exclude_from_discover). fmf reads the directory of a node last,
        so they override what the other files give the plan, and
        "discover+: []" drops a "discover+" of those files, which would
        apply once more. The tmt run that executes the tests applies them
        to the tests it discovers itself, phase by phase.

        exported is the verbatim export (parse_exported_plans): the
        phases are written back as tmt has written them, the other keys
        of an existing main.fmf stay as they are (write_plan_discover).
        PyYAML reads YAML 1.1, tmt YAML 1.2: what PyYAML would write back
        isn't always what tmt has read ("yes" becomes true).

        tmt applies the adjust rules of the plan on top again: a rule
        that changes discover under the context of the run would apply
        twice. "tmt plans export" has to give the plan as before, value
        by value as text, only with the new discover, or its file is put
        back.

        Returns {plan: why} for the plans left as they are.
        """
        unchanged = {}
        written = {}
        for plan in plans:
            data = exported.get(plan)
            if not data:
                unchanged[plan] = '"tmt plans export" has not given the plan'
                continue
            if data.get('plan'):
                unchanged[plan] = 'the plan imports another one'
                continue
            phases = plan_discover_phases(data)
            discover = exclude_from_discover(phases, rules)
            if discover == phases:
                continue
            relative = Path(plan.lstrip('/'), 'main.fmf')
            original = Path(repo_path, relative)
            try:
                text = write_plan_discover(
                    original.read_text() if original.is_file() else '', discover,
                )
            except (OSError, ValueError, yaml.YAMLError) as exc:
                unchanged[plan] = f'Cannot write the skip rules into {relative}: {exc}'
                continue
            local = Path(self._work_dir, 'tmt_plans', relative)
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_text(text)
            remote = f'{remote_src}/{relative}'
            self.exec_command('mkdir', '-p', f'{remote_src}/{relative.parent}')
            exit_code, _, stderr = self.copy_to_env(str(local), remote)
            if exit_code != 0:
                unchanged[plan] = f'Cannot copy {relative} into the environment: {stderr}'
                continue
            written[plan] = (discover, original if original.is_file() else None, remote)
        if not written:
            return unchanged

        def normalized(data: dict) -> dict:
            # Where the data come from: tmt >= 1.77 lists the files of the
            # node, <plan>/main.fmf too
            data = {
                key: value for key, value in data.items()
                if key not in ('sources', 'web-link')
            }
            return dict(data, discover=plan_discover_phases(data))

        _, changed = self._export_tmt_plans(remote_src, context_args, list(written), log)
        for plan, (discover, original, remote) in written.items():
            expected = normalized(dict(exported[plan], discover=discover))
            got = normalized(changed[plan]) if plan in changed else {}
            if got == expected:
                log.append(f'Skip rules of {plan}: {Path(plan.lstrip("/"), "main.fmf")}')
                continue
            different = sorted(
                str(key) for key in {*expected, *got} if expected.get(key) != got.get(key)
            )
            unchanged[plan] = (
                'tmt gives another plan with the excluded tests '
                f'(different: {", ".join(different)}): {got.get("discover")}'
            )
            if original:
                self.copy_to_env(str(original), remote)
            else:
                self.exec_command('rm', '-f', remote)
        return unchanged

    def _read_tmt_discovery(
        self,
        run_dir: str,
        plans: List[str],
    ) -> Tuple[Dict[str, str], Dict[str, List[DiscoveredTest]]]:
        """The tests "tmt run discover" has found in run_dir."""
        errors = {}
        discovered = {}
        for plan in plans:
            path = f'{run_dir}{plan}/discover'
            try:
                code, status, _ = self.exec_command('cat', f'{path}/step.yaml')
                if code or parse_step_status(status) != 'done':
                    errors[plan] = 'discover failed'
                    continue
                code, text, err = self.exec_command('cat', f'{path}/tests.yaml')
                if code:
                    errors[plan] = f'Cannot read discovered tests: {err}'
                    continue
                discovered[plan] = parse_discovered_tests(text)
            except (ValueError, yaml.YAMLError) as exc:
                errors[plan] = str(exc)
        return errors, discovered

    @staticmethod
    def _read_tmt_plan(
        plan_dir: Path, plan: str, tmt_output: str,
    ) -> Tuple[List[TmtResult], str]:
        def status(step):
            path = plan_dir / step / 'step.yaml'
            return parse_step_status(path.read_text()) if path.is_file() else None

        results = []
        try:
            if not plan_dir.is_dir():
                return results, 'plan not run'
            if status('discover') != 'done':
                return results, 'discover failed'
            results_file = plan_dir / 'execute' / 'results.yaml'
            if results_file.is_file():
                results = read_plan_results(results_file.read_text(), plan)
            if not results and plan_had_no_tests(tmt_output, plan):
                discovered = plan_dir / 'discover' / 'tests.yaml'
                if discovered.is_file() and not read_discovered_tests(discovered.read_text()):
                    return [], ''
            steps = ['provision', 'prepare', 'execute', 'report', 'finish']
            if (plan_dir / 'cleanup').is_dir():
                steps.append('cleanup')
            for step in steps:
                if status(step) != 'done':
                    return results, f'{step} failed'
            if not results or any(result.result == 'pending' for result in results):
                return results, 'execute has missing or pending results'
        except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
            return results, f'Cannot read tmt plan: {exc}'
        return results, ''

    def _add_skipped_tmt_test(self, key: str):
        if key not in self._skipped_tmt_tests:
            self._skipped_tmt_tests.append(key)

    def _record_tmt_results(
        self,
        results: List[TmtResult],
        local_run_dir: Path,
    ):
        section = self._artifacts.setdefault(TMT_SECTION_NAME, {})
        reported = []
        for key, result in zip(make_result_keys(results), results):
            if result.skipped:
                self._add_skipped_tmt_test(key)
                continue
            output = ''
            output_log = get_output_log(result)
            relative = Path(output_log) if output_log else None
            if relative and not relative.is_absolute() and '..' not in relative.parts:
                output_path = Path(
                    local_run_dir,
                    result.plan.lstrip('/'),
                    'execute',
                    relative,
                )
                if output_path.is_file():
                    output = output_path.read_text(errors='replace')
            summary = format_result_summary(result, read_output_tail(output))
            section[key] = {
                'exit_code': 0 if result.success else 1,
                'stdout': format_result_summary(result) + '\n\n' + output,
                'stderr': '',
                'tmt': {
                    'name': result.name,
                    'plan': result.plan,
                    'result': result.result,
                    'duration': result.duration,
                    'note': result.note,
                    'summary': self.redact(summary),
                },
            }
            reported.append(result)
        return reported

    def _run_tmt_tests(
        self,
        package_tests: PackageTests,
        skipped_tests: List[str],
        module: Optional[str],
    ) -> Tuple[int, str, str]:
        tmt_config = package_tests.tmt
        report = self._tmt_report
        report.update({
            'url': package_tests.url,
            'commit': package_tests.commit,
        })
        log = [f'Tests: {package_tests.url} at {package_tests.commit}']
        requested = list(dict.fromkeys(tmt_config.plans)) if tmt_config else []
        plan_reports = {
            plan: {'name': plan, 'error': 'plan not run'}
            for plan in requested
        }
        report['plans'] = list(plan_reports.values())
        report['counts'] = {}
        if not tmt_config or not tmt_config.plans:
            log.append('No tmt plans to run')
            return 1, '\n'.join(log), 'No tmt plans were requested'

        def fail_before_run(error: str) -> Tuple[int, str, str]:
            for entry in plan_reports.values():
                entry['error'] = self.redact(error)
            return 1, '\n'.join(log), error

        repo_path, error = fetch_git_commit(
            package_tests.url,
            package_tests.commit,
            Path(self._work_dir, 'tmt_tests'),
            self._logger,
        )
        if not repo_path:
            return fail_before_run(error)
        dirs = TmtDirs.new()
        remote_src = f'{dirs.tests}/{repo_path.name}'
        self.exec_command('mkdir', '-p', dirs.tests)
        exit_code, _, stderr = self.copy_to_env(str(repo_path), remote_src)
        if exit_code != 0:
            return fail_before_run(f'Cannot copy the tests into the environment:\n{stderr}')

        if package_tests.packages:
            exit_code, stdout, stderr = self._install_tmt_build_packages(
                package_tests.packages, package_tests.build_repository, module=module,
            )
            log.append(stdout)
            if exit_code != 0:
                return fail_before_run(stderr)

        _, os_release, _ = self.exec_command('cat', '/etc/os-release')
        context, ignored_keys = build_tmt_context(
            parse_os_release(os_release),
            self.dist_version,
            self.dist_arch,
            tmt_config.context,
        )
        report['context'] = context
        context_args = self._tmt_context_args(context)
        log.append(
            'tmt context: '
            + ' '.join(f'{key}={value}' for key, value in context.items())
        )
        if ignored_keys:
            log.append(
                'Context set by ALTS, ignored in the request: '
                + ', '.join(ignored_keys)
            )

        exported, exported_verbatim = self._export_tmt_plans(
            remote_src,
            context_args,
            tmt_config.plans,
            log,
        )
        internal_plans = find_internal_plans(tmt_config.plans, list(exported.values()))
        report['excluded_plans'] = [
            {'name': plan, 'reason': self.redact(reason)}
            for plan, reason in internal_plans.items()
        ]
        for plan, reason in internal_plans.items():
            plan_reports[plan]['error'] = self.redact(f'excluded: {reason}')
            log.append(f'Plan {plan} is not run: {reason}')
        plans = [plan for plan in requested if plan not in internal_plans]
        if not plans:
            return 1, '\n'.join(log), 'All requested tmt plans were excluded'

        _, tmt_help, tmt_help_err = self.exec_command('tmt', '--help')
        command_options = {
            'environment': tmt_config.environment,
            'test_filter': tmt_config.filter,
            'feeling_safe': '--feeling-safe' in tmt_help + tmt_help_err,
            'timeout': CONFIG.tmt_exec_timeout,
        }
        rules = TmtSkipRules(skipped_tests)
        phase_names = {
            plan: [phase['name'] for phase in plan_discover_phases(exported.get(plan, {}))]
            for plan in plans
        }
        if rules:
            # The tests the skip rules leave out, for skipped_tests. The
            # run that executes the tests leaves them out itself, by the
            # exclude of the discover phases, from what it discovers.
            # It isn't a resumed run either: on tmt 1.26 a run resumed
            # from discover/tests.yaml loses the beakerlib libraries of
            # the tests, it keeps only their packages, and "rlImport
            # --all" finds nothing.
            discover_code, discover_out, discover_err = self.exec_command(
                *build_tmt_command(
                    plans, context, discover_only=True,
                    run_dir=dirs.discover, **command_options,
                ),
                workdir=remote_src,
                timeout=CONFIG.tmt_exec_timeout + 300,
            )
            filter_errors, discovered = self._read_tmt_discovery(dirs.discover, plans)
            if discover_code or filter_errors:
                report['tmt_exit_code'] = discover_code
                for plan, error in filter_errors.items():
                    details = extract_step_errors(f'{discover_out}\n{discover_err}', plan)
                    plan_reports[plan]['error'] = self.redact(
                        f'{error}: {details[0]}' if details else error,
                    )
                log.extend(['tmt discovery output:', discover_out, discover_err])
                return 1, '\n'.join(log), 'Cannot apply tmt skips before execution'
            excluded = {}
            for plan, tests in discovered.items():
                if not phase_names[plan]:
                    phase_names[plan] = sorted({test.phase for test in tests})
                several = len(phase_names[plan]) > 1
                excluded[plan] = [
                    test for test in tests
                    if rules.match(test.name, test.phase if several else None)
                ]
            unchanged = self._exclude_tmt_tests_in_plans(
                repo_path, remote_src, plans, exported_verbatim, rules, context_args, log,
            )
            for plan, reason in unchanged.items():
                if excluded.get(plan):
                    error = f'Cannot leave the skipped tests out: {reason}'
                    plan_reports[plan]['error'] = self.redact(error)
                    log.append(f'Plan {plan} is not run. {error}')
                else:
                    log.append(f'Plan {plan} runs as it is, no skip rule matches its tests: {reason}')
            plans = [plan for plan in plans if not (plan in unchanged and excluded.get(plan))]
            if not plans:
                return 1, '\n'.join(log), 'Cannot leave the skipped tests out of the plans'
            for plan in plans:
                for test in excluded.get(plan, []):
                    self._add_skipped_tmt_test(get_tmt_test_key(test.name))
            if self._skipped_tmt_tests:
                log.append('Skipped tests:')
                log.extend(f'  {key}' for key in self._skipped_tmt_tests)

        cmd = build_tmt_command(plans, context, run_dir=dirs.run, **command_options)
        log.append(f'Command: {" ".join(shlex.quote(arg) for arg in cmd)}')
        self._logger.info('Running tmt tests on %s', self.env_name)
        try:
            tmt_exit_code, tmt_stdout, tmt_stderr = self.exec_command(
                *cmd,
                workdir=remote_src,
                timeout=CONFIG.tmt_exec_timeout + 300,
            )
        except ProcessTimedOut:
            tmt_exit_code, tmt_stdout, tmt_stderr = (
                COMMAND_TIMEOUT_EXIT_CODE, '', 'tmt has timed out',
            )
        report['tmt_exit_code'] = tmt_exit_code
        log.append(f'tmt exit code: {tmt_exit_code}')
        env_running = self.is_env_running()
        if not env_running:
            log.append(
                'The environment has stopped during the tmt run, '
                'probably a test rebooted it'
            )

        local_run_dir = Path(self._work_dir, 'tmt_run', dirs.token)
        local_run_dir.parent.mkdir(parents=True, exist_ok=True)
        exit_code, _, stderr = self.copy_from_env(dirs.run, str(local_run_dir))
        log.extend(['', 'tmt output:', tmt_stdout, tmt_stderr])
        if exit_code:
            return 1, '\n'.join(log), f'Cannot copy the tmt run directory: {stderr}'

        results = []
        tmt_output = f'{tmt_stdout}\n{tmt_stderr}'
        for plan in plans:
            plan_dir = local_run_dir / plan.lstrip('/')
            plan_results, error = self._read_tmt_plan(plan_dir, plan, tmt_output)
            if any(
                rules.match(result.name, result_phase(result.name, phase_names[plan]))
                for result in plan_results
            ):
                error = 'A test excluded from this plan was reported by tmt'
            results.extend(plan_results)
            entry = plan_reports[plan]
            if error:
                details = extract_step_errors(tmt_output, plan, error.split()[0])
                entry['error'] = self.redact(f'{error}: {details[0]}' if details else error)
            else:
                entry.pop('error')
                entry['counts'] = count_outcomes(plan_results)

        reported = self._record_tmt_results(results, local_run_dir)
        report['counts'] = count_outcomes(reported)
        errors = [
            f'{entry["name"]}: {entry["error"]}'
            for entry in report['plans'] if 'error' in entry
        ]
        if not env_running:
            errors.append('The environment stopped during tmt')
        if not tmt_exit_matches_results(tmt_exit_code, results):
            errors.append(f'tmt exit code {tmt_exit_code} is not explained by the test results')
        log.append('Results:')
        log.extend(f'  {entry["name"]}: {entry.get("counts", entry.get("error"))}'
                   for entry in report['plans'])
        return int(bool(errors)), '\n'.join(log), '\n'.join(errors)

    @command_decorator(
        TMT_STAGE_NAME,
        'tmt tests stage has failed',
        exception_class=TmtTestsError,
    )
    def run_tmt_tests(
        self,
        package_tests: Union[dict, PackageTests],
        skipped_tests: Optional[List[str]] = None,
        module: Optional[str] = None,
    ):
        """
        Runs the tmt plans of tests/<pkg> (ALTS-5). A failed tmt test
        doesn't fail the stage, it's reported in the "tmt" section;
        the stage fails only if it is broken itself: the tests can't be
        fetched, a plan has no results.
        """
        if isinstance(package_tests, dict):
            package_tests = PackageTests(**package_tests)
        try:
            return self._run_tmt_tests(package_tests, skipped_tests or [], module)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            self._logger.exception('tmt tests stage has failed')
            return 1, '', traceback.format_exc()

    def publish_artifacts_to_storage(self):
        # Should upload artifacts from artifacts directory to preferred
        # artifacts storage (S3, Minio, etc.)

        if CONFIG.logs_uploader_config.skip_artifacts_upload:
            self._logger.warning(
                'Skipping artifacts upload due to configuration',
            )
            return

        def replace_host_name(log_string) -> str:
            return re.sub(r'\[local\]', f'[{self._task_id}]', log_string)

        def write_to_file(file_base_name: str, artifacts_section: dict):
            log_file_path = os.path.join(
                self._artifacts_dir,
                f'{get_log_file_base_name(file_base_name)}_{self._task_id}.log',
            )
            with open(log_file_path, 'wb') as fd:
                stdout_ = replace_host_name(artifacts_section["stdout"])
                file_content = (
                    f'\nTask ID: {self._task_id}\n'
                    f'Time: {datetime.datetime.utcnow().isoformat()}\n'
                    f'Exit code: {artifacts_section["exit_code"]}\n'
                    f'Stdout:\n\n{stdout_}'
                )
                if artifacts_section.get('stderr'):
                    stderr = replace_host_name(artifacts_section["stderr"])
                    file_content += f'\n\nStderr:\n\n{stderr}'
                fd.write(gzip.compress(self.redact(file_content).encode()))

        for artifact_key, content in self.artifacts.items():
            if artifact_key in TESTS_SECTIONS_NAMES:
                for inner_artifact_key, inner_content in content.items():
                    log_base_name = inner_artifact_key
                    if not log_base_name.startswith(artifact_key):
                        log_base_name = f'{artifact_key}_{inner_artifact_key}'
                    write_to_file(log_base_name, inner_content)
            elif artifact_key == 'initialize_terraform':
                stdout = content['stdout']
                content['stdout'] = f'Task ID: {self._task_id}\n\n{stdout}'
                write_to_file(artifact_key, content)
            else:
                write_to_file(artifact_key, content)

        upload_dir = os.path.join(
            CONFIG.logs_uploader_config.artifacts_root_directory,
            self._task_id,
        )
        try:
            artifacts = self._uploader.upload(
                self._artifacts_dir,
                upload_dir=upload_dir,
            )
            self._uploaded_logs = artifacts
        except UploadError as e:
            self._uploaded_logs = e.uploaded_logs
            raise PublishArtifactsError from e

    def _stop_env(self):
        if not os.path.exists(self._work_dir):
            return 0, '', f'Working directory {self._work_dir} does not exist'
        self._logger.info(
            'Destroying the environment %s...',
            self.env_name,
        )
        self._logger.debug(
            'Running "terraform destroy --auto-approve" command'
        )
        cmd_args = ['destroy', '--auto-approve', '-no-color']
        if self.TF_VARIABLES_FILE:
            cmd_args.extend(['--var-file', self.TF_VARIABLES_FILE])
        return local['terraform'].with_env(TF_LOG='TRACE').with_cwd(self._work_dir).run(
            args=cmd_args,
            retcode=None,
            timeout=CONFIG.provision_timeout,
        )

    # After: install_package and run_tests
    @command_decorator(
        'stop_environment',
        'Cannot destroy environment',
        exception_class=StopEnvironmentError,
        is_abortable=False,
    )
    def stop_env(self):
        return self._stop_env()

    def erase_work_dir(self):
        if not self._work_dir:
            return
        if self._work_dir and not os.path.exists(self._work_dir):
            return
        self._logger.info('Erasing working directory...')
        try:
            shutil.rmtree(self._work_dir)
        except Exception as e:
            self._logger.error(
                'Error while erasing working directory: %s',
                e,
            )
        else:
            self._logger.info('Working directory was successfully removed')

    def setup(self, skip_provision: bool = False):
        self._stats['started_at'] = datetime.datetime.utcnow().isoformat()
        self.prepare_work_dir_files()
        self._task_log_file = os.path.join(
            self._work_dir,
            f'alts-{self._task_id}-{self._dist_arch}.log',
        )
        self._task_log_handler = self.__init_task_logger(self._task_log_file)
        self.initialize_terraform()
        self.start_env()
        if not skip_provision:
            self.initial_provision()

    def teardown(self, publish_artifacts: bool = True):
        try:
            self.stop_env()
        except Exception as e:
            self._logger.error('Error while stop environment: %s', e)
        if publish_artifacts:
            try:
                self.publish_artifacts_to_storage()
            except Exception as e:
                self._logger.exception(
                    'Exception while publishing artifacts: %s',
                    str(e),
                )
            if self._uploaded_logs is None:
                self._uploaded_logs = []
            if self._task_log_handler:
                try:
                    self.__close_task_logger(self._task_log_handler)
                    if not CONFIG.logs_uploader_config.skip_artifacts_upload:
                        worker_log = self._uploader.upload_single_file(
                            self._task_log_file,
                        )
                        self._uploaded_logs.append(worker_log)
                except Exception:
                    self._logger.exception(
                        'Cannot publish worker log %s', self._task_log_file,
                    )

        self.erase_work_dir()

    @staticmethod
    def init_test_task_logger(
        task_id,
        arch,
        verbose: bool = False,
        secrets: Iterable[str] = (),
    ):
        """
        Test task logger initialization.

        Returns
        -------
        logging.Logger
            Test task logger.
        """
        logger = logging.getLogger(f'test_task-{task_id}-{arch}-logger')
        logger.handlers = []
        log_level = logging.DEBUG if verbose else logging.INFO
        logger.setLevel(log_level)
        formatter = RedactingFormatter(
            "%(asctime)s %(levelname)-8s: %(message)s",
            "%H:%M:%S %d.%m.%y",
            secrets=secrets,
        )
        handler = logging.StreamHandler()
        handler.setLevel(log_level)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        return logger

    def reboot_target(self, reboot_timeout: int = 300) -> bool:
        ansible = local[self.ansible_binary]
        cmd_args = (
            '-i',
            str(self.ANSIBLE_INVENTORY_FILE),
            '-m',
            'reboot',
            '-a',
            f'reboot_timeout={reboot_timeout}',
            'all',
        )
        exit_code, stdout, stderr = ansible.with_cwd(self._work_dir).run(
            args=cmd_args,
            retcode=None,
            timeout=CONFIG.provision_timeout,
        )
        if exit_code == 0:
            return True
        self._logger.error(
            'Unable to connect to VM. Stdout: %s\nStderr: %s',
            stdout,
            stderr,
        )
        return False

    def _raise_if_aborted(self):
        if self._task_is_aborted():
            self.already_aborted = True
            raise AbortedTestTask


class GenericVMRunner(BaseRunner):
    VM_RESTART_OUTPUT_TRIGGER = '>>>VMRESTART<<<'

    def __init__(
        self,
        task_id: str,
        task_is_aborted: Callable,
        dist_name: str,
        dist_version: Union[str, int],
        repositories: Optional[List[dict]] = None,
        dist_arch: str = 'x86_64',
        artifacts_uploader: Optional[BaseLogsUploader] = None,
        package_channel: Optional[str] = None,
        test_configuration: Optional[dict] = None,
        test_flavor: Optional[Dict[str, str]] = None,
        vm_alive: bool = False,
        verbose: bool = False,
        package_tests: Optional[dict] = None,
    ):
        super().__init__(
            task_id,
            task_is_aborted,
            dist_name,
            dist_version,
            repositories=repositories,
            dist_arch=dist_arch,
            artifacts_uploader=artifacts_uploader,
            package_channel=package_channel,
            test_configuration=test_configuration,
            test_flavor=test_flavor,
            verbose=verbose,
            package_tests=package_tests,
        )
        self._tests_dir = CONFIG.tests_base_dir
        self._ssh_client: Optional[Union[AsyncSSHClient, LongRunSSHClient]] = None
        self._vm_ip = None
        self._vm_alive = vm_alive

    def _wait_for_ssh(self, retries=60):
        ansible = local[self.ansible_binary]
        cmd_args = ('-i', self.ANSIBLE_INVENTORY_FILE, '-m', 'ping', 'all')
        stdout = None
        stderr = None
        exit_code = 0
        while retries > 0:
            exit_code, stdout, stderr = ansible.with_cwd(self._work_dir).run(
                args=cmd_args,
                retcode=None,
            )
            if exit_code == 0:
                return exit_code, stdout, stderr
            retries -= 1
            time.sleep(10)
        self._logger.error(
            'Unable to connect to VM. Stdout: %s\nStderr: %s',
            stdout,
            stderr,
        )
        return exit_code, stdout, stderr

    @property
    def vm_ip(self):
        return self._vm_ip

    @property
    def default_ssh_params(self) -> Dict[str, Any]:
        max_keepalive_msgs = (
            CONFIG.task_soft_time_limit // CONFIG.keepalive_interval
        ) + 5
        return {
            'host': self.vm_ip or '',
            'username': 'root',
            'client_keys_files': ['~/.ssh/id_rsa.pub'],
            'disable_known_hosts_check': True,
            'ignore_encrypted_keys': True,
            'logging_level': 'DEBUG' if self._verbose else 'INFO',
            'keepalive_interval': CONFIG.keepalive_interval,
            'keepalive_count_max': max_keepalive_msgs,
        }

    def get_test_executor_params(self) -> dict:
        params = super().get_test_executor_params()
        params['ssh_client'] = self._ssh_client
        return params

    @command_decorator(
        'start_environment',
        'Cannot start environment',
        exception_class=StartEnvironmentError,
        is_abortable=False,
    )
    def start_env(self):
        exit_code, stdout, stderr = super().start_env()
        # VM gets its IP address only after deploy.
        # To extract it, the `vm_ip` output should be defined
        # in Terraform main file.
        ip_exit_code, ip_stdout, ip_stderr = local['terraform'].with_env(TF_LOG='TRACE').with_cwd(
            self._work_dir).run(
            args=('output', '-raw',  '-no-color', 'vm_ip'),
            retcode=None,
            timeout=CONFIG.provision_timeout,
        )
        if ip_exit_code != 0:
            error_message = f'Cannot get VM IP: {ip_stderr}'
            self._logger.error(error_message)
            return ip_exit_code, ip_stdout, ip_stderr
        self._vm_ip = ip_stdout
        # Because we don't know about a VM's IP before its creating
        # And get an IP after launch of terraform script
        self._create_ansible_inventory_file(vm_ip=self._vm_ip)
        self._logger.info('Waiting for SSH port to be available')
        ssh_exit_code, ssh_stdout, ssh_stderr = self._wait_for_ssh()
        if ssh_exit_code:
            self._logger.error(
                'Machine %s is started, but SSH connection is not working',
                self.env_name,
            )
        else:
            self._logger.info('Machine is available for SSH connection')
        final_exit_code = exit_code or ssh_exit_code
        final_stdout = f'{stdout}\n\n{ssh_stdout}'
        final_stderr = f'{stderr}\n\n{ssh_stderr}'
        return final_exit_code, final_stdout, final_stderr

    def setup(self, skip_provision: bool = False):
        super().setup(skip_provision=skip_provision)
        params = self.default_ssh_params
        params['timeout'] = CONFIG.provision_timeout
        self._ssh_client = LongRunSSHClient(**params)

    def teardown(self, publish_artifacts: bool = True):
        if not self._vm_alive:
            if self._ssh_client:
                try:
                    self._ssh_client.close()
                except:
                    pass
            super().teardown(publish_artifacts=publish_artifacts)

    def exec_command(self, *args, **kwargs) -> Tuple[int, str, str]:
        command = ' '.join(args)
        result = self._ssh_client.sync_run_command(command)
        return result.exit_code, result.stdout, result.stderr

    def clone_third_party_repo(
            self,
            repo_url: str,
            git_ref: str,
    ) -> Optional[Path]:
        git_repo_path = super().clone_third_party_repo(repo_url, git_ref)
        if not git_repo_path:
            return
        if self._ssh_client:
            repo_path = Path(
                self._tests_dir,
                Path(repo_url).name.replace('.git', ''),
            )
            result = None
            for attempt in range(1, 6):
                cmd = (f'if [ -e {repo_path} ]; then cd {repo_path} && '
                       f'git reset --hard origin/master && git checkout master && git pull; '
                       f'else cd {self._tests_dir} && git clone {repo_url}; fi')
                result = self._ssh_client.sync_run_command(cmd)
                if result.is_successful():
                    break
                self._logger.warning(
                    'Attempt to clone repository on VM failed:\n%s\n%s',
                    result.stdout, result.stderr,
                )
                time.sleep(random.randint(5, 10))
            if not result or (result and not result.is_successful()):
                return

            repo_path = Path(
                self._tests_dir,
                Path(repo_url).name.replace('.git', ''),
            )
            command = f'git fetch origin && git checkout {git_ref}'
            if 'gerrit' in repo_url:
                command = prepare_gerrit_command(git_ref)
            result = self._ssh_client.sync_run_command(
                f'cd {repo_path} && {command}',
            )
            if not result.is_successful():
                self._logger.error(
                    'Cannot prepare git repository:\n%s',
                    result.stderr,
                )
                return
        return git_repo_path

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
        result = executor.run(
            cmd_args=cmd_args,
            workdir=workdir,
            env_vars=env_vars,
        )
        if (self.VM_RESTART_OUTPUT_TRIGGER in result.stdout
                or self.VM_RESTART_OUTPUT_TRIGGER in result.stderr):
            reboot_result = self.reboot_target()
            if not reboot_result:
                exit_code = 1
                stderr = result.stderr + '\n\nReboot failed'
                return exit_code, result.stdout, stderr
        return result.model_dump().values()
