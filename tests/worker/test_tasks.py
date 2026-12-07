"""Tests for the build check and the result callback of `run_tests`.

A test task of a build removed from the build system is skipped, a 4xx
answer to the result callback does not retry the whole task, and a 429
from the build system is retried after its Retry-After.
"""
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
import requests

from alts.worker import tasks

BUILD_ID = '65a1b2c3d4e5f60718293a4b'
CALLBACK_HREF = f'/api/v1/tests/{BUILD_ID}/65a1b2c3d4e5f60718293a4c/2/result/'
BUILD_PATH = f'/api/v1/builds/{BUILD_ID}/'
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


def _mock_session(status_code: int) -> MagicMock:
    """A session for `requests.Session()` to return; `with` yields itself."""
    session = MagicMock()
    session.__enter__.return_value = session
    session.request.return_value = _response(status_code)
    return session


def _closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    return f'http://127.0.0.1:{port}/'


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
    429 carries `Retry-After: <retry_after>`. Points CONFIG.bs_host at it.
    Sleeping is mocked and the 429 jitter is zero; `state['sleep']`
    records the waits. Request it after `runner_class`, so its sleep mock
    is the one in effect.
    """
    state = {
        'statuses': [200],
        'retry_after': str(RETRY_AFTER),
        'requests': [],
    }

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
                self.send_header('Retry-After', state['retry_after'])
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
            patch.object(tasks.random, 'uniform', return_value=0), \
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
    assert build_system['requests'] == [('GET', BUILD_PATH)]


@pytest.mark.parametrize('statuses, expected', [
    pytest.param([429, 404], False, id='429-then-missing'),
    pytest.param([429, 429, 200], True, id='429-twice-then-exists'),
])
def test_build_exists_retries_429(build_system, statuses, expected):
    build_system['statuses'] = statuses
    assert tasks.build_exists(CALLBACK_HREF) is expected
    assert len(build_system['requests']) == len(statuses)
    # Each 429 waits out the Retry-After the build system sent
    assert build_system['sleep'].call_args_list == [
        ((RETRY_AFTER,), {}),
    ] * statuses.count(429)


def test_build_exists_runs_tests_when_429_persists(build_system):
    build_system['statuses'] = [429]
    assert tasks.build_exists(CALLBACK_HREF) is True
    retries = tasks.BUILD_CHECK_RATE_LIMIT_RETRIES
    assert len(build_system['requests']) == retries + 1
    assert build_system['sleep'].call_count == retries


@pytest.mark.parametrize('retry_after, wait', [
    pytest.param('3600', tasks.RATE_LIMIT_MAX_WAIT, id='capped'),
    pytest.param(
        'Wed, 21 Oct 2026 07:28:00 GMT', tasks.RATE_LIMIT_DEFAULT_WAIT,
        id='http-date',
    ),
    pytest.param('-5', 0, id='negative'),
])
def test_rate_limit_wait_is_bounded(build_system, retry_after, wait):
    build_system['statuses'] = [429, 200]
    build_system['retry_after'] = retry_after
    assert tasks.build_exists(CALLBACK_HREF) is True
    build_system['sleep'].assert_called_once_with(wait)


def test_build_exists_does_not_retry_connection_errors():
    with patch.object(tasks.CONFIG, 'bs_host', _closed_port_url()), \
            patch.object(tasks.time, 'sleep') as sleep, \
            patch.object(
                tasks.requests.Session, 'request',
                autospec=True, wraps=requests.Session.request,
            ) as request:
        assert tasks.build_exists(CALLBACK_HREF) is True
    request.assert_called_once()
    sleep.assert_not_called()


@pytest.mark.parametrize('callback_href', [
    None,
    '',
    '/api/v1/some/other/callback/',
])
def test_build_exists_without_build_id(callback_href):
    with patch.object(tasks.requests.Session, 'request') as request:
        assert tasks.build_exists(callback_href) is True
    request.assert_not_called()


def test_run_tests_skips_missing_build(runner_class):
    with patch.object(tasks, 'build_exists', return_value=False), \
            patch.object(tasks.requests, 'Session') as session:
        assert tasks.run_tests(_task_params()) is None
    runner_class.assert_not_called()
    session.assert_not_called()


@pytest.mark.parametrize('status_code', [400, 404, 422])
def test_run_tests_callback_4xx_is_not_retried(runner_class, status_code):
    session = _mock_session(status_code)
    with patch.object(tasks, 'build_exists', return_value=True), \
            patch.object(tasks.requests, 'Session', return_value=session):
        summary = tasks.run_tests(_task_params())
    runner_class.return_value.setup.assert_called_once()
    session.request.assert_called_once()
    session.__exit__.assert_called_once()
    assert summary is not None


def test_run_tests_callback_waits_out_429(runner_class, build_system):
    build_system['statuses'] = [200, 429, 429, 200]
    summary = tasks.run_tests(_task_params())
    assert summary is not None
    assert build_system['requests'] == [
        ('GET', BUILD_PATH),
        ('POST', CALLBACK_HREF),
        ('POST', CALLBACK_HREF),
        ('POST', CALLBACK_HREF),
    ]
    # The 5-10 s spread before the runner starts, then one wait per 429
    waits = [c.args[0] for c in build_system['sleep'].call_args_list]
    assert waits[1:] == [RETRY_AFTER, RETRY_AFTER]


@pytest.mark.parametrize('status_code, attempts', [
    pytest.param(429, tasks.CALLBACK_RATE_LIMIT_RETRIES + 1, id='429'),
    pytest.param(502, tasks.CALLBACK_RETRIES + 1, id='502'),
])
def test_run_tests_callback_retries_task_when_status_persists(
    runner_class, build_system, status_code, attempts,
):
    # Called directly, a task raises the exception it would retry on
    build_system['statuses'] = [200, status_code]
    with patch.object(
        tasks.run_tests, 'retry', wraps=tasks.run_tests.retry,
    ) as retry:
        with pytest.raises(requests.HTTPError):
            tasks.run_tests(_task_params())
    retry.assert_called_once()
    posts = [r for r in build_system['requests'] if r[0] == 'POST']
    assert len(posts) == attempts


@pytest.mark.parametrize('status_code', [500, 503])
def test_run_tests_callback_5xx_is_retried(runner_class, status_code):
    session = _mock_session(status_code)
    with patch.object(tasks, 'build_exists', return_value=True), \
            patch.object(tasks.requests, 'Session', return_value=session), \
            patch.object(tasks.run_tests, 'retry', wraps=tasks.run_tests.retry) as retry:
        with pytest.raises(requests.HTTPError):
            tasks.run_tests(_task_params())
    retry.assert_called_once()


def test_run_tests_callback_connection_error_is_retried(runner_class):
    with patch.object(tasks, 'build_exists', return_value=True), \
            patch.object(tasks.CONFIG, 'bs_host', _closed_port_url()), \
            patch.object(tasks.run_tests, 'retry', wraps=tasks.run_tests.retry) as retry:
        with pytest.raises(requests.ConnectionError):
            tasks.run_tests(_task_params())
    retry.assert_called_once()
