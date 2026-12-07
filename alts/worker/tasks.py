# -*- mode:python; coding:utf-8; -*-
# author: Vasily Kleschov <vkleschov@cloudlinux.com>
# created: 2021-04-13

"""AlmaLinux Test System package testing tasks running."""

import logging
import re
import traceback
import random
import time
import urllib.parse
import base64
import gzip
from celery.contrib.abortable import AbortableTask
from collections import defaultdict
from socket import timeout
from typing import Union

import requests
import requests.adapters
import tap.parser
from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
    HTTPError,
    ReadTimeout,
    ConnectTimeout,
)
from urllib3 import Retry
from urllib3.exceptions import TimeoutError

from alts.shared.constants import API_VERSION, DEFAULT_REQUEST_TIMEOUT, TapStatusEnum
from alts.shared.exceptions import (
    InstallPackageError,
    OpenNebulaQuotaExceededError,
    PackageIntegrityTestsError,
    ProvisionError,
    StartEnvironmentError,
    StopEnvironmentError,
    TerraformInitializationError,
    ThirdPartyTestError,
    UninstallPackageError,
    AbortedTestTask,
    VMImageNotFound,
    WorkDirPreparationError,
)
from alts.worker import CONFIG
from alts.worker.app import celery_app
from alts.worker.mappings import RUNNER_MAPPING
from alts.worker.runners.base import TESTS_SECTIONS_NAMES
from alts.worker.runners.docker import DockerRunner
from alts.worker.runners.opennebula import OpennebulaRunner

__all__ = ['run_tests']

AUTO_RETRY_EXCEPTIONS = (
    timeout,
    HTTPError,
    ReadTimeout,
    ConnectTimeout,
    # Raised by the result callback when the build system can't be
    # reached, or once urllib3 runs out of retries on a read timeout
    RequestsConnectionError,
    TimeoutError,
    OpenNebulaQuotaExceededError,
    StartEnvironmentError,
    TerraformInitializationError,
)

# callback_href looks like /api/v1/tests/<build_id>/<package_id>/.../result/
CALLBACK_BUILD_ID_RE = re.compile(r'/tests/(?P<build_id>[0-9a-f]{24})/')
BUILD_CHECK_TIMEOUT = 30
CALLBACK_RETRIES = 5
# The build system's nginx answers 429 with a Retry-After header (seconds)
# when its API limits are full, e.g. the cap on concurrent single-build
# GETs. A 429 is waited out here rather than by urllib3, so it gets its own
# retry budget, a capped wait and jitter: workers rejected together by the
# concurrency cap should not all come back in the same second.
RATE_LIMITED = 429
RATE_LIMIT_DEFAULT_WAIT = 2
RATE_LIMIT_MAX_WAIT = 30
BUILD_CHECK_RATE_LIMIT_RETRIES = 3
# A callback that still gets 429 afterwards re-runs the whole test, so it
# waits much longer than the build check
CALLBACK_RATE_LIMIT_RETRIES = 20


def _bs_session(retry: Retry) -> requests.Session:
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(max_retries=retry)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session


def _rate_limit_wait(response: requests.Response) -> float:
    """
    Returns the seconds to wait after a 429: the response's Retry-After,
    capped at RATE_LIMIT_MAX_WAIT, plus up to a second of jitter.
    """
    try:
        wait = float(response.headers.get('Retry-After', ''))
    except ValueError:
        wait = RATE_LIMIT_DEFAULT_WAIT
    wait = min(max(wait, 0), RATE_LIMIT_MAX_WAIT)
    return wait + random.uniform(0, 1)


def _send_bs_request(
    session: requests.Session,
    method: str,
    url: str,
    rate_limit_retries: int,
    **kwargs,
) -> requests.Response:
    """
    Sends a request to the build system, waiting out up to
    `rate_limit_retries` 429 answers. Returns the last response, which is
    still a 429 when the retries ran out.
    """
    for attempt in range(rate_limit_retries + 1):
        response = session.request(method, url, **kwargs)
        if (
            response.status_code != RATE_LIMITED
            or attempt == rate_limit_retries
        ):
            return response
        wait = _rate_limit_wait(response)
        logging.info(
            'Build system rate limited %s %s, retrying in %.1f s',
            method, url, wait,
        )
        response.close()
        time.sleep(wait)
    return response


