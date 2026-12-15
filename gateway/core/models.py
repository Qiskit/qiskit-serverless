"""Models."""

# pylint: disable=too-many-lines

import logging
import operator
import uuid
from datetime import datetime
from enum import StrEnum
from functools import reduce

from concurrency.fields import IntegerVersionField
from django.contrib.auth.models import Group
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator
from django.db import models
from django.db.models import F, Value
from django.db.models.functions import Coalesce, Now
from django.utils import timezone
from django_prometheus.models import ExportModelOperationsMixin

from core.config_key import ConfigKey
from core.domain.business_models import BusinessModel
from core.domain.crn import region_crn_regex
from core.domain.function_sizes import VALID_SIZES as FUNCTION_SIZE_VALID_SIZES
from core.domain.subsidized_license_mapping import licensed_job_from_db
from core.model_managers.code_engine_projects import CodeEngineProjectQuerySet
from core.model_managers.compute_profiles import ComputeProfileQuerySet
from core.model_managers.function_sizes import FunctionSizeQuerySet
from core.model_managers.functions import FunctionsQuerySet
from core.model_managers.job_events import JobEventQuerySet
from core.model_managers.jobs import UNASSIGNED_PROJECT, JobQuerySet
from core.model_managers.providers import ProviderQuerySet

logger = logging.getLogger("core.models")

VIEW_PROGRAM_PERMISSION = "view_program"
RUN_PROGRAM_PERMISSION = "run_program"

# Platform permissions (Runtime API instances access client)
PLATFORM_PERMISSION_READ = "function.read"  # see function in catalog and retrieve its metadata
PLATFORM_PERMISSION_RUN = "function.run"  # execute a new job of this function
PLATFORM_PERMISSION_USER_FILES_READ = "function-files.read"  # list and download files in user space
PLATFORM_PERMISSION_USER_FILES_WRITE = "function-files.write"  # upload and delete files in user space
# Provider admin permissions
PLATFORM_PERMISSION_WRITE = "function.write"  # create or update this function's code
PLATFORM_PERMISSION_JOBS_READ = "function-job.read"  # list or retrieve jobs from this function (non-author access)
PLATFORM_PERMISSION_PROVIDER_LOGS = "function-provider-logs.read"  # read provider-side logs of jobs from this function
PLATFORM_PERMISSION_PROVIDER_FILES_READ = "function-provider-files.read"  # list and download files in provider space
PLATFORM_PERMISSION_PROVIDER_FILES_WRITE = "function-provider-files.write"  # upload and delete files in provider space
# Custom function permissions (user-owned, no provider)
PLATFORM_PERMISSION_CUSTOM_WRITE = "function-custom.write"  # create or update a custom function
PLATFORM_PERMISSION_CUSTOM_RUN = "function-custom.run"  # execute a custom function


def get_upload_path(instance, filename):
    """Returns save path for artifacts."""
    return f"{instance.author.username}/{instance.id}/{filename}"


DEFAULT_PROGRAM_ENTRYPOINT = "main.py"


class JobConfig(models.Model):
    """Job Configuration model."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)

    auto_scaling = models.BooleanField(default=False, null=True)
    workers = models.IntegerField(
        null=True,
    )
    min_workers = models.IntegerField(
        null=True,
    )
    max_workers = models.IntegerField(
        null=True,
    )

    class Meta:
        app_label = "api"

    def __str__(self):
        return f"{self.id}"


class Provider(models.Model):
    """Provider model."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)
    updated = models.DateTimeField(auto_now=True, null=True)

    name = models.CharField(max_length=255, db_index=True, unique=True)
    readable_name = models.CharField(max_length=255, null=True, blank=True, default=None)
    url = models.TextField(null=True, blank=True, default=None)
    icon_url = models.TextField(null=True, blank=True, default=None)
    registry = models.CharField(max_length=255, null=True, blank=True, default=None)
    admin_groups = models.ManyToManyField(Group)

    code_engine_project = models.ForeignKey(
        "CodeEngineProject",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="providers",
        help_text="Code Engine project this provider's Fleets functions run in; empty for the shared default project",
    )

    objects = ProviderQuerySet.as_manager()

    class Meta:
        app_label = "api"

    def __str__(self):
        return f"{self.name}"

    def clean(self):
        """Keep a provider off the shared default project, which only takes custom functions without one."""
        super().clean()
        if self.code_engine_project and self.code_engine_project.project_name == settings.CE_DEFAULT_PROJECT_NAME:
            raise ValidationError(
                {"code_engine_project": "This is the shared default project. A provider needs its own project."}
            )


