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

"""Tests for URL utility functions."""

import pytest

from qiskit_serverless.utils.urls import url_path_join


@pytest.mark.parametrize(
    "base,parts,expected",
    [
        (
            "https://example.com",
            ("api", "v1", "jobs"),
            "https://example.com/api/v1/jobs",
        ),
        (
            "https://example.com/",
            ("api", "v1", "jobs"),
            "https://example.com/api/v1/jobs",
        ),
        (
            "https://example.com///",
            ("health",),
            "https://example.com/health",
        ),
        ("https://example.com/base", (), "https://example.com/base"),
    ],
)
def test_url_path_join(base, parts, expected):
    """Test url_path_join normalizes trailing slashes on base."""
    assert url_path_join(base, *parts) == expected
