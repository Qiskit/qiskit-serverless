"""Which jobs the timeline of a single job shows.

Two ways to pick them, both centered on the job the page was opened for:

- its neighbours: the N jobs created right before it and the M created right after it, which the
  operator can grow in steps;
- a window of time around its start (6 hours, 1 day, 7 days) or exactly its own span, with every
  job that was alive at some moment inside the window.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional
from uuid import UUID

from django.db.models import Q
from django.utils import timezone

from core.models import Job

NEIGHBOUR_DEFAULT = 10
NEIGHBOUR_STEP = 10
NEIGHBOUR_MAX = 100

# Rows a window can draw. A busy day has close to 300 jobs and a week more than a thousand, and
# every row is a fixed height, so past this many the page stops being readable.
WINDOW_MAX_JOBS = 400

WINDOW_JOB = "job"
WINDOWS = {"6h": timedelta(hours=6), "1d": timedelta(days=1), "7d": timedelta(days=7)}
WINDOW_LABELS = {"6h": "6 hours", "1d": "1 day", "7d": "7 days", WINDOW_JOB: "Job span"}

# extra room on each side when the window is the job's own span, as a share of that span
SPAN_MARGIN = 0.05
MIN_SPAN = timedelta(minutes=1)


@dataclass
class TimelineScope:
    """The jobs to draw, and what the page needs to know about how they were chosen."""

    job_ids: list = field(default_factory=list)
    more_before: bool = False
    more_after: bool = False
    window_start: Optional[datetime] = None
    window_end: Optional[datetime] = None
    # how many jobs the window held when it had to be cut to WINDOW_MAX_JOBS
    window_total: Optional[int] = None


def _before(created, job_id):
    return Q(created__lt=created) | Q(created=created, id__lt=job_id)


def _after(created, job_id):
    return Q(created__gt=created) | Q(created=created, id__gt=job_id)


def neighbour_scope(job_id: UUID, before: int, after: int) -> TimelineScope:
    """The job plus the `before` jobs created right before it and the `after` right after it.

    The total is always `before + after` neighbours when the table has that many: when one side
    runs short (the job is the last one, or the first), the jobs it lacks are taken from the other
    side instead. So the timeline of the newest job shows the newest 20, not 10.

    Ordered by (created, id) so jobs created in the same instant still have a stable place. Rows
    are read up to the total on each side, which covers the case where the other side is empty,
    and one more to know whether there is anything left to load.
    """
    job = Job.objects.filter(pk=job_id).values("id", "created").first()
    if job is None:
        return TimelineScope()
    created = job["created"]
    reach = before + after + 1
    earlier = list(
        Job.objects.filter(_before(created, job_id)).order_by("-created", "-id").values_list("id", flat=True)[:reach]
    )
    later = list(
        Job.objects.filter(_after(created, job_id)).order_by("created", "id").values_list("id", flat=True)[:reach]
    )
    take_before = min(len(earlier), before + max(0, after - len(later)))
    take_after = min(len(later), after + max(0, before - len(earlier)))
    return TimelineScope(
        job_ids=[*earlier[:take_before], job_id, *later[:take_after]],
        more_before=len(earlier) > take_before,
        more_after=len(later) > take_after,
    )


def window_scope(job_id: UUID, kind: str) -> TimelineScope:
    """Every job alive at some moment of a window centered on the job's start.

    `kind` is one of WINDOWS, or WINDOW_JOB for the job's own span (start to end, with a margin).
    A job still going counts as alive until now, so one stuck in a queue shows in every window
    that starts after it did.
    """
    job = Job.objects.filter(pk=job_id).values("id", "created", "updated", "status").first()
    if job is None:
        return TimelineScope()
    start = job["created"]
    if kind == WINDOW_JOB:
        end = job["updated"] if job["status"] in Job.TERMINAL_STATUSES else timezone.now()
        end = max(end, start + MIN_SPAN)
        margin = (end - start) * SPAN_MARGIN
        window_start, window_end = start - margin, end + margin
    else:
        half = WINDOWS[kind] / 2
        window_start, window_end = start - half, start + half

    touching = Job.objects.filter(created__lte=window_end).filter(
        Q(updated__gte=window_start) | ~Q(status__in=Job.TERMINAL_STATUSES)
    )
    total = touching.count()
    offset = 0
    if total > WINDOW_MAX_JOBS:
        # keep the rows around the job the page is about, not the oldest ones
        position = touching.filter(_before(start, job_id)).count()
        offset = max(0, min(position - WINDOW_MAX_JOBS // 2, total - WINDOW_MAX_JOBS))
    ids = list(touching.order_by("created", "id").values_list("id", flat=True)[offset : offset + WINDOW_MAX_JOBS])
    return TimelineScope(
        job_ids=ids,
        window_start=window_start,
        window_end=window_end,
        window_total=total if total > WINDOW_MAX_JOBS else None,
    )
