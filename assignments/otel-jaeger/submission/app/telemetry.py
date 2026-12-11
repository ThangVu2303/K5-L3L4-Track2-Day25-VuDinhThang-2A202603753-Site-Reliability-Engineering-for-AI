"""OpenTelemetry setup shared by both services.

Everything is configured through the standard OTEL_* environment variables
(set in docker-compose.yml), nothing is hard-coded here:
  OTEL_SERVICE_NAME            -> Resource service.name (read by Resource.create)
  OTEL_EXPORTER_OTLP_ENDPOINT  -> OTLP/HTTP exporter target (the Collector)
  OTEL_TRACES_SAMPLER(_ARG)    -> sampler (read by TracerProvider)
"""
from __future__ import annotations

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def setup_tracing(app: FastAPI) -> trace.Tracer:
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    # SERVER spans + W3C traceparent extraction for every incoming request.
    # Skip the ASGI-internal "http send/receive" spans: they add noise, not insight.
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider,
                                       excluded_urls="health", exclude_spans=["send", "receive"])
    return trace.get_tracer("ai-agent-observability")
