import ast
import io
import json
import re
import tarfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple
from unittest.mock import Mock

import pytest
import yaml
from threading import Event, Thread

from alts.shared.exceptions import TmtTestsError
from alts.worker import CONFIG
from alts.worker.runners import DockerRunner
from alts.worker.runners import base as base_runner
from alts.worker.runners import docker as docker_runner
from alts.worker.tmt import plan_discover_phases

COMMIT = 'a' * 40
# TmtDirs of the stage runs of the fake runner
TOKEN = '0123456789ab'
PACKAGE_TESTS = {
    'url': 'https://git.almalinux.org/tests/chrony.git',
    'commit': COMMIT,
    'tmt': {
        'plans': ['/plans/tier1/public', '/plans/tier1/internal'],
        'context': {'component': 'chrony'},
    },
}
PUBLIC_TESTS = dict(PACKAGE_TESTS, tmt={'plans': ['/plans/tier1/public']})
RESULTS_YAML = """
- name: /Sanity/basic
  result: pass
  duration: '00:00:05'
  log:
    - data/guest/default-0/Sanity/basic-1/output.txt
- name: /Sanity/broken
  result: fail
  note: [failed in the test phase]
  log:
    - data/guest/default-0/Sanity/broken-1/output.txt
- name: /Sanity/warned
  result: warn
- name: /Sanity/upstream-skip
  result: skip
"""


def task_is_aborted():
    return False


@pytest.fixture(autouse=True)
def no_env_cleanup(monkeypatch: pytest.MonkeyPatch):
    # BaseRunner.__del__ destroys the environment of a runner that has
    # a working directory
    monkeypatch.setattr(base_runner.BaseRunner, '__del__', lambda self: None)


def make_runner(
    dist_version: str = '9',
    package_tests: Optional[dict] = None,
    dist_name: str = 'almalinux',
    work_dir: Optional[Path] = None,
    dist_arch: str = 'x86_64',
) -> DockerRunner:
    runner = DockerRunner(
        'task_id',
        task_is_aborted,
        dist_name,
        dist_version,
        dist_arch=dist_arch,
        package_tests=package_tests,
    )
    if work_dir:
        runner._work_dir = str(work_dir)
    return runner


EL8_FMF_REPO = 'https://example.org/ALTS-almalinux-8-$basearch-dr/'
EL8_FMF_KEY = 'https://example.org/RPM-GPG-KEY-ALTS'


@pytest.mark.parametrize(
    'distro, version, package_tests, repo_url, key, extra_vars',
    [
        pytest.param(
            'almalinux', '8.10', PUBLIC_TESTS, EL8_FMF_REPO, EL8_FMF_KEY,
            {'tmt_el8_repository_url': EL8_FMF_REPO, 'tmt_el8_repository_gpgkey': EL8_FMF_KEY},
            id='el8-tmt-custom-key',
        ),
        pytest.param(
            'almalinux', '8', PUBLIC_TESTS, EL8_FMF_REPO, None,
            {'tmt_el8_repository_url': EL8_FMF_REPO}, id='el8-tmt-default-key',
        ),
        pytest.param(
            'almalinux', '8', PUBLIC_TESTS, None, EL8_FMF_KEY, {}, id='el8-tmt-no-repo',
        ),
        pytest.param(
            'almalinux', '8', None, EL8_FMF_REPO, EL8_FMF_KEY, {}, id='el8-ordinary-task',
        ),
        pytest.param(
            'almalinux', '9', PUBLIC_TESTS, EL8_FMF_REPO, EL8_FMF_KEY, {}, id='el9-tmt',
        ),
        pytest.param(
            'centos', '8', PUBLIC_TESTS, EL8_FMF_REPO, EL8_FMF_KEY, {}, id='non-almalinux',
        ),
    ],
)
def test_el8_fmf_repository_provision_vars(
    tmp_path, monkeypatch, distro, version, package_tests, repo_url, key, extra_vars,
):
    runner = make_runner(version, package_tests, dist_name=distro, work_dir=tmp_path)
    monkeypatch.setattr(CONFIG, 'tmt_el8_repository_url', repo_url)
    monkeypatch.setattr(CONFIG, 'tmt_el8_repository_gpgkey', key)
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        return 0, '', ''

    monkeypatch.setattr(runner, 'run_ansible_command', run)
    assert runner.initial_provision()[0] == 0
    (args,) = commands
    variables = ast.literal_eval(args[args.index('-e') + 1])
    assert {k: v for k, v in variables.items() if k.startswith('tmt_el8_')} == extra_vars
    assert variables['repositories'] == []


@pytest.mark.parametrize(
    'package_tests, expected',
    [
        pytest.param(None, [], id='ordinary-task'),
        pytest.param(PUBLIC_TESTS, [], id='no-packages'),
        pytest.param(
            dict(PUBLIC_TESTS, packages=[
                'rsyslog-8.2102.0-15.el9.x86_64',
                'rsyslog-mmjsonparse-8.2102.0-15.el9.x86_64',
                'chrony-2:4.6-1.el9.x86_64',
                'chrony-2:4.6-1.el9.i686',
            ]),
            ['chrony', 'rsyslog', 'rsyslog-mmjsonparse'],
            id='packages',
        ),
    ],
)
def test_build_package_names_provision_var(
    tmp_path, monkeypatch, package_tests, expected,
):
    """The provision doesn't install released packages the build has."""
    runner = make_runner(package_tests=package_tests, work_dir=tmp_path)
    run = Mock(return_value=(0, '', ''))
    monkeypatch.setattr(runner, 'run_ansible_command', run)
    assert runner.initial_provision()[0] == 0
    args = run.call_args.args[0]
    variables = ast.literal_eval(args[args.index('-e') + 1])
    assert variables['tmt_build_packages'] == expected