def build_exists(callback_href: str) -> bool:
    """
    Checks the build of a test task still exists in the build system.

    Only a 404 answer counts as a missing build: on any other answer or
    a request error the tests run as usual. A 429 is retried after the
    Retry-After the build system sends, up to BUILD_CHECK_RATE_LIMIT_RETRIES
    times. Connection errors and timeouts are not retried.

    Parameters
    ----------
    callback_href : str
        Callback URL of the test task, carries the build id.

    Returns
    -------
    bool
    """
    match = CALLBACK_BUILD_ID_RE.search(callback_href or '')
    if not match:
        return True
    url = urllib.parse.urljoin(
        CONFIG.bs_host,
        CONFIG.bs_build_endpoint.format(build_id=match.group('build_id')),
    )
    session = requests.Session()
    try:
        response = _send_bs_request(
            session,
            'GET',
            url,
            BUILD_CHECK_RATE_LIMIT_RETRIES,
            headers={'Authorization': f'Bearer {CONFIG.bs_token}'},
            timeout=BUILD_CHECK_TIMEOUT,
        )
    except requests.RequestException as exc:
        logging.warning('Cannot check build %s exists: %s', url, exc)
        return True
    finally:
        session.close()
    if response.status_code == RATE_LIMITED:
        logging.warning(
            'Cannot check build %s exists, still rate limited after '
            '%d retries; running the tests',
            url, BUILD_CHECK_RATE_LIMIT_RETRIES,
        )
    return response.status_code != 404


def are_tap_tests_success(tests_output: str):
    """
    Checks if TAP tests were successful. Returns one of the 3 values:
    True - all tests are successful
    False - one or more tests have failed
    None - not a TAP input

    Parameters
    ----------
    tests_output

    Returns
    -------

    """
    parser = tap.parser.Parser()
    try:
        tap_data = list(parser.parse(tests_output))
    except Exception:
        return None
    errors = 0
    for test_case in tap_data:
        if test_case.category == 'test':
            if any((test_case.todo, test_case.skip, test_case.ok)):
                continue
            errors += 1
    return errors == 0


def parse_tap_output(text):
    """
    Parses TAP test output and returns list of TAP-formatted entities.
    Returns list of dicts with detailed status report for each test in file.

    Parameters
    ----------
    text: str or unicode or bytes
        Test output from VM

    Returns
    -------
    list

    """
    def to_unicode(s):
        if isinstance(s, bytes):
            return s.decode('utf8')
        if isinstance(s, str):
            return s
        return str(s)

    def get_diagnostic(tap_item):
        diagnostics = []
        index = raw_data.index(tap_item) + 1
        while (
            index < len(raw_data)
            and raw_data[index].category == 'diagnostic'
        ):
            diagnostics.append(raw_data[index].text)
            index += 1
        return "\n".join(diagnostics)

    try:
        prepared_text = to_unicode(text).replace('\r\n', '\n')
    except TypeError:
        prepared_text = to_unicode(text.replace(b'\r\n', b'\n'))
    tap_parser = tap.parser.Parser()
    try:
        raw_data = list(tap_parser.parse_text(prepared_text))
    except Exception:
        return

    tap_output = []
    if not all((item.category == 'unknown' for item in raw_data)):
        for test_result in raw_data:
            if test_result.category != 'test':
                continue
            test_name = test_result.description
            if not test_name:
                test_name = test_result.directive.text
            status = TapStatusEnum.FAILED
            if test_result.todo:
                status = TapStatusEnum.TODO
            elif test_result.skip:
                status = TapStatusEnum.SKIPPED
            elif test_result.ok:
                status = TapStatusEnum.DONE
            tap_output.append({
                'test_name': test_name,
                'status': status,
                'diagnostic': get_diagnostic(test_result),
            })
    return tap_output


def parse_and_compress_stage_results(stage_data: dict, log_name: str = ''):
    code = stage_data.get('exit_code')
    out = stage_data.get('stdout', '')
    err = stage_data.get('stderr', '')
    log = f'Exit code: {code}\nStdout:\n{out}\nStderr:\n{err}'
    result = {
        'exit_code': code,
        'compressed_log': base64.b64encode(
            gzip.compress(log.encode()),
        ).decode('utf-8'),
    }
    if out and 'bats' in log_name:
        result['tap_results'] = parse_tap_output(out)
    return result


