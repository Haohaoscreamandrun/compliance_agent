# cSpell:words genai APHIA MSDSs
"""Two-Phase Compliance Copilot (ADR-001 Decision 1): Phase 1 tool loop -> Phase 2 JSON report."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from typing import Any

from google import genai
from google.genai import types

from app.schemas.report import (
    CitationRef,
    ComplianceAuditReport,
    ComplianceChecklistItem,
    OverallComplianceStatus,
)
from app.services.cascade_diff import CascadeDiffFinding, normalize_reg_no
from app.services.moa_client import split_reg_no
from app.services.parser import _generate_with_5xx_fallback, extract_response_json
from app.services.telemetry import get_tracer
from app.services.tool_registry import (
    ToolPermissionError,
    ToolRegistry,
    ToolSandboxPolicy,
    ToolSchemaError,
    build_compliance_tool_registry,
)
from app.services.tools import CopilotToolset

log = logging.getLogger(__name__)

MAX_PHASE1_TURNS = 6

_COPILOT_SYSTEM_PROMPT = """You are a senior Taiwan Agrochemical Regulatory Affairs (RA) Compliance Copilot.
Phase 1: Use the 4 tools in order for the target permit `reg_no`:
1. `lookup_moa_registry(reg_no)`
2. `get_baseline_documents(reg_no)`
3. `search_official_letters(reg_no, common_name)`
4. `run_compliance_diff(reg_no)`
Do not guess any regulatory facts before running all relevant tools."""

_PHASE2_SYSTEM_PROMPT = """You are synthesizing a Taiwan Agrochemical Label Compliance Audit Report.
Produce `ComplianceAuditReport` JSON grounded strictly in the provided deterministic diff findings and tool outputs.
Write concise, accurate `executive_summary_zh` (natural Traditional Chinese only, no mixed English verbs) and `executive_summary_en` (English).
Use the provided `overall_status` verbatim when stating the overall compliance status in both summaries, and only mention missing/changed items (do not claim items already present on the label are newly added).
Preserve every deterministic `field_name`, `category`, `action_status`, and `[doc_id, page, box_2d]` citation verbatim.
Additionally, if `crop_usage_comparison.moa_approved_usages` is non-empty and `crop_usage_comparison.label_crop_usages` is provided, compare the label's crop-usage table against MOA `approved_usages_json` and emit `checklist_items` with `category="crop_usage_sync"` for:
1. Wrong numbers (`action_status="must_update"`): mismatched dilution ratio (`稀釋倍數`), dosage per ha (`每公頃使用用藥量`), interval (`施藥間隔`), application count (`施用次數`), or PHI (`安全採收期`). Ground `current_label_citation` to that printed label cell's `{doc_id, page, box_2d, verbatim_quote}`.
2. Different wording (`action_status="verify_warning"`): differing crop/pest/timing/notes wording (`作物名稱`, `病蟲害名稱`, `使用時期`, `注意事項`/`備註`).
3. Allowed but not displayed (`action_status="verify_warning"`, `current_label_citation: null`): list MOA-allowed `(作物名稱, 病蟲害名稱)` entries absent from the label so the user knows which allowed crops are omitted due to label layout space."""


def _derive_overall_status(
    findings: list[CascadeDiffFinding],
    *,
    has_label: bool,
    has_moa: bool,
) -> OverallComplianceStatus:
    statuses = {f.action_status for f in findings}
    if "pending_moa_approval" in statuses:
        return "pending_moa_approval"
    if "must_update" in statuses:
        return "action_required"
    if "verify_warning" in statuses or not has_label or not has_moa:
        return "needs_verification"
    return "compliant"


def _to_checklist_items(findings: list[CascadeDiffFinding]) -> list[ComplianceChecklistItem]:
    items: list[ComplianceChecklistItem] = []
    for f in findings:
        items.append(
            ComplianceChecklistItem(
                field_name=f.field_name,
                category=f.category,
                action_status=f.action_status,
                current_label_value=f.current_label_value,
                recommended_new_value=f.recommended_new_value,
                rationale=f.rationale,
                current_label_citation=(
                    CitationRef(**asdict(f.current_label_citation)) if f.current_label_citation else None
                ),
                supporting_citations=[CitationRef(**asdict(c)) for c in f.supporting_citations],
            )
        )
    return items


async def run_compliance_audit(
    *,
    client: genai.Client,
    toolset: CopilotToolset,
    reg_no: str,
    model_name: str = "gemini-3.8-flash",
    fallback_models: list[str] | None = None,
    usage_out: dict[str, Any] | None = None,
    registry: ToolRegistry | None = None,
) -> ComplianceAuditReport:
    """Execute Phase 1 tool-calling loop followed by Phase 2 Constrained Decoding."""
    canon_reg = normalize_reg_no(reg_no)
    split_reg_no(canon_reg)  # Validate permit format upfront before calling Gemini
    candidate_models = list(dict.fromkeys([model_name, *(fallback_models or [])]))

    active_registry = registry or build_compliance_tool_registry(
        toolset,
        ToolSandboxPolicy(
            company_id=toolset.company_id,
            allowed_reg_nos=frozenset({canon_reg}),
        ),
    )

    tracer = get_tracer()
    with tracer.start_as_current_span("compliance.audit") as audit_span:
        audit_span.set_attribute("compliance.permit.reg_no", canon_reg)
        audit_span.set_attribute("compliance.tenant.company_id", active_registry.policy.company_id)
        audit_span.set_attribute("gen_ai.request.model", model_name)

        prompt_tokens = 0
        output_tokens = 0
        total_tokens = 0

        # --- Phase 1: Tool-Calling Evidence Gathering ---
        with tracer.start_as_current_span("compliance.audit.phase1_tools"):
            phase1_config = types.GenerateContentConfig(
                system_instruction=_COPILOT_SYSTEM_PROMPT,
                temperature=0.0,
                tools=[types.Tool(function_declarations=active_registry.to_gemini_declarations())],
            )
            contents: list[Any] = [
                f"Run a full compliance audit for Taiwan pesticide permit '{canon_reg}'."
            ]

            called_tools: set[str] = set()
            completed_cleanly = False
            for _ in range(MAX_PHASE1_TURNS):
                resp, _ = await _generate_with_5xx_fallback(client, candidate_models, contents, phase1_config)
                usage = getattr(resp, "usage_metadata", None)
                prompt_tokens += int(getattr(usage, "prompt_token_count", 0) or 0)
                output_tokens += int(getattr(usage, "candidates_token_count", 0) or 0)
                total_tokens += int(getattr(usage, "total_token_count", 0) or 0)
                fcalls = getattr(resp, "function_calls", None) or []
                if not fcalls:
                    completed_cleanly = True
                    break

                if getattr(resp, "candidates", None):
                    model_content = resp.candidates[0].content
                    if model_content is not None:
                        contents.append(model_content)

                fn_parts: list[types.Part] = []
                for call in fcalls:
                    fn_name = getattr(call, "name", None) or ""
                    try:
                        result = await active_registry.invoke(
                            fn_name,
                            dict(call.args or {}),
                            source="copilot_phase1",
                        )
                    except (ToolPermissionError, ToolSchemaError) as exc:
                        result = {"error": str(exc)}
                    if "error" not in result:
                        called_tools.add(fn_name)
                    fn_parts.append(types.Part.from_function_response(name=fn_name, response=result))
                contents.append(types.Content(role="user", parts=fn_parts))

            if not completed_cleanly:
                log.warning("Phase 1 tool loop reached MAX_PHASE1_TURNS=%d for %s", MAX_PHASE1_TURNS, canon_reg)

            # Guarantee all 4 deterministic steps ran and run_compliance_diff reflects complete state
            if "lookup_moa_registry" not in called_tools:
                await active_registry.invoke("lookup_moa_registry", {"reg_no": canon_reg}, source="copilot_backfill")
            if "get_baseline_documents" not in called_tools:
                await active_registry.invoke("get_baseline_documents", {"reg_no": canon_reg}, source="copilot_backfill")
            if "search_official_letters" not in called_tools:
                await active_registry.invoke(
                    "search_official_letters",
                    {
                        "reg_no": canon_reg,
                        "common_name": toolset.moa_chinese_name or toolset.label_common_name,
                    },
                    source="copilot_backfill",
                )
            diff_payload = await active_registry.invoke(
                "run_compliance_diff",
                {"reg_no": canon_reg},
                source="copilot_backfill",
            )

        # --- Phase 2: Constrained Decoding into ComplianceAuditReport ---
        with tracer.start_as_current_span("compliance.audit.phase2_synthesis"):
            crop_evidence = toolset.build_crop_usage_evidence() if hasattr(toolset, "build_crop_usage_evidence") else {}
            pre_overall = _derive_overall_status(
                toolset.last_findings,
                has_label=toolset.has_label,
                has_moa=toolset.has_moa,
            )
            evidence_bundle = {
                "reg_no": canon_reg,
                "overall_status": pre_overall,
                "product_name_zh": toolset.moa_chinese_name or toolset.label_common_name,
                "product_name_en": toolset.moa_english_name,
                "moa_snapshot_stale": toolset.moa_stale,
                "msds_doc_id_used": toolset.msds_doc_id_used,
                "audit_warnings": toolset.warnings,
                "deterministic_diff": diff_payload,
                "crop_usage_comparison": {
                    "label_crop_usages": crop_evidence.get("label_crop_usages", []),
                    "moa_approved_usages": crop_evidence.get("moa_approved_usages", []),
                },
            }
            phase2_config = types.GenerateContentConfig(
                system_instruction=_PHASE2_SYSTEM_PROMPT,
                temperature=0.0,
                response_mime_type="application/json",
                response_json_schema=ComplianceAuditReport.model_json_schema(),
            )
            phase2_resp, phase2_model = await _generate_with_5xx_fallback(
                client,
                candidate_models,
                [json.dumps(evidence_bundle, ensure_ascii=False)],
                phase2_config,
            )
            usage2 = getattr(phase2_resp, "usage_metadata", None)
            prompt_tokens += int(getattr(usage2, "prompt_token_count", 0) or 0)
            output_tokens += int(getattr(usage2, "candidates_token_count", 0) or 0)
            total_tokens += int(getattr(usage2, "total_token_count", 0) or 0)
            if usage_out is not None:
                usage_out.update(
                    {
                        "model_used": phase2_model,
                        "prompt_tokens": prompt_tokens,
                        "output_tokens": output_tokens,
                        "total_tokens": total_tokens,
                    }
                )
            report = extract_response_json(phase2_resp, ComplianceAuditReport)
            assert isinstance(report, ComplianceAuditReport)

        # Grounding safeguard: enforce exact deterministic findings, citations, names, and warnings,
        # while preserving validated semantic `crop_usage_sync` items from Phase 2.
        valid_label_doc_ids = set(crop_evidence.get("valid_label_doc_ids", []))
        crop_items: list[ComplianceChecklistItem] = []
        for item in report.checklist_items:
            if item.category != "crop_usage_sync":
                continue
            cite = item.current_label_citation
            if cite is not None and cite.doc_id not in valid_label_doc_ids:
                cite = None
            crop_items.append(item.model_copy(update={"current_label_citation": cite, "supporting_citations": []}))

        merged_items = _to_checklist_items(toolset.last_findings) + crop_items
        merged_statuses = {f.action_status for f in toolset.last_findings} | {i.action_status for i in crop_items}
        if "pending_moa_approval" in merged_statuses:
            overall: OverallComplianceStatus = "pending_moa_approval"
        elif "must_update" in merged_statuses:
            overall = "action_required"
        elif "verify_warning" in merged_statuses or not toolset.has_label or not toolset.has_moa:
            overall = "needs_verification"
        else:
            overall = "compliant"

        audit_span.set_attribute("gen_ai.response.model", phase2_model)
        audit_span.set_attribute("gen_ai.usage.input_tokens", prompt_tokens)
        audit_span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        audit_span.set_attribute("compliance.audit.overall_status", overall)
        audit_span.set_attribute("compliance.audit.finding_count", len(merged_items))

        log.info(
            "Copilot audit complete reg_no=%s model=%s status=%s basic_items=%d crop_items=%d",
            canon_reg,
            phase2_model,
            overall,
            len(toolset.last_findings),
            len(crop_items),
        )

        return report.model_copy(
            update={
                "reg_no": canon_reg,
                "product_name_zh": toolset.moa_chinese_name or toolset.label_common_name or report.product_name_zh,
                "product_name_en": toolset.moa_english_name or report.product_name_en,
                "overall_status": overall,
                "checklist_items": merged_items,
                "moa_snapshot_stale": toolset.moa_stale,
                "msds_doc_id_used": toolset.msds_doc_id_used,
                "audit_warnings": list(toolset.warnings),
            }
        )
