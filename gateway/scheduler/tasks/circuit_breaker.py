"""In-memory circuit breaker for a scheduler task's outbound sends.

Not persisted: a process restart resets it to closed. Loops in different threads share these breakers, so the state
is only touched holding the lock. Config entries are read before taking it, because a read can query the database.
"""

import threading
import time

from core.config_key import ConfigKey
from core.models import Config

DEFAULT_FAILURE_THRESHOLD = 5
DEFAULT_PAUSE_SECONDS = 60


class CircuitBreaker:
    """Opens after N consecutive failures; reports closed again once a pause elapses, with the failure streak
    back at zero, so it takes a whole new streak to open it again.

    The failure threshold and the pause are the Config entries `failure_threshold_key` and `pause_seconds_key`,
    read every time they are needed, so they can change at runtime without recreating the breaker or
    restarting the process.
    """

    def __init__(self, failure_threshold_key: ConfigKey, pause_seconds_key: ConfigKey):
        self._failure_threshold_key = failure_threshold_key
        self._pause_seconds_key = pause_seconds_key
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._opened_at: float | None = None

    @property
    def is_open(self) -> bool:
        """Whether sends should currently be skipped."""
        with self._lock:
            if self._opened_at is None:
                return False  # closed, which is nearly always: no Config read, so no query
        pause_seconds = self._pause_seconds()
        with self._lock:
            if self._opened_at is None:  # another thread closed it while the pause was being read
                return False
            if time.monotonic() - self._opened_at < pause_seconds:
                return True
            self._consecutive_failures = 0
            self._opened_at = None
            return False

    def record_success(self) -> None:
        """Reset the failure streak after a successful send."""
        with self._lock:
            self._consecutive_failures = 0

    def record_failure(self) -> None:
        """Count one failed send, opening the breaker once the threshold is reached."""
        failure_threshold = self._failure_threshold()
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= failure_threshold and self._opened_at is None:
                self._opened_at = time.monotonic()

    def _failure_threshold(self) -> int:
        return Config.get_int(self._failure_threshold_key, default=DEFAULT_FAILURE_THRESHOLD)

    def _pause_seconds(self) -> int:
        return Config.get_int(self._pause_seconds_key, default=DEFAULT_PAUSE_SECONDS)
