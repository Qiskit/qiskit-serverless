"""Signal handling for the scheduler loops."""

import logging
import signal
import time

logger = logging.getLogger("scheduler.kill_signal")

# How late a stop can be noticed
POLL_SECONDS = 0.1


class KillSignal:
    """Encapsulates signal handling for graceful shutdown.

    The handler runs on the main thread in the middle of whatever it was doing, so it must not take a lock: if the
    main thread already held it, the handler would wait for itself for ever. So it only sets a flag, and the waiters
    poll it instead of blocking on an Event (setting one takes a lock).
    """

    def __init__(self):
        self.received = False

    def wait(self, timeout: float) -> bool:
        """Sleep up to ``timeout`` seconds, or until a stop is requested. Returns whether it was."""
        deadline = time.monotonic() + timeout
        while not self.received:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(POLL_SECONDS, remaining))
        return self.received

    def register(self):
        """Register the signal handlers. Python only allows it from the main thread."""
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum, _frame):
        logger.info("Received signal %s, stopping scheduler loops...", signum)
        self.received = True
