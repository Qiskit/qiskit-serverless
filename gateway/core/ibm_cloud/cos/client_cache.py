"""A cache of COS clients that builds each one once, however many threads ask for it at the same time."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

T = TypeVar("T")


class CosClientCache(Generic[T]):
    """Keeps the client built for each key for ``ttl_seconds``, and builds a new one after that.

    Building a COS client costs network calls (the HMAC secret and the IAM token), and several scheduler loops ask
    for the same project together. So each key has its own lock, held while its client is built: two threads that
    ask for the same key at once build it once, and the second gets the first one's result. A slow build of one key
    only makes the threads that want that same key wait. Hits, and other keys, never wait for it.

    A short lock guards the two dictionaries and is never held while building.

    Nothing refreshes a client before it expires: the first ``get`` after the ttl pays for the build.

    The cache does not know what a client is: ``get`` takes the function that builds it.
    """

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[Hashable, tuple[T, float]] = {}
        self._key_locks: dict[Hashable, threading.Lock] = {}

    def get(self, key: Hashable, build: Callable[[], T]) -> T:
        """The cached client for ``key``, or the one ``build`` returns, which is stored.

        If ``build`` raises, nothing is stored and the error reaches the caller. The threads that were waiting for
        the same key then try to build it themselves, one after the other.
        """
        with self._lock:
            client = self._fresh(key)
            if client is not None:
                return client
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                client = self._fresh(key)  # the thread that held the key lock before may have built it
            if client is not None:
                return client
            client = build()
            with self._lock:
                self._entries[key] = (client, time.monotonic())
            return client

    def clear(self) -> None:
        """Drop every cached client."""
        with self._lock:
            self._entries.clear()

    def _fresh(self, key: Hashable) -> T | None:
        """The stored client if it has not expired. The caller holds ``self._lock``."""
        entry = self._entries.get(key)
        if entry and time.monotonic() - entry[1] < self._ttl_seconds:
            return entry[0]
        return None
