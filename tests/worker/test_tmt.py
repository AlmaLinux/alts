import fnmatch
import re
from typing import List, Optional

import pytest
import yaml

from alts.worker.tmt import (
    DiscoveredTest,
    TmtDirs,
    TmtResult,
    TmtSkipRules,
    build_distro_context,
    build_tmt_command,
    build_tmt_context,
    count_outcomes,
    exclude_from_discover,
    extract_step_errors,
    find_conflicting_variants,
    find_internal_plans,
    make_result_keys,
    parse_discovered_tests,
    parse_exported_plans,
    plan_discover_phases,
    result_phase,
    parse_os_release,
    parse_step_status,
    read_output_tail,
    read_plan_results,
    write_plan_discover,
)

TMT_PATH = 'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
# tmt runs the tests without HOME (foomatic-rip of cups-filters crashes)
TMT_HOME = 'HOME=/root'


@pytest.mark.parametrize(
    'skipped_tests, selected, excluded',
    [
        pytest.param(
            None,
            ['/Sanity/basic'],
            [],
            id='nothing-skipped',
        ),
        pytest.param(
            ['third_party_test_smoke.sh', 'uninstall_package', 'tmt_tests'],
            ['/Sanity/basic'],
            [],
            id='no-tmt-test-rules',
        ),
        pytest.param(
            ['tmt_test_/Sanity/cups-systemd-units-smoke'],
            [
                '/Sanity/basic',
                '/Sanity/cups-systemd-units-smoke-2',
                '/Regression/Sanity/cups-systemd-units-smoke',
            ],
            ['/Sanity/cups-systemd-units-smoke'],
            id='exact-name',
        ),
        pytest.param(
            ['tmt_test_/Regression/RHEL-9973-*', 'tmt_test_/Sanity/a?c'],
            ['/Regression/RHEL-997', '/Sanity/ac', '/Sanity/abcd'],
            ['/Regression/RHEL-9973-x', '/Regression/RHEL-9973-', '/Sanity/abc'],
            id='patterns',
        ),
        pytest.param(
            ['tmt_test_/Sanity/bz[0-9]*', 'tmt_test_/x/[!a]'],
            ['/Sanity/bza', '/x/a'],
            ['/Sanity/bz1', '/x/b'],
            id='character-classes',
        ),
        pytest.param(
            ['tmt_test_/a.b+c(d)'],
            ['/aXb+c(d)', '/a.bbc(d)'],
            ['/a.b+c(d)'],
            id='regex-characters-are-literal',
        ),
        pytest.param(
            ['tmt_test_*'],
            [],
            ['/Sanity/basic', '/a'],
            id='everything',
        ),
    ],
)
def test_skip_rule_name_patterns(skipped_tests, selected, excluded):
    rules = TmtSkipRules(skipped_tests or [])
    regex = rules.exclude_regex('default-0', several_phases=False)
    for name in selected:
        assert not rules.match(name)
        assert not regex or not re.search(regex, name)
    for name in excluded:
        assert rules.match(name)
        assert re.search(regex, name)


@pytest.mark.parametrize(
    'pattern',
    [
        '/a*b?c', '/x/[!a]', '/x/[]]', '/x/[!]]', '/x/[^a]', '/x/[a-c]*',
        '/x/[\\]', '/x/[', '/x/a[b', '/x/[&~|]', '*', '/x/**', '/x/*[[]*',
    ],
)
def test_skip_rules_are_fnmatch(pattern: str):
    """The rules match as fnmatch does, the exclude regex too."""
    names = [
        '/x/a', '/x/b', '/x/]', '/x/^', '/x/\\', '/x/[', '/x/a[b', '/x/&',
        '/x/|', '/x/c-d', '/x/[x', '/aXbYc', '/ab-c', '/x/', '',
    ]
    rules = TmtSkipRules([f'tmt_test_{pattern}'])
    regex = rules.exclude_regex('default-0', several_phases=False)
    for name in names:
        expected = fnmatch.fnmatchcase(name, pattern)
        assert rules.match(name) is expected, name
        assert bool(re.search(regex, name)) is expected, name


