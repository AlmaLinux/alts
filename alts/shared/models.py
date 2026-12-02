import os
import re
import ssl
from logging import Logger
from typing import (
    Any,
    Dict,
    List,
    Literal,
    Optional,
    Union,
    Set,
)

from pydantic import BaseModel, ConfigDict, computed_field, field_validator

from alts.shared import constants
from alts.shared.utils.path_utils import get_abspath

__all__ = [
    'AsyncSSHParams',
    'CeleryConfig',
    'CommandResult',
    'PackageTests',
    'Repository',
    'SchedulerConfig',
    'TaskRequestResponse',
    'TaskRequestPayload',
    'TaskResultResponse',
    'TmtTestsConfig',
]


class Repository(BaseModel):
    name: Optional[str] = None
    baseurl: str


class AsyncSSHParams(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    host: str
    username: Optional[str] = None
    password: Optional[str] = None
    timeout: Optional[int] = None
    client_keys_files: Optional[List[str]] = None
    known_hosts_files: Optional[List[str]] = None
    env_vars: Optional[Dict[str, Any]] = None
    disable_known_hosts_check: bool = False
    ignore_encrypted_keys: bool = False
    keepalive_interval: int = 0
    keepalive_count_max: int = 3
    logger: Optional[Logger] = None
    logger_name: str = 'asyncssh-client'
    logging_level: Literal['DEBUG', 'INFO'] = 'INFO'
    preferred_auth: Union[
        str,
        List[str],
    ] = constants.DEFAULT_SSH_AUTH_METHODS


class CommandResult(BaseModel):
    exit_code: int
    stdout: str
    stderr: str

    def is_successful(self, expected_exit_code: int = 0) -> bool:
        return self.exit_code == expected_exit_code


class TestConfiguration(BaseModel):
    tests: List[dict] = []
    test_env: Optional[dict] = None


class TestFlavor(BaseModel):
    name: str
    version: str


class TmtTestsConfig(BaseModel):
    # Plans to run, ALBS sends only the plans for the platform and the
    # architecture of the task (alts.yaml tmt.plans, CFG-1)
    plans: List[str] = []
    # Like "tmt run tests --filter"
    filter: Optional[str] = None
    # Added to the context ALTS sets itself (distro, arch, initiator),
    # e.g. component, the source package name (D-8, ALTS-14)
    context: Dict[str, Union[str, List[str]]] = {}
    # Environment variables of the tests ("tmt run -e")
    environment: Dict[str, str] = {}


class PackageTests(BaseModel):
    # tests/<pkg> repository and the commit to test, a full hash:
    # ALTS checks out exactly this commit and fails if it can't (ALTS-3)
    url: str
    commit: str
    # Binary packages of the build to install before running tmt and to
    # put into /var/share/test-artifacts, as CentOS CI does (ALTS-5),
    # as dnf package specs, e.g. name-version-release.arch
    packages: List[str] = []
    # Repository ID for this build's RPMs on the task platform and arch.
    build_repository: Optional[str] = None
    # Run the tmt tests stage; a task with it is a component test task
    # (D-3): the stages of a single package are not run
    tmt: Optional[TmtTestsConfig] = None

    @field_validator('commit')
    @classmethod
    def validate_commit(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', value):
            raise ValueError('commit must be a full git commit hash')
        return value


class TaskRequestPayload(BaseModel):
    bs_task_id: int
    runner_type: Literal['any', 'docker', 'opennebula'] = 'any'
    dist_name: str
    dist_version: Union[str, int]
    dist_arch: str
    package_channel: Optional[Literal["stable", "beta"]] = None
    test_configuration: Optional[TestConfiguration] = None
    test_flavor: Optional[TestFlavor] = None
    repositories: List[Repository] = []
    package_name: str
    package_version: Optional[str] = None
    package_epoch: Optional[int] = None
    module_name: Optional[str] = None
    module_stream: Optional[str] = None
    module_version: Optional[str] = None
    callback_href: Optional[str] = None
    verbose: bool = False
    # Tests not to run: install_package, package_integrity_tests,
    # third_party_tests, uninstall_package, or third_party_test_<test file>
    # for a single third-party test, where the file may be a shell pattern
    skipped_tests: Optional[List[str]] = None
    # tmt tests of the component from tests/<pkg>, see PackageTests
    package_tests: Optional[PackageTests] = None


class TaskRequestResponse(BaseModel):
    success: bool
    error_description: Optional[str] = None
    task_id: Optional[str] = None
    api_version: str


class TaskResultResponse(BaseModel):
    state: str
    result: Optional[dict] = None


class CancelTaskResponse(BaseModel):
    success: bool


class SslConfig(BaseModel):
    security_key: str
    security_certificate: str
    security_digest: str = 'sha256'
    broker_ca_certificates: str
    cert_required: int = ssl.CERT_REQUIRED

    @property
    def security_cert_store(self) -> str:
        # FIXME: Find correct way to search for certs store
        search_folder = '/etc/ssl/certs/'
        for file_ in os.listdir(search_folder):
            if file_.startswith('ca-') and '.trust' not in file_:
                return os.path.join(search_folder, file_)
        raise ValueError('Cannot find SSL certificates file')


class BaseBrokerConfig(BaseModel):
    @property
    def broker_url(self) -> str:
        raise NotImplementedError()


class BaseLogsConfig(BaseModel):
    uploader_concurrency: int = constants.DEFAULT_UPLOADER_CONCURRENCY
    artifacts_root_directory: str = 'alts_artifacts'
    skip_artifacts_upload: bool = False


class BaseResultsConfig(BaseModel):
    pass


class OpennebulaConfig(BaseModel):
    # OpenNebula section
    rpc_endpoint: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    vm_group: Optional[str] = None
    default_vm_disk_size: Optional[int] = 15360
    default_vm_ram_size: Optional[int] = 1536
    network: Optional[str] = None


class QueueArchOverride(BaseModel):
    # Sends matching tasks to a different queue architecture, e.g. to
    # schedule AlmaLinux 10 x86_64 tasks only on x86-64-v3 capable workers
    dist_name: str
    # Matched against the full version and its major part
    dist_versions: List[str]
    # Queue architecture the task would be scheduled to otherwise
    arch: str
    queue_arch: str

    @field_validator('arch', 'queue_arch')
    @classmethod
    def check_queue_arch(cls, value: str) -> str:
        # Tasks sent to an undeclared queue are never picked up
        if value not in constants.ARCHITECTURES:
            raise ValueError(
                f'{value} is not one of {", ".join(constants.ARCHITECTURES)}'
            )
        return value


class RabbitmqBrokerConfig(BaseBrokerConfig):
    use_ssl: bool = False
    ssl_config: Optional[SslConfig] = None
    rabbitmq_host: str
    rabbitmq_port: int = 5672
    rabbitmq_ssl_port: int = 5671
    rabbitmq_user: str
    rabbitmq_password: str
    rabbitmq_vhost: str

    @property
    def broker_url(self) -> str:
        if self.use_ssl:
            schema = 'amqps'
            port = self.rabbitmq_ssl_port
        else:
            schema = 'amqp'
            port = self.rabbitmq_port
        return (
            f'{schema}://{self.rabbitmq_user}:{self.rabbitmq_password}@'
            f'{self.rabbitmq_host}:{port}/{self.rabbitmq_vhost}'
        )


class RedisBrokerConfig(BaseBrokerConfig):
    redis_host: str
    redis_port: int = 6379
    redis_db_number: int = 0
    redis_user: str = 'default'
    redis_password: Optional[str] = None

    @property
    def broker_url(self) -> str:
        if self.redis_user and self.redis_password:
            return (
                f'redis://{self.redis_user}:{self.redis_password}@'
                f'{self.redis_host}:{self.redis_port}/{self.redis_db_number}'
            )
        return (
            f'redis://{self.redis_host}:{self.redis_port}/'
            f'{self.redis_db_number}'
        )


class AzureResultsConfig(BaseResultsConfig):
    azureblockblob_container_name: Optional[str] = None
    azureblockblob_base_path: str = 'celery_result_backend/'
    azure_connection_string: Optional[str] = None


class FilesystemResultsConfig(BaseResultsConfig):
    path: str


class RedisResultsConfig(BaseResultsConfig, RedisBrokerConfig):
    pass


class S3ResultsConfig(BaseResultsConfig):
    s3_access_key_id: str
    s3_secret_access_key: str
    s3_bucket: str
    s3_base_path: str = 'celery_result_backend/'
    s3_region: str
    s3_endpoint_url: str


class AzureLogsConfig(BaseLogsConfig, AzureResultsConfig):
    azure_logs_container: Optional[str] = None


class PulpLogsConfig(BaseLogsConfig):
    pulp_host: Optional[str] = None
    pulp_user: Optional[str] = None
    pulp_password: Optional[str] = None


class CeleryConfig(BaseModel):
    def __init__(self, **data):
        super().__init__(**data)
        # Fill attributes from results config
        for (
            field_name,
            field,
        ) in self.results_backend_config.model_dump().items():
            if field_name == 'broker_url' or field_name.startswith(
                ('s3_', 'azure')
            ):
                setattr(self, field_name, field)

    # Sentry params
    sentry_dsn: str = ''
    sentry_traces_sample_rate: float = 0.2
    sentry_profiles_sample_rate: float = 0.2
    sentry_environment: str = 'dev'
    # Whether to setup Celery SSL
    use_ssl: bool = False
    # SSL configuration section
    ssl_config: Optional[SslConfig] = None
    # Celery configuration variables
    broker_config: Union[RabbitmqBrokerConfig, RedisBrokerConfig]
    opennebula_config: Optional[OpennebulaConfig] = None
    results_backend_config: Union[
        RedisResultsConfig,
        FilesystemResultsConfig,
        AzureResultsConfig,
        S3ResultsConfig,
    ]
    result_backend_always_retry: bool = True
    result_expires: int = 3600  # 1 hour in seconds
    result_backend_max_retries: int = 10
    s3_access_key_id: Optional[str] = None
    s3_secret_access_key: Optional[str] = None
    s3_bucket: Optional[str] = None
    s3_base_path: Optional[str] = None
    s3_region: Optional[str] = None
    s3_endpoint_url: Optional[str] = None
    azureblockblob_container_name: Optional[str] = None
    azureblockblob_base_path: str = 'celery_result_backend/'
    azure_connection_string: Optional[str] = None
    task_default_queue: str = 'default'
    task_acks_late: bool = True
    task_track_started: bool = True
    worker_prefetch_multiplier: int = 1
    worker_deduplicate_successful_tasks: bool = True
    worker_max_tasks_per_child: int = 5
    broker_pool_limit: int = 20
    # Task track timeout
    task_tracking_timeout: int = 7300
    task_soft_time_limit: int = 7200  # 2 hours
    # Application-level settings
    # Supported architectures and distributions
    supported_architectures: List[str] = constants.SUPPORTED_ARCHITECTURES
    rhel_flavors: List[str] = constants.RHEL_FLAVORS
    debian_flavors: List[str] = constants.DEBIAN_FLAVORS
    supported_runners: Union[List[str], str] = 'all'
    allowed_channel_names: List[str] = constants.ALLOWED_CHANNELS
    enable_integrity_tests: bool = True
    gerrit_username: str = ''
    # Build system settings
    bs_host: Optional[str] = None
    bs_tasks_endpoint: str = '/api/v1/tests/get_test_tasks/'
    bs_token: Optional[str] = None
    # Log uploader settings
    logs_uploader_config: Optional[
        Union[PulpLogsConfig, AzureLogsConfig]
    ] = None
    uninstall_excluded_pkgs: List[str] = [
        'almalinux-release',
        'kernel',
        'dnf',
    ]
    keepalive_interval: int = 30  # unit in seconds
    commands_exec_timeout: int = 30  # unit in seconds
    provision_timeout: int = 600  # 10 minutes in seconds
    tests_exec_timeout: int = 1800  # 30 minutes in seconds
    deprecated_ansible_venv: str = get_abspath('~/ansible_env')
    epel_release_urls: Dict[str, str] = {
        '6': 'http://dl.fedoraproject.org/pub/archive/epel/6/x86_64/'
             'epel-release-6-8.noarch.rpm',
        '7': 'https://dl.fedoraproject.org/pub/archive/epel/7/x86_64/'
             'Packages/e/epel-release-7-14.noarch.rpm',
    }
    centos_baseurl: str = 'http://mirror.centos.org/centos'
    git_reference_directory: Optional[str] = None
    tests_base_dir: str = '/tests'
    package_proxy: str = ''
    cleanup_yum_conf_docs_settings: bool = True
    ignore_ansible_install_errors: bool = False
    # The only source of the images of the docker environments, by
    # "<dist_name>-<dist_version>" of the task, e.g. "almalinux-9" or
    # "almalinux-10-kitten"; "<dist_name>-<dist_version>-<dist_arch>"
    # (e.g. "almalinux-9-i686") takes precedence for an architecture.
    # The major version is tried after the full one ("almalinux-9" for
    # 9.6). A value is the full name with its tag of an init image
    # (systemd as PID 1), e.g. almalinux/9-init:9. A task of a platform
    # not listed here fails.
    docker_images: Dict[str, str] = {}
    # Optional EL8 repository for the tmt fmf backport. DNF expands $basearch
    # inside the test container. The key defaults to the image's AlmaLinux key.
    tmt_el8_repository_url: Optional[str] = None
    tmt_el8_repository_gpgkey: Optional[str] = None
    # tmt tasks install tmt and much more in initial provision
    tmt_provision_timeout: int = 1800  # 30 minutes in seconds
    # Must fit into task_soft_time_limit together with the provision
    tmt_exec_timeout: int = 5400  # 1.5 hours in seconds
    development_mode: bool = False
    authorize_build_repositories: bool = False

    @property
    def result_backend(self) -> str:
        if isinstance(self.results_backend_config, RedisResultsConfig):
            return self.results_backend_config.broker_url
        if isinstance(self.results_backend_config, AzureResultsConfig):
            con_str = self.results_backend_config.azure_connection_string
            return f'azureblockblob://{con_str}'
        if isinstance(self.results_backend_config, S3ResultsConfig):
            return 's3'
        if isinstance(self.results_backend_config, FilesystemResultsConfig):
            return self.results_backend_config.path
        raise ValueError('Cannot figure out the results backend')

    @property
    def broker_url(self) -> str:
        return self.broker_config.broker_url

    @computed_field(return_type=Set[str])
    @property
    def supported_distributions(self):
        return set(self.rhel_flavors + self.debian_flavors)

    def get_secret_values(self) -> List[str]:
        """Credentials that must not appear in task logs and artifacts."""
        secrets = [
            self.bs_token,
            self.s3_secret_access_key,
            self.azure_connection_string,
            getattr(self.broker_config, 'rabbitmq_password', None),
            getattr(self.broker_config, 'redis_password', None),
        ]
        if self.opennebula_config:
            secrets.append(self.opennebula_config.password)
        for config in (self.results_backend_config, self.logs_uploader_config):
            for field in (
                'redis_password',
                's3_secret_access_key',
                'azure_connection_string',
                'pulp_password',
            ):
                secrets.append(getattr(config, field, None))
        return [secret for secret in secrets if secret]

    def get_celery_config_dict(self) -> Dict[str, Any]:
        config_dict = {
            'broker_url': self.broker_config.broker_url,
            'broker_pool_limit': self.broker_pool_limit,
            'result_backend': self.result_backend,
            'result_backend_always_retry': True,
            'result_expires': self.result_expires,  # 1 hour in seconds
            'result_backend_max_retries': self.result_backend_max_retries,
            'task_default_queue': 'default',
            'task_acks_late': True,
            'task_track_started': True,
            'task_soft_time_limit': self.task_soft_time_limit,
            'worker_prefetch_multiplier': self.worker_prefetch_multiplier,
            'worker_deduplicate_successful_tasks': self.worker_deduplicate_successful_tasks,
            'worker_max_tasks_per_child': self.worker_max_tasks_per_child,
            'broker_transport_options': {'visibility_timeout': 36000}
        }
        if isinstance(self.results_backend_config, AzureResultsConfig):
            for key in (
                'azureblockblob_container_name',
                'azureblockblob_base_path',
                'azure_connection_string'
            ):
                config_dict[key] = getattr(self.results_backend_config, key)
        elif isinstance(self.results_backend_config, S3ResultsConfig):
            for key in (
                's3_access_key_id',
                's3_secret_access_key',
                's3_bucket',
                's3_base_path',
                's3_region',
                's3_endpoint_url',
            ):
                config_dict[key] = getattr(self.results_backend_config, key)
        return config_dict


class SchedulerConfig(CeleryConfig):
    testing: bool = False
    working_directory: str = '/srv/alts/scheduler'
    jwt_secret: str
    hashing_algorithm: str = 'HS256'
    excluded_tests_url: str = 'https://git.almalinux.org/almalinux/alts-exclusions/raw/branch/main/skipped_tests.json'
    excluded_tests_cache_size: str = 1
    excluded_tests_cache_update_interval: int = 600
    queue_arch_overrides: List[QueueArchOverride] = []
