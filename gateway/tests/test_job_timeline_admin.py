"""Tests for the Job Timeline admin page."""

import re
from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from api.domain.job_timeline import _jobs_from_queryset, compute_timeline, FILLER_TEXT_COLOR, render_job_timeline
from core.domain.business_models import BusinessModel
from core.model_managers.job_events import JobEventContext, JobEventOrigin
from core.models import ComputeProfile, Job, JobEvent, Program, Provider


def _job_with_events(
    status=Job.SUCCEEDED, compute_profile="bx3d-24x120", base=None, runner=Program.FLEETS, **extra_fields
):
    """Create one Job plus a QUEUED/PENDING/RUNNING/<status> JobEvent trail with known gaps.

    `JobEvent.created` and `Job.created` are `auto_now_add`, so Django ignores any value passed
    to `.create()` for them — the only way to control the timestamps is to create the rows first,
    then overwrite `created` with a bulk `.update()`, which issues a raw UPDATE and bypasses
    `auto_now_add` entirely. That's what the four `.update()` calls below are for.

    `base` defaults to "now" but can be passed in explicitly so two jobs share the exact same
    starting point (needed by the overlap test below — computing "now" twice, once per job,
    could in theory land a second apart and make the test flaky around a second boundary).

    `extra_fields` is forwarded straight to `Job.objects.create` (e.g. `account_id=...`), for
    tests that need to check the job details panel.
    """
    if base is None:
        base = timezone.now().replace(microsecond=0)
    user = User.objects.create_user(username=f"u{uuid4().hex[:8]}", password="x")
    provider = Provider.objects.create(name=f"P{uuid4().hex[:8]}")
    program = Program.objects.create(title="t", author=user, provider=provider)
    # The timeline reads the profile through job.compute_profile_id (the FK), so the
    # value under test has to live on a ComputeProfile row, not a bare string column.
    profile = None
    if compute_profile is not None:
        profile, _ = ComputeProfile.objects.get_or_create(compute_profile_id=compute_profile)
    job = Job.objects.create(
        author=user,
        program=program,
        status=status,
        compute_profile=profile,
        runner=runner,
        **extra_fields,
    )

    queued_event = job.job_events.add_status_event(
        job_id=job.id, origin=JobEventOrigin.API, context=JobEventContext.RUN_PROGRAM, status=Job.QUEUED
    )
    pending_event = job.job_events.add_status_event(
        job_id=job.id, origin=JobEventOrigin.SCHEDULER, context=JobEventContext.SCHEDULE_JOBS, status=Job.PENDING
    )
    running_event = job.job_events.add_status_event(
        job_id=job.id, origin=JobEventOrigin.SCHEDULER, context=JobEventContext.UPDATE_JOB_STATUS, status=Job.RUNNING
    )
    final_event = job.job_events.add_status_event(
        job_id=job.id, origin=JobEventOrigin.SCHEDULER, context=JobEventContext.UPDATE_JOB_STATUS, status=status
    )

    JobEvent.objects.filter(pk=queued_event.pk).update(created=base)
    JobEvent.objects.filter(pk=pending_event.pk).update(created=base + timedelta(seconds=5))
    JobEvent.objects.filter(pk=running_event.pk).update(created=base + timedelta(seconds=51))
    JobEvent.objects.filter(pk=final_event.pk).update(created=base + timedelta(seconds=99))
    return job


@pytest.mark.django_db
def test_render_job_timeline_reports_per_state_durations_and_outcome():
    job = _job_with_events()

    context = render_job_timeline(Job.objects.filter(pk=job.pk).prefetch_related("job_events"))

    assert context["timeline_jobs_count"] == 1
    svg = context["timeline_svg"]
    assert str(job.id)[:8] in svg
    # pending ran from base+5s to base+51s, running from base+51s to base+99s: both segments
    # are wide enough in a single-job chart to carry their own status and duration inline
    assert ">PENDING 46s<" in svg
    assert ">RUNNING 48s<" in svg
    assert ">SUCCEEDED<" in svg  # same wording as the job list's status badge


