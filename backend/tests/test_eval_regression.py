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



@pytest.mark.asyncio
async def test_live_eval_runner_contract_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from app.evals.runner import format_combined_markdown_report, run_live_eval
    from app.schemas.extraction import (
        AuthorizedProductItem,
        CropUsageRow,
        MsdsExtraction,
        NotarizedCertExtraction,
        OfficialLetterExtraction,
        ProductLabelExtraction,
    )
    from app.schemas.grounded import GroundedField
    from app.services.parser import ParseResult

    def gf(text: str, value: str | None = None, page: int = 1) -> GroundedField[str]:
        return GroundedField[str](
            verbatim_text=text,
            value=value if value is not None else text,
            page=page,
            box_2d=[100, 100, 200, 500],
        )

    fake_results = {
        "label": ParseResult(
            extraction=ProductLabelExtraction(
                reg_no=gf("農藥進字第99001號", "農藥進99001"),
                common_name=gf("綠安寧"),
                dosage_and_content=gf("25%"),
                formulation_type=gf("水懸劑"),
                foreign_manufacturer_name=gf("DemoChem Manufacturing GmbH"),
                local_permit_holder_name=gf("範例農業科技股份有限公司"),
                signal_word=gf("警告"),
                ghs_pictograms=[gf("GHS07", "GHS07")],
                hazard_statements=[gf("造成嚴重眼睛刺激（H319）", "H319"), gf("吞食可能有害（H303）", "H303")],
                crop_usage_table=[
                    CropUsageRow(crop_name=gf("水稻", page=3), pest_name=gf("紋枯病", page=3)),
                    CropUsageRow(crop_name=gf("柑桔類", page=3), pest_name=gf("黑點病", page=3)),
                ],
            ),
            model_used="gemini-3.8-flash",
            used_fallback=False,
            prompt_tokens=2000,
            output_tokens=400,
            total_tokens=2400,
        ),
        "msds": ParseResult(
            extraction=MsdsExtraction(
                common_name=gf("Verdantizole"),
                dosage_and_content=gf("25%"),
                formulation_type=gf("SC"),
                issued_version=gf("Version 5.0", "5.0"),
                sec2_ghs_pictograms=[gf("GHS07", "GHS07"), gf("GHS09", "GHS09")],
                sec2_hazard_statements=[gf("H319"), gf("H303"), gf("H410")],
            ),
            model_used="gemini-3.6-flash",
            used_fallback=True,
            prompt_tokens=3000,
            output_tokens=500,
            total_tokens=3500,
        ),
        "change_cert": ParseResult(
            extraction=NotarizedCertExtraction(
                cert_subtype=gf("Letter of Authorization", "loa", page=2),
                effective_date=gf("September 10, 2026", "2026-09-10", page=2),
                authorizing_entity_name=gf("Helios AgroScience Holding AG", page=2),
                authorized_entity_name=gf("範例農業科技股份有限公司", page=2),
                certified_factory_name=gf("Helios AgroScience S.A.", page=2),
                products=[AuthorizedProductItem(common_name=gf("Verdantizole", page=2))],
            ),
            model_used="gemini-3.8-flash",
            used_fallback=False,
            prompt_tokens=1500,
            output_tokens=300,
            total_tokens=1800,
        ),
        "official_letter": ParseResult(
            extraction=OfficialLetterExtraction(
                issue_number=gf("防檢二字第1159900123號"),
                issue_date=gf("中華民國115年10月1日", "2026-10-01"),
                compliance_deadline=gf("中華民國116年4月1日前", "2027-04-01"),
                affected_reg_nos=[gf("農藥進字第99001號", "農藥進99001")],
                mandate_clauses=[gf("本劑對水生生物具高毒性，請勿使用於水源保護區及魚塭周邊")],
            ),
            model_used="gemini-3.8-flash",
            used_fallback=False,
            prompt_tokens=1000,
            output_tokens=250,
            total_tokens=1250,
        ),
    }

    async def _fake_parse_document_pages(*, doc_type: str, **kwargs):
        return fake_results[doc_type]

    monkeypatch.setattr("app.evals.runner.parse_document_pages", _fake_parse_document_pages)

    fake_settings = SimpleNamespace(
        gemini_parse_model="gemini-3.8-flash",
        gemini_parse_fallback_models=["gemini-3.6-flash", "gemini-3.5-flash-lite"],
        page_image_max_edge_px=2400,
        page_image_webp_quality=90,
    )
    live_summary, doc_scores, e2e_findings = await run_live_eval(
        client=object(),
        settings=fake_settings,  # type: ignore[arg-type]
    )

    assert len(doc_scores) == 4
    assert live_summary.all_gates_passed is True
    assert live_summary.field_accuracy == 1.0
    assert live_summary.ghs_and_hcode_f1 == 1.0
    assert live_summary.teco_cover_skip_rate == 1.0
    assert live_summary.spatial_bounds_validity == 1.0
    assert live_summary.e2e_finding_recall == 1.0
    assert live_summary.fallback_rate == pytest.approx(0.25)
    assert live_summary.estimated_cost_usd > 0.0

    offline_summary, offline_cases = await run_offline_eval()
    md = format_combined_markdown_report(
        offline_summary, offline_cases, live_summary, doc_scores, e2e_findings
    )
    assert "Tier 2: Live Multimodal VLM + E2E Benchmark" in md
    assert "03_change_cert_99001.pdf" in md
