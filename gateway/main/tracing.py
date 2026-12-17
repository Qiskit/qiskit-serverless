"""Gateway OpenTelemetry tracing configuration."""

import os
from contextvars import ContextVar

from django.conf import settings
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON, ParentBased, Sampler

from core.config_key import ConfigKey
from core.models import Config

# Set while the sampler reads the flag, whose query opens a span of its own.
_reading_flag: ContextVar[bool] = ContextVar("tracing_reading_flag", default=False)


class TracingToggleSampler(Sampler):
    """Samples spans while the tracing.enabled dynamic config is true, so tracing is switched from the backoffice."""

    def should_sample(  # pylint: disable=too-many-positional-arguments
        self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None
    ):
        """Sample when the flag is on. Spans started while reading the flag are dropped instead of reading it again."""
        enabled = False
        if not _reading_flag.get():
            token = _reading_flag.set(True)
            try:
                enabled = Config.get_bool(ConfigKey.TRACING_ENABLED)
            except Exception:  # pylint: disable=broad-exception-caught
                # the database is down or the flag is not registered yet: never break the call being traced
                enabled = False
            finally:
                _reading_flag.reset(token)
        sampler = ALWAYS_ON if enabled else ALWAYS_OFF
        return sampler.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)

    def get_description(self) -> str:
        return "TracingToggleSampler"


def setup_gateway_tracing(service_name: str = "QiskitServerless-Gateway") -> None:
    """Configure OTLP tracing for the gateway process.

    In the gateway and the scheduler, sets up a global TracerProvider with an OTLP HTTP exporter. Whether spans
    are exported is decided per trace by the tracing.enabled dynamic config, so it can be switched without a
    restart. Also enables Django and psycopg2 auto-instrumentation for automatic request and query spans.
    This is a process-level singleton — call once at startup (e.g. in AppConfig.ready).

    Reads from environment:
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: collector endpoint (default: http://otel-collector:4318/v1/traces)
    """
    if settings.IS_GATEWAY or settings.IS_SCHEDULER:
        toggle = TracingToggleSampler()
        # A root span, or one continuing a sampled trace from elsewhere (an incoming request, a job's
        # stored traceparent), reads the flag; local child spans follow their parent.
        provider = TracerProvider(
            resource=Resource(attributes={SERVICE_NAME: service_name}),
            sampler=ParentBased(root=toggle, remote_parent_sampled=toggle),
        )
        otel_exporter = BatchSpanProcessor(
            OTLPSpanExporter(
                endpoint=os.environ.get(
                    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
                    "http://otel-collector:4318/v1/traces",
                ),
            )
        )
        provider.add_span_processor(otel_exporter)
        trace._set_tracer_provider(provider, log=False)  # pylint: disable=protected-access

    DjangoInstrumentor().instrument()
    Psycopg2Instrumentor().instrument()
