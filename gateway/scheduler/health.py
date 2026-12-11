"""Shared health state between the scheduler loops and the HTTP probe."""

import threading

from django.db.utils import InterfaceError, OperationalError

from core.synchronized import synchronized

DB_EXCEPTIONS = (OperationalError, InterfaceError)

# Must be consistent with the livenessProbe failureThreshold in deployment.yaml.
# Kubernetes restarts the pod after (failureThreshold * periodSeconds) seconds of
# unhealthy responses. Keep this threshold low enough to trigger before that window.
UNHEALTHY_THRESHOLD = 5


class SchedulerHealth:
    """Tracks the consecutive DB errors of every loop, and the loops that died, to determine scheduler liveness.

    Each loop has its own streak, so a healthy loop does not reset another one's. One bad loop makes it unhealthy.
    """

    def __init__(self):
        self._consecutive_errors: dict[str, int] = {}
        self._dead_loops: set[str] = set()
        self._lock = threading.Lock()

    @synchronized
    def set_db_error(self, loop: str) -> bool:
        """Count a DB error for a loop. Returns True on the first one in a streak."""
        self._consecutive_errors[loop] = self._consecutive_errors.get(loop, 0) + 1
        return self._consecutive_errors[loop] == 1

    @synchronized
    def clear_db_error(self, loop: str) -> None:
        """Reset the streak of a loop after a successful task run."""
        self._consecutive_errors[loop] = 0

    @synchronized
    def set_loop_dead(self, loop: str) -> None:
        """Record that a loop's thread ended on its own. Nothing restarts it, so the pod has to."""
        self._dead_loops.add(loop)

    @synchronized
    def dead_loops(self) -> set[str]:
        """The loops whose thread ended on its own, as recorded by ``set_loop_dead``."""
        return set(self._dead_loops)

    @property
    @synchronized
    def is_unhealthy(self) -> bool:
        """True if any loop died or reached the threshold of consecutive DB errors."""
        return bool(self._dead_loops) or any(
            errors >= UNHEALTHY_THRESHOLD for errors in self._consecutive_errors.values()
        )
