"""Tests for the build check and the result callback of `run_tests`.

A test task of a build removed from the build system is skipped, a 4xx
answer to the result callback does not retry the whole task, and a 429
from the build system is retried after its Retry-After.
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
import requests

from alts.worker import tasks

BUILD_ID = '65a1b2c3d4e5f60718293a4b'
CALLBACK_HREF = f'/api/v1/tests/{BUILD_ID}/65a1b2c3d4e5f60718293a4c/2/result/'
RETRY_AFTER = 2


def _response(status_code: int) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.url = 'http://web_server:8000/'
    return response


def _task_params() -> dict:
    return {
        'task_id': 'task-1',
        'runner_type': 'docker',
        'dist_name': 'almalinux',
        'dist_version': '9',
        'dist_arch': 'x86_64',
        'repositories': [],
        'package_name': 'pkg',
        'callback_href': CALLBACK_HREF,
    }


@pytest.fixture
def runner_class():
    runner = MagicMock(artifacts={}, uploaded_logs=None, stats={})
    runner_class = MagicMock(return_value=runner)
    with patch.dict(tasks.RUNNER_MAPPING, {'docker': runner_class}), \
            patch.object(tasks.time, 'sleep'):
        yield runner_class


@pytest.fixture
def build_system():
    """
    A local HTTP server standing in for the build system. Answers every
    request with the next status in `statuses` (the last one repeats); a
    429 carries `Retry-After: 2`. Points CONFIG.bs_host at it. Sleeping
    is mocked; `state['sleep']` records the waits.
    """
    state = {'statuses': [200], 'requests': []}

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            length = int(self.headers.get('Content-Length') or 0)
            if length:
                self.rfile.read(length)
            state['requests'].append((self.command, self.path))
            index = min(len(state['requests']), len(state['statuses'])) - 1
            status = state['statuses'][index]
            self.send_response(status)
            if status == 429:
                self.send_header('Retry-After', str(RETRY_AFTER))
            self.send_header('Content-Length', '0')
            self.end_headers()

        do_GET = _answer
        do_POST = _answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host = f'http://127.0.0.1:{server.server_port}/'
    with patch.object(tasks.CONFIG, 'bs_host', host), \
            patch.object(tasks.time, 'sleep') as sleep:
        state['sleep'] = sleep
        yield state
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize('status_code, expected', [
    pytest.param(404, False, id='404-missing'),
    pytest.param(200, True, id='200-exists'),
    pytest.param(500, True, id='500-unknown'),
    pytest.param(403, True, id='403-unknown'),
])
def test_build_exists_only_404_means_missing(
    build_system, status_code, expected,
):
    build_system['statuses'] = [status_code]
    assert tasks.build_exists(CALLBACK_HREF) is expected
    assert build_system['requests'] == [
        ('GET', f'/api/v1/builds/{BUILD_ID}/'),
    ]


@pytest.mark.parametrize('statuses, expected', [
    pytest.param([429, 404], False, id='429-then-missing'),
    pytest.param([429, 429, 200], True, id='429-twice-then-exists'),
])
def test_build_exists_retries_429(build_system, statuses, expected):
    build_system['statuses'] = statuses
    assert tasks.build_exists(CALLBACK_HREF) is expected
    assert len(build_system['requests']) == len(statuses)
    # Each 429 waits out the Retry-After the build system sent
    retries = statuses.count(429)
    assert build_system['sleep'].call_args_list == [
        ((RETRY_AFTER,), {}),
    ] * retries


def test_build_exists_runs_tests_when_429_persists(build_system):
    build_system['statuses'] = [429]
    assert tasks.build_exists(CALLBACK_HREF) is True
    assert len(build_system['requests']) == tasks.BUILD_CHECK_RETRIES + 1


def test_build_exists_on_request_error():
    with patch.object(
        tasks.requests.Session, 'get',
        side_effect=requests.ConnectionError('refused'),
    ):
        assert tasks.build_exists(CALLBACK_HREF) is True


@pytest.mark.parametrize('callback_href', [
    None,
    '',
    '/api/v1/some/other/callback/',
])
def test_build_exists_without_build_id(callback_href):
    with patch.object(tasks.requests.Session, 'get') as get:
        assert tasks.build_exists(callback_href) is True
    get.assert_not_called()


def test_run_tests_skips_missing_build(runner_class):
    with patch.object(tasks, 'build_exists', return_value=False), \
            patch.object(tasks, '_bs_session') as session:
        assert tasks.run_tests(_task_params()) is None
    runner_class.assert_not_called()
    session.assert_not_called()


@pytest.mark.parametrize('status_code', [400, 404, 422])
def test_run_tests_callback_4xx_is_not_retried(runner_class, status_code):
    with patch.object(tasks, 'build_exists', return_value=True), \
            patch.object(tasks, '_bs_session') as session:
        session.return_value.post.return_value = _response(status_code)
        summary = tasks.run_tests(_task_params())
    runner_class.return_value.setup.assert_called_once()
    session.return_value.post.assert_called_once()
    assert summary is not None


@pytest.mark.parametrize('status_code', [429, 500, 502, 503])
def test_run_tests_callback_busy_or_5xx_is_retried(runner_class, status_code):
    # Called directly, a task raises the exception it would retry on
    with patch.object(tasks, 'build_exists', return_value=True), \
            patch.object(tasks, '_bs_session') as session, \
            patch.object(tasks.run_tests, 'retry', wraps=tasks.run_tests.retry) as retry:
        session.return_value.post.return_value = _response(status_code)
        with pytest.raises(requests.HTTPError):
            tasks.run_tests(_task_params())
    retry.assert_called_once()


def test_run_tests_callback_waits_out_429(runner_class, build_system):
    build_system['statuses'] = [200, 429, 429, 200]
    summary = tasks.run_tests(_task_params())
    assert summary is not None
    build_system['sleep'].assert_any_call(RETRY_AFTER)
    assert build_system['requests'] == [
        ('GET', f'/api/v1/builds/{BUILD_ID}/'),
        ('POST', CALLBACK_HREF),
        ('POST', CALLBACK_HREF),
        ('POST', CALLBACK_HREF),
    ]
