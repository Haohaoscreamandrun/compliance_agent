"""Tier-1 offline CI regression tests and metric unit tests for Compliance Agent."""

from __future__ import annotations

import json
import time

import pytest

from app.evals.metrics import (
    compute_multiset_prf,
    compute_prf,
    estimate_api_cost_usd,
    percentile_ms,
)
from app.evals.runner import (
    format_json_report,
    format_markdown_report,
    run_offline_eval,
)


def test_metrics_prf_multiset_cost_and_percentiles() -> None:
    empty = compute_prf(set(), set())
    assert (empty.precision, empty.recall, empty.f1) == (1.0, 1.0, 1.0)

    fp_only = compute_prf({"extra"}, set())
    assert (fp_only.precision, fp_only.recall, fp_only.f1) == (0.0, 1.0, 0.0)

    fn_only = compute_prf(set(), {"missing"})
    assert (fn_only.precision, fn_only.recall, fn_only.f1) == (0.0, 0.0, 0.0)

    # 5 true findings + 1 false alarm -> recall=1.0, precision=5/6
    pred_list = [("a", "1"), ("b", "1"), ("c", "1"), ("d", "1"), ("d", "1"), ("false", "1")]
    exp_list = [("a", "1"), ("b", "1"), ("c", "1"), ("d", "1"), ("d", "1")]
    m_prf = compute_multiset_prf(pred_list, exp_list)
    assert m_prf.true_positives == 5
    assert m_prf.false_positives == 1
    assert m_prf.false_negatives == 0
    assert m_prf.recall == pytest.approx(1.0)
    assert m_prf.precision == pytest.approx(5 / 6)

    # Reuses billing.MODEL_RATES_USD_PER_1M with markup=1.0 ($0.30/1M in, $1.20/1M out for 3.8-flash)
    cost = estimate_api_cost_usd("gemini-3.8-flash", 1_000_000, 500_000)
    assert cost == pytest.approx(0.90)

    assert percentile_ms([], 50.0) == 0.0
    assert percentile_ms([12.5], 95.0) == 12.5
    assert percentile_ms([10.0, 20.0, 30.0, 40.0], 50.0) == pytest.approx(25.0)


@pytest.mark.asyncio
async def test_tier1_offline_eval_regression_gates() -> None:
    t0 = time.perf_counter()
    summary, cases = await run_offline_eval()
    elapsed_s = time.perf_counter() - t0

    assert len(cases) == 7
    assert all(c.passed for c in cases), [c for c in cases if not c.passed]
    assert summary.passed_cases == 7
    assert summary.finding_recall == 1.0
    assert summary.finding_precision == 1.0
    assert summary.finding_f1 == 1.0
    assert summary.overall_status_accuracy == 1.0
    assert summary.tool_coverage_rate == 1.0
    assert summary.citation_grounding_rate == 1.0
    assert summary.schema_validity_rate == 1.0
    assert summary.estimated_cost_usd == 0.0
    assert elapsed_s < 5.0


@pytest.mark.asyncio
async def test_offline_report_formatters() -> None:
    summary, cases = await run_offline_eval()
    parsed = json.loads(format_json_report(summary, cases))
    assert parsed["summary"]["mode"] == "offline"
    assert len(parsed["cases"]) == 7

    md = format_markdown_report(summary, cases)
    assert "Compliance Agent Evaluation Report" in md
    for case in cases:
        assert case.case_id in md
