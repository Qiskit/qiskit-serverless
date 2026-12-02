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

"""Tests for ServerlessError."""

from qiskit_serverless.core.serverless_error import ServerlessError


def test_serverless_error_without_details():
    """Test string formatting when details are omitted or None."""
    err = ServerlessError(code="ERR_001", message="Something failed")
    assert err.code == "ERR_001"
    assert err.message == "Something failed"
    assert err.details is None
    assert str(err) == "[ERR_001] Something failed"


def test_serverless_error_with_details():
    """Test string formatting when details are provided."""
    err = ServerlessError(
        code="ERR_002",
        message="Invalid input",
        details={"field": "shots"},
    )
    assert err.details == {"field": "shots"}
    assert str(err) == "[ERR_002] Invalid input\n{'field': 'shots'}"