class TestInitContainer:
    @pytest.mark.parametrize(
        'package_tests',
        [
            pytest.param(PACKAGE_TESTS, id='tmt-task'),
            pytest.param(None, id='package-task'),
            pytest.param(
                {'url': 'https://x/y.git', 'commit': COMMIT},
                id='package-tests-without-tmt',
            ),
        ],
    )
    @pytest.mark.parametrize(
        'dist_version, dist_arch, image, platform',
        [
            pytest.param(
                '9', 'x86_64', 'almalinux/9-init:9', 'linux/amd64', id='9',
            ),
            pytest.param(
                '9', 'i686', 'almalinux/9-init:9', 'linux/386', id='9-i686',
            ),
            pytest.param(
                '8.10', 'aarch64', 'almalinux/8-init:8', 'linux/arm64/v8',
                id='8.10',
            ),
            pytest.param(
                '10-kitten', 'x86_64_v2', 'almalinux/10-kitten-init:10-kitten',
                'linux/amd64/v2', id='kitten-x86_64_v2',
            ),
        ],
    )
    def test_render_init_container(
        self,
        tmp_path: Path,
        dist_version: str,
        dist_arch: str,
        image: str,
        platform: str,
        package_tests: Optional[dict],
    ):
        """
        Every docker task, tmt or not, runs in the init image of
        docker_images (tests/tests_config.yaml) with the init flags. The
        container asks for the platform of the task: x86_64 and i686
        tasks share a multi-platform tag.
        """
        runner = DockerRunner(
            'task_id',
            task_is_aborted,
            'almalinux',
            dist_version,
            dist_arch=dist_arch,
            package_tests=package_tests,
        )
        runner._work_dir = str(tmp_path)
        assert runner.init_container
        runner._render_tf_main_file()
        tf = Path(tmp_path, 'docker.tf').read_text()
        assert runner.docker_image == image
        assert 'image = var.image_id' in tf
        assert 'resource "docker_image"' not in tf
        assert f'  platform = "{platform}"' in tf
        assert 'cgroupns_mode = "private"' in tf
        assert 'security_opts = ["writable-cgroups=true"]' in tf
        assert re.search(r'tmpfs = \{\s*"/run" = ""\s*"/run/lock" = ""\s*\}', tf)
        assert 'command' not in tf
        assert 'privileged =' not in tf

    @pytest.mark.parametrize(
        'dist_version, dist_arch, expected',
        [
            ('10', 'i686', True),
            ('10.1', 'i386', True),
            ('10-kitten', 'i686', True),
            ('10', 'x86_64', False),
            ('10', 'x86_64_v2', False),
            ('9', 'i686', False),
            ('8.10', 'i686', False),
        ],
    )
    def test_dnf_cache_in_tmpfs(
        self,
        tmp_path: Path,
        dist_version: str,
        dist_arch: str,
        expected: bool,
    ):
        """Only dnf of i686 EL10 can't read a cache with big inodes."""
        make_runner(
            dist_version, work_dir=tmp_path, dist_arch=dist_arch,
        )._render_tf_main_file()
        tf = Path(tmp_path, 'docker.tf').read_text()
        tmpfs = re.search(r'^  tmpfs = \{\n(.*?)^  \}$', tf, re.MULTILINE | re.DOTALL)
        assert ('"/var/cache/dnf" = "mode=0755"' in tmpfs.group(1)) == expected
        assert '"/run/lock" = ""' in tmpfs.group(1)

    @pytest.mark.parametrize(
        'cgroup_v2, docker_version, error',
        [
            pytest.param(True, (0, '29.1.0', ''), None, id='supported'),
            pytest.param(True, (0, 'v29.8.1', ''), None, id='prefixed'),
            pytest.param(True, (0, 'v28.0.0', ''), None, id='minimum-prefixed'),
            pytest.param(True, (0, 'v29.0.0-rc.1', ''), None, id='prerelease'),
            pytest.param(
                True, (0, 'v29.8.1-1.el10', ''), None, id='package-release',
            ),
            pytest.param(
                True, (0, '29.8.1+azure', ''), None, id='build-metadata',
            ),
            pytest.param(
                False, (0, 'v29.8.1', ''), 'need cgroup v2', id='cgroup-v1',
            ),
            pytest.param(
                True,
                (0, 'v27.5.1', ''),
                r'need Docker >= 28\.0',
                id='old-prefixed',
            ),
            pytest.param(
                True, (0, 'version v29.8.1', ''), 'Cannot get the Docker',
                id='invalid-prefix',
            ),
            pytest.param(
                True, (0, 'v29.8oops', ''), 'Cannot get the Docker',
                id='invalid-version',
            ),
            pytest.param(
                True, (1, ' v29.8.1\n', ' daemon unavailable\n'),
                'Cannot get the Docker server version: daemon unavailable$',
                id='failed-cli-with-version-and-stderr',
            ),
            pytest.param(
                True,
                (1, 'Cannot connect', ''),
                'Cannot get the Docker server version: Cannot connect$',
                id='failed-cli-with-stdout',
            ),
            pytest.param(
                True,
                (1, '', ''),
                'Cannot get the Docker server version: docker version exited 1$',
                id='failed-cli-without-output',
            ),
        ],
    )
    def test_check_init_container_support(
        self,
        monkeypatch: pytest.MonkeyPatch,
        cgroup_v2: bool,
        docker_version: Tuple[int, str, str],
        error: Optional[str],
    ):
        monkeypatch.setattr(
            docker_runner.os.path,
            'exists',
            lambda path: cgroup_v2
            if path == docker_runner.CGROUP_V2_CONTROLLERS_FILE
            else False,
        )
        calls = []

        class DockerCLI:
            def run(self, args, *, retcode):
                assert args == ['version', '--format', '{{.Server.Version}}']
                assert retcode is None
                calls.append(args)
                return docker_version

        monkeypatch.setattr(docker_runner, 'local', {'docker': DockerCLI()})
        runner = make_runner(package_tests=PACKAGE_TESTS)
        result = runner.check_init_container_support()
        assert len(calls) == int(cgroup_v2)
        if error:
            assert re.search(error, result)
        else:
            assert result is None

    @pytest.mark.parametrize(
        'package_tests',
        [
            pytest.param(PACKAGE_TESTS, id='tmt-task'),
            pytest.param(None, id='package-task'),
        ],
    )
    def test_start_env_fails_without_support(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        package_tests: Optional[dict],
    ):
        monkeypatch.setattr(
            DockerRunner,
            'check_init_container_support',
            lambda self: 'Init containers need cgroup v2',
        )
        runner = make_runner(package_tests=package_tests, work_dir=tmp_path)
        with pytest.raises(Exception, match='Cannot start environment'):
            runner.start_env()
        assert runner.artifacts['start_environment'] == {
            'exit_code': 1,
            'stdout': '',
            'stderr': 'Init containers need cgroup v2',
        }


    @pytest.mark.parametrize('descriptor', ['', 'application/vnd.oci.image.index.v1+json'])
    @pytest.mark.parametrize('unsupported_error', [
        'unknown flag: --platform',
        '"--platform" requires API version 1.49, but the Docker daemon API version is 1.48',
    ])
    def test_docker_28_fallback(self, monkeypatch, tmp_path, descriptor, unsupported_error):
        image_id = 'sha256:' + 'a' * 64
        calls = []

        def run_docker(*args, timeout=None):
            calls.append(args)
            if '--platform' in args and args[:2] == ('image', 'inspect'):
                return 125, '', unsupported_error
            if args[0] == 'pull':
                return 0, '', ''
            info = {'Id': image_id, 'Os': 'linux', 'Architecture': 'amd64' if descriptor else '386'}
            if descriptor:
                info['Descriptor'] = {'mediaType': descriptor}
            return 0, json.dumps(info), ''

        monkeypatch.setattr(DockerRunner, 'run_docker', staticmethod(run_docker))
        monkeypatch.setattr(docker_runner, 'IMAGE_RESOLUTION_LOCK', str(tmp_path / 'lock'))
        assert make_runner(dist_arch='i686')._resolve_image_id('linux/386') == (image_id, '')
        assert ('pull', '--platform', 'linux/386', 'almalinux/9-init:9') in calls
        assert ('image', 'ls') not in [call[:2] for call in calls]

    def test_docker_28_rejects_wrong_classic_platform(self, monkeypatch, tmp_path):
        def run_docker(*args, timeout=None):
            if args[0] == 'pull':
                return 0, '', ''
            return 0, json.dumps({
                'Id': 'sha256:' + 'a' * 64, 'Os': 'linux', 'Architecture': 'amd64',
            }), ''

        monkeypatch.setattr(DockerRunner, 'run_docker', staticmethod(run_docker))
        monkeypatch.setattr(docker_runner, 'IMAGE_RESOLUTION_LOCK', str(tmp_path / 'lock'))
        image_id, error = make_runner(dist_arch='i686')._resolve_image_id('linux/386')
        assert image_id is None
        assert 'Cannot resolve' in error

    @pytest.mark.parametrize(
        'platform, metadata, error',
        [
            ('linux/s390x', {'Architecture': 's390x'}, ''),
            ('linux/amd64/v2', {'Architecture': 'amd64', 'Variant': 'v2'}, ''),
            (
                'linux/amd64/v2',
                {'Architecture': 'amd64', 'Descriptor': {
                    'platform': {'os': 'linux', 'architecture': 'amd64', 'variant': 'v2'},
                }},
                '',
            ),
            ('linux/amd64/v2', {'Architecture': 'amd64'},
             'image platform is linux/amd64, expected linux/amd64/v2'),
            ('linux/s390x', {'Architecture': 'amd64'},
             'image platform is linux/amd64, expected linux/s390x'),
            (
                'linux/amd64/v2',
                {'Architecture': 'amd64', 'Variant': 'v2',
                 'Descriptor': {'platform': {'variant': 'v3'}}},
                'conflicting platform metadata',
            ),
        ],
    )
    def test_inspect_platform_metadata(self, monkeypatch, tmp_path, platform, metadata, error):
        image_id = 'sha256:' + 'a' * 64
        calls = []

        def docker(*args, timeout=None):
            calls.append(args)
            if args[0] == 'pull':
                return 0, '', ''
            if args[:2] == ('image', 'ls'):
                return 0, image_id + '\n', ''
            assert args[2:6] == ('--platform', platform, '--format', '{{json .}}')
            return 0, json.dumps({'Id': image_id, 'Os': 'linux', **metadata}), ''

        monkeypatch.setattr(DockerRunner, 'run_docker', staticmethod(docker))
        monkeypatch.setattr(docker_runner, 'IMAGE_RESOLUTION_LOCK', str(tmp_path / 'lock'))
        resolved, diagnostic = make_runner()._resolve_image_id(platform)
        if error:
            assert resolved is None
            assert error in diagnostic
            assert [call[0] for call in calls] == ['image', 'pull', 'image']
        else:
            assert (resolved, diagnostic) == (image_id, '')
            assert [call[:2] for call in calls] == [('image', 'inspect'), ('image', 'ls')]

    @pytest.mark.parametrize('pulled', [True, False], ids=['local', 'pull'])
    @pytest.mark.parametrize('store', ['classic', 'containerd'])
    def test_resolve_listed_image_id(self, monkeypatch, tmp_path, caplog, store, pulled):
        index_id = 'sha256:' + 'c' * 64
        platform_id = 'sha256:' + 'd' * 64  # config ID or manifest digest
        other_id = 'sha256:' + 'e' * 64
        present = pulled
        calls = []

        def docker(*args, timeout=None):
            nonlocal present
            calls.append(args)
            if args[0] == 'pull':
                present = True
                return 0, '', ''
            if args[:2] == ('image', 'ls'):
                listed = platform_id if store == 'classic' else index_id
                return 0, f'{other_id}\n{listed}\n', ''
            if not present:
                return 1, '', 'Error response from daemon: No such image'
            info = {'Id': platform_id, 'Os': 'linux', 'Architecture': '386'}
            if store == 'containerd':
                info['Descriptor'] = {
                    'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                    'platform': {'os': 'linux', 'architecture': '386'},
                }
                if '--platform' not in args:
                    info = {
                        'Id': index_id, 'Os': 'linux', 'Architecture': 'amd64',
                        'Descriptor': {'mediaType': 'application/vnd.oci.image.index.v1+json'},
                    }
            return 0, json.dumps(info), ''

        monkeypatch.setattr(DockerRunner, 'run_docker', staticmethod(docker))
        monkeypatch.setattr(docker_runner, 'IMAGE_RESOLUTION_LOCK', str(tmp_path / 'lock'))
        caplog.set_level('INFO')
        resolved = make_runner(dist_arch='i686')._resolve_image_id('linux/386')

        steps = [call[:3] for call in calls]
        expected = [('image', 'inspect', '--platform')]
        if not pulled:
            expected += [('pull', '--platform', 'linux/386'), ('image', 'inspect', '--platform')]
        expected.append(('image', 'ls', '--no-trunc'))
        fallback = [
            record.getMessage() for record in caplog.records
            if 'not in the Docker image list' in record.getMessage()
        ]
        if store == 'classic':
            assert resolved == (platform_id, '')
            assert steps == expected
            assert not fallback
        else:
            # The provider finds the index ID in ImageList, docker_container
            # selects the platform.
            assert resolved == (index_id, '')
            assert steps == expected + [('image', 'inspect', '--format')]
            assert fallback == [
                f'Image almalinux/9-init:9 for linux/386 is {platform_id}, '
                'not in the Docker image list (containerd image store), '
                'using the image index ID'
            ]

    def test_resolve_image_id_cannot_list_images(self, monkeypatch, tmp_path):
        def docker(*args, timeout=None):
            if args[:2] == ('image', 'ls'):
                return 1, '', 'permission denied\n'
            return 0, json.dumps({
                'Id': 'sha256:' + 'a' * 64, 'Os': 'linux', 'Architecture': 'amd64',
            }), ''

        monkeypatch.setattr(DockerRunner, 'run_docker', staticmethod(docker))
        monkeypatch.setattr(docker_runner, 'IMAGE_RESOLUTION_LOCK', str(tmp_path / 'lock'))
        assert make_runner()._resolve_image_id('linux/amd64') == (
            None, 'Cannot list Docker images: permission denied',
        )

    def test_classic_store_retag_between_resolution_and_apply(self, monkeypatch, tmp_path):
        images = {'linux/amd64': 'sha256:' + 'a' * 64, 'linux/386': 'sha256:' + 'b' * 64}
        tag = 'linux/amd64'
        ready, retagged = Event(), Event()
        applied = []

        def docker(*args, timeout=None):
            nonlocal tag
            if args[:2] == ('image', 'ls'):
                # the image the tag has left stays as <none>:<none>
                return 0, '\n'.join(images.values()), ''
            platform = args[args.index('--platform') + 1]
            if args[0] == 'pull':
                tag = platform
                return 0, '', ''
            if tag != platform:
                return 1, '', 'local tag is for a different platform'
            os_name, arch = tag.split('/')
            return 0, json.dumps({
                'Id': images[tag], 'Os': os_name, 'Architecture': arch,
            }), ''

        def apply(runner):
            if runner.dist_arch == 'i686':
                ready.set()
                assert retagged.wait(5)
            else:
                retagged.set()
            tfvars = Path(runner._work_dir, 'docker.auto.tfvars').read_text()
            applied.append((runner.dist_arch, tfvars, tag))
            return 0, '', ''

        monkeypatch.setattr(docker_runner, 'IMAGE_RESOLUTION_LOCK', str(tmp_path / 'lock'))
        monkeypatch.setattr(DockerRunner, 'run_docker', staticmethod(docker))
        monkeypatch.setattr(DockerRunner, 'check_init_container_support', lambda self: None)
        monkeypatch.setattr(base_runner.BaseRunner, '_start_env', apply)
        amd64, i686 = tmp_path / 'amd64', tmp_path / 'i686'
        amd64.mkdir()
        i686.mkdir()
        runner = make_runner(dist_arch='i686', work_dir=i686)
        first = Thread(target=runner._start_env)
        first.start()
        try:
            assert ready.wait(5)
            assert make_runner(dist_arch='x86_64', work_dir=amd64)._start_env()[0] == 0
        finally:
            first.join(5)
        assert not first.is_alive()
        assert sorted(applied) == [
            ('i686', f'image_id = "{images["linux/386"]}"\n', 'linux/amd64'),
            ('x86_64', f'image_id = "{images["linux/amd64"]}"\n', 'linux/amd64'),
        ]

    def test_start_env_fails_without_the_image(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        monkeypatch.setattr(
            DockerRunner, 'check_init_container_support', lambda self: None,
        )
        monkeypatch.setattr(
            DockerRunner,
            'run_docker',
            staticmethod(lambda *args, timeout=None: (1, '', 'no network')),
        )
        runner = make_runner(dist_arch='i686', work_dir=tmp_path)
        with pytest.raises(Exception, match='Cannot start environment'):
            runner.start_env()
        assert runner.artifacts['start_environment']['stderr'] == (
            'Cannot pull almalinux/9-init:9 for linux/386: no network'
        )

DISCOVERED_YAML = (
    '- name: /Sanity/basic\n  discover-phase: default-0\n'
    '- name: /Sanity/reboot\n  discover-phase: default-0\n'
    '- name: /Sanity/reboot-other\n  discover-phase: default-0\n'
)


class FakeDockerRunner(DockerRunner):
    """Runs the tmt stage against a fake environment."""

    discovered_yaml = DISCOVERED_YAML
    # discover of /plans/tier1/public in "tmt plans export"
    exported_discover = {'how': 'fmf', 'filter': 'tier: 1'}
    # A phase an adjust rule of the plan adds under the context of the
    # run: tmt applies it again on top of <plan>/main.fmf
    adjust_phase = None
    # tmt run: exit code and output; status of discover/step.yaml by plan
    tmt_run = (1, 'tmt output', '')
    discover_status: Dict[str, str] = {}
    incomplete_step = None

    def __init__(self, *args, results: Dict[str, str], tmt_help: str,
                 env_running: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        self.commands: List[Tuple[str, ...]] = []
        self.copied_to_env: List[Tuple[str, str]] = []
        # <plan>/main.fmf ALTS has written into the copy of the tests
        self.plan_files: Dict[str, dict] = {}
        self.plan_texts: Dict[str, str] = {}
        # The text of /plans/tier1/public/main.fmf in the repository
        self.repo_plan_text = ''
        self.results = results
        self.tmt_help = tmt_help
        self.env_running = env_running

    def exec_command(self, *args, workdir=None, timeout=None):
        self.commands.append(tuple(args))
        args = list(args)
        if args[0] == 'timeout':
            args = args[3:]
        if args[:2] == ['cat', '/etc/os-release']:
            return 0, 'NAME="AlmaLinux"\nVERSION_ID="9.7"\n', ''
        if args[:2] == ['tmt', '--help']:
            return 0, self.tmt_help, ''
        if args[0] == 'tmt' and 'export' in args:
            plan_file = self.plan_files.get('/plans/tier1/public')
            discover = self.exported_discover
            # tmt >= 1.77 lists the files of the plan node
            sources = [f'/var/tmp/tmt-tests/{TOKEN}/chrony/plans/tier1.fmf']
            if plan_file:
                discover = plan_file['discover'] + [self.adjust_phase] * bool(self.adjust_phase)
                sources.append(f'/var/tmp/tmt-tests/{TOKEN}/chrony/plans/tier1/public/main.fmf')
            exported = yaml.safe_dump([{
                'name': '/plans/tier1/public', 'discover': discover, 'sources': sources,
            }])
            # environment of the plan as tmt writes it: the text of the
            # file, a plain "yes" stays "yes" (YAML 1.2)
            text = self.plan_texts.get('/plans/tier1/public', self.repo_plan_text)
            environment = re.search(r'^environment:\n((?:  .*\n)*)', text, re.M)
            if environment:
                exported += '  environment:\n' + ''.join(
                    f'  {line}\n' for line in environment.group(1).splitlines()
                )
            return 0, exported, ''
        if args[:2] == ['rm', '-f'] and args[2].endswith('/main.fmf'):
            self.plan_files.pop(self._plan_of(args[2]))
            self.plan_texts.pop(self._plan_of(args[2]))
            return 0, '', ''
        if args[0] == 'cat' and args[1].endswith('/discover/step.yaml'):
            return 0, 'status: done\n', ''
        if args[0] == 'cat' and args[1].endswith('/discover/tests.yaml'):
            return 0, self.discovered_yaml, ''
        if args[0] == 'tmt' and 'provision' in args:
            return self.tmt_run
        if args[0] == 'rpm' or (args[0] == 'bash' and 'rpm -qp' in args[2]):
            return 0, f'chrony-4.6-1.el9.x86_64 {"a" * 64}\n', ''
        return 0, '', ''

    @staticmethod
    def _plan_of(remote_path: str) -> str:
        tests = f'/var/tmp/tmt-tests/{TOKEN}/chrony'
        assert remote_path.startswith(f'{tests}/') and remote_path.endswith('/main.fmf')
        return remote_path[len(tests):-len('/main.fmf')]

    def copy_to_env(self, local_path: str, remote_path: str):
        if remote_path.endswith('/main.fmf'):
            text = Path(local_path).read_text()
            if text == self.repo_plan_text:
                self.plan_files.pop(self._plan_of(remote_path))
                self.plan_texts.pop(self._plan_of(remote_path))
                return 0, '', ''
            self.plan_files[self._plan_of(remote_path)] = yaml.safe_load(text)
            self.plan_texts[self._plan_of(remote_path)] = text
        else:
            self.copied_to_env.append((local_path, remote_path))
        return 0, '', ''

    def copy_from_env(self, remote_path: str, local_path: str):
        for plan, text in self.results.items():
            root = Path(local_path, plan.lstrip('/'))
            step = root / 'discover' / 'step.yaml'
            step.parent.mkdir(parents=True)
            step.write_text(f'status: {self.discover_status.get(plan, "done")}\n')
            discovered = self.discovered_yaml if yaml.safe_load(text) else '[]'
            (step.parent / 'tests.yaml').write_text(discovered)
            plan_dir = root / 'execute'
            for step_name in ('provision', 'prepare', 'execute', 'report', 'finish'):
                if not yaml.safe_load(text):
                    break
                step = root / step_name / 'step.yaml'
                step.parent.mkdir(parents=True)
                step.write_text(f'status: {"todo" if step_name == self.incomplete_step else "done"}\n')
            plan_dir.mkdir(parents=True, exist_ok=True)
            Path(plan_dir, 'results.yaml').write_text(text)
            output = Path(
                plan_dir,
                'data/guest/default-0/Sanity/broken-1/output.txt',
            )
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text('line 1\nline 2\n:: [ FAIL ] :: broken\n')
        return 0, '', ''

    def is_env_running(self) -> bool:
        return self.env_running


def make_fake_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    results: Dict[str, str],
    tmt_help: str = 'Options:\n  --feeling-safe  ...',
    env_running: bool = True,
    package_tests: Optional[dict] = None,
    plan_text: Optional[str] = None,
) -> FakeDockerRunner:
    """plan_text: plans/tier1/public/main.fmf of the repository."""
    repo = Path(tmp_path, 'tmt_tests', 'chrony')

    def fetch_git_commit(url, commit, work_dir, logger):
        assert (url, commit) == (PACKAGE_TESTS['url'], COMMIT)
        repo.mkdir(parents=True)
        if plan_text is not None:
            plan = Path(repo, 'plans/tier1/public/main.fmf')
            plan.parent.mkdir(parents=True)
            plan.write_text(plan_text)
        return repo, ''

    monkeypatch.setattr(base_runner, 'fetch_git_commit', fetch_git_commit)
    monkeypatch.setattr(base_runner.TmtDirs, 'new', classmethod(lambda cls: cls(TOKEN)))
    runner = FakeDockerRunner(
        'task_id',
        task_is_aborted,
        'almalinux',
        '9',
        package_tests=package_tests or PACKAGE_TESTS,
        results=results,
        tmt_help=tmt_help,
        repositories=[{'name': 'build-br', 'url': 'https://example.com/build/'}],
        env_running=env_running,
    )
    runner._work_dir = str(tmp_path)
    runner.repo_plan_text = plan_text or ''
    return runner


def get_tmt_command(runner: FakeDockerRunner) -> List[str]:
    commands = [
        list(cmd) for cmd in runner.commands
        if 'tmt' in cmd and 'provision' in cmd
    ]
    assert len(commands) == 1
    return commands[0]


def get_selected_tests(
    runner: FakeDockerRunner,
    names: List[str],
    phase: Optional[str] = None,
) -> List[str]:
    """
    The names (without the discover phase prefix) the tmt run selects in
    the phase (the first one by default) of /plans/tier1/public: ALTS
    has listed the tests the rules leave out in another run directory
    and has written the plan with them excluded, the run that executes
    the tests has no test names on its command line.
    """
    discover = [
        list(cmd) for cmd in runner.commands
        if 'tmt' in cmd and 'discover' in cmd and 'provision' not in cmd
    ]
    assert len(discover) == 1
    assert discover[0][discover[0].index('--id') + 1] == f'/var/tmp/tmt/{TOKEN}/discover'
    cmd = get_tmt_command(runner)
    assert cmd[cmd.index('--id') + 1] == f'/var/tmp/tmt/{TOKEN}/run'
    assert '--name' not in cmd[cmd.index('plans') + 2::2]
    plan_file = runner.plan_files['/plans/tier1/public']
    assert plan_file['discover+'] == []
    phases = plan_discover_phases(plan_file)
    (data,) = [item for item in phases if item['name'] == (phase or phases[0]['name'])]
    return [
        name for name in names
        if not any(re.search(regex, name) for regex in data.get('exclude', []))
    ]


class TestRunTmtTests:
    def test_run_tmt_tests(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        package_tests = dict(
            PACKAGE_TESTS,
            packages=['chrony-4.6-1.el9.x86_64'],
            build_repository='build-br',
        )
        runner = make_fake_runner(
            tmp_path,
            monkeypatch,
            {'/plans/tier1/public': RESULTS_YAML},
            package_tests=package_tests,
        )
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(
                package_tests,
                skipped_tests=['uninstall_package', 'tmt_test_/Sanity/reboot'],
                module='chrony:stable:121',
            )
        assert runner.copied_to_env == [
            (str(Path(tmp_path, 'tmt_tests', 'chrony')),
             f'/var/tmp/tmt-tests/{TOKEN}/chrony'),
        ]
        enable = ('dnf', 'module', 'enable', '-y', 'chrony:stable:121')
        download = ('dnf', 'download', '--repo=build-br', '--arch=x86_64',
                    '--destdir', '/var/share/test-artifacts', 'chrony-4.6-1.el9.x86_64')
        assert runner.commands.index(enable) < runner.commands.index(download)
        cmd = get_tmt_command(runner)
        assert cmd[:4] == ['timeout', '--kill-after=60',
                           str(CONFIG.tmt_exec_timeout), 'tmt']
        assert '--feeling-safe' in cmd
        assert cmd[cmd.index('-c') + 1] == (
            'distro=almalinux-9.7,centos-stream-9,rhel-9.7'
        )
        assert 'component=chrony' in cmd
        # The internal plan is not run, the skipped test is left out
        # of the tmt run
        assert cmd[cmd.index('plans'):] == [
            'plans', '--name', '^/plans/tier1/public$',
        ]
        assert get_selected_tests(
            runner, ['/Sanity/basic', '/Sanity/reboot', '/Sanity/reboot-other'],
        ) == ['/Sanity/basic', '/Sanity/reboot-other']

        assert runner.skipped_tmt_tests == [
            'tmt_test_/Sanity/reboot',
            'tmt_test_/Sanity/upstream-skip',
        ]
        tmt = runner.artifacts['tmt']
        assert sorted(tmt) == [
            'tmt_test_/Sanity/basic',
            'tmt_test_/Sanity/broken',
            'tmt_test_/Sanity/warned',
        ]
        broken = tmt['tmt_test_/Sanity/broken']
        assert broken['exit_code'] == 1
        assert ':: [ FAIL ] :: broken' in broken['stdout']
        assert broken['tmt'] == {
            'name': '/Sanity/broken',
            'plan': '/plans/tier1/public',
            'result': 'fail',
            'duration': '',
            'note': 'failed in the test phase',
            'summary': (
                'Result: fail\nPlan: /plans/tier1/public\n'
                'Note: failed in the test phase\n\n'
                'line 1\nline 2\n:: [ FAIL ] :: broken'
            ),
        }
        assert tmt['tmt_test_/Sanity/warned']['exit_code'] == 0
        assert tmt['tmt_test_/Sanity/basic']['exit_code'] == 0
        assert runner.tmt_report == {
            'url': PACKAGE_TESTS['url'],
            'commit': COMMIT,
            'installed_packages': ['chrony-4.6-1.el9.x86_64'],
            'context': {
                'distro': 'almalinux-9.7,centos-stream-9,rhel-9.7',
                'arch': 'x86_64',
                'initiator': 'albs',
                'component': 'chrony',
            },
            'excluded_plans': [
                {'name': '/plans/tier1/internal', 'reason': 'internal plan'},
            ],
            'tmt_exit_code': 1,
            'plans': [
                {
                    'name': '/plans/tier1/public',
                    'counts': {'pass': 1, 'fail': 1, 'warn': 1, 'skip': 1},
                },
                {'name': '/plans/tier1/internal', 'error': 'excluded: internal plan'},
            ],
            'counts': {'pass': 1, 'fail': 1, 'warn': 1},
        }
        assert runner.artifacts['tmt_tests']['exit_code'] == 1

    @pytest.mark.parametrize(
        'skip_rule',
        [
            'tmt_test_/cups-public/Sanity/cups-systemd-units-smoke',
            'tmt_test_/Sanity/cups-systemd-units-smoke',
        ],
        ids=['with-phase-prefix', 'without-phase-prefix'],
    )
    def test_run_tmt_tests_several_discover_phases(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        skip_rule: str,
    ):
        """
        A plan with two discover phases: tmt names the tests
        /<phase>/<name> in discover and in the results, "tests --name"
        matches the name without the prefix. The skip rule in either form
        leaves the test out of the run and the result.
        """
        monkeypatch.setattr(
            FakeDockerRunner,
            'discovered_yaml',
            '- name: /cups-public/Sanity/basic-commands\n'
            '  discover-phase: cups-public\n'
            '- name: /cups-public/Sanity/cups-systemd-units-smoke\n'
            '  discover-phase: cups-public\n'
            '- name: /cups-filters-public/Sanity/smoke\n'
            '  discover-phase: cups-filters-public\n',
        )
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (0, 'tmt output', ''))
        monkeypatch.setattr(FakeDockerRunner, 'exported_discover', [
            {'name': 'cups-public', 'how': 'fmf'},
            {'name': 'cups-filters-public', 'how': 'fmf'},
        ])
        results_yaml = (
            '- name: /cups-public/Sanity/basic-commands\n'
            '  result: pass\n'
            '- name: /cups-filters-public/Sanity/smoke\n'
            '  result: pass\n'
        )
        runner = make_fake_runner(
            tmp_path,
            monkeypatch,
            {'/plans/tier1/public': results_yaml},
        )
        exit_code, stdout, stderr = runner.run_tmt_tests(
            PUBLIC_TESTS,
            skipped_tests=[skip_rule],
        )
        assert exit_code == 0, stderr
        assert get_selected_tests(runner, [
            '/Sanity/basic-commands', '/Sanity/cups-systemd-units-smoke',
        ]) == ['/Sanity/basic-commands']
        assert get_selected_tests(runner, ['/Sanity/smoke'], 'cups-filters-public') == [
            '/Sanity/smoke',
        ]
        assert runner.skipped_tmt_tests == [
            'tmt_test_/cups-public/Sanity/cups-systemd-units-smoke',
        ]
        assert sorted(runner.artifacts['tmt']) == [
            'tmt_test_/cups-filters-public/Sanity/smoke',
            'tmt_test_/cups-public/Sanity/basic-commands',
        ]
        assert 'is skipped but has run' not in stdout

    def test_same_name_in_another_phase_runs(self, tmp_path, monkeypatch):
        """
        A rule for /one/Sanity/reboot leaves the test out of the phase
        one only: /two/Sanity/reboot runs.
        """
        monkeypatch.setattr(
            FakeDockerRunner,
            'discovered_yaml',
            '- name: /one/Sanity/reboot\n  discover-phase: one\n'
            '- name: /two/Sanity/reboot\n  discover-phase: two\n'
            '- name: /two/Sanity/basic\n  discover-phase: two\n',
        )
        monkeypatch.setattr(FakeDockerRunner, 'exported_discover', [
            {'name': 'one', 'how': 'fmf'}, {'name': 'two', 'how': 'fmf'},
        ])
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (0, 'tmt output', ''))
        runner = make_fake_runner(
            tmp_path,
            monkeypatch,
            {'/plans/tier1/public': (
                '- name: /two/Sanity/reboot\n  result: pass\n'
                '- name: /two/Sanity/basic\n  result: pass\n'
            )},
        )
        exit_code, stdout, stderr = runner.run_tmt_tests(
            PUBLIC_TESTS, skipped_tests=['tmt_test_/one/Sanity/reboot'],
        )
        assert exit_code == 0, stderr
        assert get_selected_tests(runner, ['/Sanity/reboot'], 'one') == []
        assert get_selected_tests(runner, ['/Sanity/reboot', '/Sanity/basic'], 'two') == [
            '/Sanity/reboot', '/Sanity/basic',
        ]
        assert runner.skipped_tmt_tests == ['tmt_test_/one/Sanity/reboot']
        assert sorted(runner.artifacts['tmt']) == [
            'tmt_test_/two/Sanity/basic', 'tmt_test_/two/Sanity/reboot',
        ]

    @pytest.mark.parametrize(
        'skip_rule, plan_runs',
        [
            pytest.param('tmt_test_/Sanity/reboot', False, id='rule-matches-a-test'),
            pytest.param('tmt_test_/Sanity/none', True, id='rule-matches-nothing'),
        ],
    )
    def test_plan_tmt_changes_otherwise(self, tmp_path, monkeypatch, skip_rule, plan_runs):
        """
        An adjust rule of the plan adds a discover phase under the context
        of the run: tmt would apply it on top of <plan>/main.fmf once
        more. ALTS removes the file; the plan doesn't run if a rule
        matches one of its tests, it runs as it is otherwise.
        """
        monkeypatch.setattr(FakeDockerRunner, 'adjust_phase', {'name': 'extra', 'how': 'shell'})
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (0, 'tmt output', ''))
        runner = make_fake_runner(tmp_path, monkeypatch, {'/plans/tier1/public': RESULTS_YAML})
        try:
            runner.run_tmt_tests(PUBLIC_TESTS, skipped_tests=[skip_rule])
        except TmtTestsError:
            pass
        stage = runner.artifacts['tmt_tests']
        assert runner.plan_files == {}
        provision = [cmd for cmd in runner.commands if 'tmt' in cmd and 'provision' in cmd]
        if plan_runs:
            assert len(provision) == 1
            assert 'Plan /plans/tier1/public runs as it is' in stage['stdout']
            assert runner.tmt_report['plans'][0]['counts']
            return
        assert stage['exit_code'] == 1
        assert provision == []
        (plan,) = runner.tmt_report['plans']
        assert plan['error'].startswith(
            'Cannot leave the skipped tests out: tmt gives another plan',
        )
        assert runner.skipped_tmt_tests == []

    def test_plan_values_stay_as_tmt_reads_them(self, tmp_path, monkeypatch):
        """
        The plan has its main.fmf. ALTS writes the discover phases into it
        and leaves the rest of the file as it is: PyYAML (YAML 1.1) reads
        "yes" as true, "0755" as 493 and "1:30" as 90, tmt (YAML 1.2)
        reads them as strings, and the tests get FLAG=yes.
        """
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (0, 'tmt output', ''))
        head = (
            '# chrony tier 1\n'
            'summary: Tier 1 tests\n'
            'environment:\n'
            '  FLAG: yes\n'
            '  MODE: 0755\n'
            '  TIME: 1:30\n'
        )
        tail = 'execute:\n  how: tmt\n'
        runner = make_fake_runner(
            tmp_path, monkeypatch, {'/plans/tier1/public': RESULTS_YAML},
            plan_text=f"{head}discover:\n  how: fmf\n  filter: 'tier: 1'\n{tail}",
        )
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(PUBLIC_TESTS, skipped_tests=['tmt_test_/Sanity/reboot'])
        text = runner.plan_texts['/plans/tier1/public']
        assert text.startswith(head + tail)
        assert get_selected_tests(runner, ['/Sanity/reboot', '/Sanity/reboot-other']) == [
            '/Sanity/reboot-other',
        ]
        assert 'Skip rules of /plans/tier1/public' in runner.artifacts['tmt_tests']['stdout']

    def test_plan_check_compares_the_values_as_text(self, tmp_path, monkeypatch):
        """
        A main.fmf written back by PyYAML: FLAG: yes becomes FLAG: true.
        PyYAML reads both as true, the check compares what tmt exports
        as text and doesn't run the plan.
        """
        def write_back(text, discover):
            node = dict(yaml.safe_load(text), discover=json.loads(json.dumps(discover)))
            node['discover+'] = []
            return yaml.safe_dump(node, sort_keys=False)

        monkeypatch.setattr(base_runner, 'write_plan_discover', write_back)
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (0, 'tmt output', ''))
        runner = make_fake_runner(
            tmp_path, monkeypatch, {'/plans/tier1/public': RESULTS_YAML},
            plan_text="environment:\n  FLAG: yes\ndiscover:\n  how: fmf\n  filter: 'tier: 1'\n",
        )
        try:
            runner.run_tmt_tests(PUBLIC_TESTS, skipped_tests=['tmt_test_/Sanity/reboot'])
        except TmtTestsError:
            pass
        assert runner.plan_files == {}
        assert [cmd for cmd in runner.commands if 'tmt' in cmd and 'provision' in cmd] == []
        (plan,) = runner.tmt_report['plans']
        assert plan['error'].startswith(
            'Cannot leave the skipped tests out: '
            'tmt gives another plan with the excluded tests (different: environment)',
        )

    @pytest.mark.parametrize(
        'plan_text', ['', '# nothing here\n', '---\n# nothing\n'],
        ids=['empty', 'comment', 'document-start'],
    )
    def test_empty_plan_file(self, tmp_path, monkeypatch, plan_text):
        """
        An empty main.fmf, or one with only comments: fmf reads an empty
        node, the plan data are in plans/tier1/public.fmf.
        """
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (0, 'tmt output', ''))
        runner = make_fake_runner(
            tmp_path, monkeypatch, {'/plans/tier1/public': RESULTS_YAML}, plan_text=plan_text,
        )
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(PUBLIC_TESTS, skipped_tests=['tmt_test_/Sanity/reboot'])
        assert runner.plan_texts['/plans/tier1/public'].startswith(plan_text)
        assert get_selected_tests(runner, ['/Sanity/reboot', '/Sanity/reboot-other']) == [
            '/Sanity/reboot-other',
        ]
        assert 'tmt_test_/Sanity/reboot' in runner.skipped_tmt_tests
        assert 'tmt_test_/Sanity/reboot-other' not in runner.skipped_tmt_tests

    def test_skipped_test_that_has_run_fails_the_plan(self, tmp_path, monkeypatch):
        runner = make_fake_runner(tmp_path, monkeypatch, {'/plans/tier1/public': RESULTS_YAML})
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(PUBLIC_TESTS, skipped_tests=['tmt_test_/Sanity/basic'])
        assert runner.tmt_report['plans'] == [{
            'name': '/plans/tier1/public',
            'error': 'A test excluded from this plan was reported by tmt',
        }]

    @pytest.mark.parametrize('step', ['provision', 'prepare', 'execute', 'report', 'finish'])
    def test_incomplete_step_fails_even_with_a_completed_test(self, tmp_path, monkeypatch, step):
        monkeypatch.setattr(FakeDockerRunner, 'incomplete_step', step)
        runner = make_fake_runner(tmp_path, monkeypatch, {'/plans/tier1/public': RESULTS_YAML})
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(PUBLIC_TESTS)
        assert runner.tmt_report['plans'] == [
            {'name': '/plans/tier1/public', 'error': f'{step} failed'},
        ]

    def test_discover_failed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        The discover step of a plan has failed (a repository of a phase
        can't be cloned): tmt exits with 2 and leaves an empty
        results.yaml, the stage fails and says which plan and why.
        """
        monkeypatch.setattr(
            FakeDockerRunner, 'discover_status',
            {'/plans/tier1/public': 'todo'},
        )
        monkeypatch.setattr(
            FakeDockerRunner, 'tmt_run',
            (2, '', (
                '/plans/tier1/public\n'
                '    discover\n'
                '        how: fmf\n'
                "        fail: Command 'git clone https://git.example.org/"
                "tests/cups-filters.git' returned 128.\n"
                '    report\n'
                '        summary: no results found\n'
            )),
        )
        runner = make_fake_runner(
            tmp_path, monkeypatch, {'/plans/tier1/public': '[]\n'},
        )
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(PUBLIC_TESTS)
        stage = runner.artifacts['tmt_tests']
        assert stage['exit_code'] == 1
        assert '/plans/tier1/public: discover failed' in stage['stderr']
        assert 'git.example.org/tests/cups-filters.git' in stage['stdout']
        assert runner.tmt_report['tmt_exit_code'] == 2
        assert runner.tmt_report['plans'] == [{
            'name': '/plans/tier1/public',
            'error': (
                "discover failed: fail: Command 'git clone https://"
                "git.example.org/tests/cups-filters.git' returned 128."
            ),
        }]
        assert runner.tmt_report['counts'] == {}

    def test_error_outcome_is_not_a_discover_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        tmt exits with 2 for a test with the error outcome too: discover
        has finished, so the stage succeeds and the test is a failure.
        """
        monkeypatch.setattr(
            FakeDockerRunner, 'discover_status',
            {'/plans/tier1/public': 'done'},
        )
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (2, 'tmt output', ''))
        runner = make_fake_runner(
            tmp_path, monkeypatch, {'/plans/tier1/public': (
                '- name: /Sanity/basic\n  result: pass\n'
                '- name: /Sanity/broken\n  result: error\n'
                '  note: [timeout]\n'
            )},
        )
        exit_code, stdout, stderr = runner.run_tmt_tests(PUBLIC_TESTS)
        assert exit_code == 0, stderr
        assert 'discover has failed' not in stdout
        assert runner.tmt_report['tmt_exit_code'] == 2
        assert runner.tmt_report['counts'] == {'pass': 1, 'error': 1}
        assert runner.artifacts['tmt']['tmt_test_/Sanity/broken'][
            'exit_code'
        ] == 1

    def test_run_tmt_tests_el8(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(FakeDockerRunner, 'tmt_run', (3, '/plans/tier1/public\n    warning: No tests found, finishing plan.\n', ''))
        runner = make_fake_runner(
            tmp_path,
            monkeypatch,
            {'/plans/tier1/public': '[]'},
            tmt_help='Options:\n  --root PATH',
        )
        exit_code, _, _ = runner.run_tmt_tests(PUBLIC_TESTS)
        assert exit_code == 0
        cmd = get_tmt_command(runner)
        assert '--feeling-safe' not in cmd
        # Nothing skipped: no discover run and no test name regex
        assert 'tests' not in cmd
        assert not [c for c in runner.commands if 'discover' in c]

    def test_run_tmt_tests_without_results(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        runner = make_fake_runner(
            tmp_path,
            monkeypatch,
            {},
            env_running=False,
        )
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(PUBLIC_TESTS)
        stage = runner.artifacts['tmt_tests']
        assert stage['exit_code'] == 1
        assert '/plans/tier1/public: plan not run' in (
            stage['stderr']
        )
        assert 'probably a test rebooted it' in stage['stdout']

    def test_run_tmt_tests_cannot_fetch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(
            base_runner,
            'fetch_git_commit',
            lambda *args: (None, f'Commit {COMMIT} is not in the repo'),
        )
        runner = make_runner(package_tests=PACKAGE_TESTS, work_dir=tmp_path)
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(PUBLIC_TESTS)
        assert runner.artifacts['tmt_tests']['stderr'] == (
            f'Commit {COMMIT} is not in the repo'
        )

    def test_run_tmt_tests_without_plans(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        package_tests = dict(PACKAGE_TESTS, tmt={'plans': []})
        runner = make_fake_runner(tmp_path, monkeypatch, {})
        with pytest.raises(TmtTestsError):
            runner.run_tmt_tests(package_tests)
        assert 'No tmt plans were requested' in runner.artifacts['tmt_tests']['stderr']
        assert runner.commands == []


def test_log_file_base_name():
    assert base_runner.get_log_file_base_name(
        'tmt_test_/Sanity/bz123 x:y@/plans/a',
    ) == 'tmt_test__Sanity_bz123_x_y_plans_a'
    assert base_runner.get_log_file_base_name(
        'third_party_test_smoke.sh',
    ) == 'third_party_test_smoke.sh'


@pytest.mark.parametrize('scenario', ['exact', 'wrong-provider', 'wrong-epoch', 'wrong-arch', 'dnf-error'])
def test_tmt_build_rpm_identity(tmp_path, monkeypatch, scenario):
    native = 'chrony-2:4.6-1.el9.x86_64'
    multilib = 'chrony-2:4.6-1.el9.i686'
    identity = 'a' * 64
    expected = f'{native} {identity}\n{multilib} {identity}\n'
    calls = []

    def run(*args):
        calls.append(args)
        if args[0] == 'bash' and 'rpm -qp' in args[2]:
            return 0, expected, ''
        if args[0] == 'bash' and 'install' in args[2] and scenario == 'dnf-error':
            return 1, '', 'unsatisfied dependency'
        if args[:2] == ('rpm', '-qa'):
            installed = expected
            if scenario == 'wrong-provider':
                installed = f'{native} {identity}\n{multilib} {"b" * 64}\n'
            elif scenario == 'wrong-epoch':
                installed = installed.replace('2:', '1:')
            elif scenario == 'wrong-arch':
                installed = installed.replace(multilib, native)
            return 0, installed, ''
        return 0, '', ''

    runner = make_runner(work_dir=tmp_path)
    runner._repositories = [
        {'name': 'linked-build-br', 'url': 'https://example.org/linked'},
        {'name': 'current-build-br', 'url': 'https://example.org/current'},
    ]
    monkeypatch.setattr(runner, 'exec_command', run)
    code, _, error = runner._install_tmt_build_packages(
        [native, multilib], 'current-build-br', module='chrony:4:7',
    )
    assert calls[0] == ('dnf', 'module', 'enable', '-y', 'chrony:4:7')
    assert ('dnf', 'download', '--repo=current-build-br', '--arch=i686,x86_64',
            '--destdir', '/var/share/test-artifacts', native, multilib) in calls
    assert all('--skip-broken' not in arg for call in calls for arg in call)
    assert code == (0 if scenario == 'exact' else 1)
    if scenario not in ('exact', 'dnf-error'):
        assert multilib in error
    if scenario == 'dnf-error':
        assert 'unsatisfied dependency' in error


@pytest.mark.parametrize('second_error', [None, 'nothing provides libfoo'])
def test_tmt_build_packages_that_conflict(tmp_path, monkeypatch, second_error):
    """
    Two pairs of a build exclude each other, dnf names one at a time: the
    variants are left out, all the rest has to be installed.
    """
    packages = [
        'curl-1:7.76-1.el9.x86_64', 'curl-minimal-1:7.76-1.el9.x86_64',
        'libcurl-1:7.76-1.el9.x86_64', 'libcurl-minimal-1:7.76-1.el9.x86_64',
    ]
    main = [packages[0], packages[2]]
    identity = 'a' * 64
    installs = []

    def conflict(name):
        return 1, '', (
            f'  - package {name}-minimal-1:7.76-1.el9.x86_64 from @commandline '
            f'conflicts with {name} provided by {name}-1:7.76-1.el9.x86_64 '
            'from @commandline'
        )

    def run(*args):
        if args[0] == 'bash' and 'rpm -qp' in args[2]:
            return 0, ''.join(f'{spec} {identity}\n' for spec in packages), ''
        if args[:2] == ('rpm', '-qa'):
            return 0, ''.join(f'{spec} {identity}\n' for spec in main), ''
        if 'install' in args or args[0] == 'bash':
            installs.append(args)
            return [
                conflict('curl'),
                conflict('libcurl'),
                (1, '', second_error) if second_error else (0, '', ''),
            ][len(installs) - 1]
        return 0, '', ''

    runner = make_runner(work_dir=tmp_path)
    runner._repositories = [{'name': 'build-br', 'url': 'https://example.org'}]
    monkeypatch.setattr(runner, 'exec_command', run)
    code, log, error = runner._install_tmt_build_packages(packages, 'build-br')
    artifacts = '/var/share/test-artifacts'
    assert installs == [
        ('bash', '-c', f'dnf -y install {artifacts}/*.rpm'),
        ('dnf', '-y', 'install', '--allowerasing',
         f'{artifacts}/curl-7.76-1.el9.x86_64.rpm',
         f'{artifacts}/libcurl-7.76-1.el9.x86_64.rpm',
         f'{artifacts}/libcurl-minimal-7.76-1.el9.x86_64.rpm'),
        ('dnf', '-y', 'install', '--allowerasing',
         f'{artifacts}/curl-7.76-1.el9.x86_64.rpm',
         f'{artifacts}/libcurl-7.76-1.el9.x86_64.rpm'),
    ]
    assert runner.tmt_report == {
        'installed_packages': main,
        'excluded_packages': [
            {'name': packages[1], 'reason': 'conflicts with curl of the same build'},
            {'name': packages[3], 'reason': 'conflicts with libcurl of the same build'},
        ],
    }
    if second_error:
        assert code == 1
        assert second_error in error
    else:
        assert (code, error) == (0, '')
        assert f'Not installed: {packages[1]}, conflicts with curl' in log


def test_copy_tmt_run_ignores_permissions_and_special_files(tmp_path, monkeypatch):
    runner = SimpleNamespace(env_name='stopped-container')

    def docker_cp(args, *, stdout):
        assert args == ['cp', 'stopped-container:/var/tmp/tmt/run/.', '-']
        with tarfile.open(fileobj=stdout, mode='w') as archive:
            directory = tarfile.TarInfo('backup-http_ca/directory-hash')
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o555
            archive.addfile(directory)

            symlink = tarfile.TarInfo(f'{directory.name}/002c0b4f.0')
            symlink.type = tarfile.SYMTYPE
            symlink.linkname = 'GlobalSign_Root_R46.pem'
            archive.addfile(symlink)

            fifo = tarfile.TarInfo('execute/socket-or-pipe')
            fifo.type = tarfile.FIFOTYPE
            archive.addfile(fifo)

            for name in ('execute/data/test/output.txt', f'{directory.name}/certificate.pem', '../outside'):
                contents = b'test output\n'
                log = tarfile.TarInfo(name)
                log.mode = 0
                log.size = len(contents)
                archive.addfile(log, io.BytesIO(contents))
        return nullcontext(SimpleNamespace(
            communicate=lambda: (None, b''), returncode=0,
        ))

    docker = Mock()
    docker.run.return_value = (1, '', 'symlinkat: permission denied')
    docker.popen.side_effect = docker_cp
    monkeypatch.setattr(docker_runner, 'local', {'docker': docker})
    dest = tmp_path / 'results'
    assert DockerRunner.copy_from_env(runner, '/var/tmp/tmt/run', str(dest)) == (0, '', '')
    assert (dest / 'execute/data/test/output.txt').read_text() == 'test output\n'
    assert (dest / 'execute/data/test/output.txt').stat().st_mode & 0o400
    assert (dest / 'backup-http_ca/directory-hash').stat().st_mode & 0o200
    assert (dest / 'backup-http_ca/directory-hash/certificate.pem').is_file()
    assert not (dest / 'backup-http_ca/directory-hash/002c0b4f.0').is_symlink()
    assert not (dest / 'execute/socket-or-pipe').exists()
    assert not (tmp_path / 'outside').exists()


def test_copy_tmt_run_restores_hard_links(tmp_path, monkeypatch):
    runner = SimpleNamespace(env_name='stopped-container')

    def member(name, contents=None, link=None):
        info = tarfile.TarInfo(name)
        if link is not None:
            info.type = tarfile.LNKTYPE
            info.linkname = link
        elif contents is None:
            info.type = tarfile.FIFOTYPE
        else:
            info.size = len(contents)
        return info, io.BytesIO(contents) if contents else None

    def docker_cp(args, *, stdout):
        with tarfile.open(fileobj=stdout, mode='w') as archive:
            for info, data in (
                # docker cp names the second name of a file a hard link
                member('./data/output.txt', b'test output\n'),
                member('./data/output-hardlink.txt', link='./data/output.txt'),
                # the file comes after the link to it
                member('./data/early-link.txt', link='./data/late.txt'),
                member('./data/late.txt', b'late\n'),
                # links to what isn't a restored file of the run
                member('./data/fifo'),
                member('./data/link-to-fifo', link='./data/fifo'),
                member('./data/link-to-missing', link='./data/missing.txt'),
                member('./data/link-up', link='../outside'),
                member('./data/link-absolute', link=str(tmp_path / 'host.txt')),
                member('../escape', link='./data/output.txt'),
            ):
                archive.addfile(info, data)
        return nullcontext(SimpleNamespace(
            communicate=lambda: (None, b''), returncode=0,
        ))

    (tmp_path / 'host.txt').write_text('host file\n')
    docker = Mock()
    docker.popen.side_effect = docker_cp
    monkeypatch.setattr(docker_runner, 'local', {'docker': docker})
    dest = tmp_path / 'results'
    assert DockerRunner.copy_from_env(runner, '/var/tmp/tmt/run', str(dest)) == (0, '', '')
    data = dest / 'data'
    assert (data / 'output.txt').read_text() == 'test output\n'
    assert (data / 'output-hardlink.txt').read_text() == 'test output\n'
    assert (data / 'early-link.txt').read_text() == 'late\n'
    assert sorted(path.name for path in data.iterdir()) == [
        'early-link.txt', 'late.txt', 'output-hardlink.txt', 'output.txt',
    ]
    assert sorted(path.name for path in tmp_path.iterdir()) == ['host.txt', 'results']
