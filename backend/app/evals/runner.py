"""Offline golden-case evaluation runner and benchmark report formatter for Compliance Agent."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.db.models import Document, MoaRegistry
from app.evals.metrics import (
    CaseEvalScore,
    DocExtractionScore,
    EvalSummary,
    LiveEvalSummary,
    aggregate_eval_summary,
    aggregate_live_summary,
    score_audit_case,
    score_extraction_fields,
)
from app.schemas.extraction import (
    MsdsExtraction,
    NotarizedCertExtraction,
    OfficialLetterExtraction,
    ProductLabelExtraction,
)
from app.schemas.grounded import GroundedField
from app.schemas.report import ComplianceAuditReport
from app.services.cascade_diff import run_cascade_diff
from app.services.copilot import _derive_overall_status, run_compliance_audit
from app.services.genai_client import build_genai_client
from app.services.parser import _filter_to_window_bounds, parse_document_pages
from app.services.preprocessor import preprocess_upload_in_memory
from app.services.tools import CopilotToolset

DEFAULT_GOLDEN_CASES_PATH = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "evals" / "golden_cases.json"
)
DEFAULT_LIVE_FIXTURE_DIR = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "evals" / "99001"
)
REQUIRED_TOOLS: tuple[str, ...] = (
    "lookup_moa_registry",
    "get_baseline_documents",
    "search_official_letters",
    "run_compliance_diff",
)


def _parse_iso_dt(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _scalars_result(rows: list[Any]) -> MagicMock:
    scalars = MagicMock()
    scalars.all.return_value = rows
    res = MagicMock()
    res.scalars.return_value = scalars
    return res


def _build_orm_inputs(case: dict[str, Any]) -> tuple[MoaRegistry, list[Document], list[Document], dict[str, int]]:
    moa_data = case["moa"]
    moa_row = MoaRegistry(
        reg_no=moa_data["reg_no"],
        permit_type=moa_data["permit_type"],
        permit_number=moa_data["permit_number"],
        chinese_name=moa_data["chinese_name"],
        english_name=moa_data["english_name"],
        company_name=moa_data["company_name"],
        foreign_manufacturer=moa_data["foreign_manufacturer"],
        formulation=moa_data["formulation"],
        content_pct=moa_data["content_pct"],
        valid_until_roc=moa_data.get("valid_until_roc"),
        raw_core_json={},
        fetched_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )
    baseline_docs: list[Document] = []
    letter_docs: list[Document] = []
    valid_doc_pages: dict[str, int] = {}
    for d in case["documents"]:
        doc = Document(
            doc_id=d["doc_id"],
            filename=d["filename"],
            doc_type=d["doc_type"],
            reg_no=d.get("reg_no"),
            is_active_baseline=bool(d.get("is_active_baseline", False)),
            page_count=int(d["page_count"]),
            extracted_data=d["extracted_data"],
            uploaded_at=_parse_iso_dt(d["uploaded_at"]),
        )
        valid_doc_pages[doc.doc_id] = doc.page_count
        if doc.doc_type == "official_letter":
            letter_docs.append(doc)
        else:
            baseline_docs.append(doc)
    return moa_row, baseline_docs, letter_docs, valid_doc_pages


def _wrap_toolset_tracking(toolset: CopilotToolset, executed_tools: set[str]) -> None:
    for tool_name in REQUIRED_TOOLS:
        orig = getattr(toolset, tool_name)

        async def _tracked(*args: Any, _name: str = tool_name, _fn: Any = orig, **kwargs: Any) -> Any:
            executed_tools.add(_name)
            return await _fn(*args, **kwargs)

        setattr(toolset, tool_name, _tracked)


async def _run_audit_case(case: dict[str, Any]) -> CaseEvalScore:
    reg_no: str = case["reg_no"]
    moa_row, baseline_docs, letter_docs, valid_doc_pages = _build_orm_inputs(case)
    moa_stale = bool(case["moa"].get("stale", False))
    confirmed_aliases = {tuple(pair) for pair in case.get("confirmed_aliases", [])}

    session = AsyncMock()
    session.execute.side_effect = [_scalars_result(baseline_docs), _scalars_result(letter_docs)]

    phase1_calls = [
        SimpleNamespace(name=tool_name, args={"reg_no": reg_no})
        for tool_name in case.get("phase1_calls", list(REQUIRED_TOOLS))
    ]
    phase1_resp = SimpleNamespace(
        function_calls=phase1_calls,
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
    )
    phase1_done = SimpleNamespace(function_calls=[], candidates=[])

    override = case.get("phase2_report_override")
    if isinstance(override, dict):
        phase2_payload = ComplianceAuditReport(
            reg_no=reg_no,
            overall_status=override.get("overall_status", case["expected_overall_status"]),
            executive_summary_zh=override.get("executive_summary_zh", "合成審查摘要。"),
            executive_summary_en=override.get("executive_summary_en", "Synthetic audit summary."),
            checklist_items=override.get("checklist_items", []),
        ).model_dump_json()
    else:
        phase2_payload = ComplianceAuditReport(
            reg_no=reg_no,
            overall_status=case["expected_overall_status"],
            executive_summary_zh="合規審查完成。",
            executive_summary_en="Compliance audit complete.",
        ).model_dump_json()

    mocked_turns = iter(
        [
            (phase1_resp, "offline-mock"),
            (phase1_done, "offline-mock"),
            (SimpleNamespace(text=phase2_payload), "offline-mock"),
        ]
    )

    async def _fake_get_snapshot(s: Any, h: Any, base_url: str, target_reg: str) -> SimpleNamespace:
        return SimpleNamespace(snapshot=moa_row, stale=moa_stale)

    async def _fake_generate(client: Any, models: Any, contents: Any, config: Any) -> tuple[Any, str]:
        return next(mocked_turns)

    executed_tools: set[str] = set()
    t0 = time.perf_counter()
    with (
        patch("app.services.tools.get_registry_snapshot", side_effect=_fake_get_snapshot),
        patch("app.services.copilot._generate_with_5xx_fallback", side_effect=_fake_generate),
    ):
        async with httpx.AsyncClient() as http:
            toolset = CopilotToolset(
                session=session,
                http=http,
                moa_api_base_url="https://data.moa.gov.tw/Service/OpenData/FromM/PesticideData.aspx",
                confirmed_aliases=confirmed_aliases,
            )
            _wrap_toolset_tracking(toolset, executed_tools)
            report = await run_compliance_audit(
                client=MagicMock(),
                toolset=toolset,
                reg_no=reg_no,
            )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    expected_findings = [(cat, st) for cat, st in case.get("expected_findings", [])]
    return score_audit_case(
        case_id=case["case_id"],
        report=report,
        expected_findings=expected_findings,
        expected_overall_status=case["expected_overall_status"],
        executed_tools=executed_tools,
        required_tools=REQUIRED_TOOLS,
        valid_doc_pages=valid_doc_pages,
        latency_ms=elapsed_ms,
        expected_moa_stale=case.get("expected_moa_stale"),
        expected_msds_doc_id=case.get("expected_msds_doc_id"),
    )


def _run_window_bounds_case(case: dict[str, Any]) -> CaseEvalScore:
    t0 = time.perf_counter()
    valid_pages = set(int(p) for p in case["valid_pages"])
    raw_extraction = ProductLabelExtraction(
        reg_no=GroundedField[str](
            verbatim_text="農藥進99007",
            value="農藥進99007",
            page=int(case["in_window_page"]),
            box_2d=[100, 100, 150, 350],
        ),
        common_name=GroundedField[str](
            verbatim_text="幻覺成分",
            value="幻覺成分",
            page=int(case["out_of_window_page"]),
            box_2d=[160, 100, 210, 350],
        ),
    )
    bounded = _filter_to_window_bounds(raw_extraction, ProductLabelExtraction, valid_pages)
    assert isinstance(bounded, ProductLabelExtraction)
    window_ok = bounded.reg_no is not None and bounded.common_name is None

    normalized_gf = GroundedField[str].model_validate(
        {
            "verbatim_text": "測試欄位",
            "value": "測試欄位",
            "page": int(case["in_window_page"]),
            "box_2d": case["inverted_box"],
        }
    )
    swap_ok = normalized_gf.box_2d == case["expected_normalized_box"]

    rejected_ok = False
    try:
        GroundedField[str].model_validate(
            {
                "verbatim_text": "越界座標",
                "value": "越界座標",
                "page": int(case["in_window_page"]),
                "box_2d": case["invalid_out_of_range_box"],
            }
        )
    except ValidationError:
        rejected_ok = True

    all_ok = window_ok and swap_ok and rejected_ok
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    notes = "" if all_ok else f"window={window_ok},swap={swap_ok},rejected={rejected_ok}"
    return CaseEvalScore(
        case_id=case["case_id"],
        kind="window_bounds",
        passed=all_ok,
        finding_prf=None,
        status_matched=all_ok,
        tool_coverage_rate=1.0,
        citation_grounding_rate=1.0,
        schema_valid=all_ok,
        latency_ms=elapsed_ms,
        notes=notes,
    )


async def run_offline_eval(
    cases_path: Path = DEFAULT_GOLDEN_CASES_PATH,
) -> tuple[EvalSummary, list[CaseEvalScore]]:
    """Run all Tier-1 deterministic offline regression scenarios ($0 API cost)."""
    payload = json.loads(cases_path.read_text(encoding="utf-8"))
    results: list[CaseEvalScore] = []
    for case in payload["cases"]:
        if case["kind"] == "audit":
            results.append(await _run_audit_case(case))
        elif case["kind"] == "window_bounds":
            results.append(_run_window_bounds_case(case))
        else:
            raise ValueError(f"Unsupported golden case kind: {case['kind']!r}")
    summary = aggregate_eval_summary(mode="offline", cases=results)
    return summary, results


def format_json_report(summary: EvalSummary, cases: Sequence[CaseEvalScore]) -> str:
    """Serialize summary and per-case eval scores as formatted JSON."""
    return json.dumps(
        {"summary": asdict(summary), "cases": [asdict(c) for c in cases]},
        ensure_ascii=False,
        indent=2,
    )


def format_markdown_report(summary: EvalSummary, cases: Sequence[CaseEvalScore]) -> str:
    """Render summary metrics and per-case results as a Markdown benchmark report."""
    lines = [
        f"# Compliance Agent Evaluation Report (`mode={summary.mode}`)",
        "",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| Passed Cases | {summary.passed_cases} / {summary.total_cases} |",
        f"| Finding Precision | {summary.finding_precision:.4f} |",
        f"| Finding Recall | {summary.finding_recall:.4f} |",
        f"| Finding F1 | {summary.finding_f1:.4f} |",
        f"| Overall Status Accuracy | {summary.overall_status_accuracy:.4f} |",
        f"| Tool Coverage Rate | {summary.tool_coverage_rate:.4f} |",
        f"| Citation Grounding Rate | {summary.citation_grounding_rate:.4f} |",
        f"| Schema Validity Rate | {summary.schema_validity_rate:.4f} |",
        f"| Latency p50 / p95 (ms) | {summary.latency_p50_ms:.2f} / {summary.latency_p95_ms:.2f} |",
        f"| Tokens (Prompt / Output) | {summary.total_prompt_tokens} / {summary.total_output_tokens} |",
        f"| Estimated Cost (USD) | ${summary.estimated_cost_usd:.4f} |",
        f"| Fallback Rate | {summary.fallback_rate:.4f} |",
        "",
        "## Per-Case Results",
        "",
        "| Case ID | Kind | Result | F1 | Citation Grounding | Latency (ms) | Notes |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for c in cases:
        f1_str = f"{c.finding_prf.f1:.2f}" if c.finding_prf is not None else "n/a"
        status = "PASS" if c.passed else "FAIL"
        lines.append(
            f"| `{c.case_id}` | `{c.kind}` | **{status}** | {f1_str} | "
            f"{c.citation_grounding_rate:.2f} | {c.latency_ms:.2f} | {c.notes or '-'} |"
        )
    return "\n".join(lines) + "\n"


async def run_live_eval(
    fixture_dir: Path = DEFAULT_LIVE_FIXTURE_DIR,
    *,
    client: Any | None = None,
    settings: Settings | None = None,
) -> tuple[LiveEvalSummary, list[DocExtractionScore], list[tuple[str, str]]]:
    """Run opt-in Tier-2 multimodal VLM + E2E compliance eval on synthetic 99001 PDFs."""
    gt = json.loads((fixture_dir / "ground_truth.json").read_text(encoding="utf-8"))
    cfg = settings or Settings()
    genai_client = client if client is not None else build_genai_client(cfg)

    doc_scores: list[DocExtractionScore] = []
    extracted_by_type: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="eval_live_") as tmp_dir:
        tmp_storage = Path(tmp_dir)
        for doc_type in ("label", "msds", "change_cert", "official_letter"):
            gt_doc = gt["documents"][doc_type]
            pdf_path = fixture_dir / gt_doc["filename"]
            pages = preprocess_upload_in_memory(
                raw_bytes=pdf_path.read_bytes(),
                filename=gt_doc["filename"],
                doc_id=f"live_{doc_type}_99001",
                storage_dir=tmp_storage,
                max_edge_px=cfg.page_image_max_edge_px,
                webp_quality=cfg.page_image_webp_quality,
            )
            t0 = time.perf_counter()
            parse_res = await parse_document_pages(
                client=genai_client,
                model_name=cfg.gemini_parse_model,
                doc_type=doc_type,
                pages=pages,
                fallback_models=cfg.gemini_parse_fallback_models,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            extracted_by_type[doc_type] = parse_res.extraction
            doc_scores.append(
                score_extraction_fields(
                    doc_type=doc_type,
                    filename=gt_doc["filename"],
                    extraction=parse_res.extraction,
                    gt_doc=gt_doc,
                    model_used=parse_res.model_used,
                    used_fallback=parse_res.used_fallback,
                    latency_ms=elapsed_ms,
                    prompt_tokens=parse_res.prompt_tokens,
                    output_tokens=parse_res.output_tokens,
                )
            )

    moa_raw = gt["moa_snapshot"]
    moa_row = MoaRegistry(
        reg_no=moa_raw["reg_no"],
        permit_type=moa_raw["permit_type"],
        permit_number=moa_raw["permit_number"],
        chinese_name=moa_raw["chinese_name"],
        pesticide_code=moa_raw.get("pesticide_code"),
        english_name=moa_raw.get("english_name"),
        brand_name=moa_raw.get("brand_name"),
        company_name=moa_raw.get("company_name"),
        foreign_manufacturer=moa_raw.get("foreign_manufacturer"),
        formulation=moa_raw.get("formulation"),
        content_pct=moa_raw.get("content_pct"),
        valid_until_roc=moa_raw.get("valid_until_roc"),
        revocation_status=moa_raw.get("revocation_status"),
        approved_usages_json=moa_raw.get("approved_usages_json"),
        raw_core_json={},
        fetched_at=datetime.now(timezone.utc),
    )
    label_ext: ProductLabelExtraction = extracted_by_type["label"]
    msds_ext: MsdsExtraction = extracted_by_type["msds"]
    cert_ext: NotarizedCertExtraction = extracted_by_type["change_cert"]
    letter_ext: OfficialLetterExtraction = extracted_by_type["official_letter"]

    findings = run_cascade_diff(
        reg_no=gt["reg_no"],
        label=label_ext,
        label_doc_id="live_label_99001",
        msds=msds_ext,
        msds_doc_id="live_msds_99001",
        change_cert=cert_ext,
        cert_doc_id="live_change_cert_99001",
        moa=moa_row,
        official_letters=[("live_official_letter_99001", letter_ext)],
    )
    e2e_findings = [(f.category, f.action_status) for f in findings]
    e2e_status = _derive_overall_status(findings, has_label=True, has_moa=True)
    expected_e2e = [(cat, st) for cat, st in gt["expected_e2e_findings"]]

    live_summary = aggregate_live_summary(
        model_configured=cfg.gemini_parse_model,
        doc_scores=doc_scores,
        e2e_predicted_findings=e2e_findings,
        e2e_expected_findings=expected_e2e,
        e2e_overall_status=e2e_status,
        timestamp_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    return live_summary, doc_scores, e2e_findings


def format_combined_json_report(
    offline_summary: EvalSummary,
    offline_cases: Sequence[CaseEvalScore],
    live_summary: LiveEvalSummary,
    doc_scores: Sequence[DocExtractionScore],
    e2e_findings: Sequence[tuple[str, str]],
) -> str:
    """Serialize combined Tier-1 offline and Tier-2 live benchmark outputs as JSON."""
    return json.dumps(
        {
            "tier1_offline": {
                "summary": asdict(offline_summary),
                "cases": [asdict(c) for c in offline_cases],
            },
            "tier2_live": {
                "summary": asdict(live_summary),
                "documents": [asdict(d) for d in doc_scores],
                "e2e_findings": [list(pair) for pair in e2e_findings],
            },
        },
        ensure_ascii=False,
        indent=2,
    )


def format_combined_markdown_report(
    offline_summary: EvalSummary,
    offline_cases: Sequence[CaseEvalScore],
    live_summary: LiveEvalSummary,
    doc_scores: Sequence[DocExtractionScore],
    e2e_findings: Sequence[tuple[str, str]],
) -> str:
    """Render combined Tier-1 CI Gate and Tier-2 Live Multimodal Benchmark report."""
    lines = [
        "# Compliance Agent Evaluation Benchmark",
        "",
        f"- **Generated (UTC):** `{live_summary.timestamp_utc}`",
        f"- **Configured Model:** `{live_summary.model_configured}`",
        f"- **Models Used:** `{', '.join(live_summary.models_used)}`",
        f"- **Tier-2 Gates Passed:** `{'PASS' if live_summary.all_gates_passed else 'FAIL'}`",
        "",
        "## Tier 2: Live Multimodal VLM + E2E Benchmark (`99001/`)",
        "",
        "| Metric | Measured | Gate |",
        "| :--- | :--- | :--- |",
        f"| Field Extraction Accuracy | {live_summary.field_accuracy:.4f} | >= 0.90 |",
        f"| GHS Pictogram & H-Code F1 | {live_summary.ghs_and_hcode_f1:.4f} | >= 0.90 |",
        f"| TECO Cover-Page Skip Rate | {live_summary.teco_cover_skip_rate:.4f} | == 1.00 |",
        f"| Spatial Bounds Validity (`0-1000`) | {live_summary.spatial_bounds_validity:.4f} | == 1.00 |",
        f"| E2E Finding Recall | {live_summary.e2e_finding_recall:.4f} | == 1.00 |",
        f"| E2E Finding Precision / F1 | {live_summary.e2e_finding_precision:.4f} / {live_summary.e2e_finding_f1:.4f} | - |",
        f"| E2E Overall Status | `{live_summary.e2e_overall_status}` | `pending_moa_approval` |",
        f"| Latency p50 / p95 (ms) | {live_summary.latency_p50_ms:.2f} / {live_summary.latency_p95_ms:.2f} | - |",
        f"| Tokens (Prompt / Output) | {live_summary.total_prompt_tokens} / {live_summary.total_output_tokens} | - |",
        f"| Estimated Cost (USD) | ${live_summary.estimated_cost_usd:.4f} | - |",
        f"| Model Fallback Rate | {live_summary.fallback_rate:.4f} | - |",
        "",
        "### Per-Document Live Extraction Results",
        "",
        "| Document | Model | Fields | GHS/H-Code F1 | TECO Skip | Spatial Valid | Latency (ms) | Tokens (in/out) | Cost (USD) | Notes |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for d in doc_scores:
        ghs_str = f"{d.ghs_hcode_prf.f1:.2f}" if d.ghs_hcode_prf is not None else "n/a"
        teco_str = "PASS" if d.teco_skip_passed is True else ("FAIL" if d.teco_skip_passed is False else "n/a")
        lines.append(
            f"| `{d.filename}` | `{d.model_used}` | {d.field_matched}/{d.field_total} ({d.field_accuracy:.2f}) | "
            f"{ghs_str} | {teco_str} | {d.spatial_valid_fields}/{d.spatial_total_fields} | "
            f"{d.latency_ms:.0f} | {d.prompt_tokens}/{d.output_tokens} | ${d.cost_usd:.4f} | {d.notes or '-'} |"
        )
    lines.extend(["", f"### E2E Emitted Findings ({len(e2e_findings)})", ""])
    for cat, status in e2e_findings:
        lines.append(f"- `{cat}` -> `{status}`")
    lines.extend(["", "---", "", format_markdown_report(offline_summary, offline_cases).rstrip()])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    import asyncio

    parser = argparse.ArgumentParser(description="Run Compliance Agent evaluation benchmarks.")
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--cases", type=Path, default=DEFAULT_GOLDEN_CASES_PATH)
    parser.add_argument("--live-dir", type=Path, default=DEFAULT_LIVE_FIXTURE_DIR)
    parser.add_argument("--out", type=Path, default=None, help="Optional Markdown report path.")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON report path.")
    args = parser.parse_args(argv)

    offline_summary, offline_cases = asyncio.run(run_offline_eval(args.cases))
    offline_ok = offline_summary.passed_cases == offline_summary.total_cases

    if args.mode == "offline":
        md = format_markdown_report(offline_summary, offline_cases)
        js = format_json_report(offline_summary, offline_cases)
        exit_code = 0 if offline_ok else 1
    else:
        live_summary, doc_scores, e2e_findings = asyncio.run(run_live_eval(args.live_dir))
        md = format_combined_markdown_report(
            offline_summary, offline_cases, live_summary, doc_scores, e2e_findings
        )
        js = format_combined_json_report(
            offline_summary, offline_cases, live_summary, doc_scores, e2e_findings
        )
        exit_code = 0 if (offline_ok and live_summary.all_gates_passed) else 1

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(md, encoding="utf-8")
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(js, encoding="utf-8")

    print(md)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
