"""Unit tests for RunFunctionUseCase."""

from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.test import override_settings
from api.domain.exceptions.active_job_limit_exceeded_exception import ActiveJobLimitExceeded
from api.domain.exceptions.engine_unavailable_exception import EngineUnavailableException
from api.domain.exceptions.function_configuration_exception import FunctionConfigurationException
from api.domain.exceptions.function_disabled_exception import FunctionDisabledException
from api.domain.exceptions.custom_function_not_entitled_exception import CustomFunctionNotEntitledException
from api.domain.exceptions.function_not_found_exception import FunctionNotFoundException
from api.domain.authentication.channel import Channel
from api.use_cases.programs.run import RunFunctionUseCase
from api.use_cases.programs.run_input import RunFunctionInput
from core.domain.authorization.function_access_result import FunctionAccessResult
from core.clients.runtime_api_errors import RuntimeApiError
from core.domain.exceptions.retryable_error import RetryableError
from core.config_key import ConfigKey
from core.models import (
    PLATFORM_PERMISSION_RUN,
    JobStoragePaths,
    CodeEngineProject,
    Config,
    ComputeProfile,
    FunctionSize,
    Job,
    JobConfig,
    JobEvent,
    Program,
    Provider,
    WorkloadMirror,
)

from tests.utils import TestUtils, create_function_access_result

pytestmark = pytest.mark.django_db


def make_input(**overrides) -> RunFunctionInput:
    defaults = dict(
        title="my-fn",
        provider_name=None,
        arguments="{}",
        config_data=None,
        function_size=None,
        channel=Channel.IBM_QUANTUM_PLATFORM,
        token="tok",
        instance=None,
        account_id=None,
        plan_id=None,
        subscription_id=None,
        carrier={},
    )
    return RunFunctionInput(**{**defaults, **overrides})


@pytest.fixture
def user():
    return User.objects.create_user(username="author")


@pytest.fixture
def ce_project():
    return CodeEngineProject.objects.create(
        project_id="ce-proj-id",
        project_name="ce-proj",
        region="us-east",
        resource_group_id="rg-id",
        subnet_pool_id="subnet-id",
        pds_name_state="pds-state",
        pds_name_users="pds-users",
        pds_name_providers="pds-providers",
        cos_bucket_user_data_name="user-data-bucket",
    )


def make_fleets_function(user, ce_project):
    return Program.objects.create(
        title="my-fn",
        author=user,
        entrypoint="main.py",
        runner=Program.FLEETS,
        code_engine_project=ce_project,
    )


def make_runnable_fleets_function(user, ce_project, monkeypatch):
    """A Fleets function a run can reach job creation for: a default size and stubbed argument storage.

    Use this for runner-agnostic tests that need to actually create a job, so they exercise the
    production (Fleets) default rather than the deprecated Ray runner.
    """
    function = make_fleets_function(user, ce_project)
    profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
    function.default_size = FunctionSize.objects.create(function=function, function_size="m", compute_profile=profile)
    function.save(update_fields=["default_size"])
    monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: mock.Mock())
    return function


def make_user_at_the_running_limit_with_queued_jobs(user, ce_project, monkeypatch):
    """A runnable Fleets function whose author is at a running limit of 1, with 1 job RUNNING and 2 QUEUED."""
    Config.set(ConfigKey.RUNNING_JOBS_PER_USER, "1")
    function = make_runnable_fleets_function(user, ce_project, monkeypatch)
    for status in (Job.RUNNING, Job.QUEUED, Job.QUEUED):
        Job.objects.create(program=function, author=user, status=status, runner=Program.FLEETS)
    return function