@pytest.mark.parametrize(
    'os_release, dist_version, expected',
    [
        pytest.param(
            'NAME="AlmaLinux"\nVERSION="9.7 (Moss Jungle Cat)"\n'
            'ID="almalinux"\nVERSION_ID="9.7"\n',
            '9',
            'almalinux-9.7,centos-stream-9,rhel-9.7',
            id='almalinux-9',
        ),
        pytest.param(
            'NAME="AlmaLinux"\nVERSION_ID="8.10"\n',
            '8',
            'almalinux-8.10,centos-stream-8,rhel-8.10',
            id='almalinux-8',
        ),
        pytest.param(
            'NAME="AlmaLinux Kitten"\nVERSION="10 (Lion Cub)"\n'
            'VERSION_ID="10"\n',
            '10-kitten',
            'almalinux-kitten-10,centos-stream-10',
            id='kitten',
        ),
        pytest.param(
            '',
            '10.1',
            'almalinux-10.1,centos-stream-10,rhel-10.1',
            id='no-os-release',
        ),
    ],
)
def test_build_distro_context(os_release: str, dist_version: str, expected):
    assert build_distro_context(
        parse_os_release(os_release),
        dist_version,
    ) == expected


def test_build_tmt_context():
    context, ignored = build_tmt_context(
        {'VERSION_ID': '9.7', 'NAME': 'AlmaLinux'},
        '9',
        'x86_64_v2',
        {
            'component': 'chrony',
            'distro': 'fedora-42',
            'trigger': ['build', 'commit'],
        },
    )
    assert context == {
        'distro': 'almalinux-9.7,centos-stream-9,rhel-9.7',
        'arch': 'x86_64',
        'initiator': 'albs',
        'component': 'chrony',
        'trigger': 'build,commit',
    }
    assert ignored == ['distro']


def test_tmt_dirs():
    first, second = TmtDirs.new(), TmtDirs.new()
    assert first != second
    dirs = TmtDirs('0123456789ab')
    assert dirs.tests == '/var/tmp/tmt-tests/0123456789ab'
    assert dirs.run == '/var/tmp/tmt/0123456789ab/run'
    assert dirs.discover == '/var/tmp/tmt/0123456789ab/discover'


def test_build_tmt_command():
    cmd = build_tmt_command(
        ['/plans/tier1/public', '/plans/others/public'],
        {'distro': 'almalinux-9.7,centos-stream-9,rhel-9.7', 'arch': 'x86_64'},
        environment={
            'TEST_PROFILE': 'container', 'PATH': '/bin', 'HOME': '/home/x',
        },
        test_filter='tier: 1',
        feeling_safe=True,
        run_dir='/var/tmp/tmt/run',
        timeout=5400,
    )
    assert cmd == [
        'timeout', '--kill-after=60', '5400',
        'tmt', '--feeling-safe',
        '-c', 'distro=almalinux-9.7,centos-stream-9,rhel-9.7',
        '-c', 'arch=x86_64',
        'run', '--id', '/var/tmp/tmt/run',
        '-e', 'TEST_PROFILE=container',
        '-e', TMT_HOME,
        '-e', TMT_PATH,
        '--all', 'provision', '--how', 'local',
        'plans',
        '--name', r'^/plans/tier1/public$',
        '--name', r'^/plans/others/public$',
        'tests', '--filter', 'tier: 1',
    ]


