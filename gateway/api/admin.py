"""Admin module."""

# This module holds every ModelAdmin in the app and sits just over pylint's 1000-line cap.
# pylint: disable=too-many-lines

import json
import logging
import uuid
from dataclasses import fields as dataclass_fields
from datetime import datetime, timedelta

from django import forms
from django.contrib import admin, messages
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.models import Count, F, Q
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode
from django.utils.safestring import mark_safe
from django.urls import path, reverse
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.admin.views.main import PAGE_VAR

from api.domain.arguments_schema import (
    MAX_SCHEMA_LENGTH,
    UnsupportedSchemaError,
    check_uploaded_schema_in_isolation,
)
from api.domain.job_timeline import render_job_timeline
from api.domain.timeline_scope import (
    NEIGHBOUR_DEFAULT,
    NEIGHBOUR_MAX,
    NEIGHBOUR_STEP,
    WINDOW_LABELS,
    neighbour_scope,
    window_scope,
)
from api.domain.exceptions.invalid_arguments_exception import InvalidArgumentsException
from api.use_cases.programs.upload import no_ce_project_message
from api.use_cases.programs.validate_arguments import validate_arguments
from core.models import (
    BlockedCloudResource,
    BlockedInstance,
    CodeEngineProject,
    ComputeProfile,
    Config,
    FunctionSize,
    GroupMetadata,
    JobConfig,
    JobEvent,
    Provider,
    Program,
    ProgramHistory,
    ComputeResource,
    Job,
    JobStoragePaths,
    RuntimeJob,
)
from core.domain.exceptions.invalid_job_transition_exception import InvalidJobTransitionException
from core.model_managers.job_events import JobEventContext, JobEventOrigin, JobEventType
from core.services.job_transitions import JobTransitionService
from core.services.workload_best_effort_mirror import WorkloadInlineMirror
from core.services.runners import RunnerError, RunnerRetryableError
from core.services.storage.job_file_explorer import JobFileExplorer
from core.domain.storage_paths import StoragePaths

logger = logging.getLogger("gateway.admin")

STORAGE_PATH_FIELDS = [field.name for field in dataclass_fields(StoragePaths)]

# How many jobs the "Timeline" admin action can carry in the redirect query string
MAX_TIMELINE_JOBS = 200

# The admin home page is hit far more often than the Timeline page itself, so the recent-Fleets
# widget it embeds (query plus SVG build plus overlap detection) is cached for a short while
# instead of being rebuilt on every single load.
RECENT_TIMELINE_CACHE_KEY = "admin_dashboard_recent_fleets_timeline"
RECENT_TIMELINE_CACHE_TTL_SECONDS = 30


def get_dashboard_stats():
    """Return platform-wide stats for the admin dashboard.

    Filler jobs are counted separately: they are created by the scheduler to keep
    scarce GPU capacity busy, so mixing them into these figures would overstate
    how much of the platform users are asking for.
    """
    real_jobs = Job.objects.exclude(filler=True)
    total_jobs = real_jobs.count()

    status_rows = real_jobs.values("status").annotate(count=Count("id")).order_by("-count")
    jobs_by_status = [
        {
            "status": row["status"],
            "count": row["count"],
            "pct": round(row["count"] * 100 / total_jobs) if total_jobs else 0,
        }
        for row in status_rows
    ]

    provider_rows = real_jobs.values(name=F("program__provider__name")).annotate(count=Count("id")).order_by("-count")
    jobs_by_provider = [
        {
            "name": row["name"] or "Custom",
            "count": row["count"],
            "pct": round(row["count"] * 100 / total_jobs) if total_jobs else 0,
        }
        for row in provider_rows
    ]

    return {
        "providers_count": Provider.objects.count(),
        "providers_active": Provider.objects.filter(program__disabled=False).distinct().count(),
        "programs_count": Program.objects.count(),
        "programs_disabled": Program.objects.filter(disabled=True).count(),
        "jobs_count": total_jobs,
        "jobs_active": real_jobs.filter(status__in=Job.ACTIVE_STATUSES).count(),
        "jobs_filler_active": Job.objects.filter(filler=True, status__in=Job.ACTIVE_STATUSES).count(),
        "ce_projects_count": CodeEngineProject.objects.count(),
        "ce_projects_active": CodeEngineProject.objects.filter(active=True).count(),
        "jobs_by_status": jobs_by_status,
        "jobs_by_provider": jobs_by_provider,
    }


@admin.register(JobConfig)
class JobConfigAdmin(admin.ModelAdmin):
    """JobConfigAdmin."""

    search_fields = ["id"]


@admin.register(CodeEngineProject)
class CodeEngineProjectAdmin(admin.ModelAdmin):
    """CodeEngineProjectAdmin."""

    search_fields = ["project_name", "project_id", "region"]
    list_display = ["project_name", "region"]


@admin.register(Provider)
class ProviderAdmin(admin.ModelAdmin):
    """ProviderAdmin."""

    search_fields = ["name", "code_engine_project__project_name"]
    list_display = ["name", "code_engine_project"]
    list_select_related = ["code_engine_project"]
    filter_horizontal = ["admin_groups"]


@admin.register(ComputeProfile)
class ComputeProfileAdmin(admin.ModelAdmin):
    """ComputeProfileAdmin."""

    # search_fields is required for FunctionSizeAdmin's autocomplete on compute_profile
    search_fields = ["compute_profile_id", "name"]
    list_display = ["compute_profile_id", "name", "cpu", "gpu", "memory", "sizes_using", "updated"]
    ordering = ["compute_profile_id"]
    readonly_fields = ["created", "updated"]

    def get_queryset(self, request):
        # Annotate the reference count once per changelist so `sizes_using` does not run a
        # query per row. The FK to ComputeProfile is PROTECT, so this count is exactly what an
        # operator needs to see before editing or trying to delete a profile.
        return super().get_queryset(request).annotate(sizes_using_count=Count("function_sizes"))

    @admin.display(description="Sizes using", ordering="sizes_using_count")
    def sizes_using(self, obj):
        """How many FunctionSize rows reference this profile (PROTECTs deletion when > 0)."""
        return obj.sizes_using_count


