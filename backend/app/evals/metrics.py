"""Pure evaluation scoring primitives for Compliance Agent offline and live benchmarks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any

from pydantic import BaseModel

from app.schemas.grounded import GroundedField
from app.schemas.report import CitationRef, ComplianceAuditReport
from app.services.billing import calculate_cost_micros
from app.services.cascade_diff import normalize_reg_no

_H_CODE_RE = re.compile(r"(?<![A-Za-z0-9])(H[234]\d{2})(?![A-Za-z0-9])", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class PrecisionRecallF1:
    precision: float
    recall: float
    f1: float
    true_positives: int
    false_positives: int
    false_negatives: int


@dataclass(frozen=True, slots=True)
class CaseEvalScore:
    case_id: str
    kind: str
    passed: bool
    finding_prf: PrecisionRecallF1 | None
    status_matched: bool
    tool_coverage_rate: float
    citation_grounding_rate: float
    schema_valid: bool
    latency_ms: float
    notes: str = ""


@dataclass(frozen=True, slots=True)
class EvalSummary:
    mode: str
    total_cases: int
    passed_cases: int
    finding_precision: float
    finding_recall: float
    finding_f1: float
    overall_status_accuracy: float
    tool_coverage_rate: float
    citation_grounding_rate: float
    schema_validity_rate: float
    latency_p50_ms: float
    latency_p95_ms: float
    total_prompt_tokens: int
    total_output_tokens: int
    estimated_cost_usd: float
    fallback_rate: float


def _build_prf(tp: int, fp: int, fn: int) -> PrecisionRecallF1:
    precision = tp / (tp + fp) if (tp + fp) > 0 else (1.0 if fn == 0 else 0.0)
    recall = tp / (tp + fn) if (tp + fn) > 0 else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return PrecisionRecallF1(
        precision=precision,
        recall=recall,
        f1=f1,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
    )


def compute_prf(predicted: set[str], expected: set[str]) -> PrecisionRecallF1:
    """Compute exact-set precision, recall, and F1 without mutating caller sets."""
    return _build_prf(
        tp=len(predicted & expected),
        fp=len(predicted - expected),
        fn=len(expected - predicted),
    )


def compute_multiset_prf(
    predicted: Sequence[tuple[str, str]],
    expected: Sequence[tuple[str, str]],
) -> PrecisionRecallF1:
    """Compute multiset precision, recall, and F1 preserving duplicate (category, status) pairs."""
    pred_counts = Counter(predicted)
    exp_counts = Counter(expected)
    tp = sum((pred_counts & exp_counts).values())
    fp = sum((pred_counts - exp_counts).values())
    fn = sum((exp_counts - pred_counts).values())
    return _build_prf(tp=tp, fp=fp, fn=fn)


def estimate_api_cost_usd(model_name: str, prompt_tokens: int, output_tokens: int) -> float:
    """Reuse billing rate table (raw USD cost, markup=1.0) for eval cost telemetry."""
    micros = calculate_cost_micros(model_name, prompt_tokens, output_tokens, markup=1.0)
    return micros / 1_000_000.0


def percentile_ms(samples: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile latency in milliseconds."""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return float(ordered[lo] + frac * (ordered[hi] - ordered[lo]))


def _valid_box(box: Sequence[int]) -> bool:
    if len(box) != 4:
        return False
    ymin, xmin, ymax, xmax = box
    return 0 <= ymin < ymax <= 1000 and 0 <= xmin < xmax <= 1000


def is_valid_citation(citation: CitationRef, valid_doc_pages: Mapping[str, int]) -> bool:
    """Verify citation doc_id exists, page is within doc bounds, and box_2d is valid."""
    max_page = valid_doc_pages.get(citation.doc_id)
    if max_page is None or not (1 <= citation.page <= max_page):
        return False
    if not _valid_box(citation.box_2d):
        return False
    return all(_valid_box(extra) for extra in citation.extra_boxes_2d)