class Program(ExportModelOperationsMixin("program"), models.Model):
    """Program model."""

    GENERIC = "GENERIC"
    APPLICATION = "APPLICATION"
    CIRCUIT = "CIRCUIT"
    PROGRAM_TYPES = [
        (GENERIC, "Generic"),
        (APPLICATION, "Application"),
        (CIRCUIT, "Circuit"),
    ]

    # Runner types
    RAY = "ray"
    FLEETS = "fleets"
    RUNNER_CHOICES = [
        (RAY, "Ray"),
        (FLEETS, "Fleets"),
    ]

    DEFAULT_DISABLED_MESSAGE = "IBM has temporarily disabled access to this function"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)

    title = models.CharField(max_length=255, db_index=True)
    readable_title = models.CharField(max_length=255, null=True, blank=True, default=None)

    disabled = models.BooleanField(default=False, null=False)
    disabled_message = models.TextField(default=DEFAULT_DISABLED_MESSAGE, null=True, blank=True)
    type = models.CharField(
        max_length=20,
        choices=PROGRAM_TYPES,
        default=GENERIC,
    )
    description = models.TextField(null=True, blank=True)
    version = models.TextField(null=True, blank=True, default=None)
    documentation_url = models.TextField(null=True, blank=True, default=None)
    additional_info = models.TextField(null=True, blank=True, default="{}")

    entrypoint = models.CharField(max_length=255, default=DEFAULT_PROGRAM_ENTRYPOINT)
    artifact = models.FileField(
        upload_to=get_upload_path,
        null=True,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["tar"])],
    )
    image = models.CharField(max_length=511, null=True, blank=True)
    env_vars = models.TextField(null=False, blank=True, default="{}")
    dependencies = models.TextField(null=False, blank=True, default="[]")
    arguments_schema = models.TextField(null=True, blank=True, default="{}")

    runner = models.CharField(
        max_length=20, choices=RUNNER_CHOICES, default=FLEETS, help_text="Execution backend for this program"
    )

    gpu = models.BooleanField(
        default=False,
        db_default=False,
        null=False,
        help_text=(
            "Whether this program should run on GPU nodes. "
            "Applies only to the Ray runner; ignored by the Fleets runner."
        ),
    )
    default_size = models.ForeignKey(
        to="FunctionSize",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="default_for_functions",
        help_text="Size used when a run request omits an explicit size. Must belong to this same function.",
    )

    instances = models.ManyToManyField(Group, blank=True, related_name="program_instances")
    trial_instances = models.ManyToManyField(Group, blank=True, related_name="program_trial_instances")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
    )
    provider = models.ForeignKey(
        to=Provider,
        on_delete=models.SET_NULL,
        default=None,
        null=True,
        blank=True,
    )
    code_engine_project = models.ForeignKey(
        "CodeEngineProject",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Code Engine project for Fleets runner programs",
    )

    objects: FunctionsQuerySet = FunctionsQuerySet.as_manager()

    class Meta:
        app_label = "api"
        permissions = ((RUN_PROGRAM_PERMISSION, "Can run function"),)
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "title"],
                condition=models.Q(provider__isnull=False),
                name="unique_provider_title",
            ),
            models.UniqueConstraint(
                fields=["author", "title"],
                condition=models.Q(provider__isnull=True),
                name="unique_author_title_no_provider",
            ),
        ]

    def __str__(self):
        if self.provider:
            return f"{self.provider.name}/{self.title}"
        return f"{self.title}"

    def clean(self):
        """Validate that ``default_size`` belongs to this function.

        The rule spans two tables (``program.id`` vs ``function_size.function_id``),
        so it cannot be expressed as a row-local database CHECK constraint.
        """
        super().clean()
        if self.default_size_id and self.default_size.function_id != self.id:
            raise ValidationError({"default_size": "default_size must be a FunctionSize belonging to this function."})


class ProgramHistory(models.Model):
    """
    Program History model.
    Every record in this table is an action to add or remove an instance from a program.
    """

    ADD = "ADD"
    REMOVE = "REMOVE"
    ACTIONS = [
        (ADD, "Add"),
        (REMOVE, "Remove"),
    ]

    PROGRAM_FIELD_INSTANCES = "instances"
    PROGRAM_FIELD_TRIAL_INSTANCES = "trial_instances"
    FIELD_NAMES = [
        (PROGRAM_FIELD_INSTANCES, PROGRAM_FIELD_INSTANCES),
        (PROGRAM_FIELD_TRIAL_INSTANCES, PROGRAM_FIELD_TRIAL_INSTANCES),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    program = models.ForeignKey(Program, on_delete=models.CASCADE)
    action = models.CharField(max_length=255, choices=ACTIONS)
    field_name = models.CharField(max_length=255, choices=FIELD_NAMES)
    entity = models.CharField(max_length=255)
    entity_id = models.CharField(max_length=255)
    description = models.CharField(max_length=255, null=True)
    changed = models.DateTimeField(auto_now_add=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    class Meta:
        app_label = "api"


class ComputeResource(models.Model):
    """Compute resource model."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True)

    title = models.CharField(max_length=100, blank=False, null=False)
    host = models.CharField(max_length=100, blank=False, null=False)

    active = models.BooleanField(default=True, null=True)

    owner = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        default=None,
        null=True,
        blank=True,
    )

    gpu = models.BooleanField(default=False, null=False)

    class Meta:
        app_label = "api"

    def __str__(self):
        return self.title


class CodeEngineProject(models.Model):
    """
    Code Engine Project configuration.

    Represents an IBM Code Engine project with all its associated resources:
    - Region and resource group
    - VPC networking (subnet pool)
    - Persistent Data Stores (PDS)
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    # Code Engine identifiers (we could save one or both)
    project_id = models.CharField(max_length=255, help_text="IBM Code Engine project UUID")
    project_name = models.CharField(max_length=255, help_text="Code Engine project name in IBM Cloud")

    # Location and ownership
    region = models.CharField(max_length=50, help_text="IBM Cloud region (e.g., us-east, eu-de)")
    resource_group_id = models.CharField(max_length=255, help_text="IBM Cloud resource group ID")

    # Networking
    subnet_pool_id = models.CharField(max_length=255, help_text="Subnet pool ID for fleet networking")
    zone = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        unique=True,
        help_text="[DEPRECATED] Kept for rollback compatibility — not used by current code",
    )

    # Storage and state management
    pds_name_state = models.CharField(max_length=255, help_text="Persistent Data Store name for task state")

    pds_name_users = models.CharField(max_length=255, help_text="Persistent Data Store name for users")

    pds_name_providers = models.CharField(max_length=255, help_text="Persistent Data Store name for providers")

    # COS (Cloud Object Storage) configuration for logging
    # Three separate buckets corresponding to the three PDS stores
    cos_bucket_task_store_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="COS bucket name for task store (corresponds to pds_name_state)",
    )
    cos_bucket_user_data_name = models.CharField(
        max_length=255, null=True, blank=True, help_text="COS bucket name for user data (corresponds to pds_name_users)"
    )
    cos_bucket_provider_data_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="COS bucket name for provider data (corresponds to pds_name_providers)",
    )
    cos_instance_name = models.CharField(max_length=255, null=True, blank=True, help_text="COS instance name")
    cos_key_name = models.CharField(
        max_length=255, null=True, blank=True, help_text="COS HMAC key name for authentication"
    )

    # Legacy field - kept for backward compatibility, can be removed in future
    cos_bucket_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="[DEPRECATED] Legacy single bucket field - use cos_bucket_task_store_name instead",
    )

    # Status and ownership
    active = models.BooleanField(default=True, help_text="Whether this project is available for job execution")

    objects: CodeEngineProjectQuerySet = CodeEngineProjectQuerySet.as_manager()

    class Meta:
        app_label = "api"

    def __str__(self):
        return f"{self.project_name} ({self.region})"