def test_build_tmt_command_el8():
    # tmt 1.26 from EPEL 8 has no --feeling-safe
    cmd = build_tmt_command(
        ['/plans/tier1/public'],
        {'distro': 'almalinux-8.10,centos-stream-8,rhel-8.10'},
        feeling_safe=False,
        run_dir='/var/tmp/tmt/run',
    )
    assert cmd == [
        'tmt',
        '-c', 'distro=almalinux-8.10,centos-stream-8,rhel-8.10',
        'run', '--id', '/var/tmp/tmt/run',
        '-e', TMT_HOME,
        '-e', TMT_PATH,
        '--all', 'provision', '--how', 'local',
        'plans', '--name', r'^/plans/tier1/public$',
    ]
    for plan in ('/plans/tier1/public',):
        assert re.search(cmd[-1], plan)
    assert not re.search(cmd[-1], '/plans/tier1/public-extra')
    assert not re.search(cmd[-1], '/plans/tier1/internal')


def test_build_tmt_command_discover_only():
    cmd = build_tmt_command(
        ['/plans/tier1/public'], {}, test_filter='tier: 1',
        run_dir='/var/tmp/tmt/x/discover', discover_only=True,
    )
    assert cmd == [
        'tmt', '--feeling-safe', 'run', '--id', '/var/tmp/tmt/x/discover',
        '-e', TMT_HOME, '-e', TMT_PATH, 'discover',
        'plans', '--name', r'^/plans/tier1/public$',
        'tests', '--filter', 'tier: 1',
    ]


DNF_BRLTTY = """\
Error:
 Problem: package brltty-6.6-16.el10.x86_64 from @commandline conflicts with brltty-minimal provided by brltty-minimal-6.6-16.el10.x86_64 from @commandline
  - package brltty-minimal-6.6-16.el10.x86_64 from @commandline conflicts with brltty provided by brltty-6.6-16.el10.x86_64 from @commandline
  - conflicting requests
"""
DNF_CURL = """\
Error:
 Problem: problem with installed package libcurl-minimal-8.12.1-9.el10_3.x86_64
  - package libcurl-minimal-8.12.1-9.el10_3.x86_64 from @System conflicts with libcurl(x86-64) provided by libcurl-8.12.1-9.el10_3.x86_64 from @commandline
  - package libcurl-minimal-8.12.1-6.el10.x86_64 from baseos conflicts with libcurl(x86-64) provided by libcurl-8.12.1-9.el10_3.x86_64 from @commandline
  - conflicting requests
"""
DNF_ALTERNATIVES = """\
Error:
 Problem: package exporter-openjdk11-0.12.0-9.el8.noarch from @commandline conflicts with exporter-jdk-binding provided by exporter-openjdk17-0.12.0-9.el8.noarch from @commandline
  - conflicting requests
"""


@pytest.mark.parametrize(
    'dnf_output, packages, expected',
    [
        pytest.param(
            DNF_BRLTTY, ['brltty', 'brltty-minimal', 'brltty-docs'],
            {'brltty-minimal': 'brltty'}, id='both-ways',
        ),
        pytest.param(
            DNF_CURL, ['curl', 'libcurl', 'libcurl-minimal'],
            {'libcurl-minimal': 'libcurl'}, id='capability-and-installed',
        ),
        pytest.param(
            DNF_CURL, ['libcurl', 'libcurl-devel'], {}, id='not-of-the-build',
        ),
        pytest.param(
            DNF_ALTERNATIVES, ['exporter-openjdk11', 'exporter-openjdk17'], {},
            id='no-main-package',
        ),
        pytest.param(
            'Error: nothing provides libfoo needed by brltty-6.6-16.el10.x86_64',
            ['brltty', 'brltty-minimal'], {}, id='another-error',
        ),
    ],
)
def test_find_conflicting_variants(dnf_output, packages, expected):
    assert find_conflicting_variants(dnf_output, packages) == expected