def score_audit_case(
    *,
    case_id: str,
    report: ComplianceAuditReport,
    expected_findings: Sequence[tuple[str, str]],
    expected_overall_status: str,
    executed_tools: set[str],
    required_tools: Sequence[str],
    valid_doc_pages: Mapping[str, int],
    latency_ms: float,
    expected_moa_stale: bool | None = None,
    expected_msds_doc_id: str | None = None,
) -> CaseEvalScore:
    """Score one compliance audit output against deterministic expectations and grounding checks."""
    include_crop = any(cat == "crop_usage_sync" for cat, _ in expected_findings)
    predicted_findings = [
        (item.category, item.action_status)
        for item in report.checklist_items
        if include_crop or item.category != "crop_usage_sync"
    ]
    prf = compute_multiset_prf(predicted_findings, expected_findings)
    status_matched = report.overall_status == expected_overall_status
    tool_cov = (
        len(set(required_tools) & executed_tools) / len(required_tools)
        if required_tools
        else 1.0
    )

    citations: list[CitationRef] = []
    for item in report.checklist_items:
        if item.current_label_citation is not None:
            citations.append(item.current_label_citation)
        citations.extend(item.supporting_citations)
    valid_cites = sum(1 for c in citations if is_valid_citation(c, valid_doc_pages))
    cite_rate = valid_cites / len(citations) if citations else 1.0

    stale_ok = expected_moa_stale is None or report.moa_snapshot_stale == expected_moa_stale
    msds_ok = expected_msds_doc_id is None or report.msds_doc_id_used == expected_msds_doc_id
    schema_valid = isinstance(report, ComplianceAuditReport)

    notes: list[str] = []
    if not status_matched:
        notes.append(f"status={report.overall_status}!={expected_overall_status}")
    if not stale_ok:
        notes.append(f"moa_stale={report.moa_snapshot_stale}!={expected_moa_stale}")
    if not msds_ok:
        notes.append(f"msds={report.msds_doc_id_used}!={expected_msds_doc_id}")
    if cite_rate < 1.0:
        notes.append(f"invalid_citations={len(citations) - valid_cites}")

    passed = (
        prf.precision == 1.0
        and prf.recall == 1.0
        and status_matched
        and tool_cov == 1.0
        and cite_rate == 1.0
        and schema_valid
        and stale_ok
        and msds_ok
    )
    return CaseEvalScore(
        case_id=case_id,
        kind="audit",
        passed=passed,
        finding_prf=prf,
        status_matched=status_matched,
        tool_coverage_rate=tool_cov,
        citation_grounding_rate=cite_rate,
        schema_valid=schema_valid,
        latency_ms=latency_ms,
        notes="; ".join(notes),
    )


def aggregate_eval_summary(
    *,
    mode: str,
    cases: Sequence[CaseEvalScore],
    total_prompt_tokens: int = 0,
    total_output_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
    fallback_rate: float = 0.0,
) -> EvalSummary:
    """Aggregate per-case eval scores into summary metrics and latency percentiles."""
    total = len(cases)
    if total == 0:
        return EvalSummary(
            mode=mode,
            total_cases=0,
            passed_cases=0,
            finding_precision=0.0,
            finding_recall=0.0,
            finding_f1=0.0,
            overall_status_accuracy=0.0,
            tool_coverage_rate=0.0,
            citation_grounding_rate=0.0,
            schema_validity_rate=0.0,
            latency_p50_ms=0.0,
            latency_p95_ms=0.0,
            total_prompt_tokens=total_prompt_tokens,
            total_output_tokens=total_output_tokens,
            estimated_cost_usd=estimated_cost_usd,
            fallback_rate=fallback_rate,
        )

    tp = sum(c.finding_prf.true_positives for c in cases if c.finding_prf is not None)
    fp = sum(c.finding_prf.false_positives for c in cases if c.finding_prf is not None)
    fn = sum(c.finding_prf.false_negatives for c in cases if c.finding_prf is not None)
    micro_prf = _build_prf(tp=tp, fp=fp, fn=fn)
    latencies = [c.latency_ms for c in cases]

    return EvalSummary(
        mode=mode,
        total_cases=total,
        passed_cases=sum(1 for c in cases if c.passed),
        finding_precision=micro_prf.precision,
        finding_recall=micro_prf.recall,
        finding_f1=micro_prf.f1,
        overall_status_accuracy=sum(1 for c in cases if c.status_matched) / total,
        tool_coverage_rate=sum(c.tool_coverage_rate for c in cases) / total,
        citation_grounding_rate=sum(c.citation_grounding_rate for c in cases) / total,
        schema_validity_rate=sum(1 for c in cases if c.schema_valid) / total,
        latency_p50_ms=percentile_ms(latencies, 50.0),
        latency_p95_ms=percentile_ms(latencies, 95.0),
        total_prompt_tokens=total_prompt_tokens,
        total_output_tokens=total_output_tokens,
        estimated_cost_usd=estimated_cost_usd,
        fallback_rate=fallback_rate,
    )



