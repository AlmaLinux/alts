"""
Flow tests of the tmt skip rules (tmt_test_<glob> of skipped_tests):
a stage run again in the same environment starts from scratch.
"""

from alts.shared.exceptions import TmtTestsError
from alts.worker.runners import DockerRunner
from tests.e2e.test_tmt_task_flow import (  # noqa: F401 (fixture)
    FIXTURES,
    Flow,
    flow,
    load_payload,
)

GATING = '/plans/e2e/gating'
INFO = '/plans/e2e/info'
# The e2e-plans plans ALTS runs, /e2e/skipme left out (the stage itself
# fails there: the payload has an internal plan, ALTS doesn't run it)
PLAN_COUNTS = [
    {'name': GATING, 'counts': {'pass': 1, 'fail': 1}},
    {'name': INFO, 'counts': {'pass': 1, 'warn': 1, 'skip': 1}},
]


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
