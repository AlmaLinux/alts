"""
Provision of the tmt tasks in the preparation role (ALTS-6): what the
init container gets besides tmt itself.
"""

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from jinja2.nativetypes import NativeEnvironment

from alts.worker import RESOURCES_DIR

ROLE_DIR = Path(RESOURCES_DIR, 'roles', 'preparation')


def load_yaml(*parts: str):
    return yaml.safe_load(Path(ROLE_DIR, *parts).read_text())


def get_task(name: str) -> dict:
    tasks = load_yaml('tasks', 'rhel.yml')
    return next(task for task in tasks if task.get('name') == name)


def get_yum_transactions(
    major_version: str,
    userspace_architecture: str,
    tmt: bool = False,
) -> list[dict[str, Any]]:
    """
    Goes through rhel.yml with the facts of an x86_64 kernel and returns
    the yum tasks that would run: their packages and enabled repositories.
    Stops at a fail task and returns it as {'fail': message}.
    """
    env = NativeEnvironment()
    env.filters['bool'] = lambda value: str(value).lower() in (
        'true',
        'yes',
        'on',
        '1',
    )
    variables = {
        **load_yaml('defaults', 'main.yml'),
        'ansible_facts': {
            'os_family': 'RedHat',
            'distribution': 'AlmaLinux',
            'distribution_major_version': major_version,
            'architecture': 'x86_64',
            'userspace_architecture': userspace_architecture,
        },
        'ansible_distribution_file_variety': 'RedHat',
        'epel_release_url': 'https://example.org/epel-release.noarch.rpm',
        'init_container': True,
        'pytest_is_needed': not tmt,
        'tmt_is_needed': tmt,
        'yum_conf_stat': {'stat': {}},
    }
    transactions = []

    def render(value):
        if isinstance(value, list):
            return [render(item) for item in value]
        if isinstance(value, str) and '{{' in value:
            return env.from_string(value).render(variables)
        return value

    def is_true(conditions) -> bool:
        if not isinstance(conditions, list):
            conditions = [conditions]
        return all(
            env.compile_expression(str(condition))(variables)
            for condition in conditions
        )

    def run(tasks) -> bool:
        for task in tasks:
            if not is_true(task.get('when', True)):
                continue
            for key, value in task.get('vars', {}).items():
                variables[key] = render(value)
            if 'block' in task and run(task['block']):
                return True
            for key, value in task.get('set_fact', {}).items():
                variables[key] = render(value)
            if 'fail' in task:
                transactions.append({'fail': render(task['fail']['msg'])})
                return True
            if 'yum' in task:
                names = render(task['yum']['name'])
                repos = render(task['yum'].get('enablerepo', []))
                transactions.append({
                    'names': names if isinstance(names, list) else [names],
                    'repos': repos if isinstance(repos, list) else [repos],
                })
        return False

    run(load_yaml('tasks', 'rhel.yml'))
    return transactions


@pytest.mark.parametrize('userspace', ['i386', 'i686'])
@pytest.mark.parametrize('major_version', ['7', '8', '9', '10'])
def test_no_epel_on_i686(major_version: str, userspace: str):
    """
    There is no EPEL for i686: neither epel-release nor packages only
    EPEL has are installed, though the kernel of the container is x86_64.
    """
    transactions = get_yum_transactions(major_version, userspace)
    assert all(item['repos'] == [] for item in transactions)
    names = [name for item in transactions for name in item['names']]
    assert not [name for name in names if 'epel-release' in name]
    assert not {
        'ansible',
        'ansible-collection-ansible-posix',
        'ansible-collection-community-general',
        'bats',
        'tmt',
        'beakerlib',
    } & set(names)
    assert {'file', 'iproute', 'procps-ng'} <= set(names)
    # AppStream 8 has no ansible-core for i686
    assert ('ansible-core' in names) == (major_version in ('9', '10'))
    assert ('python3-pip' in names) == (major_version != '7')


@pytest.mark.parametrize('major_version', ['8', '9', '10'])
def test_no_tmt_on_i686(major_version: str):
    transactions = get_yum_transactions(major_version, 'i386', tmt=True)
    assert len(transactions) == 1
    assert 'not supported on i686' in transactions[0]['fail']


@pytest.mark.parametrize('tmt', [False, True])
@pytest.mark.parametrize('major_version', ['8', '9', '10'])
def test_epel_on_x86_64(major_version: str, tmt: bool):
    transactions = get_yum_transactions(major_version, 'x86_64', tmt=tmt)
    assert transactions[0] == {'names': ['epel-release'], 'repos': []}
    from_epel = [
        name
        for item in transactions
        if item['repos'] == ['epel']
        for name in item['names']
    ]
    assert 'bats' in from_epel
    if tmt:
        assert {'tmt', 'beakerlib'} <= set(from_epel)
    elif major_version == '10':
        assert 'ansible-collection-community-general' in from_epel
    else:
        assert 'ansible' in from_epel