@pytest.mark.django_db
def test_compute_timeline_falls_back_to_created_when_there_is_no_queued_event():
    """A filler job's row is written with status=QUEUED directly (BalanceFillerJobs calls
    job.save(), never add_status_event, for that first status), so its first real JobEvent is
    the later transition to PENDING. _job_with_events always adds a QUEUED event, so this
    builds the event trail by hand instead to exercise the gap."""
    base = timezone.now().replace(microsecond=0)
    user = User.objects.create_user(username=f"u{uuid4().hex[:8]}", password="x")
    program = Program.objects.create(title="t", author=user)
    job = Job.objects.create(author=user, program=program, status=Job.PENDING, runner=Program.FLEETS, filler=True)
    Job.objects.filter(pk=job.pk).update(created=base)
    pending_event = job.job_events.add_status_event(
        job_id=job.id, origin=JobEventOrigin.SCHEDULER, context=JobEventContext.FILLER_SUBMIT, status=Job.PENDING
    )
    JobEvent.objects.filter(pk=pending_event.pk).update(created=base + timedelta(seconds=5))

    jobs = _jobs_from_queryset(Job.objects.filter(pk=job.pk).prefetch_related("job_events"))
    timeline = compute_timeline(jobs[0])

    assert timeline["t_queue"] == base


@pytest.mark.django_db
def test_render_job_timeline_marks_filler_jobs_with_a_hatch_and_grey_text():
    job = _job_with_events(filler=True)

    context = render_job_timeline(Job.objects.filter(pk=job.pk).prefetch_related("job_events"))

    svg = context["timeline_svg"]
    # pointer-events="none" is only on the hatch drawn over a gantt bar, not on the concurrency area
    assert 'fill="url(#qs-filler-hatch)" pointer-events="none"' in svg
    assert f'fill="{FILLER_TEXT_COLOR}"' in svg
    assert "qs-swatch--filler" in context["timeline_legend"]
    assert "qs-swatch--stopping" in context["timeline_legend"]


def _area_top(svg, fill):
    """Highest point (smallest y, since y grows downwards) of the concurrency area with this fill."""
    path_d = re.search(rf'<path class="conc-path is-visible"[^>]*d="([^"]+)"[^>]*fill="{re.escape(fill)}"', svg)
    assert path_d, f"no visible concurrency area filled with {fill}"
    return min(float(y) for y in re.findall(r"[ML] [\d.]+ ([\d.]+)", path_d.group(1)))


@pytest.mark.django_db
def test_render_job_timeline_stacks_the_filler_jobs_under_the_concurrency_area():
    """The area counts every job, and the hatch over its bottom says how many of them are filler."""
    base = timezone.now().replace(microsecond=0) - timedelta(minutes=10)
    real_jobs = [_job_with_events(status=Job.RUNNING, base=base) for _ in range(2)]
    filler_job = _job_with_events(status=Job.RUNNING, base=base, filler=True)

    context = render_job_timeline(
        Job.objects.filter(pk__in=[job.pk for job in real_jobs] + [filler_job.pk]).prefetch_related("job_events")
    )

    svg = context["timeline_svg"]
    assert "peak overlap: 3" in svg  # the three jobs overlap, filler job included
    # one filler out of three jobs, so the hatch has to stop well below the top of the area
    assert _area_top(svg, "url(#qs-filler-hatch)") > _area_top(svg, "#3b82f6")


@pytest.mark.django_db
def test_render_job_timeline_draws_a_single_concurrency_area_without_filler_jobs():
    """With no filler job in the selection the chart looks exactly as it did before."""
    job = _job_with_events(status=Job.RUNNING, base=timezone.now().replace(microsecond=0) - timedelta(minutes=10))

    context = render_job_timeline(Job.objects.filter(pk=job.pk).prefetch_related("job_events"))

    assert "url(#qs-filler-hatch)" not in context["timeline_svg"]


@pytest.mark.django_db
def test_render_job_timeline_extends_an_unfinished_job_up_to_now():
    base = timezone.now().replace(microsecond=0) - timedelta(minutes=10)
    job = _job_with_events(status=Job.RUNNING, base=base)

    context = render_job_timeline(Job.objects.filter(pk=job.pk).prefetch_related("job_events"))

    # RUNNING started at base+51s and the job has not finished, so its RUNNING segment runs on
    # until now: ten minutes minus those 51 seconds, that is nine minutes and change
    assert "RUNNING 9m " in context["timeline_svg"]