class ComputeProfile(models.Model):
    """Compute profile model.

    Maps a Code Engine compute profile to a specific CPU/GPU/memory allocation
    (driving the classical cost we pay CE and the GPU submission payload for
    Performance tiers). In billing, the profile identifies the classical time
    rate (``classical_time_<compute_profile>``).
    """

    compute_profile_id = models.CharField(
        max_length=255,
        primary_key=True,
        help_text="Code Engine compute profile identifier (e.g., 24x120x1l40)",
    )
    created = models.DateTimeField(auto_now_add=True, editable=False)
    updated = models.DateTimeField(auto_now=True, null=True)

    name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Human-readable display name / tag for the profile (e.g., the size class label)",
    )
    cpu = models.CharField(max_length=64, help_text="Number of vCPUs (e.g., 24)")
    gpu = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        default=None,
        help_text="GPU allocation as count + model (e.g., 1l40s); null when the profile has no GPUs",
    )
    memory = models.CharField(max_length=64, help_text="Memory in GB (e.g., 120)")

    objects: ComputeProfileQuerySet = ComputeProfileQuerySet.as_manager()

    class Meta:
        app_label = "api"

    def __str__(self):
        return self.compute_profile_id


def _uppercase_function_size(size, field_names):
    """Uppercase a just-read FunctionSize row's function_size, in place."""
    if "function_size" in field_names and size.function_size:
        size.function_size = size.function_size.upper()
    return size


class FunctionSize(models.Model):
    """Function size model.

    A ``(function, function_size)`` row identifies the license fee rate
    (billing looks up ``license_fee_<function>_<size>`` in its metric table)
    and carries the ``compute_profile`` used.

    ``function_size`` is always uppercase: ``save()`` uppercases on write, ``from_db()`` on read,
    mirroring ``Job.from_db()``'s own legacy-value translation. No migration rewrites pre-existing
    rows -- a raw queryset read (``.values_list()``, ``.filter(function_size=...)``) sees whatever
    is actually stored, which is why ``FunctionSizeQuerySet.get_function_size()`` matches
    case-insensitively instead of relying on that.
    """

    VALID_SIZES: tuple[str, ...] = FUNCTION_SIZE_VALID_SIZES

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)
    updated = models.DateTimeField(auto_now=True, null=True)

    function = models.ForeignKey(
        to=Program,
        on_delete=models.CASCADE,
        related_name="function_sizes",
    )
    function_size = models.CharField(
        max_length=64,
        choices=[(size, size) for size in VALID_SIZES],
    )
    compute_profile = models.ForeignKey(
        to=ComputeProfile,
        on_delete=models.PROTECT,
        related_name="function_sizes",
    )

    objects: FunctionSizeQuerySet = FunctionSizeQuerySet.as_manager()

    class Meta:
        app_label = "api"
        constraints = [
            models.UniqueConstraint(
                fields=["function", "function_size"],
                name="unique_function_size",
            ),
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        """Read a size row, uppercasing function_size regardless of what is actually stored."""
        return _uppercase_function_size(super().from_db(db, field_names, values), field_names)

    def save(self, *args, **kwargs):
        """Uppercase function_size before every write, whatever case the caller used."""
        if self.function_size:
            self.function_size = self.function_size.upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.function} ({self.function_size})"


