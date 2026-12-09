"""What the scheduler does with each blocked-instance event consumed from Event Streams: keep
BlockedInstance a mirror of the instances billing-service blocks for exceeding their total allocation.

The topic publishes state the same way the blocked-account-plan topics do: an event with deleted absent or
false for an instance that became blocked, and deleted true for one that recovered. Applying an event twice
is a no-op, as the at-least-once consumer needs.
"""

import logging

from core.ibm_cloud.event_streams.kafka_consumer import InvalidEventError
from core.models import BlockedInstance

logger = logging.getLogger("core.services.blocked_instance_events")


class BlockedInstanceEventsService:
    """Keeps BlockedInstance a mirror of the blocked instances, one event at a time."""

    def handle(self, payload: dict, key: str | None, region: str, _topic: str) -> None:
        """Block or unblock the event's instance.

        Raises:
            InvalidEventError: instance_crn is missing, empty, not a string or too long to store, or deleted is
                not a boolean.
        """
        instance_crn = payload.get("instance_crn")
        if not isinstance(instance_crn, str) or instance_crn == "":
            raise InvalidEventError(f"instance_crn is missing or not a string (key={key})")
        max_length = BlockedInstance._meta.get_field("instance_crn").max_length
        if len(instance_crn) > max_length:
            raise InvalidEventError(f"instance_crn is longer than {max_length} characters (key={key})")
        deleted = payload.get("deleted")
        if deleted is not None and not isinstance(deleted, bool):
            raise InvalidEventError(f"deleted is a {type(deleted).__name__}, not a boolean (key={key})")

        if deleted:
            removed, _ = BlockedInstance.objects.filter(instance_crn=instance_crn).delete()
            logger.info("Unblocked instance: region=%s instance_crn=%s removed=%s", region, instance_crn, bool(removed))
            return
        _, created = BlockedInstance.objects.get_or_create(instance_crn=instance_crn)
        logger.info("Blocked instance: region=%s instance_crn=%s created=%s", region, instance_crn, created)
