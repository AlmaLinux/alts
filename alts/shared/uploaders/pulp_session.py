from http.cookies import SimpleCookie
from threading import Lock

from pulpcore.client.pulpcore import ApiClient, Configuration, LoginApi
from pulpcore.client.pulpcore.exceptions import ApiException
from urllib3.util import Retry

from alts.shared.uploaders.base import UploadError


class PulpSession:
    """One lazy login shared by the parallel uploads of a task."""

    def __init__(self, host, username, password, timeout):
        self.host = host.rstrip('/')
        self.timeout = timeout
        # A timed-out PUT may already have appended its chunk on the server.
        retries = Retry(total=False, redirect=0)
        self.client = ApiClient(Configuration(host=self.host, retries=retries))
        login_config = Configuration(
            host=self.host, username=username, password=password, retries=retries,
        )
        self._login_api = LoginApi(ApiClient(login_config))
        self._headers = None
        self._lock = Lock()

    def reset_connections(self):
        for client in (self.client, self._login_api.api_client):
            client.rest_client.pool_manager.clear()

    def _login(self):
        response = self._login_api.login_without_preload_content(
            _request_timeout=self.timeout,
        )
        try:
            if response.status != 201:
                raise ApiException(status=response.status, reason='Pulp login failed')
            cookies = SimpleCookie()
            for header in response.headers.getlist('Set-Cookie'):
                cookies.load(header)
            if not all(key in cookies for key in ('sessionid', 'csrftoken')):
                raise UploadError('Pulp login did not return session and CSRF cookies')
            csrf = cookies['csrftoken'].value
            return {
                'Cookie': f"sessionid={cookies['sessionid'].value}; csrftoken={csrf}",
                'X-CSRFToken': csrf,
                'Referer': self.host + '/',
            }
        finally:
            response.close()
            response.release_conn()

    def _session_headers(self, rejected=None):
        with self._lock:
            if self._headers is None or self._headers is rejected:
                self._headers = self._login()
            return self._headers

    def call(self, method, *args, **kwargs):
        headers = self._session_headers()
        try:
            return method(*args, **kwargs, _headers=headers.copy(),
                          _request_timeout=self.timeout)
        except ApiException as exc:
            if exc.status not in (401, 403):
                raise
        # Several uploads may have received a rejection for the same session.
        headers = self._session_headers(rejected=headers)
        return method(*args, **kwargs, _headers=headers.copy(),
                      _request_timeout=self.timeout)
