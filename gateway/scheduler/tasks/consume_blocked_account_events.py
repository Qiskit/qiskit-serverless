"""Consume blocked-account-plan and blocked-instance events from Kafka."""

import logging

from django.conf import settings

from core.ibm_cloud.event_streams import kafka_consumer
from core.ibm_cloud.event_streams.kafka_consumer import DrainStats, KafkaRegionalConsumer
from core.models import BlockedCloudResource
from core.services.blocked_account_events import BlockedAccountEventsService
from core.services.blocked_instance_events import BlockedInstanceEventsService

from scheduler.kill_signal import KillSignal
from scheduler.metrics.scheduler_metrics_collector import SchedulerMetrics
from .task import SchedulerTask

logger = logging.getLogger("scheduler.ConsumeBlockedAccountEvents")

_EVENT_OUTCOMES = {
    kafka_consumer.HANDLED: "handled",
    kafka_consumer.INVALID: "invalid",
    kafka_consumer.RETRY: "retry",
}
_ERROR_KINDS = {
    kafka_consumer.CONSUMER_ERROR: "consumer",
    kafka_consumer.COMMIT_ERROR: "commit",
    kafka_consumer.FATAL: "fatal",
}


def blocked_accounts_topics(environment: str) -> dict[str, str]:
    """The topics the blocked-account-plan events are published to, each with the reason its blocks are stored under."""
    return {
        f"quantum.{environment}.blocked-account-plans.v1": BlockedCloudResource.TOTAL,
        f"quantum.{environment}.blocked-account-plans-non-quantum.v1": BlockedCloudResource.NON_QUANTUM,
    }


def blocked_instances_topic(environment: str) -> str:
    """The topic the blocked-instance events are published to."""
    return f"quantum.{environment}.blocked-instances.v1"


class ConsumeBlockedAccountEvents(SchedulerTask):
    """Drain the blocked-account-plan events the regions have queued, within this tick."""

    def __init__(self, kill_signal: KillSignal, metrics: SchedulerMetrics):
        self.kill_signal = kill_signal
        self.metrics = metrics
        self.consumer: KafkaRegionalConsumer | None = None
        if settings.EVENT_STREAMS_ENABLED:
            topic_reasons = blocked_accounts_topics(settings.ENVIRONMENT)
            instances_topic = blocked_instances_topic(settings.ENVIRONMENT)
            accounts = BlockedAccountEventsService(topic_reasons).handle
            instances = BlockedInstanceEventsService().handle

            def handle(payload: dict, key: str | None, region: str, topic: str) -> None:
                (instances if topic == instances_topic else accounts)(payload, key, region, topic)

            self.consumer = KafkaRegionalConsumer(
                topics=[*topic_reasons, instances_topic],
                group_id=f"qiskit-serverless-scheduler-blocked-accounts-{settings.ENVIRONMENT}",
                handler=handle,
            )
        else:
            logger.info("EVENT_STREAMS_ENABLED is False, blocked-account events will not be consumed")

    def run(self) -> None:
        """Handle whatever every region has queued, and return. Raises the first event whose
        handling failed transiently, once the others are done, for the loop to record it."""
        if self.consumer is None:
            return
        stats = DrainStats()
        try:
            self.consumer.drain(lambda: self.kill_signal.received, stats)
        finally:
            self._report(stats)

    def close(self) -> None:
        """Have every region's consumer leave its group now, so its partitions are reassigned at once."""
        if self.consumer is not None:
            self.consumer.close()

    def _report(self, stats: DrainStats) -> None:
        """Turn what the drain counted into metrics."""
        for (region, outcome), count in stats.counts.items():
            if outcome in _EVENT_OUTCOMES:
                self.metrics.increment_blocked_account_event(region, _EVENT_OUTCOMES[outcome], count)
            elif outcome in _ERROR_KINDS:
                self.metrics.increment_blocked_account_consumer_error(region, _ERROR_KINDS[outcome], count)
        for (region, topic), lag in stats.lag.items():
            self.metrics.set_blocked_account_consumer_lag(region, topic, lag)
