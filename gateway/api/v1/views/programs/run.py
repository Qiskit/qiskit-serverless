"""API endpoint for running a Qiskit Function."""

import logging
from typing import cast

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from drf_yasg.utils import swagger_auto_schema
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from rest_framework import permissions, serializers, status
from rest_framework.decorators import permission_classes
from rest_framework.request import Request
from rest_framework.response import Response

from api.domain.authentication.channel import Channel
from api.use_cases.programs.run import RunFunctionUseCase
from api.use_cases.programs.run_input import RunFunctionInput
from api.utils import sanitize_name
from api.v1.endpoint_decorator import endpoint
from api.v1.exception_handler import endpoint_handle_exceptions
from api.v1.views.serializer_utils import ComputeProfileSerializer
from api.domain.function_sizes import normalize_function_size
from core.domain.authorization.function_access_result import FunctionAccessResult
from core.domain.crn import Crn
from core.models import BlockedCloudResource, BlockedInstance, Job, JobConfig, Program

logger = logging.getLogger("api.api.v1.views.programs.run")

BLOCKED_RESOURCE_WARNING = (
    "This job was queued, but your account, plan, subscription or instance is blocked. "
    "It will not start until the block is lifted."
)

RAY_DEPRECATION_WARNING_CUSTOM = (
    'This function runs on Ray, a deprecated platform. Please migrate to the Fleets runner (runner="fleets").'
)
RAY_DEPRECATION_WARNING_PROVIDER = (
    "This function runs on Ray, a deprecated platform. Please contact the function vendor to migrate it "
    "to the Fleets runner."
)


class InputSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Request body for the /programs/run endpoint."""

    title = serializers.CharField(max_length=255)
    arguments = serializers.CharField()
    config = serializers.JSONField()
    provider = serializers.CharField(required=False, allow_null=True)
    function_size = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Declared size label (e.g. 'm') to run at; resolves through the function's size catalog.",
    )

    class Meta:
        ref_name = "ProgramsRunInput"

    def validate_title(self, value):
        """Sanitize title."""
        return sanitize_name(value)

    def validate_provider(self, value):
        """Sanitize provider name."""
        return sanitize_name(value) if value else value

    def validate(self, attrs):
        """Reject a non-null compute_profile; existing clients always send it as null."""
        if self.initial_data.get("compute_profile") is not None:
            raise serializers.ValidationError(
                {
                    "compute_profile": (
                        "'compute_profile' is no longer supported. Use 'function_size' with one of "
                        "the labels this function declares (see the function's 'sizes' catalog)."
                    )
                }
            )
        return attrs

    def validate_function_size(self, value):
        """Normalize the requested size label to its canonical (strip+upper) form.

        Only normalization happens here. Whether the label is one the function
        declares is a database question answered in the use case, which has the
        function.
        """
        return normalize_function_size(value)


class JobConfigSerializer(serializers.ModelSerializer):
    """Config sub-serializer for Ray cluster settings."""

    workers = serializers.IntegerField(
        max_value=settings.RAY_CLUSTER_WORKER_REPLICAS_MAX,
        required=False,
        allow_null=True,
    )
    min_workers = serializers.IntegerField(
        max_value=settings.RAY_CLUSTER_WORKER_MIN_REPLICAS_MAX,
        required=False,
        allow_null=True,
    )
    max_workers = serializers.IntegerField(
        max_value=settings.RAY_CLUSTER_WORKER_MAX_REPLICAS_MAX,
        required=False,
        allow_null=True,
    )
    auto_scaling = serializers.BooleanField(default=False, required=False, allow_null=True)

    class Meta:
        model = JobConfig
        fields = ["workers", "min_workers", "max_workers", "auto_scaling"]
        ref_name = "ProgramsRunJobConfig"


class OutputSerializer(serializers.ModelSerializer):
    """Response serializer for a queued job."""

    compute_profile = ComputeProfileSerializer(read_only=True)
    # Documents the field run_program adds for a Ray deprecation notice, a blocked resource, or both
    warning = serializers.CharField(read_only=True, required=False)

    class Meta:
        model = Job
        fields = [
            "id",
            "result",
            "status",
            "program",
            "created",
            "arguments",
            "compute_profile",
            "size_source",
            "warning",
        ]
        ref_name = "ProgramsRunOutput"


def _region(instance: str | None) -> str | None:
    """The region of the instance CRN, or None when it has none."""
    crn = Crn.parse(instance)
    return crn.region if crn else None


@swagger_auto_schema(
    method="post",
    operation_description="Run an existing Qiskit Function",
    request_body=InputSerializer,
    responses={status.HTTP_200_OK: OutputSerializer},
)
@endpoint("programs/run", method="POST", name="programs-run")
@permission_classes([permissions.IsAuthenticated])
@endpoint_handle_exceptions
def run_program(request: Request) -> Response:
    """Enqueue a job for an existing Qiskit Function."""
    user = cast(AbstractUser, request.user)
    accessible_functions = cast(FunctionAccessResult, request.auth.accessible_functions)

    serializer = InputSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    title = serializer.validated_data.get("title")
    provider_name = serializer.validated_data.get("provider")
    arguments = serializer.validated_data.get("arguments")
    function_size_value = serializer.validated_data.get("function_size")

    config_data = None
    if serializer.validated_data.get("config"):
        config_serializer = JobConfigSerializer(data=serializer.validated_data["config"])
        config_serializer.is_valid(raise_exception=True)
        config_data = dict(config_serializer.validated_data)

    channel = Channel.IBM_QUANTUM_PLATFORM
    token = ""
    instance = None
    account_id = None
    plan_id = None
    subscription_id = None
    if request.auth:
        channel = request.auth.channel
        token = request.auth.token.decode()
        instance = request.auth.instance
        account_id = request.auth.account_id
        plan_id = request.auth.plan_id
        subscription_id = request.auth.subscription_id

    carrier = {}
    TraceContextTextMapPropagator().inject(carrier)

    logger.info(
        "[programs-run] user_id=%s title=%s provider=%s accessible_functions=%s",
        user.id,
        title,
        provider_name,
        accessible_functions,
    )

    job = RunFunctionUseCase().execute(
        user,
        accessible_functions,
        RunFunctionInput(
            title=title,
            provider_name=provider_name,
            arguments=arguments,
            config_data=config_data,
            function_size=function_size_value,
            channel=channel,
            token=token,
            instance=instance,
            account_id=account_id,
            plan_id=plan_id,
            subscription_id=subscription_id,
            carrier=carrier,
        ),
    )
    logger.info("[programs-run] user_id=%s job_id=%s | Job queued ok", user.id, job.id)
    data = OutputSerializer(job).data

    # A run can raise more than one warning (a Ray function that is also on a blocked resource), so
    # they are collected and joined rather than one overwriting the other. Deprecation comes first.
    # Each warning is a self-contained sentence ending in a period, so they are joined with a plain
    # space (one sentence after another); a comma would leave a period next to it ("...runner.").
    warnings = []
    if job.runner == Program.RAY:
        warnings.append(RAY_DEPRECATION_WARNING_PROVIDER if job.program.provider_id else RAY_DEPRECATION_WARNING_CUSTOM)
        logger.warning(
            "[programs-run] user_id=%s job_id=%s program=%s | Ray function run on a deprecated platform",
            user.id,
            job.id,
            job.program.title,
        )
    if BlockedCloudResource.blocks(account_id, plan_id, subscription_id, _region(instance)) or BlockedInstance.blocks(
        instance
    ):
        warnings.append(BLOCKED_RESOURCE_WARNING)
    if warnings:
        data["warning"] = " ".join(warnings)
    return Response(data)