def test_find_internal_plans():
    exported = [
        {
            'name': '/plans/public',
            'discover': {'how': 'fmf', 'filter': 'tier: 1'},
        },
        {
            'name': '/plans/gitlab',
            'discover': [
                {'how': 'fmf'},
                {'how': 'fmf', 'url': 'https://gitlab.com/redhat/rhel/tests/x'},
            ],
        },
        {
            'name': '/plans/import',
            'plan': {'import': {'url': 'https://pkgs.devel.redhat.com/x'}},
        },
    ]
    assert find_internal_plans(
        [
            '/plans/public',
            '/plans/tier1/internal',
            '/plans/gitlab',
            '/plans/import',
            '/plans/not-exported',
        ],
        exported,
    ) == {
        '/plans/tier1/internal': 'internal plan',
        '/plans/gitlab': (
            'uses internal Red Hat repository '
            'https://gitlab.com/redhat/rhel/tests/x'
        ),
        '/plans/import': (
            'uses internal Red Hat repository https://pkgs.devel.redhat.com/x'
        ),
    }


RESULTS_YAML = """
- name: /Sanity/basic
  serial-number: 1
  result: pass
  note: []
  duration: '00:00:12'
  log:
    - data/guest/default-0/Sanity/basic-1/output.txt
    - data/guest/default-0/Sanity/basic-1/journal.txt
- name: /Sanity/warned
  result: warn
  note:
    - beakerlib WARN
  log: []
- name: /Regression/failed
  result: fail
  note: 'check failed'
  duration: '00:01:00'
- name: /Regression/skipped
  result: skip
"""


def test_parse_results():
    results = read_plan_results(RESULTS_YAML, '/plans/tier1/public')
    assert results == [
        TmtResult(
            name='/Sanity/basic',
            plan='/plans/tier1/public',
            result='pass',
            note='',
            duration='00:00:12',
            logs=[
                'data/guest/default-0/Sanity/basic-1/output.txt',
                'data/guest/default-0/Sanity/basic-1/journal.txt',
            ],
        ),
        TmtResult(
            name='/Sanity/warned',
            plan='/plans/tier1/public',
            result='warn',
            note='beakerlib WARN',
        ),
        TmtResult(
            name='/Regression/failed',
            plan='/plans/tier1/public',
            result='fail',
            note='check failed',
            duration='00:01:00',
        ),
        TmtResult(
            name='/Regression/skipped',
            plan='/plans/tier1/public',
            result='skip',
        ),
    ]
    # D-20: warn doesn't fail the task
    assert [result.success for result in results] == [
        True, True, False, False,
    ]
    assert [result.skipped for result in results] == [
        False, False, False, True,
    ]
    assert count_outcomes(results) == {
        'pass': 1, 'warn': 1, 'fail': 1, 'skip': 1,
    }


@pytest.mark.parametrize('text', ['', 'null', '- name: /a', '- result: pass'])
def test_malformed_results_are_not_zero(text):
    with pytest.raises(ValueError):
        read_plan_results(text, '/plans/x')


@pytest.mark.parametrize('phase_key', ['discover-phase', 'discover_phase'])
def test_parse_discovered_tests(phase_key):
    text = yaml.safe_dump([
        {'name': f'/{phase}/same', phase_key: phase, 'serial-number': index}
        for index, phase in enumerate(('one', 'two'), 1)
    ])
    assert parse_discovered_tests(text) == [
        DiscoveredTest('/one/same', 'one'), DiscoveredTest('/two/same', 'two'),
    ]
    assert parse_discovered_tests('[]') == []
    with pytest.raises(ValueError):
        parse_discovered_tests('- name: /a')


@pytest.mark.parametrize(
    'exported, phases',
    [
        pytest.param({'name': '/p'}, [], id='no-discover'),
        pytest.param(
            {'discover': {'how': 'fmf'}},
            [{'how': 'fmf', 'name': 'default-0'}],
            id='single-phase',
        ),
        pytest.param(
            {'discover': [{'how': 'fmf', 'name': 'a'}, {'how': 'shell'}]},
            [{'how': 'fmf', 'name': 'a'}, {'how': 'shell', 'name': 'default-1'}],
            id='several-phases',
        ),
    ],
)
def test_plan_discover_phases(exported, phases):
    assert plan_discover_phases(exported) == phases