class FunctionSizeInline(admin.TabularInline):
    """A function's size catalog (its sizes map) shown inline on the function page.

    Each row maps a size key (e.g. ``S``/``M``/``L``) to the compute profile it runs on. Editing
    the catalog here, next to ``default_size``, is what the upload endpoint's ``sizes`` payload
    builds; the separate FunctionSize changelist stays available for cross-function views.
    """

    model = FunctionSize
    extra = 0
    fields = ["function_size", "compute_profile", "updated"]
    readonly_fields = ["updated"]
    autocomplete_fields = ["compute_profile"]
    verbose_name_plural = "Sizes (compute profile per size)"


@admin.register(FunctionSize)
class FunctionSizeAdmin(admin.ModelAdmin):
    """FunctionSizeAdmin."""

    list_display = ["function", "function_size", "compute_profile", "updated"]
    list_filter = ["function_size"]
    search_fields = ["function__title", "function_size", "compute_profile__compute_profile_id"]
    autocomplete_fields = ["function", "compute_profile"]
    list_select_related = ["function", "compute_profile"]
    readonly_fields = ["created", "updated"]


@admin.register(BlockedCloudResource)
class BlockedCloudResourceAdmin(admin.ModelAdmin):
    """BlockedCloudResourceAdmin."""

    list_display = ["account", "plan", "subscription", "reason", "region", "created", "updated"]
    list_filter = ["reason", "region", "created", "updated"]
    search_fields = ["account", "plan", "subscription"]
    readonly_fields = ["created", "updated", "id"]


@admin.register(BlockedInstance)
class BlockedInstanceAdmin(admin.ModelAdmin):
    """BlockedInstanceAdmin."""

    list_display = ["instance_crn", "created", "updated"]
    list_filter = ["created", "updated"]
    search_fields = ["instance_crn"]
    readonly_fields = ["created", "updated", "id"]


def _arguments_schema_error(value: str | None) -> str | None:
    """Return why `value` is not a usable arguments schema, or None when it is.

    The wording matches the upload endpoint's serializer on purpose, so a schema turned down here
    and one turned down there read the same in the logs.
    """
    if not value:
        # The column allows null and defaults to "{}", so a blank field means the function does not
        # declare a schema. Django strips a form CharField, so spaces only arrive as "".
        return None

    if len(value) > MAX_SCHEMA_LENGTH:
        return f"arguments_schema is {len(value)} characters long and the maximum is {MAX_SCHEMA_LENGTH}."

    try:
        check_uploaded_schema_in_isolation(value)
    except UnsupportedSchemaError as exc:
        return f"arguments_schema cannot be used: {exc}."

    return None


class ProgramAdminForm(forms.ModelForm):
    """Program form that validates arguments_schema the way the upload endpoint does.

    Without this, the admin was the only way left to store a schema the gateway cannot evaluate, and
    a single bad row breaks `client.functions()` for everyone who can see that function, because the
    SDK decodes the whole list at once.
    """

    class Meta:
        model = Program
        # A ModelForm has to name fields or exclude, or Django raises ImproperlyConfigured when the
        # class is declared. ProgramAdmin narrows this down to its fieldsets anyway.
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stored_schema_error = None
        # Only when showing an existing row: a bound form is handling a submission, where the stored
        # value is no longer what the page is about, and an unsaved instance has nothing stored yet.
        if self.is_bound or not self.instance.pk:
            return

        self.stored_schema_error = _arguments_schema_error(self.instance.arguments_schema)
        if self.stored_schema_error is None:
            return

        field = self.fields["arguments_schema"]
        field.help_text = format_html(
            '<span style="color: var(--error-fg);">{}</span>{}',
            self.stored_schema_error,
            f" {field.help_text}" if field.help_text else "",
        )

    def clean_arguments_schema(self):
        """Check the schema, but only when this field is the one being changed.

        A function whose stored schema is already broken still has to be editable: disabling it is
        exactly what you want to be able to do quickly, and validating on every save would stand in
        the way.
        """
        value = self.cleaned_data["arguments_schema"]
        if "arguments_schema" not in self.changed_data:
            return value

        error = _arguments_schema_error(value)
        if error is not None:
            raise forms.ValidationError(error)

        return value

    def clean(self):
        """Assign a Code Engine project to a Fleets function, and refuse the save if none is available.

        The upload endpoint auto-assigns a CE project (provider's project, or the deployment default)
        and rejects a Fleets function it cannot place, since one is not runnable without an active
        project. A plain admin save skips that, so replicate it here: fail loud with the same wording
        rather than let an operator persist a function that can never run.

        Runs before ``_post_clean`` copies cleaned values onto the instance, so the assigned project
        is written back into ``cleaned_data`` for the save to pick up. Leaving a project the operator
        chose alone falls out of ``assign_to_program`` being a no-op when one is already set.
        """
        cleaned_data = super().clean()

        if cleaned_data.get("runner") != Program.FLEETS:
            return cleaned_data

        # Mirror the request onto the instance so the manager sees the values being saved, not the
        # stored ones, then let it assign (in place) exactly as the upload use case does.
        self.instance.runner = Program.FLEETS
        self.instance.provider = cleaned_data.get("provider")
        self.instance.code_engine_project = cleaned_data.get("code_engine_project")
        try:
            CodeEngineProject.objects.assign_to_program(self.instance)
        except ValueError:
            # select_default() raises when CE_DEFAULT_PROJECT_NAME is unconfigured; treat it as
            # "no project available" and fall through to the rejection below.
            pass

        if not self.instance.code_engine_project:
            raise forms.ValidationError(no_ce_project_message(self.instance))

        cleaned_data["code_engine_project"] = self.instance.code_engine_project
        return cleaned_data