class RetryableTask(AbortableTask):
    autoretry_for = AUTO_RETRY_EXCEPTIONS
    max_retries = 5
    default_retry_delay = 10
    retry_backoff = 5
    soft_time_limit = CONFIG.task_soft_time_limit


@celery_app.task(bind=True, base=RetryableTask)
def run_tests(self, task_params: dict):
    """
    Executes a package test in a specified environment.

    Parameters
    ----------
    task_params : dict
        Task parameters.

    Returns
    -------
    dict
        Result summary of a test execution.
    """
    aborted = False
    retry_exc = None

    def is_success(stage_data_: dict):
        tap_result = are_tap_tests_success(stage_data_.get('stdout', ''))
        if tap_result is not None:
            return tap_result
        if stage_data_.get('exit_code') is None:
            stage_data_['exit_code'] = 255
            return False
        return stage_data_['exit_code'] == 0

    def set_artifacts_when_stage_has_unexpected_exception(
        _artifacts: dict,
        error_message: str,
        section_name: str,
    ):
        if section_name not in _artifacts:
            _artifacts[section_name] = {}
        _artifacts_section = _artifacts[section_name]
        _artifacts_section = {
            'exit_code': 1,
            'stdout': error_message,
        }

    logging.info('Starting work with the following params: %s', task_params)

    for key in [
        'task_id',
        'runner_type',
        'dist_name',
        'dist_version',
        'dist_arch',
        'repositories',
        'package_name',
    ]:
        if task_params.get(key) is None:
            logging.error('Parameter %s is not specified', key)
            return

    if not build_exists(task_params.get('callback_href')):
        logging.warning(
            'Build of task %s no longer exists, skipping tests',
            task_params['task_id'],
        )
        return

    runner_args = (
        task_params['task_id'],
        self.is_aborted,
        task_params['dist_name'],
        task_params['dist_version'],
    )

    runner_kwargs = {
        'repositories': task_params.get('repositories', []),
        'dist_arch': task_params.get('dist_arch', 'x86_64'),
        'package_channel': task_params.get('package_channel', 'beta'),
        'test_configuration': task_params.get('test_configuration', {}),
        'test_flavor': task_params.get('test_flavor', {}),
        'vm_alive': task_params.get('vm_alive'),
    }

    runner_class = RUNNER_MAPPING[task_params['runner_type']]
    runner: Union[DockerRunner, OpennebulaRunner] = runner_class(
        *runner_args,
        **runner_kwargs,
    )
    package_name = task_params['package_name']
    package_version = task_params.get('package_version')
    package_epoch = task_params.get('package_epoch')
    module_name = task_params.get('module_name')
    module_stream = task_params.get('module_stream')
    module_version = task_params.get('module_version')
    allow_install_fail = False
    try:
        # Wait a bit to not spawn all environments at once when
        # a lot of tasks are coming to the machine
        time.sleep(random.randint(5, 10))
        runner.setup()
        runner.run_system_info_commands()
        runner.install_package(
            package_name,
            package_version=package_version,
            package_epoch=package_epoch,
            module_name=module_name,
            module_stream=module_stream,
            module_version=module_version,
            allow_fail=allow_install_fail,
            dist_name=task_params['dist_name'],
            semi_verbose=True,
        )
        if CONFIG.enable_integrity_tests:
            runner.run_package_integrity_tests(package_name, package_version)
        runner.run_third_party_tests(
            package_name,
            package_version=package_version,
            package_epoch=package_epoch,
        )
        runner.uninstall_package(package_name)
    except VMImageNotFound as exc:
        logging.exception('Cannot find VM image: %s', exc)
    except WorkDirPreparationError:
        runner.artifacts['prepare_environment'] = {
            'exit_code': 1,
            'stdout': '',
            'stderr': traceback.format_exc()
        }
    except TerraformInitializationError as exc:
        logging.exception(
            'Cannot initialize terraform for task %s, scheduling retry: %s',
            task_params['task_id'], exc,
        )
        retry_exc = exc
    except StartEnvironmentError as exc:
        logging.exception(
            'Cannot start environment for task %s, scheduling retry: %s',
            task_params['task_id'], exc,
        )
        retry_exc = exc
    except ProvisionError as exc:
        logging.exception('Cannot run initial provision: %s', exc)
    except InstallPackageError as exc:
        logging.exception('Cannot install package: %s', exc)
    except PackageIntegrityTestsError as exc:
        logging.exception('Package integrity tests failed: %s', exc)
    except ThirdPartyTestError as exc:
        logging.exception('Third party tests failed: %s', exc)
    except UninstallPackageError as exc:
        logging.exception('Cannot uninstall package: %s', exc)
    except StopEnvironmentError as exc:
        logging.exception('Cannot stop environment: %s', exc)
    except AbortedTestTask:
        logging.warning(
            'Task %s has been aborted. Gracefully stopping tests.',
            task_params['task_id']
        )
        aborted = True
    except OpenNebulaQuotaExceededError as exc:
        logging.warning(
            'OpenNebula quota exceeded for task %s, scheduling retry: %s',
            task_params['task_id'], exc,
        )
        retry_exc = exc
    except Exception as exc:
        logging.exception('Unexpected exception: %s', exc)
        set_artifacts_when_stage_has_unexpected_exception(
            _artifacts=runner.artifacts,
            error_message=f'Unexpected exception: {traceback.format_exc()}',
            section_name='Unexpected errors during tests',
        )
    finally:
        runner.teardown()
        if retry_exc is not None and self.request.retries < self.max_retries:
            if isinstance(runner, OpennebulaRunner):
                raise retry_exc
        summary = defaultdict(dict)
        if aborted:
            summary['revoked'] = True
        else:
            for stage, stage_data in runner.artifacts.items():
                # FIXME: Temporary solution, needs to be removed when this
                #  test system will be the only running one
                if stage not in TESTS_SECTIONS_NAMES:
                    stage_info = {'success': is_success(stage_data)}
                    if CONFIG.logs_uploader_config.skip_artifacts_upload:
                        stage_info.update(
                            parse_and_compress_stage_results(
                                stage_data,
                                log_name=stage,
                            ),
                        )
                    summary[stage] = stage_info
                    continue
                if stage not in summary:
                    summary[stage] = {}
                for inner_stage, inner_data in stage_data.items():
                    stage_info = {'success': is_success(inner_data)}
                    if CONFIG.logs_uploader_config.skip_artifacts_upload:
                        stage_info.update(
                            parse_and_compress_stage_results(
                                inner_data,
                                log_name=inner_stage,
                            ),
                        )
                    summary[stage][inner_stage] = stage_info
            if runner.uploaded_logs:
                summary['logs'] = runner.uploaded_logs
        if task_params.get('callback_href'):
            full_url = urllib.parse.urljoin(
                CONFIG.bs_host,
                task_params['callback_href'],
            )
            payload = {
                'api_version': API_VERSION,
                'result': summary,
                'stats': runner.stats,
            }
            # urllib3 retries a 502 with backoff; a 429 is waited out by
            # _send_bs_request (urllib3 must not act on its Retry-After).
            # Once retries run out the last answer is checked below, so
            # a 502 or 429 that never cleared retries the whole task.
            session = _bs_session(Retry(
                total=CALLBACK_RETRIES,
                backoff_factor=5,
                status_forcelist=[502],
                allowed_methods=['POST'],
                raise_on_status=False,
                respect_retry_after_header=False,
            ))
            try:
                response = _send_bs_request(
                    session,
                    'POST',
                    full_url,
                    CALLBACK_RATE_LIMIT_RETRIES,
                    json=payload,
                    headers={'Authorization': f'Bearer {CONFIG.bs_token}'},
                    timeout=DEFAULT_REQUEST_TIMEOUT,
                )
            finally:
                session.close()
            try:
                response.raise_for_status()
            except HTTPError as exc:
                # Client errors (e.g. 404 for a removed build task) won't
                # be fixed by re-running the whole test task. A 429 will:
                # it means the build system is busy, not that the result
                # is wrong.
                if (
                    400 <= response.status_code < 500
                    and response.status_code != RATE_LIMITED
                ):
                    logging.error(
                        'Callback %s for task %s failed with client error, '
                        'skipping retry: %s',
                        full_url, task_params['task_id'], exc,
                    )
                else:
                    raise

        return summary
