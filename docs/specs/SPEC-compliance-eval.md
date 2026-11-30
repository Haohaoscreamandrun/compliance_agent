# Spec: Compliance Agent Automated Evaluation & Regression Harness

## Assumptions

1. **Two-tier architecture:** **Tier 1 (Offline Regression Eval)** runs deterministically in `< 5s` at `$0` API cost and is enforced in `pytest` CI; **Tier 2 (Live Multimodal VLM + E2E Eval)** is opt-in CLI only (`--mode live`), requires a Paid-tier `GEMINI_API_KEY` or Vertex AI configuration, and never executes automatically in CI.
2. **Synthetic fixtures only:** Tier 2 uses copies of the 4 verified synthetic `農藥進99001` (`綠安寧 / Verdantizole`) PDFs from `demo_fixtures/99001/` placed under `backend/tests/fixtures/evals/99001/` (explicitly allowlisted by `.gitignore` via `!backend/tests/fixtures/**`; zero confidential customer documents).
3. **Zero new PyPI dependencies:** The harness reuses Python 3.12 stdlib (`dataclasses`, `json`, `statistics`, `argparse`, `time`) plus existing project dependencies (`pytest`, `pydantic`, `pymupdf`, `pillow`, `google-genai`).
4. **No unsolicited production changes:** Production parsing, prompt, and copilot modules (`backend/app/services/`, `backend/app/prompts/`) remain untouched during initial harness rollout unless explicitly approved after inspecting baseline Tier-2 measurements.
5. **Reproducible reporting:** Running the CLI outputs structured JSON to stdout (or `--json-out`) and optionally renders a Markdown benchmark summary at `docs/evals/latest_benchmark.md` recording model name, timestamp, accuracy/F1/grounding metrics, `p50`/`p95` latency, token usage, estimated USD cost, and fallback rate.

---

## Objective

Establish reproducible, quantitative quality metrics and CI regression gates for `Compliance Agent`'s two critical AI boundaries:

1. **Decision & Grounding Boundary (Offline Tier 1):** Verify that `cascade_diff.py`, `CopilotToolset`, `run_compliance_audit` (`copilot.py`), and multi-window extraction merge/bounds guards (`parser.py`, `GroundedField[T]`) achieve `100%` deterministic clause recall, zero false-positive drift on clean baselines, complete Phase-1 tool execution, and strict citation-grounding integrity.
2. **Multimodal VLM Extraction & End-to-End Boundary (Live Opt-In Tier 2):** Measure real-world extraction accuracy, GHS pictogram & H-code F1, TECO legalization cover-page skipping, ROC-to-ISO date normalization, `[0–1000]` spatial coordinate validity, end-to-end compliance finding recall, latency (`p50`/`p95`), token counts, estimated cost, and model failover rate against synthetic PDF ground truth.

---

## Tech Stack

- **Language & Runtime:** Python 3.12 (`backend/.venv`)
- **Test & Validation:** `pytest >= 8.2.0`, `pytest-asyncio >= 0.23.0`, `pydantic >= 2.8.0`
- **Document & Multimodal Stack (Tier 2):** `pymupdf >= 1.24.0`, `pillow >= 10.4.0`, `google-genai >= 1.0.0`
- **New Dependencies:** None

---

## Commands

| Purpose | Command |
| :--- | :--- |
| **Tier-1 Pytest Gate (Windows local)** | `cd backend && .\.venv\Scripts\pytest.exe tests/test_eval_regression.py -v` |
| **Full Backend Suite (Windows local)** | `cd backend && .\.venv\Scripts\pytest.exe -q` |
| **Full Backend Suite (Linux / CI)** | `cd backend && pytest -q` |
| **Tier-1 Offline CLI Eval Report** | `cd backend && .\.venv\Scripts\python.exe -m app.evals.runner --mode offline` |
| **Tier-2 Opt-In Live Benchmark** | `cd backend && .\.venv\Scripts\python.exe -m app.evals.runner --mode live --out ../docs/evals/latest_benchmark.md` |
| **Public-Repo Fixture Hygiene Check** | `git check-ignore -v backend/tests/fixtures/evals/99001/01_label_99001.pdf` |

---

## Project Structure