@pytest.mark.django_db
def test_render_job_timeline_lists_every_segment_after_the_bar_dimmed_in_its_status_color():
    base_a = timezone.now().replace(microsecond=0)
    base_b = base_a + timedelta(hours=10)
    job_a = _job_with_events(base=base_a)
    job_b = _job_with_events(base=base_b)

    context = render_job_timeline(Job.objects.filter(pk__in=[job_a.pk, job_b.pk]).prefetch_related("job_events"))

    svg = context["timeline_svg"]
    # each job's ~46s/48s segments are a tiny sliver of a ten-hour chart: not even the time alone
    # fits inside, so the bar says nothing and the summary after it carries the status name
    assert re.search(r'class="qs-out-time" fill="#[0-9a-fA-F]{6}"[^>]*>PENDING 46s<', svg)
    assert re.search(r'class="qs-out-time"[^>]*>RUNNING 48s<', svg)
    # the outcome comes first, right after the bar, and the times follow it
    assert svg.index(">SUCCEEDED<") < svg.index(">PENDING 46s<")


@pytest.mark.django_db
def test_render_job_timeline_keeps_the_time_after_the_bar_when_it_fits_inside_the_segment():
    base_a = timezone.now().replace(microsecond=0)
    job_a = _job_with_events(base=base_a)
    job_b = _job_with_events(base=base_a + timedelta(minutes=30))

    context = render_job_timeline(Job.objects.filter(pk__in=[job_a.pk, job_b.pk]).prefetch_related("job_events"))

    svg = context["timeline_svg"]
    # about 50px of chart per 46s segment: "PENDING 46s" needs 63, "46s" alone needs 20, so only the
    # time goes inside, and the full "PENDING 46s" is still listed after the bar
    assert ">PENDING 46s<" in svg
    assert re.search(r'class="qs-out-time"[^>]*>PENDING 46s<', svg)
    assert re.search(r'fill="#[0-9a-fA-F]{6}" text-anchor="middle" font-size="9">46s<', svg)


@pytest.mark.django_db
def test_render_job_timeline_flags_overlapping_running_jobs():
    shared_base = timezone.now().replace(microsecond=0)
    job_a = _job_with_events(base=shared_base)
    job_b = _job_with_events(status=Job.FAILED, base=shared_base)

    context = render_job_timeline(Job.objects.filter(pk__in=[job_a.pk, job_b.pk]).prefetch_related("job_events"))

    svg = context["timeline_svg"]
    # both jobs share the same base timestamp, so their RUNNING windows fully overlap: each
    # job's row label gets a "overlaps with 1 other job" badge, and each row names the other as
    # its overlap partner so the JS can highlight it on hover/click
    assert svg.count("⧉1") == 2
    assert f'data-overlaps="{job_b.id}"' in svg
    assert f'data-overlaps="{job_a.id}"' in svg


@pytest.mark.django_db
def test_render_job_timeline_does_not_flag_overlaps_across_runners():
    shared_base = timezone.now().replace(microsecond=0)
    job_ray = _job_with_events(base=shared_base, runner=Program.RAY)
    job_fleets = _job_with_events(status=Job.FAILED, base=shared_base, runner=Program.FLEETS)

    context = render_job_timeline(Job.objects.filter(pk__in=[job_ray.pk, job_fleets.pk]).prefetch_related("job_events"))

    # same RUNNING window, but Ray and Fleets run on separate infrastructure, so neither job
    # should be flagged as overlapping the other
    assert "⧉" not in context["timeline_svg"]


@pytest.mark.django_db
def test_render_job_timeline_orders_jobs_by_creation_oldest_first():
    job_old = _job_with_events()
    job_new = _job_with_events()

    context = render_job_timeline(Job.objects.filter(pk__in=[job_old.pk, job_new.pk]).prefetch_related("job_events"))

    svg = context["timeline_svg"]
    assert svg.index(str(job_old.id)[:8]) < svg.index(str(job_new.id)[:8])


@pytest.mark.django_db
def test_render_job_timeline_builds_a_runner_filter_bar():
    job = _job_with_events(runner=Program.RAY)

    context = render_job_timeline(Job.objects.filter(pk=job.pk).prefetch_related("job_events"))

    assert 'data-runner="ray"' in context["timeline_runner_filter_bar"]
    assert "Ray" in context["timeline_runner_filter_bar"]


@pytest.mark.django_db
def test_the_job_change_page_lets_an_operator_flip_the_filler_flag(client):
    """Marking a job as filler by hand is how the hatching is checked without running the balancer."""
    job = _job_with_events()
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    response = client.get(reverse("admin:api_job_change", args=[job.pk]))

    assert response.status_code == 200
    assert 'name="filler"' in response.content.decode()


