import logging
import random
import threading
import time
import urllib.parse
import uuid
from typing import List, Optional
from cachetools import TTLCache

import requests
from pydantic import ValidationError

from alts.scheduler import CONFIG
from alts.scheduler.db import Session, Task
from alts.shared.constants import DEFAULT_REQUEST_TIMEOUT
from alts.shared.models import TaskRequestPayload
from alts.worker.mappings import RUNNER_MAPPING
from alts.worker.tasks import (
    post_task_result,
    run_tests,
    should_skip_test,
    tmt_task_failure,
)
from alts.worker.tmt import TMT_STAGE_NAME


class TestsScheduler(threading.Thread):
    def __init__(
        self,
        terminated_event: threading.Event,
        graceful_terminate: threading.Event,
        celery_app,
        get_result_timeout: int = 1,
    ):
        super().__init__()
        self.__terminated_event = terminated_event
        self.__graceful_terminate = graceful_terminate
        self.__celery = celery_app
        self.__get_result_timeout = get_result_timeout
        self.__cached_config = TTLCache(
            maxsize=CONFIG.excluded_tests_cache_size,
            ttl=CONFIG.excluded_tests_cache_update_interval,
        )
        self.logger = logging.getLogger(__file__)
        self._pending_rejections = {}

    def get_available_test_tasks(self) -> List[dict]:
        response_as_json = []
        try:
            self.logger.info('Getting new available test tasks')
            response = requests.get(
                urllib.parse.urljoin(
                    CONFIG.bs_host,
                    CONFIG.bs_tasks_endpoint,
                ),
                headers={'Authorization': f'Bearer {CONFIG.bs_token}'},
                timeout=DEFAULT_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            response_as_json = response.json()
            if not response_as_json:
                self.logger.info('There are no available test tasks')
        except Exception:
            self.logger.exception('Cannot get available test tasks:')
        return response_as_json

    def get_excluded_packages(self, distro: str) -> Optional[dict]:
        if 'excluded_packages' not in self.__cached_config:
            uri = f'{CONFIG.excluded_tests_url}'
            try:
                response = requests.get(uri, timeout=10)
                response.raise_for_status()
                self.__cached_config['excluded_packages'] = response.json()
            except requests.RequestException:
                return {}
        pkgs = self.__cached_config.get('excluded_packages', {})
        return pkgs.get(distro, {})

    @staticmethod
    def get_queue_arch(
        runner_class,
        payload: TaskRequestPayload,
    ) -> Optional[str]:
        """
        Returns the architecture part of the queue name for the task,
        applying the first matching override from the config.
        """
        queue_arch = None
        for (
            arch,
            supported_arches,
        ) in runner_class.ARCHITECTURES_MAPPING.items():
            if payload.dist_arch in supported_arches:
                queue_arch = arch
        if not queue_arch:
            return None
        dist_version = str(payload.dist_version)
        major_version = dist_version.split('.')[0]
        for override in CONFIG.queue_arch_overrides:
            if (
                override.dist_name == payload.dist_name
                and override.arch == queue_arch
                and (
                    dist_version in override.dist_versions
                    or major_version in override.dist_versions
                )
            ):
                return override.queue_arch
        return queue_arch

    def _post_tmt_rejection(self, bs_task_id: int):
        callback_href, summary = self._pending_rejections[bs_task_id]
        try:
            post_task_result(callback_href, summary, {})
        except requests.RequestException:
            # ALBS already claimed the task. Retry delivery without scheduling
            # any test task or leaving the rejection unreported.
            self.logger.exception('Cannot report tmt verdict for task %s', bs_task_id)
        else:
            self._pending_rejections.pop(bs_task_id)

    def _reject_tmt_task(self, payload: TaskRequestPayload, error: str) -> dict:
        summary = {'skipped_tests': []}
        skipped_tests = payload.skipped_tests or []
        excluded = self.get_excluded_packages(f'{payload.dist_name}-{payload.dist_version}') or {}
        if should_skip_test(payload.package_name, 'run_tmt_tests', excluded, skipped_tests):
            summary['skipped_tests'].append(TMT_STAGE_NAME)
        else:
            self.logger.error('Rejecting tmt task %s: %s', payload.bs_task_id, error)
            summary[TMT_STAGE_NAME] = tmt_task_failure(payload.package_tests.model_dump(), error)
        if payload.callback_href:
            self._pending_rejections[payload.bs_task_id] = (payload.callback_href, summary)
            self._post_tmt_rejection(payload.bs_task_id)
        return summary

    def schedule_test_task(self, payload: TaskRequestPayload):
        """
        Schedules new tasks in Test System.

        Parameters
        ----------
        payload : TaskRequestPayload
            Loader task data in appropriate for request form.

        Returns
        -------
        JSONResponse
            JSON-encoded response if task executed successfully or not.
        """
        tmt_task = payload.package_tests and payload.package_tests.tmt
        # Get only supported runners mapping based on the config
        if (
            isinstance(CONFIG.supported_runners, str)
            and CONFIG.supported_runners == 'all'
        ):
            runner_mapping = RUNNER_MAPPING
        elif isinstance(CONFIG.supported_runners, list):
            runner_mapping = {
                key: value
                for key, value in RUNNER_MAPPING.items()
                if key in CONFIG.supported_runners
            }
        else:
            self.logger.error(
                'Misconfiguration found: supported_runners is %s',
                CONFIG.supported_runners,
            )
            if tmt_task:
                return self._reject_tmt_task(payload, 'No supported Docker runner is configured')
            return
        runner_type = payload.runner_type
        if tmt_task:
            if runner_type not in ('docker', 'any') or 'docker' not in runner_mapping:
                return self._reject_tmt_task(
                    payload, 'tmt tasks require a supported Docker runner',
                )
            runner_type = 'docker'
        elif runner_type == 'any':
            runner_type = random.choice(list(runner_mapping.keys()))
        runner_class = RUNNER_MAPPING[runner_type]

        if payload.dist_arch not in CONFIG.supported_architectures:
            if tmt_task:
                return self._reject_tmt_task(payload, f'Unsupported tmt architecture: {payload.dist_arch}')
            self.logger.error('Unknown architecture: %s', payload.dist_arch)
            return
        if payload.dist_name not in CONFIG.supported_distributions:
            if tmt_task:
                return self._reject_tmt_task(payload, f'Unsupported tmt distribution: {payload.dist_name}')
            self.logger.error('Unknown distribution: %s', payload.dist_name)
            return

        # TODO: Make decision on what queue to use for particular task based on
        #  queues load
        queue_arch = self.get_queue_arch(runner_class, payload)
        if not queue_arch:
            if tmt_task:
                return self._reject_tmt_task(payload, f'No Docker queue for tmt architecture: {payload.dist_arch}')
            self.logger.error(
                'Cannot map requested architecture to any '
                'host architecture, possible coding error'
            )
            return

        # Make sure all repositories have their names
        # (needed only for RHEL-like distributions)
        # Convert repositories structures to dictionaries
        repositories = []
        repo_counter = 0
        for repository in payload.repositories:
            repo_name = repository.name
            if not repo_name:
                repo_name = f'repo-{repo_counter}'
                repo_counter += 1
            repositories.append({'url': repository.baseurl, 'name': repo_name})

        queue_name = f'{runner_type}-{queue_arch}-{runner_class.COST}'
        task_id = str(uuid.uuid4())
        task_params = payload.model_dump()
        task_params['task_id'] = task_id
        task_params['runner_type'] = runner_type
        task_params['repositories'] = repositories
        distro = f"{task_params['dist_name']}-{task_params['dist_version']}"
        try:
            run_tests.apply_async(
                (
                    task_params,
                    self.get_excluded_packages(distro),
                ),
                task_id=task_id,
                queue=queue_name,
            )
        except Exception:
            # TODO: report error to the web server
            self.logger.exception('Cannot launch the task:')
        with Session() as session, session.begin():
            try:
                task_record = Task(
                    task_id=task_id,
                    bs_task_id=payload.bs_task_id,
                    callback_href=payload.callback_href,
                    queue_name=queue_name,
                    status='NEW',
                )
                session.add(task_record)
                session.commit()
            except Exception:
                self.logger.exception('Cannot save task data into DB:')

    def run(self):
        while (
                not self.__graceful_terminate.is_set()
                or not self.__terminated_event.is_set()
        ):
            for bs_task_id in list(self._pending_rejections):
                self._post_tmt_rejection(bs_task_id)
            for test_task_payload in self.get_available_test_tasks():
                try:
                    payload = TaskRequestPayload(**test_task_payload)
                except ValidationError:
                    # One bad payload must not stop the scheduler thread
                    self.logger.exception(
                        'Invalid test task payload: %s',
                        test_task_payload,
                    )
                    continue
                self.schedule_test_task(payload)
            time.sleep(10)
