"""Decorator for the methods of an object that several threads share."""

import functools


def synchronized(method):
    """Run the method holding ``self._lock``, which is not reentrant. Do not synchronize a method that reads Config:
    the read can query the database with the lock held."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:  # pylint: disable=protected-access
            return method(self, *args, **kwargs)

    return wrapper
