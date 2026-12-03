"""Tests for the filters of the Job changelist in the backoffice: the date range, the compute profile and the counts."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from core.models import ComputeProfile, Job, Program


def _job(created, compute_profile="bx3d-24x120", status=Job.SUCCEEDED, minutes=2):
    """A Fleets job that started at `created` and was last touched `minutes` later."""
    author, _ = User.objects.get_or_create(username="author")
    profile, _ = ComputeProfile.objects.get_or_create(compute_profile_id=compute_profile)
    job = Job.objects.create(author=author, program=None, status=status, runner=Program.FLEETS, compute_profile=profile)
    # `created` and `updated` are stamped on insert, so the times under test are written afterwards
    Job.objects.filter(pk=job.pk).update(created=created, updated=created + timedelta(minutes=minutes))
    return job


def _admin_client(client):
    client.force_login(User.objects.create_superuser(username="admin", password="x", email="a@b.c"))
    return client


@pytest.mark.django_db
def test_changelist_show_counts_has_a_compute_profile_filter_and_splits_the_numbers(client):
    _job(timezone.now())

    content = _admin_client(client).get(reverse("admin:api_job_changelist") + "?_facets=True").content.decode()

    assert 'data-filter-title="compute profile"' in content.lower()
    assert '<span class="qs-facet-count">1</span>' in content
    assert "qs-facet-zero" in content


@pytest.mark.django_db
def test_changelist_active_between_keeps_the_jobs_that_touch_the_range_from_either_side(client):
    first_day = timezone.now() - timedelta(days=10)
    old = _job(first_day)
    recent = _job(first_day + timedelta(days=9))

    day = timezone.localtime(first_day).strftime("%Y-%m-%d")
    content = (
        _admin_client(client).get(reverse("admin:api_job_changelist") + f"?active_from={day}&active_to={day}").content
    ).decode()

    assert str(old.pk) in content
    assert str(recent.pk) not in content


@pytest.mark.django_db
def test_changelist_active_between_dates_sit_next_to_the_search_box_in_the_same_form(client):
    url = reverse("admin:api_job_changelist") + "?q=abc&active_from=2026-12-01&_facets=True"

    content = _admin_client(client).get(url).content.decode()

    start = content.index('id="changelist-search"')
    form = content[start : content.index("</form>", start)]
    assert 'name="q"' in form and 'value="abc"' in form
    assert form.count('name="active_from"') == 1 and 'value="2026-12-01"' in form  # not repeated as a hidden field
    assert 'name="active_to"' in form
    assert 'name="_facets"' in form  # the other parameters still travel with the search
    assert 'data-filter-title="Active between"' not in content  # nothing left in the sidebar