class ValidateArgumentsForm(forms.Form):
    """Arguments to try against a function's stored schema."""

    arguments = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 12, "cols": 80}),
        label="Arguments (JSON)",
        help_text="Leave empty to check what an empty argument list does.",
    )


def _format_arguments_path(error_path: list) -> str:
    """Render a validation path the way it would be written in the arguments document.

    `jsonschema` hands back the location of the failure as a list of property names and array
    indices. Written out, it is the part of the payload to go and look at; an empty list means the
    whole document failed, and the caller leaves it out.
    """
    parts: list[str] = []
    for segment in error_path:
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        else:
            parts.append(f".{segment}" if parts else str(segment))
    return "".join(parts)


def _validate_arguments_result(program: Program, arguments: str) -> dict:
    """Check `arguments` against `program`'s schema and describe the outcome for the page.

    Calls the same function the API calls, so the verdict here is the verdict a client would get,
    including the size limits and the isolated evaluation. That also means a schema that cannot be
    used comes back as a rejection with the reason, never as a server error.
    """
    try:
        validate_arguments(program, arguments)
    except InvalidArgumentsException as exc:
        return {"valid": False, "message": exc.message, "path": _format_arguments_path(exc.path)}

    return {"valid": True}


@admin.register(Program)
class ProgramAdmin(admin.ModelAdmin):
    """ProgramAdmin."""

    form = ProgramAdminForm
    inlines = [FunctionSizeInline]
    search_fields = ["title", "author__username"]
    list_filter = ["provider", "type", "runner", "disabled"]
    filter_horizontal = ["instances", "trial_instances"]
    autocomplete_fields = ["author", "provider", "code_engine_project"]
    change_form_template = "program/change_form.html"
    fieldsets = [
        (
            "Info",
            {
                "fields": [
                    "title",
                    "readable_title",
                    "type",
                    "description",
                    "version",
                    "documentation_url",
                    "additional_info",
                ]
            },
        ),
        ("Status", {"fields": ["disabled", "disabled_message"]}),
        (
            "Execution",
            {"fields": ["runner", "gpu", "entrypoint", "artifact", "image", "dependencies", "arguments_schema"]},
        ),
        ("Fleets", {"fields": ["code_engine_project"]}),
        ("Ownership", {"fields": ["author", "provider", "instances", "trial_instances"]}),
        (
            "Default size",
            {
                "fields": ["default_size"],
                "description": (
                    "T-shirt sizes for the Fleets runner. Edit the size catalog (each size &rarr; "
                    "compute profile) in the <b>Sizes</b> table above, then pick the "
                    "<code>default_size</code> used when a run omits a size. The default must be one "
                    "of this function's own sizes."
                ),
            },
        ),
    ]

    list_display = [
        "title",
        "provider",
        "author",
        "type",
        "runner",
        "sizes_summary",
        "disabled",
    ]

    # Columns shown in the list, plus default_size for `sizes_summary`.
    list_select_related = ["default_size", "provider", "author"]

    def get_queryset(self, request):
        # Count the size rows once per changelist for `sizes_summary`.
        return super().get_queryset(request).annotate(declared_sizes_count=Count("function_sizes"))

    @admin.display(description="Sizes", ordering="declared_sizes_count")
    def sizes_summary(self, obj):
        """At-a-glance size config: how many sizes are declared and which is the default."""
        if not obj.declared_sizes_count:
            return "-"
        default = obj.default_size.function_size if obj.default_size_id else "none"
        return f"{obj.declared_sizes_count} (default: {default})"

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # default_size must belong to this same function (Program.clean() enforces it), so the
        # dropdown is limited to this function's own sizes rather than every FunctionSize row.
        # On the add form there is no function yet and therefore no sizes to choose from.
        if db_field.name == "default_size":
            resolver_match = getattr(request, "resolver_match", None)
            object_id = resolver_match.kwargs.get("object_id") if resolver_match else None
            kwargs["queryset"] = (
                FunctionSize.objects.filter(function_id=object_id) if object_id else FunctionSize.objects.none()
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if obj:
            readonly_fields.append("title")
        return readonly_fields

    def render_change_form(self, request, context, *args, **kwargs):
        """Warn at the top of the page when the stored arguments_schema is unusable.

        The form has already worked out the reason, so this costs nothing extra. It only fires on a
        page being shown, since `stored_schema_error` stays None for a bound form.

        The remaining arguments are passed straight through: Django's `_changeform_view` sends `add`,
        `change`, `form_url` and `obj` by keyword, and none of them matter here.
        """
        stored_schema_error = getattr(context["adminform"].form, "stored_schema_error", None)
        if stored_schema_error:
            messages.warning(request, stored_schema_error)

        return super().render_change_form(request, context, *args, **kwargs)

    def get_urls(self):
        """Add the program history and validate arguments urls to the available urls."""
        custom_urls = [
            path(
                "<path:object_id>/program-history/",
                self.admin_site.admin_view(self.program_history_view),
                name="program_history_view",
            ),
            path(
                "<path:object_id>/validate-arguments/",
                self.admin_site.admin_view(self.program_validate_arguments_view),
                name="program_validate_arguments_view",
            ),
        ]
        return custom_urls + super().get_urls()

    def program_history_view(self, request, object_id):
        """View to display the program history."""
        program = get_object_or_404(Program, pk=object_id)

        history_entries_list = ProgramHistory.objects.filter(program=program).order_by("-changed")

        paginator = self.get_paginator(request, history_entries_list, 100)
        page_number = request.GET.get(PAGE_VAR, 1)
        page_obj = paginator.get_page(page_number)
        page_range = paginator.get_elided_page_range(page_obj.number)

        context = {
            **self.admin_site.each_context(request),
            "object": program,
            "history_entries": page_obj,
            "page_range": page_range,
            "page_var": PAGE_VAR,
            "pagination_required": paginator.count > 100,
            "opts": self.model._meta,
            "app_label": self.model._meta.app_label,
        }

        return render(request, "program/program_history.html", context)

    def program_validate_arguments_view(self, request, object_id):
        """View to try arguments against the schema this function already has stored.

        Nothing is written: the page only reads the function to get its schema. Checking a schema
        used to mean going through the API with a token and an instance, which is a lot of setup for
        a question you are asking while looking at the function in the admin.
        """
        program = get_object_or_404(Program, pk=object_id)

        form = ValidateArgumentsForm(request.POST) if request.method == "POST" else ValidateArgumentsForm()
        result = _validate_arguments_result(program, form.cleaned_data["arguments"]) if form.is_valid() else None

        context = {
            **self.admin_site.each_context(request),
            "object": program,
            "form": form,
            "result": result,
            # An empty schema validates everything, which is the right answer but reads as a pass.
            # The page says so next to the verdict, and needs to know which case it is in.
            "has_schema": bool(program.arguments_schema) and program.arguments_schema != "{}",
            "opts": self.model._meta,
            "app_label": self.model._meta.app_label,
        }

        return render(request, "program/validate_arguments.html", context)


@admin.register(ComputeResource)
class ComputeResourceAdmin(admin.ModelAdmin):
    """ComputeResourceAdmin."""

    search_fields = ["title", "owner__username"]
    list_filter = ["active"]
    autocomplete_fields = ["owner"]


class JobEventInline(admin.TabularInline):
    """JobEventInline for admin views."""

    model = JobEvent
    extra = 0
    ordering = ("-created",)
    fields = ("created", "event_type", "pretty_status", "origin", "context", "render_data_json")
    readonly_fields = ("created", "pretty_status", "event_type", "origin", "context", "render_data_json")
    can_delete = False

    verbose_name_plural = "Job Events History"

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description="Data JSON")
    def render_data_json(self, instance):
        """Format JSON field to visualize it like code."""
        if not instance.data:
            return ""

        pretty_json = json.dumps(instance.data, indent=2).strip()

        return format_html('<pre class="event-json-block">{}</pre>', pretty_json)

    @admin.display(description="Status/SubStatus")
    def pretty_status(self, instance):
        """Add a badge color per status type."""

        status = "None"
        if instance.event_type == JobEventType.STATUS_CHANGE:
            status = instance.data["status"]
        elif instance.event_type == JobEventType.SUB_STATUS_CHANGE:
            status = instance.data["sub_status"]

        return format_html('<span class="event-badge" data-event-status="{}">{}</span>', status, status)

    class Media:  # pylint: disable=too-few-public-methods
        """JobEventInline Media"""

        css = {"all": ["admin/css/admin_job_event_inline.css"]}