def test_result_phase():
    assert result_phase('/one/x', ['one']) is None
    assert result_phase('/one/x', ['one', 'one-two']) == 'one'
    assert result_phase('/one-two/x', ['one', 'one-two']) == 'one-two'
    assert result_phase('/three/x', ['one', 'two']) is None


def excluded_tests(phases, skipped_tests, tests):
    """
    Which of the tests {phase: [name without the prefix]} tmt leaves out
    with the discover of exclude_from_discover(), as /<phase>/<name> in
    a plan with several phases.
    """
    discover = exclude_from_discover(plan_discover_phases({'discover': phases}),
                                     TmtSkipRules(skipped_tests))
    several = len(discover) > 1
    result = []
    for phase in discover:
        for name in tests.get(phase['name'], []):
            if phase['how'] == 'shell':
                left_out = name not in [test['name'] for test in phase['tests']]
            else:
                left_out = any(re.search(regex, name) for regex in phase.get('exclude', []))
            if left_out:
                result.append(f'/{phase["name"]}{name}' if several else name)
    return result


def test_rule_with_phase_prefix_stays_in_its_phase():
    """
    The same name in two phases: a rule with the prefix of one phase
    leaves out the test of that phase only, a rule without the prefix
    both.
    """
    phases = [{'name': 'one', 'how': 'fmf'}, {'name': 'two', 'how': 'fmf'}]
    tests = {'one': ['/same', '/other'], 'two': ['/same']}
    assert excluded_tests(phases, ['tmt_test_/one/same'], tests) == ['/one/same']
    assert excluded_tests(phases, ['tmt_test_/same'], tests) == ['/one/same', '/two/same']
    assert excluded_tests(phases, ['tmt_test_/*/same'], tests) == ['/one/same', '/two/same']
    assert excluded_tests(phases, ['tmt_test_/o*r'], tests) == ['/one/other']


def test_single_phase_plan_keeps_the_full_name():
    """
    tmt adds no prefix in a plan with one discover phase, even if the
    names of its tests start with the name of the phase.
    """
    phases = [{'name': 'tests', 'how': 'fmf'}]
    tests = {'tests': ['/tests/smoke', '/smoke']}
    assert excluded_tests(phases, ['tmt_test_/tests/smoke'], tests) == ['/tests/smoke']
    assert excluded_tests(phases, ['tmt_test_/smoke'], tests) == ['/smoke']


EXPORTED_PLAN = """
- name: /plans/flags
  environment:
    FLAG: yes
    MODE: 0755
    QUOTED: 'no'
  discover:
    how: fmf
    filter: 'tier: 1'
    test:
    - on
    dist-git-source: true
"""


def test_parse_exported_plans_verbatim():
    """
    Verbatim, every plain scalar is the text tmt has written (YAML 1.2
    reads "yes" as a string, PyYAML as true).
    """
    (plan,) = parse_exported_plans(EXPORTED_PLAN)
    assert plan['environment'] == {'FLAG': True, 'MODE': 493, 'QUOTED': 'no'}
    (plan,) = parse_exported_plans(EXPORTED_PLAN, verbatim=True)
    assert plan['environment'] == {'FLAG': 'yes', 'MODE': '0755', 'QUOTED': 'no'}
    assert plan['discover']['dist-git-source'] == 'true'


def test_write_plan_discover():
    """
    The discover keys of main.fmf give way to the phases, written back
    as tmt has written them; the other lines stay as they are.
    """
    (plan,) = parse_exported_plans(EXPORTED_PLAN, verbatim=True)
    discover = [dict(plan['discover'], name='default-0', exclude=['^(?:/yes)$'])]
    text = write_plan_discover(
        'summary: flags\n'
        'environment:\n'
        '  FLAG: yes\n'
        'discover:\n'
        '  how: fmf\n'
        'discover+<:\n'
        '  - how: shell\n'
        'execute:\n'
        '  how: tmt\n'
        'discover-: {}',
        discover,
    )
    assert text == (
        'summary: flags\n'
        'environment:\n'
        '  FLAG: yes\n'
        'execute:\n'
        '  how: tmt\n'
        'discover:\n'
        '- how: fmf\n'
        "  filter: 'tier: 1'\n"
        '  test:\n'
        '  - on\n'
        '  dist-git-source: true\n'
        '  name: default-0\n'
        '  exclude:\n'
        "  - '^(?:/yes)$'\n"
        'discover+: []\n'
    )
    assert yaml.safe_load(text)['discover'] == [
        dict(discover[0], test=[True], **{'dist-git-source': True}),
    ]