class BlockedCloudResource(models.Model):
    """Blocked cloud resource model.

    Mirrors the upstream billing-service's blocked account/plan/subscription set.
    A row is a blocking rule at whatever scope its populated fields describe;
    row identity comes from id, never from a business column. The three columns
    are nullable so that narrower rule shapes (e.g., account-only) can be added
    later without a migration.

    Each limit billing-service enforces blocks on its own, and the Event Streams region it was
    reported from is kept with it: a resource can have one row per reason and region, an unblock
    removes only its own row, and any row left still blocks the resource.
    """

    # Reasons, one per billing-service topic
    TOTAL = "total"
    NON_QUANTUM = "non_quantum"
    REASONS = [
        (TOTAL, "Total"),
        (NON_QUANTUM, "Non-quantum"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)
    updated = models.DateTimeField(auto_now=True, null=True)

    account = models.CharField(max_length=255, null=True, blank=True, default=None)
    plan = models.CharField(max_length=255, null=True, blank=True, default=None)
    subscription = models.CharField(max_length=255, null=True, blank=True, default=None)
    reason = models.CharField(max_length=20, choices=REASONS, help_text="Which limit blocked the resource")
    region = models.CharField(max_length=50, help_text="Event Streams region that reported the block")

    class Meta:
        app_label = "api"
        constraints = [
            # Over the coalesced columns rather than the columns themselves, so a NULL counts as
            # equal to another NULL: a plain unique constraint lets (acc, NULL, NULL) repeat, and
            # nulls_distinct=False is dropped altogether on SQLite and on PostgreSQL < 15.
            # Empty strings are stored as NULL, so coalescing to "" conflates nothing.
            models.UniqueConstraint(
                Coalesce("account", Value("")),
                Coalesce("plan", Value("")),
                Coalesce("subscription", Value("")),
                F("reason"),
                F("region"),
                name="unique_blocked_resource",
            ),
            models.CheckConstraint(
                condition=models.Q(account__isnull=False)
                | models.Q(plan__isnull=False)
                | models.Q(subscription__isnull=False),
                name="blocked_resource_has_a_scope",
            ),
        ]

    def __str__(self):
        parts = []
        if self.account:
            parts.append(f"account={self.account}")
        if self.plan:
            parts.append(f"plan={self.plan}")
        if self.subscription:
            parts.append(f"subscription={self.subscription}")
        parts.append(f"reason={self.reason}")
        parts.append(f"region={self.region}")
        return f"BlockedCloudResource({', '.join(parts)})"

    @classmethod
    def blocks(cls, account: str | None, plan: str | None, subscription: str | None, region: str | None) -> bool:
        """Whether a row matches exactly this account, plan and subscription. NULL only matches NULL.

        With regional matching on, the row's region must also be this one. Always False while blocked resources
        are not enforced.
        """
        if not Config.get_bool(ConfigKey.BLOCKED_JOBS_STOP_ENABLED):
            return False
        rows = cls.objects.filter(account=account, plan=plan, subscription=subscription)
        if Config.get_bool(ConfigKey.BLOCKED_RESOURCES_REGIONAL):
            rows = rows.filter(region=region)
        return rows.exists()

    @classmethod
    def blocked_jobs_filter(cls) -> models.Q | None:
        """A Job filter matching the jobs blocks() would block, or None when nothing is blocked.

        Always None while blocked resources are not enforced.
        """
        if not Config.get_bool(ConfigKey.BLOCKED_JOBS_STOP_ENABLED):
            return None
        # distinct: a resource blocked for more than one reason (or region, when regions are not compared) has a
        # row for each
        if Config.get_bool(ConfigKey.BLOCKED_RESOURCES_REGIONAL):
            rows = cls.objects.values_list("account", "plan", "subscription", "region").distinct()
            # A job has no region column: it is the instance CRN's region
            jobs = [
                models.Q(
                    account_id=account,
                    plan_id=plan,
                    subscription_id=sub,
                    instance_crn__regex=region_crn_regex(region),
                )
                for account, plan, sub, region in rows
            ]
        else:
            rows = cls.objects.values_list("account", "plan", "subscription").distinct()
            jobs = [models.Q(account_id=account, plan_id=plan, subscription_id=sub) for account, plan, sub in rows]
        return reduce(operator.or_, jobs) if jobs else None


class BlockedInstance(models.Model):
    """An instance billing-service blocked for exceeding its total allocation.

    Mirrors the blocked-instances topic. A job matches by its exact instance CRN, which already
    carries the region.
    """

    # The reason of the topic that blocks instances; not stored, an instance is only blocked for its total allocation
    TOTAL = "total_instance"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)
    updated = models.DateTimeField(auto_now=True, null=True)

    instance_crn = models.CharField(max_length=255, unique=True)

    class Meta:
        app_label = "api"

    def __str__(self):
        return f"BlockedInstance({self.instance_crn})"

    @classmethod
    def blocks(cls, instance_crn: str | None) -> bool:
        """Whether this instance is blocked. Always False while blocked resources are not enforced."""
        if instance_crn is None or not Config.get_bool(ConfigKey.BLOCKED_JOBS_STOP_ENABLED):
            return False
        return cls.objects.filter(instance_crn=instance_crn).exists()

    @classmethod
    def blocked_jobs_filter(cls) -> models.Q | None:
        """A Job filter matching the jobs of a blocked instance, or None when nothing is blocked or not enforced."""
        if not Config.get_bool(ConfigKey.BLOCKED_JOBS_STOP_ENABLED):
            return None
        crns = list(cls.objects.values_list("instance_crn", flat=True))
        return models.Q(instance_crn__in=crns) if crns else None


def blocked_jobs_filter() -> models.Q | None:
    """A Job filter matching the jobs of a blocked account, plan, subscription or instance, or None when none is."""
    filters = [q for q in (BlockedCloudResource.blocked_jobs_filter(), BlockedInstance.blocked_jobs_filter()) if q]
    return reduce(operator.or_, filters) if filters else None


