# This code is a Qiskit project.
#
# (C) Copyright IBM 2026.
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.

"""Tests for Qiskit serializers."""

from unittest.mock import MagicMock, patch

from qiskit import QuantumCircuit

from qiskit_serverless.serializers.serializers import (
    circuit_deserializer,
    circuit_serializer,
    service_deserializer,
    service_serializer,
)


def test_circuit_serializer_round_trip():
    """Test QuantumCircuit serializes and deserializes without losing structure."""
    circuit = QuantumCircuit(2, 2)
    circuit.h(0)
    circuit.cx(0, 1)
    circuit.measure([0, 1], [0, 1])

    encoded = circuit_serializer(circuit)
    decoded = circuit_deserializer(encoded)

    assert isinstance(encoded, str)
    assert decoded == circuit


def test_service_serializer():
    """Test service_serializer delegates to active_account."""
    mock_service = MagicMock()
    expected_account = {"channel": "ibm_quantum", "token": "secret"}
    mock_service.active_account.return_value = expected_account

    assert service_serializer(mock_service) == expected_account
    mock_service.active_account.assert_called_once_with()


def test_service_deserializer():
    """Test service_deserializer constructs QiskitRuntimeService from account dict."""
    account = {"channel": "ibm_quantum", "token": "secret"}
    with patch(
        "qiskit_serverless.serializers.serializers.QiskitRuntimeService"
    ) as mock_cls:
        result = service_deserializer(account)

    mock_cls.assert_called_once_with(channel="ibm_quantum", token="secret")
    assert result is mock_cls.return_value
