from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
from pulpcore.client.pulpcore.exceptions import ApiException
from urllib3 import HTTPResponse
from urllib3._collections import HTTPHeaderDict

from alts.shared.uploaders.pulp_session import PulpSession


@pytest.mark.parametrize('status', [401, 403])
def test_concurrent_requests_refresh_session_once(status, monkeypatch):
    session = PulpSession('https://pulp.example/', 'user', 'test', 60)
    responses = []
    for label in ('old', 'new'):
        headers = HTTPHeaderDict()
        headers.add('Set-Cookie', f'sessionid={label}; HttpOnly')
        headers.add('Set-Cookie', f'csrftoken={label}; Path=/')
        responses.append(HTTPResponse(status=201, headers=headers))
    login = Mock(side_effect=responses)
    pool = session._login_api.api_client.rest_client.pool_manager
    monkeypatch.setattr(pool, 'request', login)
    barrier = Barrier(3)

    def read(*, _headers, _request_timeout):
        token = _headers['X-CSRFToken']
        assert _headers['Cookie'] == f'sessionid={token}; csrftoken={token}'
        assert _headers['Referer'] == 'https://pulp.example/'
        assert _request_timeout == 60
        if token == 'old':
            barrier.wait(timeout=5)
            raise ApiException(status=status)
        return token

    with ThreadPoolExecutor(max_workers=3) as executor:
        assert list(executor.map(lambda _: session.call(read), range(3))) == ['new'] * 3
    assert login.call_count == 2
    for c in login.call_args_list:
        assert c.args == ('POST', 'https://pulp.example/pulp/api/v3/login/')
        assert 'Authorization' in c.kwargs['headers']
        assert c.kwargs['timeout'].total == 60
    for client in (session.client, session._login_api.api_client):
        assert client.configuration.retries.total is False
