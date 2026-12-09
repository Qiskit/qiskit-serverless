"""Unit tests for what the scheduler does with each blocked-instance event: keep BlockedInstance a mirror of the
blocked instances."""

import pytest
from django.db.models import Q

from core.config_key import ConfigKey
from core.ibm_cloud.event_streams.kafka_consumer import InvalidEventError
from core.models import BlockedCloudResource, BlockedInstance, Config, blocked_jobs_filter
from core.services.blocked_instance_events import BlockedInstanceEventsService

_CRN = "crn:v1:bluemix:public:quantum-computing:us-east:a/acc-1:instance-1::"


@pytest.mark.django_db
class TestBlockedInstance:
    """Events on the instances topic keep BlockedInstance a mirror of the blocked instances."""

    def _handle(self, payload: dict) -> None:
        BlockedInstanceEventsService().handle(payload, "key", "us-east", "instances-topic")

    def test_an_event_blocks_and_a_deleted_event_unblocks_the_instance(self):
        """Blocking twice keeps one row, the row matches the instance's jobs, and a deleted event lifts it."""
        Config.add_defaults()
        Config.set(ConfigKey.BLOCKED_JOBS_STOP_ENABLED, "true")
        event = {"instance_crn": _CRN, "total_time": 10, "execution_limit": 5}

        self._handle(event)
        self._handle(event)
        assert list(BlockedInstance.objects.values_list("instance_crn", flat=True)) == [_CRN]
        assert BlockedInstance.blocks(_CRN)
        assert blocked_jobs_filter() == Q(instance_crn__in=[_CRN])
        assert not BlockedCloudResource.objects.exists()

        self._handle({**event, "deleted": True})
        assert not BlockedInstance.objects.exists()
        assert blocked_jobs_filter() is None

    @pytest.mark.parametrize(
        "payload", [{}, {"instance_crn": ""}, {"instance_crn": 1}, {"instance_crn": _CRN, "deleted": "no"}]
    )
    def test_an_invalid_event_raises(self, payload):
        """An event that can never be handled is reported invalid, not retried."""
        with pytest.raises(InvalidEventError):
            self._handle(payload)
