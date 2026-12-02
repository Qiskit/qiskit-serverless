"""Tests for BalanceFillerJobs.

These run against a real database because the whole point of the task is its
queries: the compute-profile filter, the filler filter, and the status sets.
Only the three external boundaries are mocked (Code Engine submit, COS
arguments upload, and the runner used to cancel a fleet).
"""

import logging
from unittest.mock import MagicMock, patch

import pytest
from prometheus_client import CollectorRegistry

from core.config_key import ConfigKey
from core.models import ComputeProfile, Config, FunctionSize, Job, JobEvent, JobStoragePaths, Program
from core.model_managers.job_events import JobEventContext
from core.services.runners import RunnerError, RunnerRetryableError
from core.services.storage.job_storage_paths import get_storage_paths
from scheduler.main import Main
from scheduler.metrics.scheduler_metrics_collector import SchedulerMetrics
from scheduler.tasks.balance_filler_jobs import BalanceFillerJobs, RETRY_AFTER_LOOPS
from tests.utils import TestUtils

pytestmark = pytest.mark.django_db

_MOD = "scheduler.tasks.balance_filler_jobs"
# the cancel now goes out from JobTransitionService, so that is where get_runner is looked up
_RUNNER = "core.services.job_transitions.get_runner"
_PROFILE = "160x1792x8h100"
# The filler jobs are owned by whoever owns the filler function, so the author of the
# program and the author the balancer writes on its jobs are the same user.
_AUTHOR = "filler_program_owner"
_PROVIDER = "filler-provider"
_FUNCTION = f"{_PROVIDER}/filler-function"


def _make_task():
    kill_signal = MagicMock()
    kill_signal.received = False
    return BalanceFillerJobs(kill_signal=kill_signal, metrics=MagicMock())


@pytest.fixture
def filler_program():
    """A Fleets program with a Code Engine project and a default size on the scarce profile."""
    Config.add_defaults()
    program = TestUtils.create_program(
        program_title="filler-function",
        author=_AUTHOR,
        provider=_PROVIDER,
        runner=Program.FLEETS,
        code_engine_project=TestUtils.get_or_create_ce_project(
            project_name="ce-filler",
            project_id="ce-id",
            cos_bucket_user_data_name="filler-bucket",
            cos_bucket_provider_data_name="filler-provider-bucket",
        ),
    )
    profile = ComputeProfile.objects.create(compute_profile_id=_PROFILE, cpu="160", memory="1792", gpu="8h100")
    program.default_size = FunctionSize.objects.create(function=program, function_size="l", compute_profile=profile)
    program.save()
    Config.set(ConfigKey.FILLER_ENABLED, "true")
    Config.set(ConfigKey.FILLER_FUNCTION, _FUNCTION)
    Config.set(ConfigKey.FILLER_SLOTS, "4")
    return program


def _run(task, times=1):
    """Run `times` scheduler iterations with the three external boundaries mocked out.

    One filler job is created per iteration, so filling N slots takes N iterations, and
    the returned call counts are the totals across all of them.
    """
    with (
        patch.object(task.submitter, "submit", side_effect=_fake_submit) as submit,
        patch(f"{_MOD}.get_arguments_storage") as arguments,
        patch(_RUNNER) as runner,
    ):
        for _ in range(times):
            task.run()
    return submit, arguments, runner


def _fake_submit(job, ctx, context=None):  # pylint: disable=unused-argument
    """Stand in for FleetsJobSubmitter.submit: write PENDING and report that it was reached."""
    job.update_fields({"status": Job.PENDING})
    return True