class TestRunFunctionUseCase:
    def test_creates_job_for_own_function(self, user, ce_project, monkeypatch):
        # Runner-agnostic: runs on the Fleets default like production.
        function = make_runnable_fleets_function(user, ce_project, monkeypatch)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        job = RunFunctionUseCase().execute(user, accessible, make_input())

        assert job.program.title == "my-fn"
        assert job.program.id == function.id
        assert job.author == user
        # A Fleets job saves the storage paths it reads its files from
        assert JobStoragePaths.objects.filter(job=job).exists()

    def test_raises_not_found_when_function_does_not_exist(self, user):
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(FunctionNotFoundException):
            RunFunctionUseCase().execute(user, accessible, make_input(title="nonexistent-fn"))

    def test_raises_function_disabled(self, user):
        Program.objects.create(
            title="my-fn",
            author=user,
            entrypoint="main.py",
            disabled=True,
            disabled_message="maintenance",
        )
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(FunctionDisabledException):
            RunFunctionUseCase().execute(user, accessible, make_input())

    def test_disabled_provider_function_without_run_permission_is_not_found(self, user):
        """The permission check comes before the disabled check: a forbidden caller must not learn it is disabled."""
        provider = Provider.objects.create(name="my-provider")
        Program.objects.create(
            title="my-fn", author=user, provider=provider, entrypoint="main.py", disabled=True, disabled_message="x"
        )
        caller = User.objects.create_user(username="caller")
        accessible = FunctionAccessResult(use_legacy_authorization=False, functions=[])

        with pytest.raises(FunctionNotFoundException):
            RunFunctionUseCase().execute(caller, accessible, make_input(provider_name="my-provider"))

    def test_raises_not_entitled_when_no_permission_for_custom_function(self, user):
        accessible = FunctionAccessResult(use_legacy_authorization=False, functions=[])

        with pytest.raises(CustomFunctionNotEntitledException) as exc_info:
            RunFunctionUseCase().execute(user, accessible, make_input())

        assert "function-custom.run" in str(exc_info.value)

    def test_raises_active_job_limit_after_function_resolved(self, user):
        # Runner-agnostic: the limit check runs before any Fleets-specific setup, so this uses
        # the Fleets default and needs no Code Engine project or size.
        Config.set(ConfigKey.ACTIVE_JOBS_PER_USER, "1")
        function = Program.objects.create(title="my-fn", author=user, entrypoint="main.py")
        Job.objects.create(program=function, author=user, status=Job.QUEUED)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(ActiveJobLimitExceeded) as error:
            RunFunctionUseCase().execute(user, accessible, make_input())
        assert error.value.message == "Active job limit reached. The maximum allowed is 1."

    def test_running_and_queued_jobs_both_count_toward_the_submit_limit(self, user, ce_project, monkeypatch):
        """1 RUNNING and 2 QUEUED are 3 active jobs, so a submit limit of 3 refuses a 4th."""
        make_user_at_the_running_limit_with_queued_jobs(user, ce_project, monkeypatch)
        Config.set(ConfigKey.ACTIVE_JOBS_PER_USER, "3")
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(ActiveJobLimitExceeded) as error:
            RunFunctionUseCase().execute(user, accessible, make_input())

        assert error.value.message == "Active job limit reached. The maximum allowed is 3."
        assert Job.objects.filter(author=user, status__in=Job.ACTIVE_STATUSES).count() == 3

    def test_a_user_at_the_running_limit_can_still_queue_under_the_submit_limit(self, user, ce_project, monkeypatch):
        """The running limit only keeps jobs QUEUED in the scheduler. The submit checks active_jobs_per_user alone."""
        make_user_at_the_running_limit_with_queued_jobs(user, ce_project, monkeypatch)
        Config.set(ConfigKey.ACTIVE_JOBS_PER_USER, "50")
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        job = RunFunctionUseCase().execute(user, accessible, make_input())

        assert job.status == Job.QUEUED
        assert Job.objects.filter(author=user, status__in=Job.ACTIVE_STATUSES).count() == 4

    def test_raises_not_found_not_limit_when_function_missing(self, user):
        Config.set(ConfigKey.ACTIVE_JOBS_PER_USER, "1")
        other = User.objects.create_user(username="other")
        other_fn = Program.objects.create(title="other-fn", author=other, entrypoint="main.py")
        Job.objects.create(program=other_fn, author=user, status=Job.QUEUED)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(FunctionNotFoundException):
            RunFunctionUseCase().execute(user, accessible, make_input(title="nonexistent-fn"))

    def test_rolls_back_job_and_config_when_creation_fails(self, user, ce_project, monkeypatch):
        # Runner-agnostic: runs on the Fleets default. The failure is injected at status-event
        # creation, which both runners reach, so the rollback path is the same.
        make_runnable_fleets_function(user, ce_project, monkeypatch)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(JobEvent.objects, "add_status_event", boom)

        with pytest.raises(RuntimeError):
            RunFunctionUseCase().execute(user, accessible, make_input(config_data={"workers": 1}))

        assert not Job.objects.exists()
        assert not JobConfig.objects.exists()

    @override_settings(DEFAULT_COMPUTE_PROFILE="16x128")
    def test_fleets_job_rejected_when_no_default_size_and_nothing_requested(self, user, ce_project):
        """Nothing requested and no default_size: rejected with clear 400 error."""
        make_fleets_function(user, ce_project)
        ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(FunctionConfigurationException):
            RunFunctionUseCase().execute(user, accessible, make_input())

        assert not Job.objects.exists()

    @pytest.mark.parametrize(
        "provider,missing",
        [
            (None, "cos_bucket_user_data_name"),
            ("acme", "cos_bucket_provider_data_name"),
            ("acme", "pds_name_providers"),
        ],
        ids=["custom_without_user_bucket", "provider_without_provider_bucket", "provider_without_provider_pds"],
    )
    def test_fleets_job_rejected_when_its_project_lacks_what_its_files_need(
        self, user, ce_project, monkeypatch, caplog, provider, missing
    ):
        """A project without a bucket or a data store the job's files need is a 400 with a generic message, and the
        missing setting is only in the warning log. It happens before any upload: no arguments in COS, no Job, no
        saved paths."""
        ce_project.cos_bucket_provider_data_name = "provider-data-bucket"
        setattr(ce_project, missing, "")
        ce_project.save()
        function = TestUtils.create_program(
            program_title="my-fn", author=user, provider=provider, runner=Program.FLEETS, code_engine_project=ce_project
        )
        profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        function.default_size = FunctionSize.objects.create(
            function=function, function_size="m", compute_profile=profile
        )
        function.save(update_fields=["default_size"])
        arguments_storage = mock.Mock()
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", arguments_storage)
        if provider:
            accessible = create_function_access_result(provider, "my-fn", {PLATFORM_PERMISSION_RUN})
        else:
            accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(FunctionConfigurationException) as raised:
            RunFunctionUseCase().execute(user, accessible, make_input(provider_name=provider))

        assert raised.value.message == "This function is not configured to run. Contact administrator."
        assert f"no {missing} configured" in caplog.text

        arguments_storage.assert_not_called()
        assert not Job.objects.exists()
        assert not JobStoragePaths.objects.exists()

    def test_ray_job_leaves_compute_profile_null(self, user):
        """The Ray path has no profile; the FK stays null and no registration is required."""
        Program.objects.create(title="my-fn", author=user, entrypoint="main.py", runner=Program.RAY)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        job = RunFunctionUseCase().execute(user, accessible, make_input())

        assert job.compute_profile_id is None
        assert job.compute_profile is None
        assert job.size_source == Job.SIZE_SOURCE_NONE
        assert job.function_size is None
        assert job.function_size_name is None

    def test_fleets_job_resolves_compute_profile_from_function_size(self, user, ce_project, monkeypatch):
        """A requested ``function_size`` resolves through the function's catalog to its profile."""
        function = make_fleets_function(user, ce_project)
        profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        size = FunctionSize.objects.create(function=function, function_size="m", compute_profile=profile)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: mock.Mock())

        job = RunFunctionUseCase().execute(user, accessible, make_input(function_size="M"))

        assert job.compute_profile_id == "16x128"
        assert job.compute_profile == profile
        # A user-requested size records REQUESTED and the exact size row (so a
        # different size mapping to the same profile stays distinguishable).
        assert job.size_source == Job.SIZE_SOURCE_REQUESTED
        assert job.function_size == size
        assert Job.objects.get(pk=job.pk).function_size_name == size.function_size

    def test_run_rejects_unknown_function_size(self, user, ce_project):
        """A size the function does not declare is a 400; no Job is persisted."""
        function = make_fleets_function(user, ce_project)
        profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        FunctionSize.objects.create(function=function, function_size="m", compute_profile=profile)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        with pytest.raises(FunctionConfigurationException):
            RunFunctionUseCase().execute(user, accessible, make_input(function_size="nope"))

        assert not Job.objects.exists()

    def test_fleets_job_uses_default_size_when_nothing_requested(self, user, ce_project, monkeypatch):
        """With neither input, the function's ``default_size`` wins over the settings default."""
        function = make_fleets_function(user, ce_project)
        default_profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        size = FunctionSize.objects.create(function=function, function_size="m", compute_profile=default_profile)
        function.default_size = size
        function.save(update_fields=["default_size"])
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: mock.Mock())

        job = RunFunctionUseCase().execute(user, accessible, make_input())

        assert job.compute_profile_id == "16x128"
        assert job.compute_profile == default_profile
        # Platform filled in the default: distinguishable from a user picking the
        # same size, which would record REQUESTED.
        assert job.size_source == Job.SIZE_SOURCE_DEFAULT_SIZE
        assert job.function_size == size
        assert Job.objects.get(pk=job.pk).function_size_name == size.function_size

    def test_fleets_job_keeps_the_instance_crn_of_the_request(self, user, ce_project, monkeypatch):
        """The CRN of the request is stored on the job, so a Fleets job always knows its instance."""
        function = make_fleets_function(user, ce_project)
        profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        function.default_size = FunctionSize.objects.create(
            function=function, function_size="m", compute_profile=profile
        )
        function.save(update_fields=["default_size"])
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: mock.Mock())
        crn = "crn:v1:bluemix:public:quantum-computing:us-east:a/acct:inst::"

        job = RunFunctionUseCase().execute(user, accessible, make_input(instance=crn))

        assert job.instance_crn == crn

    def test_ray_job_ignores_function_size(self, user):
        """Ray ignores sizing inputs; a stray ``function_size`` leaves the profile and FK null."""
        Program.objects.create(title="my-fn", author=user, entrypoint="main.py", runner=Program.RAY)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])

        job = RunFunctionUseCase().execute(user, accessible, make_input(function_size="m"))

        assert job.compute_profile_id is None
        assert job.compute_profile is None
        assert job.size_source == Job.SIZE_SOURCE_NONE
        assert job.function_size is None
        assert job.function_size_name is None

    def test_size_snapshot_survives_a_later_rename_and_delete_of_the_size_row(self, user, ce_project, monkeypatch):
        """End to end through RunFunctionUseCase: the snapshot is written once at creation and is not tied to the size
        row. Renaming the row (M -> L) and then deleting it (FK goes null) both leave function_size_name as "M"."""
        function = make_fleets_function(user, ce_project)
        profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        size = FunctionSize.objects.create(function=function, function_size="M", compute_profile=profile)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: mock.Mock())
        job = RunFunctionUseCase().execute(user, accessible, make_input(function_size="M"))

        size.function_size = "L"
        size.save()
        assert Job.objects.get(pk=job.pk).function_size_name == "M"

        size.delete()
        stored = Job.objects.get(pk=job.pk)
        assert stored.function_size is None
        assert stored.function_size_name == "M"