@pytest.mark.parametrize('text', ['', '# nothing here\n', '---\n# nothing\n', '# no newline'])
def test_write_plan_discover_empty_node(text: str):
    discover = [{'how': 'fmf', 'name': 'default-0', 'exclude': ['^(?:/a)$']}]
    written = write_plan_discover(text, discover)
    assert written.startswith(text)
    assert yaml.safe_load(written) == {'discover': discover, 'discover+': []}


@pytest.mark.parametrize('text', ['- a\n', '{a: 1}\n', '  a: 1\n  b: 2\n', 'a\n'])
def test_write_plan_discover_needs_a_block_mapping(text: str):
    with pytest.raises(ValueError):
        write_plan_discover(text, [{'how': 'fmf'}])


@pytest.mark.parametrize('value', ['yes', 'No', 'ON', 'null', '1', '0755', '1:30', '1e3', '', 'a: b', '~'])
def test_written_strings_stay_strings(value: str):
    """Not a plain scalar: the string reads as a string in YAML 1.1 and 1.2."""
    text = write_plan_discover('', [{'how': 'fmf', 'test': [value]}])
    assert f"- '{value}'" in text
    assert yaml.safe_load(text)['discover'][0]['test'] == [value]


def test_exclude_from_discover_phases():
    """
    An fmf phase keeps its exclude and gets one regex more, a shell
    phase loses the tests, other phases stay as they are.
    """
    phases = plan_discover_phases({'discover': [
        {'name': 'f', 'how': 'fmf', 'exclude': '^/old$'},
        {'name': 's', 'how': 'shell', 'tests': [
            {'name': '/x', 'test': 'true'}, {'name': '/y', 'test': 'true'},
        ]},
        {'name': 'o', 'how': 'other'},
    ]})
    discover = exclude_from_discover(phases, TmtSkipRules(['tmt_test_/s/x', 'tmt_test_/f/z']))
    assert discover == [
        {'name': 'f', 'how': 'fmf', 'exclude': [
            '^/old$', r'^(?:/f/z|/s/x|/z)$',
        ]},
        {'name': 's', 'how': 'shell', 'tests': [{'name': '/y', 'test': 'true'}]},
        {'name': 'o', 'how': 'other'},
    ]
    assert phases[0]['exclude'] == '^/old$'
    assert exclude_from_discover(phases, TmtSkipRules([])) == phases


# cups: the tier1 plan has two discover phases
CUPS_DISCOVERED = [
    DiscoveredTest('/cups-public/Sanity/basic-commands', 'cups-public'),
    DiscoveredTest(
        '/cups-public/Sanity/cups-systemd-units-smoke',
        'cups-public',
    ),
    DiscoveredTest(
        '/cups-public/Sanity/bz1257751-Email-notifications-lp-m-for-'
        'printer-classes',
        'cups-public',
    ),
    DiscoveredTest('/cups-filters-public/Sanity/smoke', 'cups-filters-public'),
    DiscoveredTest('/cups-filters-public/Sanity/other', 'cups-filters-public'),
]