def test_creates_filler_jobs_up_to_the_configured_slots(filler_program):
    """With no real jobs and four slots, four iterations create four filler jobs."""
    task = _make_task()

    submit, arguments, _ = _run(task, times=4)

    fillers = Job.objects.filter(filler=True)
    assert fillers.count() == 4
    assert JobStoragePaths.objects.filter(job__in=fillers).count() == 4
    assert submit.call_count == 4
    assert arguments.call_count == 4
    assert {job.compute_profile for job in fillers} == {filler_program.default_size.compute_profile}
    assert {job.compute_profile_id for job in fillers} == {_PROFILE}
    assert {job.runner for job in fillers} == {Program.FLEETS}
    assert {job.author for job in fillers} == {filler_program.author}
    assert {job.size_source for job in fillers} == {Job.SIZE_SOURCE_NONE}
    assert {job.function_size_name for job in fillers} == {filler_program.default_size.function_size}
    assert {job.ce_project_id for job in fillers} == {filler_program.code_engine_project.project_id}
    assert submit.call_args.kwargs["context"] is JobEventContext.FILLER_SUBMIT
    # The arguments are uploaded to the same paths that are saved on the row
    last = fillers.order_by("-created").first()
    assert arguments.call_args.args == (last, get_storage_paths(last))


def test_the_function_can_be_named_by_id_instead_of_provider_and_title(filler_program):
    """A value with no slash is the Program id, which resolves to the same function."""
    Config.set(ConfigKey.FILLER_FUNCTION, str(filler_program.id))
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 1
    assert Job.objects.filter(filler=True).count() == 1


def test_real_running_jobs_reduce_the_number_of_filler_jobs(filler_program):
    """Two real jobs on the profile leave room for two filler jobs."""
    for index in range(2):
        TestUtils.create_job(
            author=f"real_user_{index}",
            program=filler_program,
            status=Job.RUNNING,
            runner=Program.FLEETS,
            compute_profile=filler_program.default_size.compute_profile,
        )
    task = _make_task()

    _run(task, times=4)

    assert Job.objects.filter(filler=True).count() == 2


def test_a_prefixed_profile_row_still_counts_real_jobs(filler_program):
    """Occupancy is counted on the ComputeProfile row, not on the profile string.

    The size paths store the prefixed key verbatim while this task normalizes it, so a
    string comparison would count zero real jobs and over-provision the node.
    """
    prefixed = ComputeProfile.objects.create(
        compute_profile_id="gx3d-160x1792x8h100", cpu="160", memory="1792", gpu="8h100"
    )
    filler_program.default_size.compute_profile = prefixed
    filler_program.default_size.save()
    TestUtils.create_job(
        author="real_user",
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=prefixed,
    )
    task = _make_task()

    _run(task, times=4)

    assert Job.objects.filter(filler=True).count() == 3


def test_real_jobs_on_another_profile_do_not_count(filler_program):
    """A running job on a different compute profile leaves all four slots to fill."""
    other = ComputeProfile.objects.create(compute_profile_id="16x128", cpu="16", memory="128")
    TestUtils.create_job(
        author="real_user",
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=other,
    )
    task = _make_task()

    _run(task, times=4)

    assert Job.objects.filter(filler=True).count() == 4


def test_stops_the_oldest_filler_jobs_when_there_are_too_many(filler_program):
    """Lowering the slots stops the excess, oldest first, and cancels the fleet."""
    jobs = [
        TestUtils.create_job(
            author=_AUTHOR,
            program=filler_program,
            status=Job.RUNNING,
            runner=Program.FLEETS,
            compute_profile=filler_program.default_size.compute_profile,
            filler=True,
            fleet_id=f"fleet-{index}",
        )
        for index in range(3)
    ]
    Config.set(ConfigKey.FILLER_SLOTS, "1")
    task = _make_task()

    _run(task)

    jobs[0].refresh_from_db()
    jobs[1].refresh_from_db()
    jobs[2].refresh_from_db()
    assert jobs[0].status == Job.STOPPING
    assert jobs[1].status == Job.STOPPING
    assert jobs[2].status == Job.RUNNING
    assert JobEvent.objects.filter(job=jobs[0], context=JobEventContext.FILLER_STOP).exists()