class Job(models.Model):
    """Job model."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    QUEUED = "QUEUED"
    JOB_STATUSES = [
        (PENDING, "Pending"),
        (RUNNING, "Running"),
        (STOPPING, "Stopping"),
        (STOPPED, "Stopped"),
        (SUCCEEDED, "Succeeded"),
        (QUEUED, "Queued"),
        (FAILED, "Failed"),
    ]

    # RUNNING statuses
    MAPPING = "MAPPING"
    OPTIMIZING_HARDWARE = "OPTIMIZING_HARDWARE"
    WAITING_QPU = "WAITING_QPU"
    EXECUTING_QPU = "EXECUTING_QPU"
    POST_PROCESSING = "POST_PROCESSING"

    TERMINAL_STATUSES = [SUCCEEDED, FAILED, STOPPED]
    # ACTIVE_STATUSES is the exact complement of TERMINAL_STATUSES
    # RUNNING_STATUSES is the subset of ACTIVE_STATUSES where the engine is holding capacity
    RUNNING_STATUSES = [RUNNING, PENDING, STOPPING]
    ACTIVE_STATUSES = [QUEUED, PENDING, RUNNING, STOPPING]

    RUNNING_SUB_STATUSES = [
        MAPPING,
        OPTIMIZING_HARDWARE,
        WAITING_QPU,
        EXECUTING_QPU,
        POST_PROCESSING,
    ]

    SUB_STATUSES = [
        (MAPPING, "Mapping"),
        (OPTIMIZING_HARDWARE, "Optimizing for hardware"),
        (WAITING_QPU, "Waiting for QPU"),
        (EXECUTING_QPU, "Executing in QPU"),
        (POST_PROCESSING, "Post-processing"),
    ]

    BUSINESS_MODELS = [
        (BusinessModel.TRIAL, "Trial"),
        (BusinessModel.LICENSED, "Licensed"),
        (BusinessModel.CONSUMPTION, "Consumption"),
    ]

    # How the job's size/compute profile was determined at creation time. The
    # size is the source of truth (size -> compute profile; the reverse is not
    # unique), so provenance is captured here rather than inferred from the
    # stored compute profile.
    SIZE_SOURCE_REQUESTED = "REQUESTED"  # user asked for this size
    SIZE_SOURCE_DEFAULT_SIZE = "DEFAULT_SIZE"  # function's default_size filled in
    # No longer produced by RunFunctionUseCase (a Fleets function with no default_size
    # is now rejected instead of falling back to this): kept only so existing Job rows
    # stay readable. Candidate for deprecation/removal once none remain.
    SIZE_SOURCE_SETTINGS_DEFAULT = "SETTINGS_DEFAULT"  # deployment-wide default profile
    SIZE_SOURCE_NONE = "NONE"  # sizing not applicable (Ray / non-Fleets)
    SIZE_SOURCES = [
        (SIZE_SOURCE_REQUESTED, "Requested by user"),
        (SIZE_SOURCE_DEFAULT_SIZE, "Function default size"),
        (SIZE_SOURCE_SETTINGS_DEFAULT, "Deployment default profile"),
        (SIZE_SOURCE_NONE, "Not applicable"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)
    updated = models.DateTimeField(auto_now=True, null=True)

    arguments = models.TextField(null=False, blank=True, default="{}")
    env_vars = models.TextField(null=False, blank=True, default="{}")
    gpu = models.BooleanField(default=False, null=False)
    filler = models.BooleanField(
        default=False,
        db_default=False,
        null=False,
        help_text="True when this job was created by the filler-jobs balancer to occupy idle GPU "
        "capacity, instead of coming from a real user request.",
    )
    logs = models.TextField(default="No logs yet.")
    runner = models.CharField(
        max_length=20,
        choices=Program.RUNNER_CHOICES,
        default=Program.FLEETS,
        help_text="Execution backend: ray or fleets",
    )
    ray_job_id = models.CharField(max_length=255, null=True, blank=True)
    fleet_id = models.CharField(max_length=255, null=True, blank=True, help_text="Code Engine fleet ID")
    fleet_deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the fleet delete was accepted",
    )
    result = models.TextField(null=True, blank=True)
    status = models.CharField(
        max_length=10,
        choices=JOB_STATUSES,
        default=QUEUED,
    )
    sub_status = models.CharField(max_length=255, choices=SUB_STATUSES, default=None, null=True, blank=True)
    trial = models.BooleanField(default=False, null=False)
    business_model = models.CharField(max_length=50, choices=BUSINESS_MODELS, default=BusinessModel.LICENSED)
    version = IntegerVersionField()

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
    )
    compute_resource = models.ForeignKey(
        ComputeResource, on_delete=models.SET_NULL, null=True, blank=True, help_text="Ray cluster (for Ray runner)"
    )
    code_engine_project = models.ForeignKey(
        CodeEngineProject,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="[DEPRECATED] Kept for rollback compatibility — use program.code_engine_project instead",
    )
    config = models.ForeignKey(
        to=JobConfig,
        on_delete=models.CASCADE,
        default=None,
        null=True,
        blank=True,
    )
    program = models.ForeignKey(to=Program, on_delete=models.SET_NULL, null=True)
    # The column keeps its pre-rename name: renaming it would break the pods still running the
    # previous release during a rolling deploy.
    compute_profile = models.ForeignKey(
        to=ComputeProfile,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="jobs",
        db_column="compute_profile_fk_id",
        help_text=(
            "Compute profile used by the job, captured at creation time so the "
            "historical compute profile is preserved even if the profile changes later."
        ),
    )
    size_source = models.CharField(
        max_length=32,
        choices=SIZE_SOURCES,
        default=SIZE_SOURCE_NONE,
        help_text="How the job's size/compute profile was determined (requested, defaulted, legacy, or N/A).",
    )
    function_size = models.ForeignKey(
        to="FunctionSize",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="jobs",
        help_text=(
            "Live link to the catalog size row the job resolved to at creation. The row can be renamed "
            "or deleted later, so this is not a record of the size the job ran with: read "
            "function_size_name for that. Null when sized by the deployment default profile, a non-Fleets "
            "runner, or once the row is deleted."
        ),
    )
    function_size_name = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text=(
            "Size label the job ran with, captured at creation time and never changed, so it survives a "
            "rename or delete of the function_size row. Null when run by a non-Fleets runner or sized by the "
            "deployment default profile. A job created by a pod that predates this field (during a rollout) "
            "has it null while function_size is set: readers use Job.size_label, which falls back to the "
            "function_size row."
        ),
    )

    account_id = models.CharField(max_length=255, null=True, blank=True)
    instance_crn = models.CharField(max_length=255, null=True, blank=True)
    plan_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="IBM Cloud resource plan ID of the instance, captured at job creation time",
    )
    subscription_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="IBM Cloud subscription ID of the instance, captured at job creation time",
    )
    running_started_at = models.DateTimeField(null=True, blank=True)
    ce_project_name = models.CharField(
        max_length=255, null=True, blank=True, help_text="CE project name at execution time"
    )
    ce_region = models.CharField(max_length=50, null=True, blank=True, help_text="CE region at execution time")
    ce_project_id = models.CharField(max_length=255, null=True, blank=True, help_text="CE project id at execution time")

    objects: JobQuerySet = JobQuerySet.as_manager()

    class Meta:
        app_label = "api"
        indexes = [
            # The filler-jobs balancer lists running filler jobs oldest-first once
            # per scheduler loop. api_job is the fastest-growing table here and only
            # a handful of rows are filler jobs, so a partial index keeps that off a
            # sequential scan at almost no storage cost. It is keyed on created, not
            # on filler: the partial predicate already selects the filler rows, and
            # created is what serves the ordering.
            models.Index(fields=["created"], condition=models.Q(filler=True), name="job_filler_true_idx"),
            # Backs the admin changelist search by fleet_id.
            models.Index(fields=["fleet_id"], name="job_fleet_id_idx"),
            # Backs the retention scan in FreeFleetsResources. The condition is JobQuerySet.held_fleets.
            models.Index(
                fields=["updated"],
                condition=models.Q(fleet_deleted_at__isnull=True, fleet_id__isnull=False, runner=Program.FLEETS),
                name="job_fleet_undeleted_idx",
            ),
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        """Read a job row, translating the old business model name (temporary)."""
        return licensed_job_from_db(super().from_db(db, field_names, values), field_names)

    def __str__(self):
        return f"<Job {self.id} | {self.status}>"

    def in_terminal_state(self):
        """Returns true if job is in terminal state."""
        return self.status in self.TERMINAL_STATUSES

    @property
    def size_label(self) -> str | None:
        """The size the job ran with, uppercase, or None when no size applies.

        Reads the snapshot (``function_size_name``). A job created by a pod that predates the snapshot has none, so
        it falls back to the live ``function_size`` row's label.
        """
        label = self.function_size_name
        if not label and self.function_size is not None:
            label = self.function_size.function_size
        return label.upper() if label else None

    @property
    def first_running_at(self) -> datetime | None:
        """When the job first reached RUNNING, or None if it never did. Needs ``with_event_times()``."""
        return self._event_time("_first_running_at")

    def _event_time(self, annotation: str) -> datetime | None:
        """Read an annotation from ``with_event_times()``, raising when the queryset did not load it."""
        if annotation not in self.__dict__:
            raise RuntimeError(f"Job {self.id}: load the job with JobQuerySet.with_event_times() to read {annotation}")
        return self.__dict__[annotation]

    def save_direct(self, fields: list[str]) -> None:
        """Persist selected fields bypassing optimistic-locking validation.

        Django-concurrency raises RecordModifiedError when job.save() is called
        and the DB version differs from the instance version (another writer got
        there first). save_direct uses a raw queryset UPDATE to skip that check.

        version is still incremented so any other code that calls job.save()
        later will correctly detect the update and retry rather than silently
        overwriting it.

        refresh_from_db is required afterwards to bring the instance version
        in sync with the value that was actually written to the DB, so
        subsequent saves from this same instance don't conflict with themselves.

        updated is stamped here because auto_now only fires on Model.save(), and
        skipping save() is the whole point of this method. Without it the column
        would keep the value it got when the row was created.
        """
        update_kwargs = {field: getattr(self, field) for field in fields}
        update_kwargs.setdefault("updated", timezone.now())
        self.updated = update_kwargs["updated"]
        update_kwargs["version"] = F("version") + 1
        Job.objects.filter(pk=self.id).update(**update_kwargs)
        self.refresh_from_db(fields=["version"])

    @property
    def fleet_project(self) -> str:
        """The project this job's fleet counts under in the fleet metrics."""
        return self.ce_project_name or UNASSIGNED_PROJECT

    @property
    def fleet_region(self) -> str | None:
        """The region this job's fleet lives in: its own snapshot, or its program's project."""
        if self.ce_region:
            return self.ce_region
        project = self.program.code_engine_project if self.program_id else None
        return project.region if project else None

    def update_fields(self, fields_map: dict) -> None:
        """Persist an explicit field map bypassing optimistic-locking validation.

        Like save_direct, but the caller provides values directly instead of
        reading them from the instance. Also updates the instance attributes so
        the in-memory object stays consistent with the DB.

        updated is stamped for the same reason it is in save_direct, and a caller
        that passes it explicitly wins.
        """
        fields_map = {"updated": timezone.now(), **fields_map}
        for field, value in fields_map.items():
            setattr(self, field, value)
        update_kwargs = dict(fields_map)
        update_kwargs["version"] = F("version") + 1
        Job.objects.filter(pk=self.id).update(**update_kwargs)
        self.refresh_from_db(fields=["version"])