@pytest.mark.parametrize(
    'skipped_tests, excluded',
    [
        pytest.param(
            ['tmt_test_/cups-public/Sanity/cups-systemd-units-smoke'],
            ['/cups-public/Sanity/cups-systemd-units-smoke'],
            id='with-phase-prefix',
        ),
        pytest.param(
            ['tmt_test_/Sanity/cups-systemd-units-smoke'],
            ['/cups-public/Sanity/cups-systemd-units-smoke'],
            id='without-phase-prefix',
        ),
        pytest.param(
            ['tmt_test_*/Sanity/cups-systemd-units-smoke'],
            ['/cups-public/Sanity/cups-systemd-units-smoke'],
            id='glob-for-both',
        ),
        pytest.param(
            ['tmt_test_/cups-public/Sanity/bz1257751-*'],
            [
                '/cups-public/Sanity/bz1257751-Email-notifications-lp-m-for-'
                'printer-classes',
            ],
            id='pattern-with-phase-prefix',
        ),
        pytest.param(
            ['tmt_test_/cups-filters-public/Sanity/*'],
            [
                '/cups-filters-public/Sanity/smoke',
                '/cups-filters-public/Sanity/other',
            ],
            id='whole-phase',
        ),
        pytest.param(
            ['tmt_test_/cups-public/Sanity/smoke'],
            [],
            id='other-phase',
        ),
    ],
)
def test_skip_rules_with_phase_prefix(
    skipped_tests: List[str],
    excluded: List[str],
):
    """
    A skip rule matches a test of a plan with several discover phases by
    the name of the results (/<phase>/<name>) or by the name without
    the prefix: the test is left out of its phase in both cases, the
    tests of the other phase stay.
    """
    state = yaml.safe_dump([
        {'name': test.name, 'discover-phase': test.phase}
        for test in CUPS_DISCOVERED
    ])
    discovered = parse_discovered_tests(state)
    rules = TmtSkipRules(skipped_tests)
    assert [test.name for test in discovered if rules.match(test.name, test.phase)] == excluded
    tests = {}
    for test in discovered:
        tests.setdefault(test.phase, []).append(test.name[len(test.phase) + 1:])
    phases = [{'name': 'cups-public', 'how': 'fmf'}, {'name': 'cups-filters-public', 'how': 'fmf'}]
    assert sorted(excluded_tests(phases, skipped_tests, tests)) == sorted(excluded)


def test_make_result_keys():
    results = [
        TmtResult('/a', '/plans/tier1/public', 'pass'),
        TmtResult('/b', '/plans/tier1/public', 'pass'),
        TmtResult('/a', '/plans/all/public', 'fail'),
    ]
    assert make_result_keys(results) == [
        'tmt_test_/a@/plans/tier1/public',
        'tmt_test_/b',
        'tmt_test_/a@/plans/all/public',
    ]


def test_read_output_tail():
    text = '\n'.join(f'line {i}' for i in range(100)) + '\n'
    assert read_output_tail(text, lines=2) == 'line 98\nline 99'
    assert read_output_tail('x' * 50, limit=10) == 'x' * 10


@pytest.mark.parametrize(
    'text, status',
    [
        pytest.param('status: done\ndata: []\n', 'done', id='done'),
        pytest.param('status: todo\ndata:\n- how: fmf\n', 'todo', id='todo'),
        pytest.param('', None, id='empty'),
        pytest.param('- x\n', None, id='not-a-mapping'),
    ],
)
def test_parse_step_status(text: str, status: Optional[str]):
    assert parse_step_status(text) == status


# tmt 1.78 output of a plan whose discover phase can't clone its
# repository (live run of tests/cups, 2026-11-26)
DISCOVER_FAILED_OUTPUT = """
/var/tmp/tmt/run
warn: User is feeling safe: all unsafe behavior allowed.

/plans/tier2-tier3/public
    discover
        directory: /var/tmp/tmt-tests/cups
        how: fmf
        name: cups-public
        filter: tier: 3
        url: https://git.almalinux.org/tests/cups-filters.git
        fail: Command 'git clone https://git.almalinux.org/tests/cups-filters.git /var/tmp/tmt/run/plans/tier2-tier3/public/discover/cups-filters-public/tests' returned 128.
        fail: Command 'git clone https://git.almalinux.org/tests/cups-filters.git /var/tmp/tmt/run/plans/tier2-tier3/public/discover/cups-filters-public/tests' returned 128.
    report
        how: display
        summary: no results found
    cleanup
        warn: Nothing to cleanup, no guests provisioned.

/plans/tier1/public
    discover
        fail: something else
    execute
        fail: not discover

plan failed.
"""


