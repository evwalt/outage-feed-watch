"""OpenTelemetry setup: Cloud Trace on Cloud Run, console or nothing elsewhere."""
import os

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

_configured = False


def setup(app=None):
    """Configure the tracer provider once and instrument the FastAPI app if given.

    Cloud Run sets K_SERVICE, which selects the Cloud Trace exporter. Set
    OTEL_CONSOLE=1 to print spans locally. Otherwise spans are created and dropped.
    """
    global _configured
    if not _configured:
        provider = TracerProvider(
            resource=Resource.create({"service.name": os.environ.get("K_SERVICE", "outage-feed-watch")})
        )
        if os.environ.get("K_SERVICE"):
            from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

            provider.add_span_processor(BatchSpanProcessor(CloudTraceSpanExporter()))
        elif os.environ.get("OTEL_CONSOLE") == "1":
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        trace.set_tracer_provider(provider)
        _configured = True
    if app is not None:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app)


def tracer():
    return trace.get_tracer("outage_feed_watch")
