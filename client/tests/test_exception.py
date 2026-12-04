"""Unit tests for qiskit_serverless.exception."""

from qiskit_serverless.exception import QiskitServerlessException


def test_qiskit_serverless_exception_defaults_and_code():
    """Verify QiskitServerlessException stores message and optional error code."""
    err_default = QiskitServerlessException("something went wrong")
    assert isinstance(err_default, Exception)
    assert str(err_default) == "something went wrong"
    assert err_default._code is None  # pylint: disable=protected-access

    err_with_code = QiskitServerlessException("bad request", code=400)
    assert str(err_with_code) == "bad request"
    assert err_with_code._code == 400  # pylint: disable=protected-access
