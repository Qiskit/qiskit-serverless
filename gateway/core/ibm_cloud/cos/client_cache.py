"""A cache of COS clients that builds each one once, however many threads ask for it at the same time."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

T = TypeVar("T")


class CosClientCache(Generic[T]):
    """Keeps the client built for each key for ``ttl_seconds``, and builds a new one after that.

    Building a client costs a network call and several scheduler loops ask for the same project together, so each key
    has its own lock, held while it is built: threads that ask for the same key build it once. A slow build only makes
    the threads that want that key wait. Nothing refreshes a client before it expires.
    """

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[Hashable, tuple[T, float]] = {}
        self._key_locks: dict[Hashable, threading.Lock] = {}

    def get(self, key: Hashable, build: Callable[[], T]) -> T:
        """The cached client for ``key``, or the one ``build`` returns. If ``build`` raises, nothing is stored."""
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
        """The stored client if it has not expired. Call it holding ``self._lock``."""
        entry = self._entries.get(key)
        if entry and time.monotonic() - entry[1] < self._ttl_seconds:
            return entry[0]
        return None