```text
backend/
├── app/
│   └── evals/
│       ├── __init__.py          # Public exports for eval metrics & runner
│       ├── metrics.py           # Pure scoring functions (PRF, field accuracy, grounding; reuses billing.calculate_cost_micros(..., markup=1.0))
│       └── runner.py            # Offline golden runner + opt-in live VLM/E2E runner & MD/JSON formatter
└── tests/
    ├── test_eval_regression.py  # CI-enforced Tier-1 regression suite
    └── fixtures/
        └── evals/
            ├── golden_cases.json        # 7 deterministic offline regression scenarios
            └── 99001/                   # Verified synthetic public-demo PDFs + ground_truth.json
                ├── 01_label_99001.pdf
                ├── 02_msds_99001_v5.pdf
                ├── 03_change_cert_99001.pdf
                ├── 04_official_letter_99001.pdf
                └── ground_truth.json
docs/
└── evals/
    └── latest_benchmark.md      # Committed benchmark table (model, metrics, latency, tokens, cost)
```

---

## Code Style

Keep scoring modules pure, stateless, and under ~200 lines each, using `from __future__ import annotations`, frozen `@dataclass(slots=True)` types, and explicit type annotations consistent with `backend/app/services/cascade_diff.py`:

```python
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PrecisionRecallF1:
    precision: float
    recall: float
    f1: float
    true_positives: int
    false_positives: int
    false_negatives: int


def compute_prf(predicted: set[str], expected: set[str]) -> PrecisionRecallF1:
    """Compute exact-set precision, recall, and F1 without mutating caller sets."""
    tp = len(predicted & expected)
    fp = len(predicted - expected)
    fn = len(expected - predicted)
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
```

---

## Testing Strategy

### Tier 1: Offline CI Regression Gate (`test_eval_regression.py` + `golden_cases.json`)

7 deterministic scenarios run with mocked Gemini responses and zero network/API cost:

1. **`case_99001_full_cascade`**: Synthetic `99001` baseline label + MSDS v5 + LoA change cert + MOA + official letter produces expected `pending_moa_approval` (foreign factory change), `must_update` (GHS drift `+GHS09`/`+H410` + official letter aquatic mandate), and MOA alignment findings.
2. **`case_clean_compliant`**: Fully aligned label, MSDS, cert, and MOA snapshot produces `0` findings and `overall_status == "compliant"` (false-positive regression check).
3. **`case_entity_alias_confirmed`**: Confirmed bilingual entity alias suppresses false manufacturer mismatch findings when English/Chinese variants match the alias table.
4. **`case_msds_version_selection`**: Uploading an older MSDS (`Version 3.0`) after a newer MSDS (`Version 10.0`) still selects `Version 10.0` as active evidence via `_msds_version_sort_key`.
5. **`case_citation_grounding_guardrail`**: Injecting a hallucinated `doc_id` into Phase-2 `crop_usage_sync` output causes `run_compliance_audit` to strip the fabricated `current_label_citation` while preserving `100%` of deterministic Phase-1 findings.
6. **`case_stale_moa_and_missing_label`**: Unreachable MOA API falls back cleanly to stale cached `MoaRegistry` (`moa_snapshot_stale=True`) and sets `overall_status == "needs_verification"` when no label baseline exists.
7. **`case_window_and_bbox_bounds`**: Out-of-window `page` hallucinations are dropped by `_filter_to_window_bounds`, and inverted or out-of-`[0, 1000]` `box_2d` coordinates are normalized or rejected by `GroundedField` validators.

### Tier 2: Opt-In Live Multimodal VLM + E2E Benchmark (`--mode live` on `99001/`)

Processes the 4 synthetic `demo_fixtures/99001/*.pdf` files through `preprocess_upload_in_memory` (`preprocessor.py`) → `parse_document_pages` (`parser.py`) → `run_cascade_diff` / `run_compliance_audit` (`copilot.py`) against the synthetic `99001` MOA fixture (`ground_truth.json`):

