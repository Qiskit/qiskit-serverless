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

"""Tests for JobEvent."""

from qiskit_serverless.core.job_event import JobEvent


def test_job_event_from_json_ignores_unknown_fields():
    """Test JobEvent.from_json keeps known fields and ignores extras."""
    payload = {
        "event_type": "STATUS_CHANGE",
        "origin": "SCHEDULER",
        "context": "SET_SUB_STATUS",
        "created": "2026-01-01T00:00:00Z",
        "data": {"status": "RUNNING"},
        "extra_field": "ignored",
    }

    event = JobEvent.from_json(payload)

    assert event.event_type == "STATUS_CHANGE"
    assert event.origin == "SCHEDULER"
    assert event.context == "SET_SUB_STATUS"
    assert event.created == "2026-01-01T00:00:00Z"
    assert event.data == {"status": "RUNNING"}
    assert not hasattr(event, "extra_field")
