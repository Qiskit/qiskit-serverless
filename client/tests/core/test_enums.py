"""Unit tests for qiskit_serverless.core.enums."""

from qiskit_serverless.core.enums import Channel


def test_channel_enum_values():
    """Verify Channel enum members and string behavior."""
    assert Channel.LOCAL == "local"
    assert Channel.IBM_CLOUD == "ibm_cloud"
    assert Channel.IBM_QUANTUM_PLATFORM == "ibm_quantum_platform"

    for member in Channel:
        assert isinstance(member, str)
