# cSpell:words otlp opentelemetry
"""OpenTelemetry setup and privacy-safe per-tool span attribute helpers."""

from __future__ import annotations

from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

from app.config import Settings


def get_tracer(name: str = "compliance_agent") -> trace.Tracer:
    """Return a tracer from the active OpenTelemetry TracerProvider."""
    return trace.get_tracer(name)


def configure_telemetry(settings: Settings) -> TracerProvider | None:
    """Initialize OpenTelemetry tracing when explicitly enabled via settings/env."""
    otlp_endpoint = settings.otel_exporter_otlp_endpoint.strip()
    if not (settings.otel_enabled or otlp_endpoint or settings.otel_exporter_console):
        return None

    provider = TracerProvider(
        resource=Resource.create({"service.name": settings.otel_service_name})
    )
    if otlp_endpoint:
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint))
        )
    if settings.otel_exporter_console:
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))

    trace.set_tracer_provider(provider)
    return provider


def extract_safe_tool_metrics(
    tool_name: str,
    result: dict[str, Any],
) -> dict[str, bool | int | str]:
    """Return only low-cardinality, non-confidential metadata attributes for spans."""
    if tool_name == "lookup_moa_registry":
        return {
            "compliance.moa.found": bool(result.get("found", False)),
            "compliance.moa.stale": bool(result.get("stale", False)),
        }
    if tool_name == "get_baseline_documents":
        skipped = result.get("skipped_msds_doc_ids")
        return {
            "compliance.docs.has_label": result.get("label_doc_id") is not None,
            "compliance.docs.has_msds": result.get("msds_doc_id") is not None,
            "compliance.docs.has_cert": result.get("cert_doc_id") is not None,
            "compliance.docs.skipped_msds_count": len(skipped) if isinstance(skipped, list) else 0,
        }
    if tool_name == "search_official_letters":
        letters = result.get("candidate_letter_doc_ids")
        return {
            "compliance.letters.count": len(letters) if isinstance(letters, list) else 0,
        }
    if tool_name == "run_compliance_diff":
        return {
            "compliance.diff.finding_count": int(result.get("finding_count") or 0),
        }
    return {}