@pytest.mark.django_db
def test_timeline_action_redirects_to_a_page_that_renders_the_selected_jobs(client):
    job = _job_with_events()
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    response = client.post(
        reverse("admin:api_job_changelist"),
        data={"action": "timeline_action", "_selected_action": [str(job.pk)]},
    )

    assert response.status_code == 302
    assert response.url == reverse("admin:job_timeline_view") + f"?ids={job.pk}"

    page = client.get(response.url)
    assert page.status_code == 200
    assert str(job.id)[:8] in page.content.decode()


@pytest.mark.django_db
def test_timeline_view_redirects_to_changelist_with_no_selection(client):
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    response = client.get(reverse("admin:job_timeline_view"))

    assert response.status_code == 302
    assert response.url == reverse("admin:api_job_changelist")


@pytest.mark.django_db
def test_timeline_view_redirects_to_changelist_with_a_malformed_id(client):
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    response = client.get(reverse("admin:job_timeline_view") + "?ids=not-a-uuid")

    assert response.status_code == 302
    assert response.url == reverse("admin:api_job_changelist")


@pytest.mark.django_db
def test_timeline_view_redirects_to_changelist_when_no_job_matches_the_ids(client):
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    response = client.get(reverse("admin:job_timeline_view") + f"?ids={uuid4()}")

    assert response.status_code == 302
    assert response.url == reverse("admin:api_job_changelist")


@pytest.mark.django_db
def test_render_job_timeline_escapes_a_compute_profile_that_looks_like_markup():
    # the compute profile is shown both on the chart label and in the job details panel
    job = _job_with_events(compute_profile="<script>alert(1)</script>")

    context = render_job_timeline(Job.objects.filter(pk=job.pk).prefetch_related("job_events"))

    assert "<script>" not in context["timeline_svg"]
    assert "<script>" not in context["timeline_job_details"]
    assert "&lt;script&gt;" in context["timeline_svg"]
    assert "&lt;script&gt;" in context["timeline_job_details"]


@pytest.mark.django_db
def test_render_job_timeline_shows_job_and_fleets_details():
    job = _job_with_events(
        business_model=BusinessModel.TRIAL,
        account_id="acct-1",
        instance_crn="crn:v1:bluemix:public:quantum-computing::a/acct-1:instance-1",
        fleet_id="fleet-1",
        ce_project_name="proj-1",
        ce_region="us-south",
    )

    context = render_job_timeline(Job.objects.filter(pk=job.pk).select_related("author").prefetch_related("job_events"))

    details = context["timeline_job_details"]
    assert f'data-job-id="{job.id}"' in details
    assert job.author.username in details
    assert BusinessModel.TRIAL in details
    assert "acct-1" in details
    assert "crn:v1:bluemix:public:quantum-computing::a/acct-1:instance-1" in details
    assert "fleet-1" in details
    assert "bx3d-24x120" in details  # compute_profile, listed under "Fleets"
    assert "proj-1" in details
    assert "us-south" in details
    assert '<span class="qs-detail-label">filler</span><span class="qs-detail-value">no</span>' in details
    assert f'data-job-id="{job.id}"' in context["timeline_svg"]  # the row itself is clickable


@pytest.mark.django_db
def test_render_job_timeline_details_say_when_a_job_is_filler():
    job = _job_with_events(filler=True)

    context = render_job_timeline(Job.objects.filter(pk=job.pk).select_related("author").prefetch_related("job_events"))

    assert (
        '<span class="qs-detail-label">filler</span><span class="qs-detail-value">yes</span>'
        in context["timeline_job_details"]
    )


@pytest.mark.django_db
def test_render_job_timeline_details_list_each_status_change_with_its_time_in_status():
    job = _job_with_events()

    context = render_job_timeline(Job.objects.filter(pk=job.pk).select_related("author").prefetch_related("job_events"))

    details = context["timeline_job_details"]
    assert '<table class="qs-events">' in details
    # QUEUED -> PENDING took 5s, PENDING -> RUNNING 46s, RUNNING -> SUCCEEDED 48s
    assert re.findall(r"<td>([\d]+s|-)</td></tr>", details) == ["5s", "46s", "48s", "-"]
    for status in ("QUEUED", "PENDING", "RUNNING", "SUCCEEDED"):
        assert f'data-status="{status}"' in details