def test_a_draining_filler_does_not_take_the_place_of_a_shed(filler_program):
    """A STOPPING filler counts toward the target but cannot be shed again, so the stops come from
    the rest. Picking it instead would shed one fewer than the excess and leave the profile over
    target, or, once it reaches STOPPED, under it."""
    jobs = [
        TestUtils.create_job(
            author=_AUTHOR,
            program=filler_program,
            status=status,
            runner=Program.FLEETS,
            compute_profile=filler_program.default_size.compute_profile,
            filler=True,
            fleet_id=f"fleet-{index}",
        )
        # Two draining rows push the live count below the target, which is the case that
        # over-sheds: an unguarded `stoppable[: 2 - 3]` is `stoppable[:-1]` and stops a live one.
        for index, status in enumerate([Job.RUNNING, Job.RUNNING, Job.STOPPING, Job.STOPPING])
    ]
    Config.set(ConfigKey.FILLER_SLOTS, "3")
    task = _make_task()

    _run(task)

    for job in jobs:
        job.refresh_from_db()
    # Four count toward a target of three, two are already draining, so nothing more is owed.
    assert [job.status for job in jobs] == [Job.RUNNING, Job.RUNNING, Job.STOPPING, Job.STOPPING]


def test_does_nothing_when_the_count_already_matches(filler_program):
    """Four filler jobs and four slots means no submit and no stop."""
    for index in range(4):
        TestUtils.create_job(
            author=_AUTHOR,
            program=filler_program,
            status=Job.RUNNING,
            runner=Program.FLEETS,
            compute_profile=filler_program.default_size.compute_profile,
            filler=True,
            fleet_id=f"fleet-{index}",
        )
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 0
    assert Job.objects.filter(filler=True, status=Job.RUNNING).count() == 4


def test_zero_slots_stops_every_filler_job(filler_program):
    """FILLER_SLOTS=0 is the same as switching the feature off: clean everything up."""
    TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id="fleet-0",
    )
    Config.set(ConfigKey.FILLER_SLOTS, "0")
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 0
    assert Job.objects.filter(filler=True, status=Job.STOPPING).count() == 1


@pytest.mark.parametrize(
    "config_key,value",
    [
        (ConfigKey.FILLER_ENABLED, "false"),
        (ConfigKey.FILLER_FUNCTION, ""),
        (ConfigKey.FILLER_FUNCTION, "neither-a-name-nor-an-id"),
        (ConfigKey.FILLER_FUNCTION, "filler-provider/"),
        (ConfigKey.FILLER_FUNCTION, "filler-provider/does-not-exist"),
        (ConfigKey.MAINTENANCE, "true"),
    ],
)
def test_deactivated_stops_every_filler_job(filler_program, config_key, value):
    """Every deactivated condition creates nothing and cleans up what is running."""
    TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id="fleet-0",
    )
    Config.set(config_key, value)
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 0
    assert Job.objects.filter(filler=True, status=Job.STOPPING).count() == 1


def test_a_program_without_a_default_size_deactivates_the_feature(filler_program):
    """No default_size means no profile to derive, so the feature is off."""
    filler_program.default_size = None
    filler_program.save()
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 0
    assert Job.objects.filter(filler=True).count() == 0


def test_a_ray_program_deactivates_the_feature(filler_program):
    """A filler program on the Ray runner would write its arguments to the wrong storage."""
    filler_program.runner = Program.RAY
    filler_program.save()
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 0
    assert Job.objects.filter(filler=True).count() == 0


def test_an_inactive_code_engine_project_deactivates_the_feature(filler_program):
    """FleetsRunner refuses an inactive project, so submitting would only make FAILED jobs."""
    project = filler_program.code_engine_project
    project.active = False
    project.save()
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 0
    assert Job.objects.filter(filler=True).count() == 0


def test_a_disabled_filler_program_deactivates_the_feature(filler_program):
    """Disabling the function in the admin is the intuitive way to switch this off."""
    filler_program.disabled = True
    filler_program.save()
    task = _make_task()

    submit, _, _ = _run(task)

    assert submit.call_count == 0
    assert Job.objects.filter(filler=True).count() == 0