class TestWorkloadMirror:
    CRN = "crn:v1:bluemix:public:quantum-computing:us-east:a/acct:inst::"

    @pytest.fixture
    def put_function(self):
        with mock.patch("api.use_cases.programs.run.get_functions_operator_client") as get_client:
            yield get_client.return_value.put_function

    @pytest.fixture
    def fleets_accessible(self, user, ce_project, monkeypatch):
        function = make_fleets_function(user, ce_project)
        profile = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
        function.default_size = FunctionSize.objects.create(
            function=function, function_size="m", compute_profile=profile
        )
        function.save(update_fields=["default_size"])
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: mock.Mock())
        return FunctionAccessResult(use_legacy_authorization=True, functions=[])

    def test_a_fleets_job_is_sent_to_the_runtime_api_when_it_is_created(self, user, fleets_accessible, put_function):
        """The job is sent to the Runtime API, and its storage paths are saved with it."""
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "true")

        job = RunFunctionUseCase().execute(user, fleets_accessible, make_input(instance=self.CRN))

        saved = JobStoragePaths.objects.get(job=job)
        assert saved.arguments_key.endswith(f"/jobs/{job.id}/arguments.json")
        assert (job.ce_project_id, job.ce_project_name) == (
            job.program.code_engine_project.project_id,
            job.program.code_engine_project.project_name,
        )
        put_function.assert_called_once()
        assert put_function.call_args.kwargs["function_id"] == str(job.id)
        assert put_function.call_args.kwargs["body"]["status"] == "Queued"
        assert WorkloadMirror.objects.filter(job=job).exists()

    def test_nothing_is_sent_or_recorded_while_the_mirror_is_off(self, user, fleets_accessible, put_function):
        job = RunFunctionUseCase().execute(user, fleets_accessible, make_input(instance=self.CRN))

        put_function.assert_not_called()
        assert not WorkloadMirror.objects.filter(job=job).exists()

    def test_a_job_that_the_mirror_list_does_not_name_is_created_but_not_sent(
        self, user, fleets_accessible, put_function
    ):
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "qctrl,ibm/sampler")

        job = RunFunctionUseCase().execute(user, fleets_accessible, make_input(instance=self.CRN))

        put_function.assert_not_called()
        assert not WorkloadMirror.objects.filter(job=job).exists()

    def test_a_job_of_a_custom_function_is_sent_when_the_mirror_list_has_custom(
        self, user, fleets_accessible, put_function
    ):
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "qctrl,custom")

        job = RunFunctionUseCase().execute(user, fleets_accessible, make_input(instance=self.CRN))

        put_function.assert_called_once()
        assert WorkloadMirror.objects.filter(job=job).exists()

    def test_a_ray_job_is_created_but_not_sent(self, user, put_function):
        Program.objects.create(title="my-fn", author=user, entrypoint="main.py", runner=Program.RAY)
        accessible = FunctionAccessResult(use_legacy_authorization=True, functions=[])
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "true")

        RunFunctionUseCase().execute(user, accessible, make_input(instance=self.CRN))

        put_function.assert_not_called()
        assert Job.objects.count() == 1
        assert not WorkloadMirror.objects.exists()
        # Only Fleets jobs read their files from saved paths
        assert not JobStoragePaths.objects.exists()

    def test_a_fleets_job_without_instance_is_created_but_not_sent(self, user, fleets_accessible, put_function):
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "true")

        job = RunFunctionUseCase().execute(user, fleets_accessible, make_input())

        put_function.assert_not_called()
        assert not WorkloadMirror.objects.filter(job=job).exists()

    def test_the_job_is_stored_as_failed_if_the_runtime_api_does_not_take_it(
        self, user, fleets_accessible, put_function, monkeypatch
    ):
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "true")
        put_function.side_effect = RetryableError("down")
        arguments_storage = mock.Mock()
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: arguments_storage)

        with pytest.raises(EngineUnavailableException):
            RunFunctionUseCase().execute(user, fleets_accessible, make_input(instance=self.CRN))

        job = Job.objects.get()
        assert job.status == Job.FAILED
        assert JobEvent.objects.filter(job=job, data__code="RUNTIME_API_UNAVAILABLE").exists()
        assert not WorkloadMirror.objects.exists()
        arguments_storage.delete.assert_not_called()  # the job exists, so its arguments stay
        assert put_function.call_args.kwargs["timeout"] == 3

    def test_a_permanent_runtime_api_error_also_stores_the_job_as_failed(self, user, fleets_accessible, put_function):
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "true")
        put_function.side_effect = RuntimeApiError("rejected", status_code=400)

        with pytest.raises(EngineUnavailableException) as error:
            RunFunctionUseCase().execute(user, fleets_accessible, make_input(instance=self.CRN))

        assert "contact support" in error.value.message
        assert Job.objects.get().status == Job.FAILED

    def test_the_saved_arguments_are_deleted_if_the_job_is_rolled_back(
        self, user, fleets_accessible, put_function, monkeypatch
    ):
        Config.set(ConfigKey.WORKLOADS_MIRROR_ENABLED, "true")
        put_function.side_effect = ValueError("not an error of the Runtime API")
        arguments_storage = mock.Mock()
        monkeypatch.setattr("api.use_cases.programs.run.get_arguments_storage", lambda job, paths: arguments_storage)

        with pytest.raises(ValueError):
            RunFunctionUseCase().execute(user, fleets_accessible, make_input(instance=self.CRN))

        assert not Job.objects.exists()
        assert not JobStoragePaths.objects.exists()
        arguments_storage.delete.assert_called_once()