def test_bats_from_archive_on_i686():
    """
    bats of i686 is the pinned release with a checksum; the environment
    is usable without it.
    """
    task = get_task(
        'Install bats from the release archive (i686, 8 and higher)'
    )
    assert 'userspace_x32 | bool' in task['when']
    assert task['ignore_errors'] is True
    assert "echo '{{ bats_archive_sha256 }}  bats.tar.gz'" in task['shell']
    assert 'sha256sum -c -' in task['shell']
    assert len(load_yaml('defaults', 'main.yml')['bats_archive_sha256']) == 64


def test_tmt_extra_packages():
    defaults = load_yaml('defaults', 'main.yml')
    # bind tests need logrotate, openssl and man-db
    assert {'logrotate', 'openssl', 'man-db'} <= set(
        defaults['tmt_extra_packages']
    )
    task = get_task(
        'Install packages tests expect from CI machines (tmt tasks)'
    )
    # A package missing on a platform doesn't fail the provision
    assert '--setopt=strict=0' in task['command']
    assert 'tmt_extra_packages' in task['command']
    assert task['when'] == 'tmt_is_needed | bool'


def test_tmt_programs_of_ci_machines():
    """
    Programs tests call without requiring them, and the running rsyslog
    that writes /var/log/maillog, are only for the tmt tasks. None of
    them comes from the released packages when it is what the build has.
    """
    defaults = load_yaml('defaults', 'main.yml')
    assert {
        'chrony', 'glibc-gconv-extra', 'iputils', 'rsyslog', 'sudo', 'xz',
    } <= set(defaults['tmt_extra_packages'])
    assert defaults['tmt_build_packages'] == []
    command = get_task(
        'Install packages tests expect from CI machines (tmt tasks)'
    )['command']
    assert 'tmt_extra_packages | difference(tmt_build_packages)' in command
    task = get_task('Enable and start rsyslog (tmt tasks)')
    assert task['systemd'] == {
        'name': 'rsyslog', 'enabled': True, 'state': 'started',
    }
    assert task['when'] == [
        'tmt_is_needed | bool', "'rsyslog' not in tmt_build_packages",
    ]


@pytest.mark.parametrize(
    'ipv6_line, expected_line',
    [
        pytest.param(
            '::1\tlocalhost ip6-localhost ip6-loopback\n',
            '::1 ip6-localhost ip6-loopback\n',
            id='docker',
        ),
        pytest.param('::1 ip6-localhost localhost\n', '::1 ip6-localhost\n', id='last'),
        pytest.param('::1 ip6-localhost\n', '::1 ip6-localhost\n', id='nothing-to-do'),
        pytest.param('', '', id='no-ipv6'),
    ],
)
def test_localhost_is_ipv4_only(tmp_path: Path, ipv6_line: str, expected_line: str):
    """
    localhost loses ::1, the other names and addresses stay; the file is
    written in place, Docker mounts it into the container.
    """
    task = get_task('Resolve localhost to 127.0.0.1 only (init containers)')
    assert task['when'] == 'init_container | bool'
    content = '127.0.0.1\tlocalhost\n{}ff02::1\tip6-allnodes\n172.17.0.2\tc0ffee\n'
    hosts = Path(tmp_path, 'hosts')
    hosts.write_text(content.format(ipv6_line))
    inode = hosts.stat().st_ino
    stdout = subprocess.run(
        ['sh', '-c', task['shell'].replace('/etc/hosts', str(hosts))],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert hosts.read_text() == content.format(expected_line)
    assert hosts.stat().st_ino == inode
    assert ('changed' in stdout) == (ipv6_line != expected_line)


@pytest.mark.parametrize(
    'content, expected',
    [
        pytest.param(None, 'comment', id='missing'),
        pytest.param('', 'comment', id='empty'),
        pytest.param(
            'UUID=1 / xfs defaults 0 0\n',
            'UUID=1 / xfs defaults 0 0\n',
            id='kept',
        ),
    ],
)
def test_fstab_is_not_empty(tmp_path: Path, content, expected: str):
    """
    cups tests print /etc/fstab with lp, which refuses an empty file:
    the provision writes a comment line into a missing or empty fstab
    and keeps a non-empty one.
    """
    comment = load_yaml('defaults', 'main.yml')['tmt_fstab_comment']
    assert comment.startswith('#')
    task = get_task('Make /etc/fstab not empty (tmt tasks)')
    assert task['when'] == 'tmt_is_needed | bool'
    fstab = Path(tmp_path, 'fstab')
    if content is not None:
        fstab.write_text(content)
    script = (
        task['shell']
        .replace('/etc/fstab', str(fstab))
        .replace('{{ tmt_fstab_comment }}', comment)
    )
    assert '{{' not in script
    stdout = subprocess.run(
        ['sh', '-c', script],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if expected == 'comment':
        assert fstab.read_text() == comment + '\n'
        assert 'created' in stdout
    else:
        assert fstab.read_text() == expected
        assert stdout == ''
