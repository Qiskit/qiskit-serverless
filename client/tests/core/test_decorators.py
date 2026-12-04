"""Unit tests for qiskit_serverless.core.decorators."""

from unittest.mock import MagicMock, patch

from qiskit_serverless.core.decorators import trace_decorator_factory


def test_trace_decorator_without_explicit_name():
    """Verify trace_decorator_factory uses function.__name__ when applied directly."""
    mock_tracer = MagicMock()

    @trace_decorator_factory("my_feature")
    def sample_func(x, y=1):
        """Sample docstring."""
        return x + y

    assert sample_func.__name__ == "sample_func"
    assert sample_func.__doc__ == "Sample docstring."

    with patch("qiskit_serverless.core.decorators.trace.get_tracer", return_value=mock_tracer):
        result = sample_func(2, y=3)

    assert result == 5
    mock_tracer.start_as_current_span.assert_called_once_with("my_feature.sample_func")
    mock_tracer.start_as_current_span.return_value.__enter__.assert_called_once()
    mock_tracer.start_as_current_span.return_value.__exit__.assert_called_once()


def test_trace_decorator_with_explicit_name():
    """Verify trace_decorator_factory uses the provided string name for the span."""
    mock_tracer = MagicMock()

    @trace_decorator_factory("jobs")("custom_span")
    def run_job(value):
        return value * 2

    assert run_job.__name__ == "run_job"

    with patch("qiskit_serverless.core.decorators.trace.get_tracer", return_value=mock_tracer):
        result = run_job(4)

    assert result == 8
    mock_tracer.start_as_current_span.assert_called_once_with("jobs.custom_span")