CODE_CHIP_MAX_LENGTH = 12


def _short_datetime(value):
    """Compact local timestamp for the changelist, YY/MM/DD hh:mm:ss, so the date columns stay narrow."""
    if value is None:
        return ""
    return timezone.localtime(value).strftime("%y/%m/%d %H:%M:%S")


def _code_chip(value):
    """A short monospace chip showing at most CODE_CHIP_MAX_LENGTH characters; the full value is the title."""
    display_value = value[:CODE_CHIP_MAX_LENGTH]
    if len(value) > CODE_CHIP_MAX_LENGTH:
        display_value += "…"
    return format_html('<span class="qs-runner-id" title="{}">{}</span>', value, display_value)


class JobProgramFilter(admin.SimpleListFilter):
    """Filter jobs by provider / program."""

    title = "Program"
    parameter_name = "job_program"

    def lookups(self, request, model_admin):
        qs = model_admin.get_queryset(request)
        program_ids = qs.exclude(program__isnull=True).values_list("program_id", flat=True).distinct()
        has_custom = qs.filter(Q(program__isnull=True) | Q(program__provider__isnull=True)).exists()

        programs = Program.objects.filter(pk__in=program_ids, provider__isnull=False).select_related("provider")
        choices = [(str(program.pk), f"{program.provider.name} / {program.title}") for program in programs]
        choices.sort(key=lambda x: x[1])
        if has_custom:
            choices.insert(0, ("custom", "Custom"))
        return choices

    @staticmethod
    def _condition(value):
        """The row condition behind one choice, shared by `queryset` and the "Show counts" numbers."""
        if value == "custom":
            return Q(program__isnull=True) | Q(program__provider__isnull=True)
        return Q(program_id=value)

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(self._condition(self.value()))
        return queryset

    def get_facet_counts(self, pk_attname, filtered_qs):
        """One conditional count per choice, all inside the single aggregate Django already runs.

        Django's default re-applies `queryset()` per choice and wraps it in `pk__in=<subquery>`, so
        the changelist ran one full scan of the jobs table for every program on the page.
        """
        return {
            f"{i}__c": Count(pk_attname, filter=self._condition(value))
            for i, (value, _title) in enumerate(self.lookup_choices)
        }


