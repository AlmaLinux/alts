"""
Flow tests of the tmt skip rules (tmt_test_<glob> of skipped_tests) in
the cases the audit of the single-run exclusion found: a rule applies
to the tests the executed run discovers, in its discover phase and
plan only, by the full name of a test of a single-phase plan, with any
number of names, and a stage run again in the same environment starts
from scratch.
"""

from pathlib import Path

import yaml

from alts.shared.exceptions import TmtTestsError
from alts.worker.runners import DockerRunner
from tests.e2e.test_tmt_task_flow import (  # noqa: F401 (fixture)
    FIXTURES,
    Flow,
    flow,
    load_payload,
    scenario_copy,
)

CUPS_PLAN = '/plans/tier2-tier3/public'
CUPS_REBOOT = '/cups-public/Sanity/cups-systemd-units-smoke'
CUPS_OTHER = [
    '/cups-public/Regression/bz491190-sendff-doesnt-work',
    '/cups-extra/Regression/bz1659111-correct-permissions-on-logs',
]
GATING = '/plans/e2e/gating'
INFO = '/plans/e2e/info'
# The e2e-plans plans ALTS runs, /e2e/skipme left out (the stage itself
# fails there: the payload has an internal plan, ALTS doesn't run it)
PLAN_COUNTS = [
    {'name': GATING, 'counts': {'pass': 1, 'fail': 1}},
    {'name': INFO, 'counts': {'pass': 1, 'warn': 1, 'skip': 1}},
]


def cups_payload(skipped_tests, plans=None) -> dict:
    payload = load_payload('cups-al9')
    payload['skipped_tests'] = skipped_tests
    if plans:
        payload['package_tests']['tmt']['plans'] = plans
    return payload


def add_plan_results(scenario: Path, plan: str, names):
    path = Path(scenario, 'results', plan.lstrip('/'), 'execute', 'results.yaml')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump([
        {'name': name, 'result': 'pass', 'log': []} for name in names
    ]))


def test_rule_applies_to_the_tests_the_run_discovers(flow: Flow, tmp_path: Path):
    """
    The reboot test reaches the repository of its phase only after
    ALTS has looked at the tests (late_tests: the first discovery in the
    container doesn't see it). The rule must still keep it out of the
    run that executes the tests: matched against an earlier discovery,
    it runs and stops the container.
    """
    scenario = scenario_copy(tmp_path, 'cups-al9', late_tests={CUPS_PLAN: [CUPS_REBOOT]})
    result = flow.run(scenario, cups_payload(['tmt_test_/cups-public/Sanity/cups-systemd-*']))

    (container,) = flow.containers().values()
    assert container['running'] is True
    (tmt_run,) = flow.tmt_runs()
    assert tmt_run['executed'] == {CUPS_PLAN: CUPS_OTHER}
    assert f'tmt_test_{CUPS_REBOOT}' not in result['tmt']
    assert result['tmt_tests']['plans'][0] == {'name': CUPS_PLAN, 'counts': {'pass': 2}}


def test_single_phase_plan_keeps_the_full_test_name(flow: Flow, tmp_path: Path):
    """
    tmt adds the phase prefix to the test names only in a plan with
    several discover phases. The only phase of the gating plan is named
    e2e, like the directory of its tests: /e2e/skipme is the name of the
    test in the results and the one the rule must match, not /skipme.
    """
    scenario = scenario_copy(
        tmp_path,
        'e2e-plans',
        phases={GATING: ['e2e']},
        plans_export=[
            {'name': GATING, 'discover': {
                'how': 'fmf', 'name': 'e2e', 'test': ['^/e2e/(pass|fail|skipme)$'],
            }},
            {'name': INFO, 'discover': {
                'how': 'fmf', 'test': ['^/e2e/(pass|warn|skipped-by-tmt)$'],
            }},
            {'name': '/plans/e2e/internal', 'discover': {
                'how': 'fmf', 'url': 'https://gitlab.com/redhat/rhel/tests/grep',
            }},
        ],
    )
    result = flow.run(scenario, load_payload('e2e-plans'))

    (tmt_run,) = flow.tmt_runs()
    assert tmt_run['executed'] == {
        GATING: ['/e2e/pass', '/e2e/fail'],
        INFO: ['/e2e/pass', '/e2e/warn', '/e2e/skipped-by-tmt'],
    }
    assert 'tmt_test_/e2e/skipme' in result['skipped_tests']
    assert 'tmt_test_/e2e/skipme' not in result['tmt']
    assert result['tmt_tests']['plans'][:2] == PLAN_COUNTS


def test_single_phase_rule_with_the_phase_name_cut_off(flow: Flow, tmp_path: Path):
    """
    The rule tmt_test_/skipme names the test of the only phase e2e of
    the gating plan without the phase: tmt names it /e2e/skipme there,
    with no phase prefix, the rule doesn't match it. The test runs and
    isn't in skipped_tests.
    """
    scenario = scenario_copy(
        tmp_path,
        'e2e-plans',
        phases={GATING: ['e2e']},
        plans_export=[
            {'name': GATING, 'discover': {
                'how': 'fmf', 'name': 'e2e', 'test': ['^/e2e/(pass|fail|skipme)$'],
            }},
            {'name': INFO, 'discover': {
                'how': 'fmf', 'test': ['^/e2e/(pass|warn|skipped-by-tmt)$'],
            }},
            {'name': '/plans/e2e/internal', 'discover': {
                'how': 'fmf', 'url': 'https://gitlab.com/redhat/rhel/tests/grep',
            }},
        ],
    )
    payload = load_payload('e2e-plans')
    payload['skipped_tests'] = ['tmt_test_/skipme']
    result = flow.run(scenario, payload)

    (tmt_run,) = flow.tmt_runs()
    assert tmt_run['executed'] == {
        GATING: ['/e2e/pass', '/e2e/fail', '/e2e/skipme'],
        INFO: ['/e2e/pass', '/e2e/warn', '/e2e/skipped-by-tmt'],
    }
    assert 'tmt_test_/e2e/skipme' in result['tmt']
    assert 'tmt_test_/e2e/skipme' not in result['skipped_tests']


