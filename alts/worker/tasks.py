# -*- mode:python; coding:utf-8; -*-
# author: Vasily Kleschov <vkleschov@cloudlinux.com>
# created: 2021-04-13

"""AlmaLinux Test System package testing tasks running."""
import logging
import traceback
import random
import time
import urllib.parse
from celery.contrib.abortable import AbortableTask
from collections import defaultdict
from socket import timeout
from typing import Dict, List, Union

import requests
import requests.adapters
import tap.parser
from requests.exceptions import (
    HTTPError,
    ReadTimeout,
    ConnectTimeout,
)
from urllib3 import Retry
from urllib3.exceptions import TimeoutError

from alts.shared.constants import API_VERSION, DEFAULT_REQUEST_TIMEOUT, TESTS_MAPPING
from alts.shared.exceptions import (
    InstallPackageError,
    PackageIntegrityTestsError,
    ProvisionError,
    StartEnvironmentError,
    StopEnvironmentError,
    TerraformInitializationError,
    ThirdPartyTestError,
    TmtTestsError,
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
from alts.worker.tmt import TMT_SECTION_NAME, TMT_STAGE_NAME

__all__ = ['run_tests']

AUTO_RETRY_EXCEPTIONS = (
    timeout,
    HTTPError,
    ReadTimeout,
    ConnectTimeout,
    TimeoutError,
)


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


def should_skip_test(
    package_name: str,
    test_name: str,
    excluded_tests: Dict[str, List[str]],
    skipped_tests: List[str],
) -> bool:
    """
    Checks if a test stage shouldn't run for the package.

    Parameters
    ----------
    package_name : str
        Package name.
    test_name : str
        Test stage, one of TESTS_MAPPING keys.
    excluded_tests : dict
        Test stages excluded for packages which names start with the keys.
    skipped_tests : list
        Tests skipped for the task, named as TESTS_MAPPING values.

    Returns
    -------
    bool
    """
    if TESTS_MAPPING[test_name] in skipped_tests:
        return True
    for pkg_pattern, tests in excluded_tests.items():
        if package_name.startswith(pkg_pattern) and test_name in tests:
            return True
    return False


def post_task_result(callback_href: str, summary: dict, stats: dict):
    full_url = urllib.parse.urljoin(CONFIG.bs_host, callback_href)
    payload = {'api_version': API_VERSION, 'result': summary, 'stats': stats}
    session = requests.Session()
    retries = Retry(total=5, backoff_factor=3, status_forcelist=[502])
    retry_adapter = requests.adapters.HTTPAdapter(max_retries=retries)
    session.mount('http://', retry_adapter)
    session.mount('https://', retry_adapter)
    response = session.post(
        full_url, json=payload,
        headers={'Authorization': f'Bearer {CONFIG.bs_token}'},
        timeout=DEFAULT_REQUEST_TIMEOUT,
    )
    response.raise_for_status()


def tmt_task_failure(package_tests: dict, error: str) -> dict:
    return {
        'success': False,
        'url': package_tests.get('url'),
        'commit': package_tests.get('commit'),
        'plans': [
            {'name': plan, 'error': error}
            for plan in dict.fromkeys(package_tests['tmt'].get('plans', []))
        ],
        'counts': {},
        'error': error,
    }


class RetryableTask(AbortableTask):
    autoretry_for = AUTO_RETRY_EXCEPTIONS
    max_retries = 5
    default_retry_delay = 10
    retry_backoff = 5
    soft_time_limit = CONFIG.task_soft_time_limit


@celery_app.task(bind=True, base=RetryableTask)
def run_tests(self, task_params: dict, tests_to_skip: dict):
    """
    Executes a package test in a specified environment.

    Parameters
    ----------
    task_params : dict
        Task parameters.
    tests_to_skip : dict
        Tests mapping.

    Returns
    -------
    dict
        Result summary of a test execution.
    """
    aborted = False
    summary = defaultdict(dict)
    summary['skipped_tests'] = []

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
        'vm_alive': task_params.get('vm_alive')
    }
    package_tests = task_params.get('package_tests') or {}
    # A task with tmt tests is a component test task (D-3): it runs the
    # tmt plans of tests/<pkg> in an init container instead of the
    # stages of a single package
    tmt_task = package_tests.get('tmt') is not None
    if package_tests:
        runner_kwargs['package_tests'] = package_tests

    package_name = task_params['package_name']
    skipped_tests = task_params.get('skipped_tests') or []
    tmt_skipped = tmt_task and should_skip_test(
        package_name, 'run_tmt_tests', tests_to_skip, skipped_tests,
    )
    if tmt_task and task_params['runner_type'] != 'docker':
        if self.is_aborted():
            summary['revoked'] = True
        elif tmt_skipped:
            summary['skipped_tests'].append(TMT_STAGE_NAME)
        else:
            summary[TMT_STAGE_NAME] = tmt_task_failure(
                package_tests, 'tmt tasks require the Docker runner',
            )
        if task_params.get('callback_href'):
            post_task_result(task_params['callback_href'], summary, {})
        return summary

    runner_class = RUNNER_MAPPING[task_params['runner_type']]
    runner: Union[DockerRunner, OpennebulaRunner] = runner_class(
        *runner_args,
        **runner_kwargs,
    )
    package_version = task_params.get('package_version')
    package_epoch = task_params.get('package_epoch')
    module_name = task_params.get('module_name')
    module_stream = task_params.get('module_stream')
    module_version = task_params.get('module_version')
    try:
        # Wait a bit to not spawn all environments at once when
        # a lot of tasks are coming to the machine
        time.sleep(random.randint(5, 10))

        def run_or_skip(test_name, func, *args, **kwargs):
            if should_skip_test(
                package_name,
                test_name,
                tests_to_skip,
                skipped_tests,
            ):
                summary['skipped_tests'].append(TESTS_MAPPING[test_name])
            else:
                func(*args, **kwargs)

        runner.setup()
        runner.run_system_info_commands()
        if tmt_task:
            if tmt_skipped:
                return
            module = None
            if module_name and module_stream and module_version:
                module = f'{module_name}:{module_stream}:{module_version}'
            runner.run_tmt_tests(
                package_tests,
                skipped_tests=skipped_tests,
                module=module,
            )
            return
        run_or_skip(
            "install_package",
            runner.install_package,
            package_name,
            package_version=package_version,
            package_epoch=package_epoch,
            module_name=module_name,
            module_stream=module_stream,
            module_version=module_version,
            semi_verbose=True,
        )
        if CONFIG.enable_integrity_tests:
            run_or_skip("run_package_integrity_tests", runner.run_package_integrity_tests, package_name,
                        package_version)
        run_or_skip(
            "run_third_party_tests",
            runner.run_third_party_tests,
            package_name,
            package_version=package_version,
            package_epoch=package_epoch,
            skipped_tests=skipped_tests,
        )
        run_or_skip("uninstall_package", runner.uninstall_package, package_name)
    except VMImageNotFound as exc:
        logging.exception('Cannot find VM image: %s', exc)
    except WorkDirPreparationError:
        runner.artifacts['prepare_environment'] = {
            'exit_code': 1,
            'stdout': '',
            'stderr': traceback.format_exc()
        }
    except TerraformInitializationError as exc:
        logging.exception('Cannot initialize terraform: %s', exc)
    except StartEnvironmentError as exc:
        logging.exception('Cannot start environment: %s', exc)
    except ProvisionError as exc:
        logging.exception('Cannot run initial provision: %s', exc)
    except InstallPackageError as exc:
        logging.exception('Cannot install package: %s', exc)
    except PackageIntegrityTestsError as exc:
        logging.exception('Package integrity tests failed: %s', exc)
    except ThirdPartyTestError as exc:
        logging.exception('Third party tests failed: %s', exc)
    except TmtTestsError as exc:
        logging.exception('tmt tests stage failed: %s', exc)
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

    except Exception as exc:
        logging.exception('Unexpected exception: %s', exc)
        set_artifacts_when_stage_has_unexpected_exception(
            _artifacts=runner.artifacts,
            error_message=f'Unexpected exception: {traceback.format_exc()}',
            section_name='Unexpected errors during tests',
        )
    finally:
        runner.teardown()
        if aborted:
            summary['revoked'] = True
        else:
            if tmt_skipped:
                summary['skipped_tests'].append(TMT_STAGE_NAME)
            summary['skipped_tests'].extend(runner.skipped_third_party_tests)
            summary['skipped_tests'].extend(runner.skipped_tmt_tests)
            for stage, stage_data in runner.artifacts.items():
                # FIXME: Temporary solution, needs to be removed when this
                #  test system will be the only running one
                if stage not in TESTS_SECTIONS_NAMES:
                    stage_info = {'success': is_success(stage_data)}
                    if stage == TMT_STAGE_NAME:
                        # The stage succeeds when tmt has run all the
                        # plans, its output is not TAP
                        stage_info = {
                            'success': stage_data.get('exit_code') == 0,
                            **runner.tmt_report,
                        }
                    if CONFIG.logs_uploader_config.skip_artifacts_upload:
                        stage_info.update(stage_data)
                    summary[stage] = stage_info
                    continue
                if stage not in summary:
                    summary[stage] = {}
                for inner_stage, inner_data in stage_data.items():
                    if stage == TMT_SECTION_NAME:
                        # A failed tmt test doesn't fail the task by
                        # itself: ALBS decides by the rules of alts.yaml
                        tmt_info = dict(inner_data['tmt'])
                        stage_info = {
                            'success': inner_data['exit_code'] == 0,
                            'output': tmt_info.pop('summary'),
                            **tmt_info,
                        }
                        if CONFIG.logs_uploader_config.skip_artifacts_upload:
                            stage_info['stdout'] = inner_data['stdout']
                        summary[stage][inner_stage] = stage_info
                        continue
                    stage_info = {
                        'success': is_success(inner_data),
                        'output': inner_data['stdout'],
                    }
                    if CONFIG.logs_uploader_config.skip_artifacts_upload:
                        stage_info.update(inner_data)
                    summary[stage][inner_stage] = stage_info
            if runner.uploaded_logs:
                summary['logs'] = runner.uploaded_logs
        if (
            tmt_task and not aborted and TMT_STAGE_NAME not in summary
            and TMT_STAGE_NAME not in summary['skipped_tests']
        ):
            summary[TMT_STAGE_NAME] = tmt_task_failure(
                package_tests, 'tmt stage did not start',
            )
        if task_params.get('callback_href'):
            post_task_result(task_params['callback_href'], summary, runner.stats)

        return summary