def test_extract_step_errors():
    assert extract_step_errors(
        DISCOVER_FAILED_OUTPUT, '/plans/tier2-tier3/public',
    ) == [
        "fail: Command 'git clone https://git.almalinux.org/tests/"
        "cups-filters.git /var/tmp/tmt/run/plans/tier2-tier3/public/"
        "discover/cups-filters-public/tests' returned 128.",
    ]
    assert extract_step_errors(
        DISCOVER_FAILED_OUTPUT, '/plans/tier1/public',
    ) == [
        'fail: something else',
    ]
    assert extract_step_errors(DISCOVER_FAILED_OUTPUT, '/plans/other') == []
    assert extract_step_errors('', '/plans/tier1/public') == []


REPO = 'https://git.almalinux.org/tests/alts-live-check-missing-repository.git'
CLONE = (
    f"Command 'git clone {REPO} "
    "/var/tmp/tmt/run/plans/broken/discover/missing-public/tests' "
    "returned 128."
)
FATAL = f"fatal: Authentication failed for '{REPO}/'"
GIT_STDERR = (
    "        Cloning into '/var/tmp/tmt/run/plans/broken/discover/"
    "missing-public/tests'...\n"
    '        remote: Credentials are incorrect or have expired.\n'
    f'        {FATAL}\n'
)

# The live runs of a plan with a discover phase whose repository can't
# be cloned (tests/grep, 2026-11-26), shortened
TMT_1_78_DISCOVER_FAILED = f"""
/var/tmp/tmt/run
warn: User is feeling safe: all unsafe behavior allowed.

/plans/broken
    discover
        how: fmf
        name: grep-public
        filter: tier: 1
        url: {REPO}
        fail: {CLONE}
        fail: {CLONE}
    report
        how: display
        summary: no results found
    cleanup
        warn: Nothing to cleanup, no guests provisioned.

plan failed.

The exception was caused by 1 earlier exceptions

Cause number 1:

    Retries of 'git clone {REPO}' unsuccessful.

    The exception was caused by 3 earlier exceptions

    Cause number 1:

        {CLONE}

        # stderr (3/3 lines)
        # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
{GIT_STDERR}        # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    Cause number 2:

        {CLONE}
"""

TMT_1_26_DISCOVER_FAILED = f"""
/var/tmp/tmt/run

/plans/broken
    discover
        warn: /Regression/x: - 'author', 'check' do not match any of the \
regexes: '^extra-'
        how: fmf
        name: missing-public
        url: {REPO}
    finish
\x20\x20\x20\x20
        summary: 0 tasks completed

\x1b[31mplan failed\x1b[0m

The exception was caused by 1 earlier exceptions

Cause number 1:

    \x1b[31m{CLONE}\x1b[0m
    stderr (3/3 lines)
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
{GIT_STDERR}    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
"""


@pytest.mark.parametrize(
    'output, errors',
    [
        pytest.param(
            TMT_1_78_DISCOVER_FAILED,
            [
                f'fail: {CLONE}',
                f"Retries of 'git clone {REPO}' unsuccessful.",
                FATAL,
            ],
            id='tmt-1.78',
        ),
        pytest.param(
            TMT_1_26_DISCOVER_FAILED, [CLONE, FATAL], id='tmt-1.26',
        ),
    ],
)
def test_extract_step_errors_live(output: str, errors: List[str]):
    """The causes are taken, warnings and ANSI colors are not."""
    assert extract_step_errors(output, '/plans/broken') == errors
