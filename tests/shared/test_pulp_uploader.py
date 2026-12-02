import hashlib
import json
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call

from urllib3 import HTTPResponse
from urllib3.exceptions import ReadTimeoutError

import pytest
from pulpcore.client.pulpcore.exceptions import ApiException

from alts.shared.constants import DEFAULT_FILE_CHUNK_SIZE
from alts.shared.uploaders.base import UploadError
from alts.shared.uploaders.pulp import PulpLogsUploader


HREF = '/pulp/api/v3/artifacts/test/'
UPLOAD = '/pulp/api/v3/uploads/test/'
DATA = b'test log\n'
SHA256 = hashlib.sha256(DATA).hexdigest()


@pytest.fixture
def log(tmp_path):
    path = tmp_path / 'test.log'
    path.write_bytes(DATA)
    return path


@pytest.fixture
def uploader(monkeypatch):
    client = PulpLogsUploader('http://pulp.example', 'worker', 'test')
    monkeypatch.setattr(client._session, '_login', Mock(return_value={'Cookie': 'test'}))
    monkeypatch.setattr('alts.shared.uploaders.pulp.time.sleep', Mock())
    monkeypatch.setattr(client, '_uploads_client', Mock())
    monkeypatch.setattr(client, '_tasks_client', Mock())
    client._uploads_client.create.return_value = SimpleNamespace(pulp_href=UPLOAD)
    client._uploads_client.commit.return_value = SimpleNamespace(task='commit')
    client._tasks_client.read.return_value = SimpleNamespace(
        state='completed', created_resources=[HREF],
    )
    monkeypatch.setattr(
        client._artifacts_client, 'list', Mock(return_value=SimpleNamespace(results=[])),
    )
    return client


def pulp_error(status, body):
    error = ApiException(status=status)
    error.body = body
    return error


def test_direct_upload_at_size_limit_uses_pinned_sdk(uploader, log, monkeypatch):
    uploader._chunk_size = DEFAULT_FILE_CHUNK_SIZE + 1
    with log.open('r+b') as fd:
        fd.truncate(uploader._chunk_size)
    sha256 = hashlib.sha256(log.read_bytes()).hexdigest()
    response = HTTPResponse(body=json.dumps({'pulp_href': HREF, 'file': 'log'}).encode(),
                            status=201, headers={'Content-Type': 'application/json'})
    send = Mock(return_value=response)
    monkeypatch.setattr(uploader._session.client.rest_client.pool_manager, 'request', send)

    assert uploader.upload_single_file(str(log)) == {
        'name': log.name, 'type': 'test_log', 'href': HREF,
    }
    args, kwargs = send.call_args
    assert args == ('POST', 'http://pulp.example/pulp/api/v3/artifacts/')
    fields = dict(kwargs['fields'])
    assert fields['sha256'] == sha256
    assert int(fields['size']) == uploader._chunk_size
    assert len(fields['file'][1]) == uploader._chunk_size
    assert 'Authorization' not in kwargs['headers']
    uploader._uploads_client.create.assert_not_called()
    uploader._tasks_client.read.assert_not_called()


@pytest.mark.parametrize('race', [False, True], ids=['existing', 'concurrent'])
def test_direct_upload_reuses_href_for_same_digest(uploader, log, monkeypatch, race):
    duplicate = pulp_error(400, json.dumps({'non_field_errors': [
        f"Artifact with sha256 checksum of '{SHA256}' already exists.",
    ]}))
    direct = Mock(side_effect=duplicate)
    monkeypatch.setattr(uploader._artifacts_client, 'create', direct)
    hit = SimpleNamespace(results=[SimpleNamespace(pulp_href=HREF)])
    uploader._artifacts_client.list.side_effect = (
        [SimpleNamespace(results=[]), hit] if race else [hit]
    )

    assert uploader.upload_single_file(str(log)) == {
        'name': log.name, 'type': 'test_log', 'href': HREF,
    }
    lookup = call(sha256=SHA256, _headers=ANY, _request_timeout=60)
    assert uploader._artifacts_client.list.call_args_list == [lookup] * (1 + race)
    assert direct.call_count == int(race)
    uploader._uploads_client.create.assert_not_called()


@pytest.mark.parametrize('status, body', [
    (413, '<html>request too large</html>'),
    (403, '{"detail":"You do not have permission to perform this action."}'),
])
def test_direct_upload_falls_back_after_confirmed_refusal(
    uploader, log, monkeypatch, status, body,
):
    monkeypatch.setattr(
        uploader._artifacts_client, 'create', Mock(side_effect=pulp_error(status, body)),
    )

    assert uploader.upload_single_file(str(log))['href'] == HREF
    uploader._uploads_client.create.assert_called_once_with(
        {'size': len(DATA)}, _headers=ANY, _request_timeout=60,
    )
    uploader._uploads_client.update.assert_called_once_with(
        f'bytes 0-{len(DATA) - 1}/{len(DATA)}', UPLOAD, DATA, _headers=ANY, _request_timeout=60,
    )
    uploader._uploads_client.commit.assert_called_once_with(
        UPLOAD, {'sha256': SHA256}, _headers=ANY, _request_timeout=60,
    )