class JobActiveBetweenFilter(admin.ListFilter):
    """Jobs that were alive at some point between two moments (either end can be left empty).

    A job counts when it touches the range from either side: it started before the range ended
    AND it finished after the range started. A job still going has no end yet, so it counts as
    alive for every moment after it started.
    """

    title = "Active between"
    # The dates themselves are drawn in the toolbar (admin/api/job/change_list.html); this template is empty
    template = "admin/api/job/date_range_filter.html"
    PARAM_FROM = "active_from"
    PARAM_TO = "active_to"

    def __init__(self, request, params, model, model_admin):
        super().__init__(request, params, model, model_admin)
        for name in self.expected_parameters():
            if name in params:
                value = params.pop(name)
                self.used_parameters[name] = value[-1] if isinstance(value, list) else value

    def expected_parameters(self):
        return [self.PARAM_FROM, self.PARAM_TO]

    def has_output(self):
        return True

    @staticmethod
    def _parse(value, end_of_range=False):
        """A datetime-local ("2026-12-01T09:30") or a plain date, read in the current time zone; None if invalid."""
        for fmt, is_date in (("%Y-%m-%dT%H:%M", False), ("%Y-%m-%d", True)):
            try:
                parsed = datetime.strptime(value, fmt)
            except (TypeError, ValueError):
                continue
            if is_date and end_of_range:
                # a bare end date means "through that whole day"
                parsed += timedelta(days=1) - timedelta(seconds=1)
            return timezone.make_aware(parsed)
        return None

    def queryset(self, request, queryset):
        range_start = self._parse(self.used_parameters.get(self.PARAM_FROM))
        range_end = self._parse(self.used_parameters.get(self.PARAM_TO), end_of_range=True)
        if range_end is not None:
            queryset = queryset.filter(created__lte=range_end)
        if range_start is not None:
            queryset = queryset.filter(Q(updated__gte=range_start) | ~Q(status__in=Job.TERMINAL_STATUSES))
        return queryset

    def choices(self, changelist):
        """Nothing to list: the two dates are drawn in the toolbar, next to the search box."""
        return iter(())


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    """JobAdmin."""

    search_fields = [
        "id",
        "author__username",
        "program__title",
        "program__provider__name",
        "fleet_id",
        "compute_profile__compute_profile_id",
        "function_size_name",
        "status",
        "instance_crn",
    ]
    list_filter = [
        JobActiveBetweenFilter,
        "status",
        "compute_profile",
        "runner",
        "filler",
        JobProgramFilter,
    ]
    list_display = [
        "id_column",
        "author_column",
        "get_program",
        "status_badge",
        "runner_column",
        "compute_profile_column",
        "function_size_column",
        "created_column",
        "updated_column",
    ]
    list_display_links = ["id_column"]
    list_select_related = [
        "author",
        "program",
        "program__provider",
        "compute_profile",
    ]
    ordering = ["-created"]
    actions = ["timeline_action"]
    inlines = []
    autocomplete_fields = ["author", "program", "compute_resource", "config", "compute_profile", "function_size"]
    change_form_template = "admin/api/job/change_form.html"
    readonly_fields = [
        "runner",
        "status_badge",
        "sub_status",
        "job_actions",
        "function_size_name",
        "fleet_deleted_at",
        "ce_project_name",
        "ce_project_id",
        "ce_region",
        "storage_paths_table",
    ]
    fieldsets = [
        (
            "Info",
            {
                "fields": [
                    "program",
                    "author",
                    "runner",
                    "status_badge",
                    "sub_status",
                    "job_actions",
                    "trial",
                    "business_model",
                    "account_id",
                    "instance_crn",
                    "version",
                ]
            },
        ),
        (
            "Fleets",
            {
                "fields": [
                    "filler",
                    "fleet_id",
                    "fleet_deleted_at",
                    "compute_profile",
                    "size_source",
                    "function_size_name",
                    "function_size",
                    "ce_project_name",
                    "ce_project_id",
                    "ce_region",
                    "code_engine_project",
                    "storage_paths_table",
                ]
            },
        ),
        ("Ray", {"fields": ["ray_job_id", "compute_resource", "gpu", "config"]}),
    ]

    def get_fieldsets(self, request, obj=None):
        """Hide whichever Fleets/Ray section doesn't match the runner (Program.RAY when obj is None)."""
        runner = obj.runner if obj is not None else Program.RAY
        hidden_section = "Fleets" if runner == Program.RAY else "Ray"
        return [fs for fs in super().get_fieldsets(request, obj) if fs[0] != hidden_section]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        formfield = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "program" and hasattr(formfield.widget, "can_delete_related"):
            formfield.widget.can_delete_related = False
        return formfield

    def _search_link(self, value):
        """Changelist URL that searches for value, so the search box shows what's filtered."""
        return f"{reverse('admin:api_job_changelist')}?{urlencode({'q': value})}"

    @admin.action(description="Timeline")
    def timeline_action(self, request, queryset):
        """Redirect to the Gantt/concurrency timeline for the selected jobs.

        The selection travels in the query string, so it has to be capped: "select all" on an
        unfiltered changelist would build a URL long enough for the webserver to reject the
        request with a 502 instead of showing an error.

        The cap is detected from a single query (fetch one row past the limit) rather than a
        separate `.count()` plus a slice: two independent queries against the same queryset could
        observe different rows if something else inserts or deletes a matching job in between,
        which would make the "showing N of TOTAL" message describe a total inconsistent with the
        ids actually captured.
        """
        ids = list(queryset.values_list("id", flat=True)[: MAX_TIMELINE_JOBS + 1])
        if len(ids) > MAX_TIMELINE_JOBS:
            ids = ids[:MAX_TIMELINE_JOBS]
            messages.warning(request, f"Showing the first {MAX_TIMELINE_JOBS} of the selected jobs.")
        return redirect(f"{reverse('admin:job_timeline_view')}?ids={','.join(str(i) for i in ids)}")

    def get_urls(self):
        custom_urls = [
            path(
                "timeline/",
                self.admin_site.admin_view(self.job_timeline_view),
                name="job_timeline_view",
            ),
            path(
                "<path:job_id>/files/",
                self.admin_site.admin_view(self.job_files_view),
                name="job_files_view",
            ),
            path(
                "<path:job_id>/events/",
                self.admin_site.admin_view(self.job_events_view),
                name="job_events_view",
            ),
            path("<path:job_id>/stop/", self.admin_site.admin_view(self.stop_job_view), name="job_stop_job_view"),
        ]
        return custom_urls + super().get_urls()

    def stop_job_view(self, request, job_id):
        """Stop job button target. Hit via JS fetch, not a form submit, so it never runs the Job
        change form (which requires fields some jobs don't have, and would save unrelated edits on
        the page). The Qiskit Runtime jobs this job started are not cancelled: that needs the
        caller's own service credentials, which the admin does not have."""
        job = get_object_or_404(Job, pk=job_id)
        if not self.has_change_permission(request, job):
            raise PermissionDenied
        if request.method != "POST" or not self._can_stop(job):
            messages.error(request, "This job can't be stopped from here.")
            return redirect(reverse("admin:api_job_change", args=[job.pk]))

        # Mirror the job (STOPPING) is inline (same thread) and best effort: a sending error is ignored
        transitions = JobTransitionService(workload_mirror=WorkloadInlineMirror())
        try:
            # The fork is what each engine owes: Ray has no cancel to confirm, Fleets does. A
            # stop strategy per runner is tracked separately.
            if job.runner == Program.RAY:
                transitions.to_stopped(job, origin=JobEventOrigin.BACKOFFICE, context=JobEventContext.STOP_JOB)
                messages.success(request, "Job stopped.")
            else:
                written = transitions.stop(job, origin=JobEventOrigin.BACKOFFICE, context=JobEventContext.STOP_JOB)
                if written == Job.STOPPING:
                    messages.success(
                        request,
                        "Stop requested. The scheduler confirms it within minutes, and a job that finished "
                        "first ends as it really did.",
                    )
                else:
                    # stop() returns STOPPING or STOPPED, nothing else
                    messages.success(request, "Job stopped, there was no fleet left to cancel.")
        except RunnerRetryableError:
            messages.error(request, "Code Engine did not answer. Try again.")
        except RunnerError:
            messages.error(request, "Cannot cancel: the job's Code Engine project is unusable.")
        except InvalidJobTransitionException:
            messages.warning(request, "The job already left that status, nothing was changed.")
        return redirect(reverse("admin:api_job_change", args=[job.pk]))

    def job_timeline_view(self, request):
        """Gantt/concurrency timeline: the jobs selected in the changelist, or the surroundings of one job."""
        selected_id = None
        scope = None
        window = None
        before = after = NEIGHBOUR_DEFAULT
        around = request.GET.get("around")
        if around:
            try:
                selected_id = uuid.UUID(around)
            except ValueError:
                selected_id = None
            if selected_id:
                window = request.GET.get("window")
                before = self._count_param(request, "before")
                after = self._count_param(request, "after")
                if window in WINDOW_LABELS:
                    scope = window_scope(selected_id, window)
                else:
                    window = None
                    scope = neighbour_scope(selected_id, before, after)
            id_list = scope.job_ids if scope else []
        else:
            raw_ids = [v for v in request.GET.get("ids", "").split(",") if v]
            id_list = []
            for raw_id in raw_ids:
                try:
                    id_list.append(uuid.UUID(raw_id))
                except ValueError:
                    continue
        # one single query: the rendering iterates the jobs again, and re-running the queryset
        # could come back empty (deleted in between) and break the rendering half way through
        jobs = list(Job.objects.filter(id__in=id_list).select_related("author").prefetch_related("job_events"))
        if not id_list or not jobs:
            messages.error(request, "No jobs selected for the timeline.")
            return redirect(reverse("admin:api_job_changelist"))

        around_context = {}
        window_bounds = None
        if scope is not None:
            if scope.window_total:
                messages.warning(
                    request,
                    f"The window holds {scope.window_total} jobs, showing the {len(id_list)} closest to this one.",
                )
            if scope.window_start is not None:
                window_bounds = (scope.window_start, scope.window_end)
            around_context = self._around_context(selected_id, window, before, after, scope)

        context = {
            **self.admin_site.each_context(request),
            **render_job_timeline(jobs, focus_id=str(selected_id) if selected_id else None, window=window_bounds),
            **around_context,
            "timeline_selected_id": str(selected_id) if selected_id else "",
            "opts": self.model._meta,
            "app_label": self.model._meta.app_label,
        }
        return render(request, "admin/api/job/timeline.html", context)

    @staticmethod
    def _count_param(request, name):
        """A neighbour count from the query string, kept inside 0..NEIGHBOUR_MAX."""
        try:
            return min(max(int(request.GET.get(name, NEIGHBOUR_DEFAULT)), 0), NEIGHBOUR_MAX)
        except ValueError:
            return NEIGHBOUR_DEFAULT

    @staticmethod
    def _timeline_url(job_id, before, after, window):
        """URL of a job's own timeline. The counts travel even with a window, so coming back keeps them."""
        params = {"around": job_id, "before": before, "after": after}
        if window:
            params["window"] = window
        return f"{reverse('admin:job_timeline_view')}?{urlencode(params)}"

    def _around_context(self, job_id, window, before, after, scope):
        """What the page needs besides the chart when it shows one job's surroundings."""
        views = [{"label": "Neighbours", "url": self._timeline_url(job_id, before, after, None), "active": not window}]
        for key, label in WINDOW_LABELS.items():
            views.append(
                {"label": label, "url": self._timeline_url(job_id, before, after, key), "active": window == key}
            )
        more_before_url = more_after_url = ""
        if not window:
            if scope.more_before and before < NEIGHBOUR_MAX:
                more_before_url = self._timeline_url(job_id, min(before + NEIGHBOUR_STEP, NEIGHBOUR_MAX), after, None)
            if scope.more_after and after < NEIGHBOUR_MAX:
                more_after_url = self._timeline_url(job_id, before, min(after + NEIGHBOUR_STEP, NEIGHBOUR_MAX), None)
        # what a click on another job carries over to that job's own timeline
        carried = {"before": before, "after": after}
        if window:
            carried["window"] = window
        return {
            "timeline_around": True,
            "timeline_nav_base": reverse("admin:job_timeline_view"),
            "timeline_views": views,
            "timeline_more_before_url": more_before_url,
            "timeline_more_after_url": more_after_url,
            "timeline_more_step": NEIGHBOUR_STEP,
            "timeline_nav_query": urlencode(carried),
        }

    def job_files_view(self, request, job_id):
        """Dedicated page listing all storage files for a job."""
        job = get_object_or_404(Job, pk=job_id)
        error = None
        groups = []
        try:
            groups = JobFileExplorer().explore(job)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.error("Error loading storage files for job %s: %s", job_id, exc, exc_info=True)
            error = str(exc)

        context = {
            **self.admin_site.each_context(request),
            "job": job,
            "groups": groups,
            "error": error,
            "opts": self.model._meta,
            "app_label": self.model._meta.app_label,
        }
        return render(request, "admin/api/job/files.html", context)

    def job_events_view(self, request, job_id):
        """Dedicated page listing all events for a job."""
        job = get_object_or_404(Job, pk=job_id)
        raw_events = job.job_events.all()
        events = []
        for event in raw_events:
            if event.event_type == JobEventType.STATUS_CHANGE:
                display_status = event.data.get("status", "")
            elif event.event_type == JobEventType.SUB_STATUS_CHANGE:
                display_status = event.data.get("sub_status", "")
            else:
                display_status = ""
            events.append(
                {
                    "obj": event,
                    "display_status": display_status,
                    "pretty_json": json.dumps(event.data, indent=2) if event.data else "",
                }
            )
        context = {
            **self.admin_site.each_context(request),
            "job": job,
            "events": events,
            "opts": self.model._meta,
            "app_label": self.model._meta.app_label,
        }
        return render(request, "admin/api/job/events.html", context)

    @admin.display(description="Id")
    def id_column(self, obj):
        """Show the job UUID as a short code chip; list_display_links turns it into the link to the job page."""
        return _code_chip(str(obj.pk))

    @admin.display(description="Fleet Id")
    def runner_column(self, obj):
        """Engine job id as a code chip, with the CE project/region for Fleets and the engine name for Ray below it."""
        is_fleets = obj.runner == Program.FLEETS
        engine_job_id = obj.fleet_id if is_fleets else obj.ray_job_id
        lines = []
        if engine_job_id:
            lines.append(_code_chip(engine_job_id))
        if is_fleets:
            # The column header already says Fleets, so only Ray jobs need the engine spelled out.
            project_and_region = " ".join(part for part in [obj.ce_project_name, obj.ce_region] if part)
            if project_and_region:
                lines.append(format_html('<span class="qs-runner-meta">{}</span>', project_and_region))
        else:
            lines.append(format_html('<span class="qs-runner-label">{}</span>', obj.get_runner_display()))
        return format_html_join(mark_safe("<br>"), "{}", ((line,) for line in lines))

    @admin.display(description="Created", ordering="created")
    def created_column(self, obj):
        """Creation timestamp in the compact changelist format."""
        return _short_datetime(obj.created)

    @admin.display(description="Updated", ordering="updated")
    def updated_column(self, obj):
        """Last-update timestamp in the compact changelist format."""
        return _short_datetime(obj.updated)

    @admin.display(description="Status")
    def status_badge(self, obj):
        """Render status as a colored badge; clicking it searches the changelist for that status."""
        return format_html(
            '<a href="{}" class="qs-status-badge" data-status="{}">{}</a>',
            self._search_link(obj.status),
            obj.status,
            obj.status,
        )

    @admin.display(description="Author")
    def author_column(self, obj):
        """Link the author's name to a changelist search for them, instance CRN below (same search)."""
        lines = [
            format_html('<a href="{}" class="qs-cell-link">{}</a>', self._search_link(obj.author.username), obj.author)
        ]
        if obj.instance_crn:
            lines.append(
                format_html(
                    '<a href="{}" class="qs-runner-meta">{}</a>', self._search_link(obj.instance_crn), obj.instance_crn
                )
            )
        return format_html_join(mark_safe("<br>"), "{}", ((line,) for line in lines))

    @admin.display(description="Compute Profile")
    def compute_profile_column(self, obj):
        """Fleets compute profile, clicking it searches the changelist for it. Empty for Ray."""
        if obj.runner != Program.FLEETS or obj.compute_profile is None:
            return ""
        return format_html(
            '<a href="{}" class="qs-cell-link">{}</a>',
            self._search_link(obj.compute_profile_id),
            obj.compute_profile,
        )

    @admin.display(description="Running Size")
    def function_size_column(self, obj):
        """The size the job ran with (the snapshot, else the live size row). Empty when no size applies."""
        return obj.size_label or ""

    @admin.display(description="Program")
    def get_program(self, obj):
        """Function name, with its provider below it, or "Custom" when the function has no provider."""
        if obj.program is None:
            return "-"
        lines = [
            format_html(
                '<a href="{}" class="qs-cell-link">{}</a>', self._search_link(obj.program.title), obj.program.title
            )
        ]
        provider = obj.program.provider
        if provider is None:
            lines.append(mark_safe('<span class="qs-runner-meta">Custom</span>'))
        else:
            lines.append(
                format_html(
                    '<span class="qs-runner-meta">Provider: <a href="{}">{}</a></span>',
                    self._search_link(provider.name),
                    provider.name,
                )
            )
        return format_html_join(mark_safe("<br>"), "{}", ((line,) for line in lines))

    def _can_stop(self, job):
        """STOPPING is excluded with the terminal statuses: its cancel is already in flight."""
        return job.status not in Job.TERMINAL_STATUSES and job.status != Job.STOPPING

    @admin.display(description="Actions")
    def job_actions(self, obj):
        """Stop job button for a job that can still be stopped; posts via a separate fetch (not the change
        form, which requires fields some jobs don't have and would save unrelated page edits).
        Click handling lives in job_stop_button.js, not an onclick attribute, since the CSP here
        (script-src 'none') silently blocks inline event handlers.
        _state.adding, not obj.pk, below: id defaults to a fresh uuid before the row is saved."""
        if obj._state.adding or not self._can_stop(obj):  # pylint: disable=protected-access
            return "-"
        stop_url = reverse("admin:job_stop_job_view", args=[obj.pk])
        button = f'<button type="button" class="button qs-stop-job-btn" data-stop-url="{stop_url}">Stop job</button>'
        return mark_safe(button)

    @admin.display(description="Storage paths")
    def storage_paths_table(self, obj):
        """Where the job's files live in COS. Read-only: the job wrote its files there, so changing the row would
        only make the gateway look somewhere else. Viewing the page never saves a row."""
        if obj._state.adding or obj.runner != Program.FLEETS:  # pylint: disable=protected-access
            return "-"
        row = JobStoragePaths.objects.filter(job=obj).first()
        if row is None:
            return "Not saved: the job's files are read from today's layout until its row is filled."
        rows = format_html_join(
            "",
            "<tr><th>{}</th><td><code>{}</code></td></tr>",
            ((name, getattr(row, name)) for name in STORAGE_PATH_FIELDS if getattr(row, name) is not None),
        )
        return format_html("<table>{}</table>", rows)

    def has_delete_permission(self, request, obj=None):
        """Disabled: a Job with a pending outbox row must not be deleted casually from the admin."""
        return False