def test_a_filler_job_that_was_never_submitted_is_discarded(filler_program):
    """A filler job stuck in QUEUED with no fleet would otherwise hold a slot forever."""
    stuck = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.QUEUED,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
    )
    task = _make_task()

    _run(task)

    stuck.refresh_from_db()
    assert stuck.status == Job.FAILED
    assert JobEvent.objects.filter(job=stuck, context=JobEventContext.FILLER_FAILED).exists()


def test_mark_failed_does_not_raise_when_the_job_already_turned_terminal(filler_program):
    """Something else may have already moved this job to a terminal status; the transition
    then raises InvalidJobTransitionException, which _mark_failed must swallow rather than
    let crash the balancer."""
    job = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.SUCCEEDED,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
    )
    task = _make_task()

    task._mark_failed(job)  # must not raise

    job.refresh_from_db()
    assert job.status == Job.SUCCEEDED


def test_a_job_that_already_turned_terminal_is_not_counted_as_stopped(filler_program):
    """A stop that lost the race must not be counted as the one that ended the job."""
    job = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.SUCCEEDED,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id="fleet-done",
    )
    task = _make_task()

    with patch(_RUNNER) as runner:
        runner.return_value.stop.return_value = True
        task._stop_one_filler_job(job)  # pylint: disable=protected-access

    task.metrics.increment_filler_jobs_stopped.assert_not_called()
    assert Job.objects.get(pk=job.pk).status == Job.SUCCEEDED


def test_an_accepted_cancel_is_counted_by_the_poller_not_here(filler_program):
    """The row goes to STOPPING, so UpdateFleetsJobsStatuses counts it when it writes the terminal
    status. Counting here too would double count, and counting here instead would count a cancel
    that was sent but never landed."""
    job = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id="fleet-live",
    )
    task = _make_task()

    with patch(_RUNNER) as runner:
        runner.return_value.stop.return_value = True
        task._stop_one_filler_job(job)  # pylint: disable=protected-access

    assert Job.objects.get(pk=job.pk).status == Job.STOPPING
    task.metrics.increment_filler_jobs_stopped.assert_not_called()


def test_nothing_left_to_cancel_is_counted_here(filler_program):
    """STOPPED already, so the poller never sees this row and this is the only place to count it."""
    job = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id="fleet-gone",
    )
    task = _make_task()

    with patch(_RUNNER) as runner:
        runner.return_value.stop.return_value = False
        task._stop_one_filler_job(job)  # pylint: disable=protected-access

    assert Job.objects.get(pk=job.pk).status == Job.STOPPED
    task.metrics.increment_filler_jobs_stopped.assert_called_once()


def test_filler_jobs_on_another_profile_are_always_stopped(filler_program):
    """Re-pointing the profile stops the filler jobs left on the old one.

    The old row normalizes to the same string as the protected one, so only the row
    tells them apart: classifying on the string would leave these jobs running forever.
    """
    old_row = ComputeProfile.objects.create(
        compute_profile_id="gx3d-160x1792x8h100", cpu="160", memory="1792", gpu="8h100"
    )
    stale = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=old_row,
        filler=True,
        fleet_id="fleet-stale",
    )
    task = _make_task()

    submit, _, _ = _run(task, times=4)

    stale.refresh_from_db()
    assert stale.status == Job.STOPPING
    # The stale one never counted towards the target, so all four slots are filled.
    assert submit.call_count == 4


def test_filler_jobs_of_another_program_are_always_stopped(filler_program):
    """Re-pointing the feature at another program stops the filler jobs of the old one.

    They sit on the right profile, so the profile half of the check alone leaves them
    running while they hold that capacity with the code the operator replaced.
    """
    old_program = TestUtils.create_program(
        program_title="old-filler-function",
        author="filler_program_owner",
        runner=Program.FLEETS,
    )
    stale = TestUtils.create_job(
        author=_AUTHOR,
        program=old_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id="fleet-old-program",
    )
    task = _make_task()

    submit, _, _ = _run(task, times=4)

    stale.refresh_from_db()
    assert stale.status == Job.STOPPING
    # It never counted towards the target either, so all four slots are filled.
    assert submit.call_count == 4