@dataclass(frozen=True, slots=True)
class DocExtractionScore:
    doc_type: str
    filename: str
    model_used: str
    used_fallback: bool
    field_matched: int
    field_total: int
    field_accuracy: float
    ghs_hcode_prf: PrecisionRecallF1 | None
    teco_skip_passed: bool | None
    spatial_valid_fields: int
    spatial_total_fields: int
    spatial_validity_rate: float
    latency_ms: float
    prompt_tokens: int
    output_tokens: int
    cost_usd: float
    notes: str = ""


@dataclass(frozen=True, slots=True)
class LiveEvalSummary:
    model_configured: str
    models_used: list[str]
    timestamp_utc: str
    field_accuracy: float
    ghs_and_hcode_f1: float
    teco_cover_skip_rate: float
    spatial_bounds_validity: float
    e2e_finding_precision: float
    e2e_finding_recall: float
    e2e_finding_f1: float
    e2e_overall_status: str
    latency_p50_ms: float
    latency_p95_ms: float
    total_prompt_tokens: int
    total_output_tokens: int
    estimated_cost_usd: float
    fallback_rate: float
    all_gates_passed: bool


def _norm(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


def _iter_grounded_fields(model: BaseModel) -> Iterator[GroundedField[Any]]:
    for field_name in type(model).model_fields:
        val = getattr(model, field_name)
        if isinstance(val, GroundedField):
            yield val
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, GroundedField):
                    yield item
                elif isinstance(item, BaseModel):
                    yield from _iter_grounded_fields(item)


def _extract_h_codes(items: Sequence[GroundedField[str]]) -> set[str]:
    codes: set[str] = set()
    for gf in items:
        for text in (str(gf.value), gf.verbatim_text):
            for match in _H_CODE_RE.findall(text):
                codes.add(match.upper())
    return codes


def _match_scalar_candidate(actual: str, candidates: Sequence[str], field_name: str) -> bool:
    if field_name == "reg_no":
        act_reg = normalize_reg_no(actual)
        return any(act_reg == normalize_reg_no(c) for c in candidates)
    act_norm = _norm(actual)
    if not act_norm:
        return False
    for cand in candidates:
        cand_norm = _norm(cand)
        if cand_norm and (cand_norm == act_norm or cand_norm in act_norm):
            return True
    return False


