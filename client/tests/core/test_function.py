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

"""Tests for QiskitFunction and RunnableQiskitFunction."""

from unittest.mock import MagicMock

import pytest

from qiskit_serverless.core.compute_profile import ComputeProfile
from qiskit_serverless.core.function import (
    QiskitFunction,
    RunnableQiskitFunction,
    _decode_arguments_schema,
    _keyword_only_params,
)
from qiskit_serverless.exception import QiskitServerlessException


def test_keyword_only_params():
    """Test _keyword_only_params extracts only keyword-only parameter names."""

    def with_kw_only(pos, *, flag_a=False, flag_b=True, **kwargs):
        return (pos, flag_a, flag_b, kwargs)

    def without_kw_only(pos, opt=None, **kwargs):
        return (pos, opt, kwargs)

    assert _keyword_only_params(with_kw_only) == {"flag_a", "flag_b"}
    assert _keyword_only_params(without_kw_only) == set()
    assert _keyword_only_params("not_callable") == set()


@pytest.mark.parametrize(
    "raw_schema,expected",
    [
        (None, None),
        ("", None),
        ("{}", None),
        ({}, None),
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        ('{"type": "object"}', {"type": "object"}),
        ({"type": "object"}, {"type": "object"}),
    ],
)
def test_decode_arguments_schema_valid(raw_schema, expected):
    """Test _decode_arguments_schema normalizes valid schemas."""
    assert _decode_arguments_schema(raw_schema) == expected


@pytest.mark.parametrize("raw_schema", ["{bad json", "[1, 2]", 123])
def test_decode_arguments_schema_invalid(raw_schema):
    """Test _decode_arguments_schema rejects malformed JSON and non-object/bool."""
    with pytest.raises(QiskitServerlessException):
        _decode_arguments_schema(raw_schema)


def test_qiskit_function_title_and_provider_parsing():
    """Test provider/title splitting and conflict validation."""
    fn = QiskitFunction(title="my-provider/my-fn")
    assert fn.provider == "my-provider"
    assert fn.title == "my-fn"
    assert str(fn) == "my-provider/my-fn"
    assert repr(fn) == "my-provider/my-fn"

    plain = QiskitFunction(title="standalone")
    assert str(plain) == "standalone"

    with pytest.raises(ValueError, match="only contain one slash"):
        QiskitFunction(title="a/b/c")

    with pytest.raises(ValueError, match="two different providers"):
        QiskitFunction(title="a/fn", provider="b")


def test_qiskit_function_from_json_maps_sizes_and_schema():
    """Test QiskitFunction.from_json remaps sizes and decodes arguments_schema."""
    fn = QiskitFunction.from_json(
        {
            "title": "my-fn",
            "sizes": {"s": "24x120"},
            "default_size": "s",
            "arguments_schema": '{"type": "object"}',
            "unknown_field": "ignored",
        }
    )

    assert fn.sizes_map == {"s": "24x120"}
    assert fn.default_size == "s"
    assert fn.arguments_schema == {"type": "object"}


def test_runnable_function_sizes_and_default_size():
    """Test sizes() and get_default_size() on RunnableQiskitFunction."""
    client = MagicMock()
    profile = ComputeProfile(
        compute_profile_id="24x120",
        cpu="24",
        memory="120",
    )
    fn = RunnableQiskitFunction(
        client=client,
        title="my-fn",
        sizes_map={"s": profile, "m": "16x128"},
        default_size="s",
    )

    assert fn.sizes() == {"s": "24x120", "m": "16x128"}
    assert fn.get_default_size() == "s"


def test_runnable_function_run_flags_and_errors():
    """Test RunnableQiskitFunction.run forwards supported flags and rejects bad args."""

    class ClientWithFlags:  # pylint: disable=too-few-public-methods
        """Stub client accepting keyword-only flags."""

        def __init__(self):
            self.calls = []

        def run(
            self,
            program,
            arguments=None,
            config=None,
            *,
            function_size=None,
            suppress_usage_warning=False,
        ):
            """Record invocation."""
            self.calls.append(
                (program, arguments, config, function_size, suppress_usage_warning)
            )
            return "job-1"

    client = ClientWithFlags()
    fn = RunnableQiskitFunction(client=client, title="my-fn")

    with pytest.warns(UserWarning, match="bypass_usage_check"):
        result = fn.run(
            shots=100,
            function_size="s",
            suppress_usage_warning=True,
            bypass_usage_check=True,
        )

    assert result == "job-1"
    assert client.calls == [(fn, {"shots": 100}, None, "s", True)]

    with pytest.raises(QiskitServerlessException, match="compute_profile"):
        fn.run(compute_profile="24x120")

    ray_fn = RunnableQiskitFunction(client=client, title="ray-fn", runner="ray")
    with pytest.warns(DeprecationWarning, match="Ray runner is deprecated"):
        ray_fn.run()


def test_runnable_function_requires_client():
    """Test methods raise ValueError when _run_service is None."""
    fn = RunnableQiskitFunction(client=None, title="orphan")

    with pytest.raises(ValueError, match="No clients specified"):
        fn.run()
    with pytest.raises(ValueError, match="No clients specified"):
        fn.jobs()
    with pytest.raises(ValueError, match="No client specified"):
        fn.validate_arguments({"a": 1})