@pytest.mark.parametrize('status, body', [
    (400, '{"non_field_errors":["The sha256 checksum did not match."]}'),
    (400, json.dumps({'non_field_errors': [
        f"Artifact with sha256 checksum of '{SHA256}' already exists.",
    ]})),  # Duplicate reported but the lookup couldn't verify it.
    (401, ''),
    (403, '{"detail":"CSRF Failed: CSRF cookie not set."}'),
    (403, '<html>forbidden by proxy</html>'),
    (429, ''),
    (500, ''),
    (504, ''),
])
def test_direct_upload_preserves_unconfirmed_errors(
    uploader, log, monkeypatch, status, body,
):
    error = pulp_error(status, body)
    monkeypatch.setattr(uploader._artifacts_client, 'create', Mock(side_effect=error))

    with pytest.raises(ApiException) as raised:
        uploader.upload_single_file(str(log))

    assert raised.value is error
    uploader._uploads_client.create.assert_not_called()


def test_direct_upload_without_href_does_not_send_again(uploader, log, monkeypatch):
    monkeypatch.setattr(
        uploader._artifacts_client, 'create', Mock(return_value=SimpleNamespace(pulp_href=None)),
    )

    with pytest.raises(UploadError, match='no href'):
        uploader.upload_single_file(str(log))

    uploader._uploads_client.create.assert_not_called()


def test_file_over_chunk_size_uses_original_upload(uploader, log, monkeypatch):
    uploader._chunk_size = len(DATA) - 1
    direct = Mock()
    monkeypatch.setattr(uploader._artifacts_client, 'create', direct)

    assert uploader.upload_single_file(str(log))['href'] == HREF
    direct.assert_not_called()
    assert [args[0] for args, _ in uploader._uploads_client.update.call_args_list] == [
        f'bytes 0-{len(DATA) - 2}/{len(DATA)}',
        f'bytes {len(DATA) - 1}-{len(DATA) - 1}/{len(DATA)}',
    ]
    uploader._uploads_client.commit.assert_called_once_with(
        UPLOAD, {'sha256': SHA256}, _headers=ANY, _request_timeout=60,
    )


def test_commit_poll_backs_off_to_five_seconds(uploader, monkeypatch):
    sleep = Mock()
    monkeypatch.setattr('alts.shared.uploaders.pulp.time.sleep', sleep)
    uploader._tasks_client.read.side_effect = [
        SimpleNamespace(state=state) for state in ['running'] * 7 + ['completed']
    ]
    assert uploader._wait_for_task_completion('task').state == 'completed'
    assert sleep.call_args_list == [call(t) for t in (.3, .6, 1.2, 2.4, 4.8, 5, 5)]
    assert uploader._tasks_client.read.call_args_list == [
        call('task', _headers=ANY, _request_timeout=60)
    ] * 8


def test_interrupted_put_restarts_file_in_new_upload(uploader, log, monkeypatch):
    from alts.shared.utils.file_utils import hash_file
    digest = Mock(wraps=hash_file)
    monkeypatch.setattr('alts.shared.uploaders.pulp.hash_file', digest)
    uploader._chunk_size = len(DATA) - 1
    uploader._uploads_client.create.side_effect = [
        SimpleNamespace(pulp_href=href) for href in ('first', 'second')
    ]
    uploader._uploads_client.update.side_effect = [
        None, ReadTimeoutError(None, None, 'lost PUT response'), None, None,
    ]
    assert uploader.upload_single_file(str(log))['href'] == HREF
    assert [c.args[:2] for c in uploader._uploads_client.update.call_args_list] == [
        ('bytes 0-7/9', 'first'), ('bytes 8-8/9', 'first'),
        ('bytes 0-7/9', 'second'), ('bytes 8-8/9', 'second'),
    ]
    uploader._uploads_client.delete.assert_called_once_with(
        'first', _headers=ANY, _request_timeout=60,
    )
    assert uploader._uploads_client.commit.call_args.args[0] == 'second'
    digest.assert_called_once()


def test_server_error_after_post_reuses_artifact(uploader, log, monkeypatch):
    direct = Mock(side_effect=pulp_error(503, 'unavailable'))
    monkeypatch.setattr(uploader._artifacts_client, 'create', direct)
    uploader._artifacts_client.list.side_effect = [
        SimpleNamespace(results=[]), SimpleNamespace(results=[SimpleNamespace(pulp_href=HREF)]),
    ]
    assert uploader.upload_single_file(str(log))['href'] == HREF
    direct.assert_called_once()


def test_new_task_clears_both_pools_before_upload(uploader, log, monkeypatch):
    pools = [uploader._session.client.rest_client.pool_manager,
             uploader._session._login_api.api_client.rest_client.pool_manager]
    events = []
    for pool in pools:
        monkeypatch.setattr(pool, 'clear', lambda: events.append('clear'))
    monkeypatch.setattr(uploader, 'upload_single_file', lambda *args: events.append('upload'))
    uploader.upload(str(log.parent), '')
    assert events == ['clear', 'clear', 'upload']


def test_retries_are_bounded_and_back_off(uploader, log, monkeypatch):
    sleep = Mock()
    monkeypatch.setattr('alts.shared.uploaders.pulp.time.sleep', sleep)
    uploader._artifacts_client.list.side_effect = pulp_error(503, 'unavailable')
    with pytest.raises(ApiException):
        uploader.upload_single_file(str(log))
    assert uploader._artifacts_client.list.call_count == 4
    assert sleep.call_args_list == [call(10), call(20), call(30)]