def test_one_filler_job_is_submitted_per_loop(filler_program):
    """The shortfall is filled one job per iteration, not all at once."""
    Config.set(ConfigKey.FILLER_SLOTS, "10")
    task = _make_task()

    submit, _, _ = _run(task, times=3)

    assert submit.call_count == 3
    assert Job.objects.filter(filler=True).count() == 3


def test_the_occupancy_of_the_protected_profile_is_reported(filler_program):
    """The gauge that says whether the feature is doing its job at all."""
    for index in range(2):
        TestUtils.create_job(
            author=f"real_user_{index}",
            program=filler_program,
            status=Job.RUNNING,
            runner=Program.FLEETS,
            compute_profile=filler_program.default_size.compute_profile,
        )
    task = _make_task()

    _run(task, times=4)

    task.metrics.set_filler_profile_slots.assert_called_with(4)
    task.metrics.set_filler_profile_jobs.assert_any_call(2, "real")
    task.metrics.set_filler_profile_jobs.assert_any_call(2, "filler")


def test_the_occupancy_series_go_away_when_the_feature_is_off(filler_program):
    """An absent series says nothing was measured, which beats a zero that lies."""
    Config.set(ConfigKey.FILLER_ENABLED, "false")
    task = _make_task()

    _run(task)

    task.metrics.set_filler_profile_slots.assert_called_once_with(0)
    task.metrics.clear_filler_profile_jobs.assert_called_once()


def _stuck_filler_job(filler_program, *, fleet_id):
    """A running filler job on the protected profile, with the feature's slots set to zero so the
    balancer sheds it."""
    job = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.RUNNING,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id=fleet_id,
    )
    Config.set(ConfigKey.FILLER_SLOTS, "0")
    return job


def test_a_fleet_that_cannot_be_cancelled_keeps_the_job_active(filler_program):
    """A failed cancel leaves the job active so the next loop retries it."""
    job = _stuck_filler_job(filler_program, fleet_id="fleet-stuck")
    task = _make_task()

    with (
        patch.object(task.submitter, "submit"),
        patch(f"{_MOD}.get_arguments_storage"),
        patch(_RUNNER) as runner,
    ):
        runner.return_value.stop.side_effect = RunnerError("Code Engine said no")
        task.run()

    job.refresh_from_db()
    assert job.status == Job.RUNNING


def test_an_undeliverable_cancel_keeps_the_filler_job_active(filler_program):
    """One try per cycle: nothing is written, so the next cycle asks again."""
    job = _stuck_filler_job(filler_program, fleet_id="fleet-429")
    task = _make_task()

    with (
        patch.object(task.submitter, "submit"),
        patch(f"{_MOD}.get_arguments_storage"),
        patch(_RUNNER) as runner,
    ):
        runner.return_value.stop.side_effect = RunnerRetryableError("Too Many Requests")
        task.run()

    job.refresh_from_db()
    assert job.status == Job.RUNNING


def test_a_paused_region_sends_no_filler_cancel(filler_program):
    """The breaker is shared with the submit, so a region that stopped answering stops the shedding too."""
    job = _stuck_filler_job(filler_program, fleet_id="fleet-paused")
    task = _make_task()
    task.canceller = MagicMock()
    task.canceller.paused.return_value = True

    with (
        patch.object(task.submitter, "submit"),
        patch(f"{_MOD}.get_arguments_storage"),
        patch(_RUNNER) as runner,
    ):
        task.run()

    job.refresh_from_db()
    assert job.status == Job.RUNNING
    runner.return_value.stop.assert_not_called()
    task.canceller.cancel.assert_not_called()


