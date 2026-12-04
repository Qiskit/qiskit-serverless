"""Unit tests for qiskit_serverless.utils.loggers."""

import logging

from qiskit_serverless.utils.loggers import (
    PrefixFormatter,
    get_logger,
    get_provider_logger,
)


def test_prefix_formatter_single_and_multiline():
    """Verify PrefixFormatter prefixes each line of a log record."""
    formatter = PrefixFormatter(prefix="[TEST]", fmt="%(levelname)s: %(message)s")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="first line\nsecond line",
        args=None,
        exc_info=None,
    )

    formatted = formatter.format(record)
    assert formatted == "[TEST] INFO: first line\n[TEST] INFO: second line"


def test_get_logger_and_get_provider_logger():
    """Verify user and provider loggers are configured without duplicating handlers."""
    user_logger = get_logger()
    assert user_logger.name == "user"
    assert user_logger.level == logging.INFO
    assert user_logger.propagate is False
    assert len(user_logger.handlers) == 1
    assert isinstance(user_logger.handlers[0].formatter, PrefixFormatter)
    assert user_logger.handlers[0].formatter.prefix == "[PUBLIC]"

    # Calling again should not add another handler
    assert get_logger() is user_logger
    assert len(user_logger.handlers) == 1

    provider_logger = get_provider_logger()
    assert provider_logger.name == "provider"
    assert provider_logger.level == logging.INFO
    assert provider_logger.propagate is False
    assert len(provider_logger.handlers) == 1
    assert isinstance(provider_logger.handlers[0].formatter, PrefixFormatter)
    assert provider_logger.handlers[0].formatter.prefix == "[PRIVATE]"

    assert get_provider_logger() is provider_logger
    assert len(provider_logger.handlers) == 1