class RuntimeJob(models.Model):
    """Runtime Job model."""

    job = models.ForeignKey(
        to=Job,
        on_delete=models.SET_NULL,
        default=None,
        null=True,
        blank=True,
        related_name="runtime_jobs",
    )
    runtime_job = models.CharField(primary_key=True, max_length=100, blank=False, null=False)
    runtime_session = models.CharField(max_length=100, blank=True, null=True, default=None)

    class Meta:
        app_label = "api"


class JobEvent(models.Model):
    """Events history for jobs."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        to=Job,
        on_delete=models.SET_NULL,
        default=None,
        null=True,
        blank=True,
        related_name="job_events",
    )
    event_type = models.CharField(max_length=100, blank=False, null=False)
    origin = models.CharField(max_length=100, blank=False, null=False)
    context = models.CharField(max_length=100, blank=False, null=False)
    created = models.DateTimeField(auto_now_add=True, null=True)
    data = models.JSONField(default=dict, blank=False, null=False)

    objects: JobEventQuerySet = JobEventQuerySet.as_manager()

    class Meta:
        app_label = "api"
        ordering = ("-created",)


class OutboxChannel(StrEnum):
    """The channels a row in the Outbox table can be sent on: the two billing facts published via Kafka, and
    the final status of a job mirrored to the Runtime API. See Outbox.channel below for what adding a member
    here costs."""

    LICENSE_FEE = "billing_license_fee"
    JOB_USAGE = "billing_job_usage"
    WORKLOAD = "workload"


class Outbox(models.Model):
    """A message waiting to be delivered best-effort, in a deferred way. One row per pending
    message, not per job: a job can have zero, one, or several rows at once, each with its own
    payload and channel, deleted independently once its own send succeeds.

    `channel` says how to send it (see OutboxChannel). `choices=` is a Django admin/forms hint,
    not a database constraint: `.objects.create(...)`, all the writer and drainer ever call, can
    still write any string. Adding a channel is a new OutboxChannel member plus the small
    migration that comes with it, since `choices=` is part of the field's tracked state.

    `payload` is the message exactly as it will be sent, built and frozen at the moment the fact
    it represents became true (see core/services/job_transitions.py and core/domain/billing_events.py). This
    table does not know what the payload means or how it was built, only that it needs to go out.
    """

    job = models.ForeignKey(
        to=Job,
        on_delete=models.CASCADE,
        help_text="Not used by delivery: the payload is self-contained. Kept only so a pending "
        "row can be found from its job (admin, debugging), without parsing the payload.",
    )
    channel = models.CharField(
        max_length=20, choices=[(c.value, c.name.replace("_", " ").title()) for c in OutboxChannel]
    )
    region = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Region of the instance CRN the message belongs to, or null when it has none. Delivery uses it "
        "only to pick the circuit breaker: a region that fails does not hold back the others.",
    )
    payload = models.JSONField()
    created = models.DateTimeField(auto_now_add=True)
    # The three of them also have a db_default: a pod still running the code from before they existed inserts rows
    # without them during a rolling deploy, and the NOT NULL column would reject that insert (and roll back the
    # job transition it belongs to) if the database had no default of its own.
    attempts = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text="How many times sending this row has failed. Delivery uses it to grow the wait between tries.",
    )
    next_attempt_at = models.DateTimeField(
        default=timezone.now,
        db_default=Now(),
        help_text="The row is not sent before this moment. A new row is due at once, and every failure moves it "
        "further away, so a row that always fails cannot keep the rows behind it from being sent.",
    )
    last_error = models.CharField(
        max_length=500,
        blank=True,
        default="",
        db_default="",
        help_text="Why the last attempt failed, only to find out what is wrong with a row that does not leave.",
    )
    unrecoverable = models.BooleanField(
        default=False,
        db_default=False,
        help_text="The destination will never take this row (it answered with a permanent error), so delivery skips "
        "it for good. It stays in the table with its last_error for someone to look at.",
    )

    class Meta:
        app_label = "api"
        indexes = [
            models.Index(fields=["channel", "created"], name="outbox_channel_created_idx"),
            models.Index(fields=["channel", "region", "created"], name="outbox_chan_reg_created_idx"),
        ]

    def __str__(self):
        return f"<Outbox id={self.id} job={self.job_id} channel={self.channel}>"


class WorkloadMirror(models.Model):
    """A job that was created in the Runtime API as a workload (see core/domain/workload_payload.py). Only these jobs
    get the later steps of the mirror: the Functions identifier in their container and the final status through the
    outbox. The row is written in the transaction that creates the job, right after the Runtime API took it, so the
    mirror flag only decides about new jobs and a job never ends up half mirrored if the flag changes. The row is
    deleted in the transaction that enqueues the final status, so the table only holds jobs still on their way. Deleting
    this table is all it takes to retire the mirror once it stays on for good."""

    job = models.OneToOneField(to=Job, on_delete=models.CASCADE, primary_key=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "api"

    def __str__(self):
        return f"<WorkloadMirror job={self.job_id}>"


class JobStoragePaths(models.Model):
    """Where the files of a Fleets job live in COS (see core/domain/storage_paths.py). Fleets jobs only: a Ray job
    never has a row, and its files are found as before, from its runner's own layout. The row is written in the
    transaction that creates the job, after its arguments are uploaded, and the container's mounts and every reader
    take the bucket and the key from it, so a later change to the layout or the bucket names only affects new jobs.
    The COS credentials come from the project the job saved at creation (``Job.ce_project_id`` and
    ``Job.ce_region``), not from this row. The names are copies, not foreign keys: the files stay where they are
    when the function or the project is changed or deleted, so the row must not depend on either. A job without
    one (created before this table, or by an old pod during a rollout) is read from today's layout until a data
    migration fills its row."""

    job = models.OneToOneField(to=Job, on_delete=models.CASCADE, primary_key=True, related_name="storage_paths")
    created = models.DateTimeField(auto_now_add=True)

    user_bucket = models.CharField(max_length=255)
    provider_bucket = models.CharField(max_length=255, null=True, blank=True)
    user_pds = models.CharField(max_length=255)
    provider_pds = models.CharField(max_length=255, null=True, blank=True)

    user_function_prefix = models.CharField(max_length=1024)
    user_job_prefix = models.CharField(max_length=1024)
    provider_function_prefix = models.CharField(max_length=1024, null=True, blank=True)
    provider_job_prefix = models.CharField(max_length=1024, null=True, blank=True)

    arguments_key = models.CharField(max_length=1024)
    results_key = models.CharField(max_length=1024)
    user_log_key = models.CharField(max_length=1024)
    provider_log_key = models.CharField(max_length=1024, null=True, blank=True)

    class Meta:
        app_label = "api"
        verbose_name_plural = "job storage paths"

    def __str__(self):
        return f"<JobStoragePaths job={self.job_id}>"


class GroupMetadata(models.Model):
    """
    This model will store metadata from different resources for Group
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, editable=False)

    # This field will store the account_id from IBM Cloud.
    account = models.CharField(max_length=255, blank=True, null=True, default=None)

    group = models.OneToOneField(Group, on_delete=models.CASCADE, related_name="metadata")

    class Meta:
        app_label = "api"

    def __str__(self):
        return f"{self.id}"