def test_a_draining_filler_job_gets_no_second_cancel(filler_program):
    """The drain and stale paths pass unfiltered lists, so without the STOPPING guard a filler that
    is already draining is cancelled again every tick and the 409 is swallowed."""
    job = TestUtils.create_job(
        author=_AUTHOR,
        program=filler_program,
        status=Job.STOPPING,
        runner=Program.FLEETS,
        compute_profile=filler_program.default_size.compute_profile,
        filler=True,
        fleet_id="fleet-draining",
    )
    Config.set(ConfigKey.FILLER_ENABLED, "false")
    task = _make_task()

    _, _, runner = _run(task, times=2)

    job.refresh_from_db()
    assert job.status == Job.STOPPING
    runner.return_value.stop.assert_not_called()


def test_a_failed_creation_waits_out_the_delay_before_trying_again(filler_program):
    """A COS problem must mean one attempt a minute, not one a second."""
    task = _make_task()

    with (
        patch.object(task.submitter, "submit"),
        patch(f"{_MOD}.get_arguments_storage", side_effect=ValueError("no bucket")) as arguments,
        patch(_RUNNER),
    ):
        task.run()
        assert arguments.call_count == 1

        for _ in range(RETRY_AFTER_LOOPS):
            task.run()
        assert arguments.call_count == 1, "the delay was not served out in full"

        task.run()
        assert arguments.call_count == 2, "the retry never came"

    assert Job.objects.filter(filler=True).count() == 0


def test_no_filler_job_is_created_while_its_region_is_paused(filler_program):
    task = _make_task()
    task.submitter = MagicMock()
    task.submitter.paused.return_value = True

    submit, arguments, _ = _run(task)

    submit.assert_not_called()
    arguments.assert_not_called()
    assert Job.objects.filter(filler=True).count() == 0
    task.submitter.paused.assert_called_with(filler_program.code_engine_project.region)


def test_an_unavailable_submit_fails_the_row_without_the_retry_delay(filler_program):
    task = _make_task()

    with (
        patch.object(task.submitter, "submit", side_effect=RunnerRetryableError("Too Many Requests")),
        patch(f"{_MOD}.get_arguments_storage"),
        patch(_RUNNER),
    ):
        task.run()

    assert Job.objects.get(filler=True).status == Job.FAILED
    assert task._retry_loops == 0  # pylint: disable=protected-access


def test_a_creation_that_fails_before_the_submit_discards_the_row(filler_program):
    """A row that was saved but never submitted is discarded in the same loop."""
    task = _make_task()

    with (
        patch.object(task.submitter, "submit", side_effect=ValueError("no runner")),
        patch(f"{_MOD}.get_arguments_storage"),
        patch(_RUNNER),
    ):
        task.run()

    job = Job.objects.get(filler=True)
    assert job.status == Job.FAILED
    assert JobEvent.objects.filter(job=job, context=JobEventContext.FILLER_FAILED).exists()


def test_the_balancer_does_not_share_a_loop_with_the_fleets_status_update(settings):
    """The status update runs alone in its loop, so a slow balancer can never delay it.

    The balancer no longer runs right after the update, so the real-job count it reads can be one iteration of the
    update loop old. That is harmless: filler jobs are excluded from the real count, and the balancer only needs
    it to be about right.
    """
    # A different port from tests/scheduler/test_main.py, which also constructs a
    # real Main and binds SITE_HOST, so the two cannot collide.
    settings.SITE_HOST = "http://127.0.0.1:8201"
    scheduler_main = Main(metrics=SchedulerMetrics(CollectorRegistry()))
    try:
        loop_of = {type(task).__name__: loop.name for loop in scheduler_main.loops for task in loop.tasks}
        assert loop_of["UpdateFleetsJobsStatuses"] == "fleets-update"
        assert loop_of["BalanceFillerJobs"] == "fleets-schedule"
    finally:
        scheduler_main.stop_http_server()
