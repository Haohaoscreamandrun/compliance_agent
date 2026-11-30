"""Pure evaluation scoring primitives for Compliance Agent offline and live benchmarks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from app.schemas.report import CitationRef, ComplianceAuditReport
from app.services.billing import calculate_cost_micros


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