class Config(models.Model):
    """Dynamic configuration stored in database with caching."""

    name = models.CharField(max_length=255, unique=True, db_index=True)
    value = models.TextField()
    description = models.TextField(blank=True, null=True)
    created = models.DateTimeField(auto_now_add=True, editable=False)
    updated = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        app_label = "api"
        verbose_name = "Configuration"
        verbose_name_plural = "Config values"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} = {self.value}"

    @classmethod
    def _get_cache_key(cls, key: ConfigKey) -> str:
        return f"dynamic_config:{key.value}"

    @classmethod
    def add_defaults(cls):
        """Insert in the db the default values from the configuration keys defined in the ConfigKey enum."""
        for value in (k.value for k in ConfigKey):
            if value not in settings.DYNAMIC_CONFIG_DEFAULTS:
                raise KeyError(f"ConfigKey '{value}' not found in DYNAMIC_CONFIG_DEFAULTS. Add it to setting.py")

            config_entry = settings.DYNAMIC_CONFIG_DEFAULTS[value]
            if "default" not in config_entry or "description" not in config_entry:
                raise KeyError(f"Error in settings.DYNAMIC_CONFIG_DEFAULTS['{value}'] Missing default/description.")

            default = config_entry["default"]
            description = config_entry["description"]
            _, created = cls.objects.get_or_create(
                name=value,
                defaults={"value": default, "description": description},
            )
            if created:
                logger.info("[add_defaults] Registered new Config: %s = %s", value, default)

    @classmethod
    def set(cls, key: ConfigKey, value: str):
        """Changes a configuration value in DB and cache."""
        # A queryset UPDATE does not fire auto_now, so updated has to be stamped
        # by hand or the admin's "updated" column would never move.
        cls.objects.filter(name=key.value).update(value=value, updated=timezone.now())
        cache.set(cls._get_cache_key(key), value, settings.DYNAMIC_CONFIG_CACHE_TTL)

    @classmethod
    def get(cls, key: ConfigKey) -> str:
        """Get configuration value with caching. Raises KeyError if key was not registered."""
        cache_key = cls._get_cache_key(key)
        cached_value = cache.get(cache_key)

        if cached_value is not None:
            return cached_value

        try:
            config = cls.objects.get(name=key.value)
            cache.set(cache_key, config.value, settings.DYNAMIC_CONFIG_CACHE_TTL)
            return config.value
        except cls.DoesNotExist as exc:
            raise KeyError(f"Config '{key.value}' not found in db. Call add_defaults() before") from exc

    @classmethod
    def get_bool(cls, key: ConfigKey) -> bool:
        """Get configuration value as boolean."""
        value = cls.get(key)
        return value.lower() == "true"

    @classmethod
    def get_list(cls, key: ConfigKey) -> list[str]:
        """Get configuration value as string list."""
        value = cls.get(key)
        return [v.strip() for v in value.split(",")]

    @classmethod
    def get_int(cls, key: ConfigKey, default: int = 0) -> int:
        """Get configuration value as integer."""
        value = cls.get(key)
        try:
            return int(value)
        except ValueError:
            logger.warning("Config key '%s' has a non-integer value '%s'; using default %s", key.value, value, default)
            return default