@pytest.mark.django_db
def test_job_timeline_around_a_job_shows_ten_jobs_before_and_after_it(client):
    base = timezone.now().replace(microsecond=0)
    jobs = [_job_with_events(base=base + timedelta(minutes=i)) for i in range(25)]
    for i, job in enumerate(jobs):
        Job.objects.filter(pk=job.pk).update(created=base + timedelta(minutes=i))
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    page = client.get(reverse("admin:job_timeline_view") + f"?around={jobs[12].pk}")

    assert page.status_code == 200
    content = page.content.decode()
    assert "21 jobs" in content
    assert f'data-selected-job="{jobs[12].pk}"' in content
    assert f'data-job-id="{jobs[2].pk}"' in content and f'data-job-id="{jobs[22].pk}"' in content
    assert f'data-job-id="{jobs[1].pk}"' not in content and f'data-job-id="{jobs[23].pk}"' not in content


@pytest.mark.django_db
def test_job_timeline_around_a_job_highlights_it_and_a_click_on_another_job_travels_there(client):
    job = _job_with_events()
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    content = client.get(reverse("admin:job_timeline_view") + f"?around={job.pk}").content.decode()

    assert content.count('class="qs-focus-band"') == 1
    # clicking is what moves to another job, so the details panel has no Timeline button
    assert "qs-focus-btn" not in content
    assert 'data-around="1"' in content
    assert f'data-nav-base="{reverse("admin:job_timeline_view")}"' in content


@pytest.mark.django_db
def test_job_timeline_of_a_selection_keeps_the_timeline_button_in_each_job(client):
    job = _job_with_events()
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    content = client.get(reverse("admin:job_timeline_view") + f"?ids={job.pk}").content.decode()

    assert f'href="{reverse("admin:job_timeline_view")}?around={job.pk}"' in content
    assert 'data-around="1"' not in content


def _numbered_jobs(count):
    """`count` jobs created a minute apart, oldest first."""
    base = timezone.now().replace(microsecond=0) - timedelta(days=1)
    jobs = [_job_with_events(base=base + timedelta(minutes=i)) for i in range(count)]
    for i, job in enumerate(jobs):
        Job.objects.filter(pk=job.pk).update(
            created=base + timedelta(minutes=i), updated=base + timedelta(minutes=i + 2)
        )
    return jobs


@pytest.mark.django_db
def test_job_timeline_of_the_newest_job_fills_the_missing_side_so_the_total_stays_twenty(client):
    jobs = _numbered_jobs(30)
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    content = client.get(reverse("admin:job_timeline_view") + f"?around={jobs[-1].pk}").content.decode()

    assert "21 jobs" in content  # the newest job and the 20 before it
    assert f'data-job-id="{jobs[9].pk}"' in content and f'data-job-id="{jobs[8].pk}"' not in content
    assert "before=20&amp;after=10" in content  # the link that loads 10 earlier jobs
    assert "Load 10 later jobs" not in content  # there is nothing after the newest job


@pytest.mark.django_db
def test_job_timeline_keeps_the_expanded_counts_when_a_click_travels_to_another_job(client):
    jobs = _numbered_jobs(30)
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    content = client.get(
        reverse("admin:job_timeline_view") + f"?around={jobs[15].pk}&before=14&after=3"
    ).content.decode()

    assert 'data-nav-query="before=14&amp;after=3"' in content
    assert "18 jobs" in content


@pytest.mark.django_db
def test_job_timeline_window_shows_the_jobs_alive_around_the_start_and_cuts_the_rest(client):
    jobs = _numbered_jobs(3)
    far = _job_with_events(base=timezone.now().replace(microsecond=0) - timedelta(hours=1))
    Job.objects.filter(pk=far.pk).update(
        created=jobs[1].created + timedelta(hours=5), updated=jobs[1].created + timedelta(hours=5, minutes=2)
    )
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    content = client.get(reverse("admin:job_timeline_view") + f"?around={jobs[1].pk}&window=6h").content.decode()

    assert all(f'data-job-id="{job.pk}"' in content for job in jobs)
    assert f'data-job-id="{far.pk}"' not in content  # 5 hours later is outside +-3 hours


@pytest.mark.django_db
def test_home_timeline_is_focused_on_the_newest_job_and_a_click_travels_to_it(client):
    jobs = _numbered_jobs(5)
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))

    content = client.get("/backoffice/").content.decode()

    assert f'data-selected-job="{jobs[-1].pk}"' in content
    assert 'data-around="1"' in content
    assert content.count('class="qs-focus-band"') == 1