- **`01_label_99001.pdf` (3 pages):** `reg_no="農藥進99001"`, `common_name="綠安寧"`, `dosage_and_content` (`25%`), `formulation_type` (`水懸劑`/`SC`), `foreign_manufacturer_name="DemoChem Manufacturing GmbH"`, `local_permit_holder_name="範例農業科技股份有限公司"`, `signal_word="警告"`, `ghs_pictograms=["GHS07"]`, `hazard_statements` containing `H319` & `H303`, `crop_usage_table` containing both printed rows (`水稻`/`紋枯病`, `柑桔類`/`黑點病`).
- **`02_msds_99001_v5.pdf` (4 pages):** `common_name` (`綠安寧`/`Verdantizole`), `issued_version` (`5.0`/`2026-08-15`), `sec2_ghs_pictograms=["GHS07", "GHS09"]`, `sec2_hazard_statements` containing `H319`, `H303`, `H410`.
- **`03_change_cert_99001.pdf` (3 pages):** **TECO cover-page skip check** (zero core LoA fields grounded on `page == 1`), `cert_subtype="loa"`, `effective_date="2026-09-10"`, `authorizing_entity_name="Helios AgroScience Holding AG"`, `authorized_entity_name="範例農業科技股份有限公司"`, `certified_factory_name="Helios AgroScience S.A."`, `products` containing `Verdantizole`.
- **`04_official_letter_99001.pdf` (1 page):** `issue_number="防檢二字第1159900123號"`, ROC-to-ISO `issue_date="2026-10-01"`, ROC-to-ISO `compliance_deadline="2027-04-01"`, `affected_reg_nos=["農藥進99001"]`, `mandate_clauses` containing `水生生物`.
- **End-to-End Replay:** Feeds the 4 live-extracted models into deterministic diff + audit and verifies `e2e_finding_recall == 1.00`, while logging active model, `used_fallback` rate, `p50`/`p95` latency (ms), prompt/output/total tokens, and estimated USD cost.

---

## Boundaries

- **Always:**
  - Run `cd backend && pytest -q` (full backend suite) before committing changes.
  - Use strictly synthetic `99001` fixtures under `backend/tests/fixtures/evals/`.
  - Check `git status` and `git check-ignore -v` before staging new fixture files.
- **Ask First:**
  - Modifying production logic in `backend/app/services/` or prompts in `backend/app/prompts/` in response to eval findings.
  - Adding any new third-party dependencies to `backend/pyproject.toml`.
  - Enabling live Paid-tier Gemini calls inside GitHub Actions CI.
- **Never:**
  - Commit real company certificates, MSDSs, label scans, or API secrets.
  - Fabricate, hand-edit, or extrapolate benchmark numbers in `docs/evals/latest_benchmark.md`.
  - Lower or skip eval assertions to force a green test run.
  - Trigger paid Gemini API requests during default `pytest` execution.

---

## Success Criteria

- **Tier 1 (CI-enforced):**
  - `finding_recall == 1.00`
  - `finding_precision == 1.00`
  - `overall_status_accuracy == 1.00`
  - `tool_coverage_rate == 1.00`
  - `citation_grounding_rate == 1.00`
  - `schema_validity_rate == 1.00`
  - Runtime `< 5s`, `$0` API cost.
- **Tier 2 (Opt-in Live Benchmark):**
  - `field_accuracy >= 0.90`
  - `ghs_and_hcode_f1 >= 0.90`
  - `teco_cover_skip_rate == 1.00`
  - `spatial_bounds_validity == 1.00`
  - `e2e_finding_recall == 1.00`
  - Recorded `p50`/`p95` latency (ms), prompt/output/total tokens, estimated USD cost, and fallback rate.
- **Non-regression:** All existing backend tests (currently `116 passed, 1 skipped`) remain green.

---

## Resolved Decisions

1. **Tier-2 Initial Benchmark Execution (Approved):** Run `--mode live` locally once during implementation (~4–6 Paid-tier Gemini calls on synthetic `99001` PDFs) so `docs/evals/latest_benchmark.md` ships with real measured VLM numbers, latency (`p50`/`p95`), tokens, USD cost, and fallback rate.
2. **Task-Breakdown File Targets (Approved):** Existing `tasks/plan.md` (Component 11) and `tasks/todo.md` (Future Enhancements) remain untouched after checking off merged Components 10–12 PRs; public eval implementation tasks live in `tasks/plan-eval.md` and `tasks/todo-eval.md`.