def test_rule_with_phase_prefix_stays_in_its_phase_and_plan(flow: Flow, tmp_path: Path):
    """
    The rule names the reboot test of the cups-public phase. The phase
    cups-extra of the same plan and the single-phase plan tier1 have
    a test of the same name, /Sanity/cups-systemd-units-smoke, which
    doesn't reboot: both run.
    """
    tier1 = '/plans/tier1/public'
    twin = '/cups-extra/Sanity/cups-systemd-units-smoke'
    scenario = scenario_copy(
        tmp_path,
        'cups-al9',
        plans=[CUPS_PLAN, tier1],
        plans_export=[
            {'name': CUPS_PLAN, 'discover': [
                {'name': 'cups-public', 'how': 'fmf', 'filter': 'tier: 3 & tag: -multihost'},
                {'name': 'cups-extra', 'how': 'fmf',
                 'test': ['/Regression/bz1659111-correct-permissions-on-logs',
                          '/Sanity/cups-systemd-units-smoke']},
            ]},
            {'name': tier1, 'discover': {'how': 'fmf', 'filter': 'tier: 1'}},
        ],
        extra_tests={},
    )
    results = Path(scenario, 'results', CUPS_PLAN.lstrip('/'), 'execute', 'results.yaml')
    tests = yaml.safe_load(results.read_text())
    tests.append(dict(tests[-1], name=twin))
    results.write_text(yaml.safe_dump(tests))
    add_plan_results(scenario, tier1, ['/Sanity/cups-systemd-units-smoke'])

    result = flow.run(scenario, cups_payload([f'tmt_test_{CUPS_REBOOT}'], [CUPS_PLAN, tier1]))

    (container,) = flow.containers().values()
    assert container['running'] is True
    (tmt_run,) = flow.tmt_runs()
    assert tmt_run['executed'] == {
        CUPS_PLAN: [*CUPS_OTHER, twin],
        tier1: ['/Sanity/cups-systemd-units-smoke'],
    }
    assert result['skipped_tests'] == [f'tmt_test_{CUPS_REBOOT}']
    assert result['tmt_tests']['success'] is True
    assert result['tmt_tests']['plans'] == [
        {'name': CUPS_PLAN, 'counts': {'pass': 3}},
        {'name': tier1, 'counts': {'pass': 1}},
    ]


def test_many_skipped_names(flow: Flow, tmp_path: Path):
    """
    A rule per test for 1500 tests with long names: more than the
    128 KiB the kernel allows a single argument of a command. ALTS must
    not put the skipped names on the tmt command line.
    """
    generated = [
        f'/e2e/generated/{"long-name-of-a-generated-test-" * 3}{i:04d}'
        for i in range(1500)
    ]
    assert sum(len(name) for name in generated) > 128 * 1024
    scenario = scenario_copy(tmp_path, 'e2e-plans')
    results = Path(scenario, 'results', GATING.lstrip('/'), 'execute', 'results.yaml')
    tests = yaml.safe_load(results.read_text())
    tests.extend({'name': name, 'result': 'fail', 'log': []} for name in generated)
    results.write_text(yaml.safe_dump(tests))
    payload = load_payload('e2e-plans')
    payload['skipped_tests'] += [f'tmt_test_{name}' for name in generated]

    result = flow.run(scenario, payload)

    (tmt_run,) = flow.tmt_runs()
    assert tmt_run['executed'] == {
        GATING: ['/e2e/pass', '/e2e/fail'],
        INFO: ['/e2e/pass', '/e2e/warn', '/e2e/skipped-by-tmt'],
    }
    assert len(result['skipped_tests']) == 1 + len(generated) + 1
    assert result['tmt_tests']['plans'][:2] == PLAN_COUNTS


def test_stage_run_again_in_the_same_environment(flow: Flow, monkeypatch):
    """
    The tmt stage runs twice in one container (a retry, an environment
    kept for debugging): first without skip rules, then with the rule
    for /e2e/skipme. The second run must discover and execute the tests
    again in fresh directories: tmt doesn't repeat the steps a run
    directory has done and would report the first run.
    """
    run_tmt_tests = DockerRunner.run_tmt_tests

    def run_twice(self, package_tests, skipped_tests=None, module=None):
        try:
            run_tmt_tests(self, package_tests, skipped_tests=[], module=module)
        except TmtTestsError:
            pass
        self._artifacts.pop('tmt', None)
        self._skipped_tmt_tests = []
        self._tmt_report = {}
        return run_tmt_tests(self, package_tests, skipped_tests=skipped_tests, module=module)

    monkeypatch.setattr(DockerRunner, 'run_tmt_tests', run_twice)
    result = flow.run(FIXTURES / 'e2e-plans', load_payload('e2e-plans'))

    first, second = flow.tmt_runs()
    assert first['executed'][GATING] == ['/e2e/pass', '/e2e/fail', '/e2e/skipme']
    assert second['executed'] == {
        GATING: ['/e2e/pass', '/e2e/fail'],
        INFO: ['/e2e/pass', '/e2e/warn', '/e2e/skipped-by-tmt'],
    }
    assert second['run_id'] != first['run_id']
    assert second['workdir'] != first['workdir']
    assert 'tmt_test_/e2e/skipme' not in result['tmt']
    assert result['tmt_tests']['plans'][:2] == PLAN_COUNTS
