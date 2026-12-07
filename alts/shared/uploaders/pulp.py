import logging
import os
import json
import time
from concurrent.futures import as_completed, ThreadPoolExecutor
from pathlib import Path
from typing import List

from pulpcore.client.pulpcore.api.tasks_api import TasksApi
from pulpcore.client.pulpcore.api.uploads_api import UploadsApi
from pulpcore.client.pulpcore.api.artifacts_api import ArtifactsApi
from pulpcore.client.pulpcore.exceptions import ApiException

from urllib3.exceptions import HTTPError

from alts.shared.uploaders.pulp_session import PulpSession
from alts.shared.constants import (
    DEFAULT_FILE_CHUNK_SIZE,
    DEFAULT_UPLOADER_CONCURRENCY,
)
from alts.shared.uploaders.base import (
    BaseLogsUploader,
    BaseUploader,
    UploadError,
)
from alts.shared.utils.file_utils import hash_file


__all__ = ['PulpBaseUploader', 'PulpLogsUploader']


class TaskFailedError(Exception):
    pass


DEFAULT_TIMEOUT = 60
FILE_RETRIES = 3


class PulpBaseUploader(BaseUploader):
    """
    Handles uploads to Pulp server.
    """

    def __init__(self, host: str, username: str, password: str,
                 chunk_size: int = DEFAULT_FILE_CHUNK_SIZE,
                 concurrency: int = DEFAULT_UPLOADER_CONCURRENCY,
                 requests_timeout: int = DEFAULT_TIMEOUT):
        """
        Initiate uploader.

        Parameters
        ----------
        host : str
            Pulp HTTP address.
        username : str
            User name to authenticate in Pulp.
        password : str
            User password.
        chunk_size : int
            Size of chunk to split files during the upload.
        """
        self._session = PulpSession(host, username, password, requests_timeout)
        api_client = self._session.client
        self._uploads_client = UploadsApi(api_client=api_client)
        self._tasks_client = TasksApi(api_client=api_client)
        self._artifacts_client = ArtifactsApi(api_client=api_client)
        if chunk_size < 1:
            raise ValueError('chunk_size must be positive')
        self._chunk_size = chunk_size
        self._concurrency = concurrency
        self._logger = logging.getLogger(__file__)

    def _wait_for_task_completion(self, task_href: str):
        delay = 0.3
        while True:
            result = self._session.call(self._tasks_client.read, task_href)
            if result.state == 'completed':
                return result
            if result.state in ('failed', 'canceled', 'skipped'):
                raise TaskFailedError(f'Pulp task {task_href} ended in {result.state}')
            time.sleep(delay)
            delay = min(delay * 2, 5)

    def _create_upload(self, file_size: int) -> str:
        response = self._session.call(
            self._uploads_client.create,
            {'size': file_size},
        )
        return response.pulp_href

    def _commit_upload(self, file_sha256: str, reference: str) -> str:
        """
        Commits upload and waits until upload will be transformed to artifact.
        Returns artifact reference upon completion.

        Parameters
        ----------
        file_sha256 : str
            SHA256 of the file.
        reference : str
            Upload reference in Pulp.

        Returns
        -------
        str
            Reference to the created resource.

        """
        response = self._session.call(
            self._uploads_client.commit,
            reference, {'sha256': file_sha256},
        )
        try:
            task_result = self._wait_for_task_completion(response.task)
        except TaskFailedError:
            # A concurrent upload or an earlier attempt may have won the race.
            href = self.check_if_artifact_exists(file_sha256)
            if href:
                return href
            raise
        return task_result.created_resources[0]

    def _put_chunks(self, file_path, file_size, reference):
        with open(file_path, 'rb') as stream:
            offset = 0
            while chunk := stream.read(self._chunk_size):
                end = offset + len(chunk)
                self._session.call(
                    self._uploads_client.update,
                    f'bytes {offset}-{end - 1}/{file_size}', reference, chunk,
                )
                offset = end

    def _send_file(self, file_path: str, file_sha256: str) -> str:
        file_size = Path(file_path).stat().st_size
        if file_size <= self._chunk_size:
            try:
                artifact = self._session.call(
                    self._artifacts_client.create,
                    file=file_path, size=file_size, sha256=file_sha256,
                )
            except ApiException as exc:
                if exc.status in (400, 403):
                    try:
                        error = json.loads(exc.body or '')
                    except (TypeError, ValueError):
                        error = None
                    duplicate = {'non_field_errors': [
                        f"Artifact with sha256 checksum of '{file_sha256}' already exists."
                    ]}
                    if exc.status == 400 and error == duplicate:
                        # Pulp reruns validation when a concurrent insert wins.
                        reference = self.check_if_artifact_exists(file_sha256)
                        if reference:
                            return reference
                    if exc.status != 403 or error != {
                        'detail': 'You do not have permission to perform this action.',
                    }:
                        raise
                elif exc.status != 413:
                    raise
                self._logger.debug(
                    'Direct artifact upload refused (HTTP %s)', exc.status,
                )
            else:
                if not artifact.pulp_href:
                    raise UploadError('Direct artifact upload returned no href')
                return artifact.pulp_href

        reference = self._create_upload(file_size)
        try:
            self._put_chunks(file_path, file_size, reference)
        except Exception:
            # Only discard an upload that has not been submitted for commit.
            try:
                self._session.call(self._uploads_client.delete, reference)
            except Exception:
                self._logger.warning('Could not discard Pulp upload %s', reference)
            raise
        return self._commit_upload(file_sha256, reference)

    def check_if_artifact_exists(self, sha256: str) -> str:
        response = self._session.call(self._artifacts_client.list, sha256=sha256)
        if response.results:
            return response.results[0].pulp_href

    def upload(
            self,
            artifacts_dir: str,
            upload_dir: str,
            **kwargs,
    ) -> List[dict]:
        """

        Parameters
        ----------
        artifacts_dir : str
            Path to files that need to be uploaded.
        upload_dir: str
            Path to upload directory
        Returns
        -------
        list
            List of the references to the artifacts inside Pulp

        """
        success_uploads = []
        errored_uploads = []
        self._session.reset_connections()
        self._logger.info('Starting files upload')
        with ThreadPoolExecutor(max_workers=self._concurrency) as executor:
            futures = {
                executor.submit(
                    self.upload_single_file,
                    artifact,
                    'test_log',
                ): artifact
                for artifact in self.get_artifacts_list(artifacts_dir)
            }
            for future in as_completed(futures):
                artifact = futures[future]
                try:
                    success_uploads.append(future.result())
                except Exception as e:
                    self._logger.exception(
                        'Cannot upload %s', artifact, exc_info=e)
                    errored_uploads.append(artifact)

        if errored_uploads:
            raise UploadError(
                f'Unable to upload files: {errored_uploads}',
                uploaded_logs=success_uploads,
            )
        return success_uploads

    def upload_single_file(self, filename: str,
                           type_: str = 'test_log') -> dict:
        """

        Parameters
        ----------
        filename : str
            Path to file that need to be uploaded.
        type_ : str
            Type of the artifact

        Returns
        -------
        dict
            Information about uploaded file

        """
        base_filename = Path(filename).name
        file_sha256 = hash_file(filename, hash_type='sha256')
        for attempt in range(FILE_RETRIES + 1):
            try:
                reference = self.check_if_artifact_exists(file_sha256)
                if not reference:
                    reference = self._send_file(filename, file_sha256)
                break
            except (ApiException, HTTPError, ConnectionError, TimeoutError) as exc:
                if isinstance(exc, ApiException) and not (
                    exc.status in (0, 408) or 500 <= (exc.status or 0) < 600
                ):
                    raise
                if attempt == FILE_RETRIES:
                    raise
                delay = 10 * (attempt + 1)
                self._logger.warning(
                    'Restarting Pulp upload of %s in %s s (attempt %s failed)',
                    base_filename, delay, attempt + 1,
                )
                time.sleep(delay)

        return dict(
            name=base_filename,
            href=reference,
            type=type_
        )


class PulpLogsUploader(PulpBaseUploader, BaseLogsUploader):
    pass
