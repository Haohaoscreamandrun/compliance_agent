"""Unit tests for OpenTelemetry per-tool and audit tracing."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.config import Settings
from app.db.models import Document, MoaRegistry
from app.mcp_server import create_mcp_server
from app.schemas.extraction import MsdsExtraction, ProductLabelExtraction
from app.schemas.grounded import GroundedField
from app.schemas.report import ComplianceAuditReport
from app.services.copilot import run_compliance_audit
from app.services.telemetry import configure_telemetry
from app.services.tool_registry import (
    ToolPermissionError,
    ToolSandboxPolicy,
    ToolSchemaError,
    build_compliance_tool_registry,
)
from app.services.tools import CopilotToolset


def _new_in_memory_tracer() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _gf(text: str, value: str | None = None) -> GroundedField[str]:
    return GroundedField[str](
        verbatim_text=text,
        value=value if value is not None else text,
        page=1,
        box_2d=[100, 100, 180, 450],
    )


@pytest.mark.asyncio
async def test_audit_and_per_tool_spans_share_trace_and_omit_confidential_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, exporter = _new_in_memory_tracer()
    monkeypatch.setattr(
        "app.services.tool_registry.get_tracer",
        lambda name="compliance_agent": provider.get_tracer(name),
    )
    monkeypatch.setattr(
        "app.services.copilot.get_tracer",
        lambda name="compliance_agent": provider.get_tracer(name),
    )

    secret_factory = "CONFIDENTIAL_FACTORY_ALPHA_LLC"
    secret_verbatim = "TOP_SECRET_CLAUSE_VERBATIM_XYZ"
    label_doc = Document(
        doc_id="lbl_1",
        filename="secret_label.webp",
        doc_type="label",
        reg_no="農藥進03225",
        is_active_baseline=True,
        page_count=1,
        extracted_data=ProductLabelExtraction(
            reg_no=_gf("農藥進03225"),
            common_name=_gf("美氟綜"),
            foreign_manufacturer_name=_gf(secret_factory),
            ghs_pictograms=[_gf(secret_verbatim, "GHS07")],
        ).model_dump(),
        uploaded_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    msds_doc = Document(
        doc_id="msds_1",
        filename="secret_msds.pdf",
        doc_type="msds",
        reg_no="農藥進03225",
        is_active_baseline=False,
        page_count=2,
        extracted_data=MsdsExtraction(
            common_name=_gf("Metaflumizone"),
            issued_version=_gf("Version 2.0", "2.0"),
            sec2_ghs_pictograms=[_gf("GHS07", "GHS07"), _gf("GHS09", "GHS09")],
        ).model_dump(),
        uploaded_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    moa_row = MoaRegistry(
        reg_no="農藥進03225",
        permit_type="農藥進",
        permit_number="03225",
        chinese_name="美氟綜",
        english_name="METAFLUMIZONE",
        foreign_manufacturer=secret_factory,
        raw_core_json={},
        fetched_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
    )

    async def _fake_snap(s, h, b, r):
        return SimpleNamespace(snapshot=moa_row, stale=False)

    monkeypatch.setattr("app.services.tools.get_registry_snapshot", _fake_snap)

    session = AsyncMock()
    session.execute.side_effect = [
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[label_doc, msds_doc])))),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))),
    ]

    turns = iter(
        [
            (
                SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(name="lookup_moa_registry", args={"reg_no": "農藥進03225"}),
                        SimpleNamespace(name="get_baseline_documents", args={"reg_no": "農藥進03225"}),
                    ],
                    candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                    usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=25, total_token_count=125),
                ),
                "gemini-3.8-flash",
            ),
            (
                SimpleNamespace(
                    function_calls=[],
                    candidates=[],
                    usage_metadata=SimpleNamespace(prompt_token_count=50, candidates_token_count=10, total_token_count=60),
                ),
                "gemini-3.8-flash",
            ),
            (
                SimpleNamespace(
                    text=ComplianceAuditReport(
                        reg_no="農藥進03225",
                        overall_status="action_required",
                        executive_summary_zh="缺少 GHS09。",
                        executive_summary_en="Missing GHS09.",
                    ).model_dump_json(),
                    usage_metadata=SimpleNamespace(prompt_token_count=200, candidates_token_count=80, total_token_count=280),
                ),
                "gemini-3.8-flash",
            ),
        ]
    )

    async def _fake_gen(client, models, contents, config):
        return next(turns)

    monkeypatch.setattr("app.services.copilot._generate_with_5xx_fallback", _fake_gen)

    async with httpx.AsyncClient() as http:
        toolset = CopilotToolset(
            session=session,
            http=http,
            moa_api_base_url="https://data.moa.gov.tw/x",
            company_id="comp_a",
        )
        await run_compliance_audit(client=MagicMock(), toolset=toolset, reg_no="農藥進03225")

    spans = exporter.get_finished_spans()
    by_name = {s.name: s for s in spans}
    assert "compliance.audit" in by_name
    assert "compliance.audit.phase1_tools" in by_name
    assert "compliance.audit.phase2_synthesis" in by_name
    for tool in ("lookup_moa_registry", "get_baseline_documents", "search_official_letters", "run_compliance_diff"):
        assert f"tool.{tool}" in by_name

    audit_span = by_name["compliance.audit"]
    phase1_span = by_name["compliance.audit.phase1_tools"]
    phase2_span = by_name["compliance.audit.phase2_synthesis"]
    trace_id = audit_span.context.trace_id

    assert phase1_span.context.trace_id == trace_id
    assert phase1_span.parent is not None and phase1_span.parent.span_id == audit_span.context.span_id
    assert phase2_span.parent is not None and phase2_span.parent.span_id == audit_span.context.span_id
    assert audit_span.attributes["gen_ai.usage.input_tokens"] == 350
    assert audit_span.attributes["gen_ai.usage.output_tokens"] == 115
    assert audit_span.attributes["compliance.audit.overall_status"] == "action_required"

    diff_span = by_name["tool.run_compliance_diff"]
    assert diff_span.parent is not None and diff_span.parent.span_id == phase1_span.context.span_id
    assert diff_span.attributes["gen_ai.tool.name"] == "run_compliance_diff"
    assert diff_span.attributes["compliance.tenant.company_id"] == "comp_a"
    assert diff_span.attributes["compliance.permit.reg_no"] == "農藥進03225"
    assert diff_span.attributes["compliance.tool.duration_ms"] >= 0
    assert diff_span.attributes["compliance.diff.finding_count"] >= 1
    assert diff_span.attributes["compliance.tool.outcome"] == "ok"

    # Privacy guarantee: no confidential document text or factory names leak into any span attribute.
    for span in spans:
        serialized = str(dict(span.attributes or {}))
        assert secret_factory not in serialized
        assert secret_verbatim not in serialized
        assert "secret_label.webp" not in serialized
        assert "secret_msds.pdf" not in serialized

    provider.shutdown()


@pytest.mark.asyncio
async def test_denied_schema_errors_and_mcp_source_traced() -> None:
    provider, exporter = _new_in_memory_tracer()
    tracer = provider.get_tracer("test")

    toolset = CopilotToolset(
        session=AsyncMock(),
        http=AsyncMock(),
        moa_api_base_url="https://data.moa.gov.tw/x",
        company_id="comp_a",
    )
    toolset.lookup_moa_registry = AsyncMock(return_value={"found": True, "stale": False})  # type: ignore[method-assign]
    registry = build_compliance_tool_registry(
        toolset,
        ToolSandboxPolicy(
            company_id="comp_a",
            allowed_reg_nos=frozenset({"農藥進03225"}),
            allowed_tools=frozenset({"lookup_moa_registry"}),
        ),
        tracer=tracer,
    )

    with pytest.raises(ToolPermissionError):
        await registry.invoke("get_baseline_documents", {"reg_no": "農藥進03225"})

    with pytest.raises(ToolSchemaError):
        await registry.invoke("lookup_moa_registry", {"reg_no": "INVALID"})

    server = create_mcp_server(registry)
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                server.run,
                server_streams[0],
                server_streams[1],
                server.create_initialization_options(),
            )
            async with ClientSession(client_streams[0], client_streams[1]) as session:
                await session.initialize()
                res = await session.call_tool("lookup_moa_registry", {"reg_no": "農藥進03225"})
                assert res.is_error is False
            tg.cancel_scope.cancel()

    spans = exporter.get_finished_spans()
    assert len(spans) == 3

    perm_span, schema_span, mcp_span = spans
    assert perm_span.status.status_code == StatusCode.ERROR
    assert perm_span.attributes["compliance.tool.outcome"] == "permission_denied"
    assert any(e.name == "exception" for e in perm_span.events)

    assert schema_span.status.status_code == StatusCode.ERROR
    assert schema_span.attributes["compliance.tool.outcome"] == "schema_error"
    assert any(e.name == "exception" for e in schema_span.events)

    assert mcp_span.attributes["compliance.tool.invocation_source"] == "mcp"
    assert mcp_span.attributes["compliance.tool.outcome"] == "ok"
    assert mcp_span.attributes["compliance.moa.found"] is True

    provider.shutdown()


def test_configure_telemetry_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    assert configure_telemetry(Settings(_env_file=None)) is None

    set_provider = MagicMock()
    monkeypatch.setattr("app.services.telemetry.trace.set_tracer_provider", set_provider)
    provider = configure_telemetry(
        Settings(_env_file=None, otel_enabled=True, otel_exporter_console=True)
    )
    assert isinstance(provider, TracerProvider)
    set_provider.assert_called_once_with(provider)
    provider.shutdown()
