from unittest.mock import MagicMock, patch

from opentelemetry.sdk.trace.sampling import Decision

from core.config_key import ConfigKey
from main import tracing
from main.tracing import TracingToggleSampler, setup_gateway_tracing


def _sample(sampler):
    return sampler.should_sample(None, 1, "span").decision


def test_sampler_drops_spans_while_tracing_is_disabled():
    with patch("main.tracing.Config.get_bool", return_value=False) as get_bool:
        assert _sample(TracingToggleSampler()) == Decision.DROP
    get_bool.assert_called_once_with(ConfigKey.TRACING_ENABLED)


def test_sampler_samples_spans_while_tracing_is_enabled():
    with patch("main.tracing.Config.get_bool", return_value=True):
        assert _sample(TracingToggleSampler()) == Decision.RECORD_AND_SAMPLE


def test_sampler_drops_spans_when_the_flag_cannot_be_read():
    """A database outage, or a flag not registered yet, must not break the call being traced."""
    with patch("main.tracing.Config.get_bool", side_effect=KeyError("tracing.enabled")):
        assert _sample(TracingToggleSampler()) == Decision.DROP


def test_sampler_drops_the_spans_started_while_reading_the_flag():
    """Reading the flag can run a query, and the query opens a span of its own: it must not read the flag again."""
    sampler = TracingToggleSampler()
    inner = []

    def get_bool(_key):
        inner.append(_sample(sampler))
        return True

    with patch("main.tracing.Config.get_bool", side_effect=get_bool) as mock_get_bool:
        assert _sample(sampler) == Decision.RECORD_AND_SAMPLE

    assert inner == [Decision.DROP]
    mock_get_bool.assert_called_once()


def _setup_with_mocks(**settings_overrides):
    mocks = {}
    with (
        patch("main.tracing.settings", MagicMock(**{"IS_GATEWAY": False, "IS_SCHEDULER": False, **settings_overrides})),
        patch("main.tracing.OTLPSpanExporter") as mocks["exporter"],
        patch("main.tracing.TracerProvider") as mocks["provider"],
        patch("main.tracing.BatchSpanProcessor"),
        patch("main.tracing.trace") as mocks["trace"],
        patch("main.tracing.DjangoInstrumentor"),
        patch("main.tracing.Psycopg2Instrumentor"),
    ):
        setup_gateway_tracing()
    return mocks


def test_setup_installs_no_provider_outside_the_gateway_and_scheduler():
    """Tests and management commands keep the no-op provider, so nothing reads the flag there."""
    mocks = _setup_with_mocks()

    mocks["provider"].assert_not_called()
    mocks["trace"]._set_tracer_provider.assert_not_called()


def test_setup_installs_a_provider_gated_by_the_flag_in_the_scheduler():
    mocks = _setup_with_mocks(IS_SCHEDULER=True)

    sampler = mocks["provider"].call_args.kwargs["sampler"]
    assert isinstance(sampler._root, TracingToggleSampler)  # pylint: disable=protected-access
    assert isinstance(sampler._remote_parent_sampled, TracingToggleSampler)  # pylint: disable=protected-access
    mocks["trace"]._set_tracer_provider.assert_called_once()


def test_setup_exports_to_the_default_http_endpoint(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)

    mocks = _setup_with_mocks(IS_GATEWAY=True)

    assert mocks["exporter"].call_args.kwargs == {"endpoint": "http://otel-collector:4318/v1/traces"}


def test_setup_uses_the_http_exporter():
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter as HttpExporter

    assert tracing.OTLPSpanExporter is HttpExporter