def score_extraction_fields(
    *,
    doc_type: str,
    filename: str,
    extraction: BaseModel,
    gt_doc: Mapping[str, Any],
    model_used: str,
    used_fallback: bool,
    latency_ms: float,
    prompt_tokens: int,
    output_tokens: int,
) -> DocExtractionScore:
    """Score one live document extraction against ground_truth.json expectations."""
    matched = 0
    total = 0
    misses: list[str] = []

    for field_name, candidates in gt_doc.get("scalar_fields", {}).items():
        total += 1
        gf = getattr(extraction, field_name, None)
        if isinstance(gf, GroundedField) and _match_scalar_candidate(str(gf.value), candidates, field_name):
            matched += 1
        else:
            got = str(gf.value) if isinstance(gf, GroundedField) else None
            misses.append(f"{field_name}={got!r}")

    for crop, pest in gt_doc.get("expected_crop_pairs", []):
        total += 1
        rows = getattr(extraction, "crop_usage_table", [])
        found = any(
            isinstance(getattr(r, "crop_name", None), GroundedField)
            and isinstance(getattr(r, "pest_name", None), GroundedField)
            and _norm(crop) in _norm(str(r.crop_name.value))
            and _norm(pest) in _norm(str(r.pest_name.value))
            for r in rows
        )
        if found:
            matched += 1
        else:
            misses.append(f"crop({crop}/{pest})")

    for prod_name in gt_doc.get("expected_product_common_names", []):
        total += 1
        prods = getattr(extraction, "products", [])
        found = any(
            isinstance(getattr(p, "common_name", None), GroundedField)
            and _match_scalar_candidate(str(p.common_name.value), [prod_name], "common_name")
            for p in prods
        )
        if found:
            matched += 1
        else:
            misses.append(f"product({prod_name})")

    if "expected_reg_nos" in gt_doc:
        extracted_regs = {
            normalize_reg_no(str(gf.value))
            for gf in getattr(extraction, "affected_reg_nos", [])
            if isinstance(gf, GroundedField)
        }
        for exp_reg in gt_doc["expected_reg_nos"]:
            total += 1
            if normalize_reg_no(exp_reg) in extracted_regs:
                matched += 1
            else:
                misses.append(f"reg({exp_reg})")

    for sub in gt_doc.get("mandate_substrings", []):
        total += 1
        clauses = getattr(extraction, "mandate_clauses", [])
        found = any(
            isinstance(gf, GroundedField)
            and (_norm(sub) in _norm(str(gf.value)) or _norm(sub) in _norm(gf.verbatim_text))
            for gf in clauses
        )
        if found:
            matched += 1
        else:
            misses.append(f"mandate({sub})")

    ghs_hcode_prf: PrecisionRecallF1 | None = None
    if "ghs_pictograms" in gt_doc or "h_codes" in gt_doc:
        ghs_attr = "sec2_ghs_pictograms" if doc_type == "msds" else "ghs_pictograms"
        h_attr = "sec2_hazard_statements" if doc_type == "msds" else "hazard_statements"
        pred_codes = {
            str(gf.value).strip().upper()
            for gf in getattr(extraction, ghs_attr, [])
            if isinstance(gf, GroundedField)
        } | _extract_h_codes(getattr(extraction, h_attr, []))
        exp_codes = {
            str(x).strip().upper()
            for x in [*gt_doc.get("ghs_pictograms", []), *gt_doc.get("h_codes", [])]
        }
        ghs_hcode_prf = compute_prf(pred_codes, exp_codes)
        if ghs_hcode_prf.f1 < 1.0:
            misses.append(f"ghs_h_fp={sorted(pred_codes - exp_codes)},fn={sorted(exp_codes - pred_codes)}")

    all_gfs = list(_iter_grounded_fields(extraction))
    forbidden = {int(p) for p in gt_doc.get("forbidden_pages", [])}
    teco_skip_passed: bool | None = None
    if forbidden:
        teco_skip_passed = bool(all_gfs) and not any(gf.page in forbidden for gf in all_gfs)
        if not teco_skip_passed:
            misses.append("teco_cover_not_skipped")

    page_count = int(gt_doc["page_count"])
    spatial_valid = sum(
        1
        for gf in all_gfs
        if 1 <= gf.page <= page_count
        and _valid_box(gf.box_2d)
        and all(_valid_box(b) for b in gf.extra_boxes_2d)
    )
    spatial_total = len(all_gfs)
    spatial_rate = spatial_valid / spatial_total if spatial_total > 0 else 0.0
    if spatial_rate < 1.0:
        misses.append(f"invalid_spatial={spatial_total - spatial_valid}")

    return DocExtractionScore(
        doc_type=doc_type,
        filename=filename,
        model_used=model_used,
        used_fallback=used_fallback,
        field_matched=matched,
        field_total=total,
        field_accuracy=matched / total if total > 0 else 1.0,
        ghs_hcode_prf=ghs_hcode_prf,
        teco_skip_passed=teco_skip_passed,
        spatial_valid_fields=spatial_valid,
        spatial_total_fields=spatial_total,
        spatial_validity_rate=spatial_rate,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        output_tokens=output_tokens,
        cost_usd=estimate_api_cost_usd(model_used, prompt_tokens, output_tokens),
        notes="; ".join(misses),
    )