@admin.register(RuntimeJob)
class RuntimeJobAdmin(admin.ModelAdmin):
    """RuntimeJobAdmin."""

    search_fields = ["job__id"]
    autocomplete_fields = ["job"]


@admin.register(GroupMetadata)
class GroupMetadataAdmin(admin.ModelAdmin):
    """GroupMetadataAdmin."""

    search_fields = ["account", "group__name"]
    autocomplete_fields = ["group"]


@admin.register(Config)
class ConfigAdmin(admin.ModelAdmin):
    """ConfigAdmin."""

    list_display = ["name", "value", "bool_value", "description", "updated"]
    search_fields = ["name", "value", "description"]
    ordering = ["name"]
    readonly_fields = ["created", "updated"]

    @admin.display(description="Bool value", boolean=True)
    def bool_value(self, obj):
        """Display the boolean interpretation of the value."""
        return obj.value.lower() == "true"


@admin.register(JobEvent)
class JobEventAdmin(admin.ModelAdmin):
    """JobEventAdmin."""

    list_display = ("created", "job", "event_type", "origin", "context")
    list_select_related = ["job"]
    date_hierarchy = "created"


class QiskitAdminSite(admin.AdminSite):
    """AdminSite subclass that injects dashboard stats into the index view."""

    @staticmethod
    def _latest_job_timeline():
        """The timeline of the newest job, the same page a job's own "Timeline" opens, so with the
        newest job focused it shows the newest 20 jobs. A click on any job travels to that job's page."""
        latest_id = Job.objects.order_by("-created", "-id").values_list("id", flat=True).first()
        if latest_id is None:
            return {}
        scope = neighbour_scope(latest_id, NEIGHBOUR_DEFAULT, NEIGHBOUR_DEFAULT)
        jobs = list(Job.objects.filter(id__in=scope.job_ids).select_related("author").prefetch_related("job_events"))
        return {
            **render_job_timeline(jobs, focus_id=str(latest_id)),
            "timeline_around": True,
            "timeline_nav_base": reverse("admin:job_timeline_view"),
            "timeline_nav_query": urlencode({"before": NEIGHBOUR_DEFAULT, "after": NEIGHBOUR_DEFAULT}),
            "timeline_selected_id": str(latest_id),
        }

    def index(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["dashboard_stats"] = get_dashboard_stats()
        timeline_context = cache.get(RECENT_TIMELINE_CACHE_KEY)
        if timeline_context is None:
            timeline_context = self._latest_job_timeline()
            cache.set(RECENT_TIMELINE_CACHE_KEY, timeline_context, RECENT_TIMELINE_CACHE_TTL_SECONDS)
        extra_context.update(timeline_context)
        return super().index(request, extra_context)


# Swap the class of the default site so all existing registrations are kept
# (including django.contrib.auth models registered by Django itself).
admin.site.__class__ = QiskitAdminSite