def aggregate_live_summary(
    *,
    model_configured: str,
    doc_scores: Sequence[DocExtractionScore],
    e2e_predicted_findings: Sequence[tuple[str, str]],
    e2e_expected_findings: Sequence[tuple[str, str]],
    e2e_overall_status: str,
    timestamp_utc: str,
) -> LiveEvalSummary:
    """Aggregate Tier-2 live extraction + E2E compliance audit scores and check spec gates."""
    total_fields = sum(d.field_total for d in doc_scores)
    matched_fields = sum(d.field_matched for d in doc_scores)
    field_accuracy = matched_fields / total_fields if total_fields > 0 else 0.0

    ghs_tp = sum(d.ghs_hcode_prf.true_positives for d in doc_scores if d.ghs_hcode_prf is not None)
    ghs_fp = sum(d.ghs_hcode_prf.false_positives for d in doc_scores if d.ghs_hcode_prf is not None)
    ghs_fn = sum(d.ghs_hcode_prf.false_negatives for d in doc_scores if d.ghs_hcode_prf is not None)
    ghs_prf = _build_prf(tp=ghs_tp, fp=ghs_fp, fn=ghs_fn)

    teco_checks = [d.teco_skip_passed for d in doc_scores if d.teco_skip_passed is not None]
    teco_rate = (sum(1 for ok in teco_checks if ok) / len(teco_checks)) if teco_checks else 1.0

    spatial_valid = sum(d.spatial_valid_fields for d in doc_scores)
    spatial_total = sum(d.spatial_total_fields for d in doc_scores)
    spatial_rate = spatial_valid / spatial_total if spatial_total > 0 else 0.0

    e2e_prf = compute_multiset_prf(e2e_predicted_findings, e2e_expected_findings)
    latencies = [d.latency_ms for d in doc_scores]
    models_used = list(dict.fromkeys(d.model_used for d in doc_scores))
    fallback_rate = (sum(1 for d in doc_scores if d.used_fallback) / len(doc_scores)) if doc_scores else 0.0

    all_gates_passed = (
        field_accuracy >= 0.90
        and ghs_prf.f1 >= 0.90
        and teco_rate == 1.0
        and spatial_rate == 1.0
        and e2e_prf.recall == 1.0
    )
    return LiveEvalSummary(
        model_configured=model_configured,
        models_used=models_used,
        timestamp_utc=timestamp_utc,
        field_accuracy=field_accuracy,
        ghs_and_hcode_f1=ghs_prf.f1,
        teco_cover_skip_rate=teco_rate,
        spatial_bounds_validity=spatial_rate,
        e2e_finding_precision=e2e_prf.precision,
        e2e_finding_recall=e2e_prf.recall,
        e2e_finding_f1=e2e_prf.f1,
        e2e_overall_status=e2e_overall_status,
        latency_p50_ms=percentile_ms(latencies, 50.0),
        latency_p95_ms=percentile_ms(latencies, 95.0),
        total_prompt_tokens=sum(d.prompt_tokens for d in doc_scores),
        total_output_tokens=sum(d.output_tokens for d in doc_scores),
        estimated_cost_usd=sum(d.cost_usd for d in doc_scores),
        fallback_rate=fallback_rate,
        all_gates_passed=all_gates_passed,
    )
