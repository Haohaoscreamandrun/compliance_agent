# Task Breakdown: Automated Evaluation & Regression Harness

Implementation tasks for [docs/specs/SPEC-compliance-eval.md](../docs/specs/SPEC-compliance-eval.md) and [tasks/plan-eval.md](plan-eval.md).

---

## Task E1: Create Synthetic `99001` Eval Fixtures & Offline Golden Scenarios

**Description:** Copy the 4 verified synthetic `農藥進99001` (`綠安寧 / Verdantizole`) PDFs from `demo_fixtures/99001/` into `backend/tests/fixtures/evals/99001/` (allowlisted by `.gitignore`) and author both `ground_truth.json` (Tier-2 per-document & E2E expectations) and `backend/tests/fixtures/evals/golden_cases.json` (7 deterministic Tier-1 offline regression scenarios).

**Acceptance criteria:**
- [x] All 4 synthetic PDFs (`01_label_99001.pdf`, `02_msds_99001_v5.pdf`, `03_change_cert_99001.pdf`, `04_official_letter_99001.pdf`) exist under `backend/tests/fixtures/evals/99001/` and are not ignored by `.gitignore`.
- [x] `ground_truth.json` captures exact expected fields, GHS/H-codes, TECO Page-1 skip constraint, ROC-to-ISO dates, and MOA `approved_usages_json` rows verified against `demo_fixtures/99001/` and `backend/app/db/seed.py`.
- [x] `golden_cases.json` defines all 7 Tier-1 offline scenarios (`case_99001_full_cascade`, `case_clean_compliant`, `case_entity_alias_confirmed`, `case_msds_version_selection`, `case_citation_grounding_guardrail`, `case_stale_moa_and_missing_label`, `case_window_and_bbox_bounds`).

**Verification:**
- [x] `git check-ignore -v backend/tests/fixtures/evals/99001/01_label_99001.pdf` confirms allowlist via `!backend/tests/fixtures/**`.
- [x] Manual check: `python -m json.tool` validates both JSON fixture files with zero syntax errors.

**Dependencies:** None

**Files likely touched:**
- `backend/tests/fixtures/evals/99001/*.pdf` (4 synthetic fixture copies)
- `backend/tests/fixtures/evals/99001/ground_truth.json`
- `backend/tests/fixtures/evals/golden_cases.json`

**Estimated scope:** Small (fixture setup + 2 JSON ground-truth files)

---

## Task E2: Implement Pure Evaluation Metrics Module (`metrics.py`)

**Description:** Create `backend/app/evals/__init__.py` and `backend/app/evals/metrics.py` (< 200 lines) implementing pure, stateless scoring primitives (`PrecisionRecallF1`, `compute_prf`, `compute_multiset_prf`, `score_audit_case`, `aggregate_eval_summary`) and reusing `calculate_cost_micros(..., markup=1.0)` from `backend/app/services/billing.py` for API cost calculation. Add focused unit tests for metric edge cases (empty sets, partial overlap, percentile latency, zero-cost offline mode) in `backend/tests/test_eval_regression.py`.

**Acceptance criteria:**
- [x] `compute_prf`, `compute_multiset_prf`, `score_audit_case`, and `aggregate_eval_summary` handle empty predicted/expected sets cleanly without `ZeroDivisionError`.
- [x] USD cost helper delegates directly to `billing.calculate_cost_micros(..., markup=1.0)` with zero duplicated pricing tables.
- [x] Unit tests in `backend/tests/test_eval_regression.py` verify edge cases and pass deterministically.

**Verification:**
- [x] Tests pass: `cd backend && .\.venv\Scripts\pytest.exe tests/test_eval_regression.py -k "metrics" -v`
- [x] Manual check: `backend/app/evals/metrics.py` stays pure (no DB/network I/O) and under ~200 lines (197 lines).

**Dependencies:** None (can be drafted alongside Task E1 once field shape is fixed)

**Files likely touched:**
- `backend/app/evals/__init__.py`
- `backend/app/evals/metrics.py`
- `backend/tests/test_eval_regression.py`

**Estimated scope:** Small (3 files)

---

## Task E3: Implement Offline Eval Runner & CI-Enforced Tier-1 Regression Gate

**Description:** Implement offline golden-case execution in `backend/app/evals/runner.py` (`--mode offline`) using mocked Gemini responses and `CopilotToolset` / `run_compliance_audit` / `run_cascade_diff` / `_filter_to_window_bounds`, plus all 7 Tier-1 CI regression tests in `backend/tests/test_eval_regression.py` enforcing `1.00` recall, precision, status accuracy, tool coverage, citation grounding, and schema validity in `< 5s` at `$0` cost.

**Acceptance criteria:**
- [x] `python -m app.evals.runner --mode offline` runs all 7 scenarios with `$0` API calls and emits structured JSON + Markdown table.
- [x] `backend/tests/test_eval_regression.py` asserts `finding_recall == 1.00`, `finding_precision == 1.00`, `overall_status_accuracy == 1.00`, `tool_coverage_rate == 1.00`, `citation_grounding_rate == 1.00`, and `schema_validity_rate == 1.00`.
- [x] Test suite executes in `< 5s` with zero external HTTP or Gemini calls.

**Verification:**
- [x] Tests pass: `cd backend && .\.venv\Scripts\pytest.exe tests/test_eval_regression.py -v`
- [x] Full suite pass: `cd backend && .\.venv\Scripts\pytest.exe -q`
- [x] Manual check: `cd backend && .\.venv\Scripts\python.exe -m app.evals.runner --mode offline` prints all 7 cases green.

**Dependencies:** Task E1, Task E2

**Files likely touched:**
- `backend/app/evals/__init__.py`
- `backend/app/evals/runner.py`
- `backend/tests/test_eval_regression.py`

**Estimated scope:** Medium (3 files)

---

## Checkpoint 1: After Tasks E1–E3 (Tier-1 Offline CI Gate)
- [x] `cd backend && .\.venv\Scripts\pytest.exe tests/test_eval_regression.py -v` passes with zero skips and `< 5s` runtime.
- [x] Full backend test suite (`cd backend && .\.venv\Scripts\pytest.exe -q`) passes with 116 existing tests + new eval tests green.
- [x] `--mode offline` CLI report prints clean JSON and Markdown metrics (`$0` API cost).

---

## Task E4: Implement Opt-In Live Multimodal VLM + E2E Eval Mode (`--mode live`)

**Description:** Extend `backend/app/evals/runner.py` with `--mode live` (and optional `--out` / `--json-out` flags) that loads `Settings()` credentials, runs `preprocess_upload_in_memory` (`preprocessor.py`) → `parse_document_pages` (`parser.py`) → `run_cascade_diff` / `run_compliance_audit` (`copilot.py`) on the 4 synthetic `99001/` PDFs against `ground_truth.json`, and reports `field_accuracy`, `ghs_and_hcode_f1`, `teco_cover_skip_rate`, `spatial_bounds_validity`, `e2e_finding_recall`, `p50`/`p95` latency (ms), prompt/output/total tokens, estimated USD cost, and `used_fallback` rate. Add a mocked `--mode live` contract test in `backend/tests/test_eval_regression.py`.

**Acceptance criteria:**
- [ ] `--mode live` executes only when explicitly requested on CLI (never invoked during default `pytest`).
- [ ] Live scoring checks TECO Page-1 skip (`0` core LoA fields grounded on `page == 1`), valid `[0–1000]` `box_2d` bounds (`0 <= ymin < ymax <= 1000`), ROC-to-ISO dates, GHS/H-code F1, and E2E finding recall.
- [ ] Mocked `--mode live` unit test in `test_eval_regression.py` verifies Markdown/JSON output schema, latency percentiles, and token/cost aggregation offline.

**Verification:**
- [ ] Tests pass: `cd backend && .\.venv\Scripts\pytest.exe tests/test_eval_regression.py -v`
- [ ] CLI help & parser check: `cd backend && .\.venv\Scripts\python.exe -m app.evals.runner --help`

**Dependencies:** Task E3

**Files likely touched:**
- `backend/app/evals/runner.py`
- `backend/app/evals/metrics.py`
- `backend/tests/test_eval_regression.py`

**Estimated scope:** Medium (3 files)

---

## Task E5: Execute Initial Tier-2 Live Benchmark & Document in `README.md`

**Description:** Run `python -m app.evals.runner --mode live --out ../docs/evals/latest_benchmark.md` once locally against Paid-tier Gemini on the synthetic `99001/` PDFs, inspect actual measured results honestly (if any gate fails due to a real parser/prompt defect, stop and log it instead of relaxing gates), and add a concise "Evaluation & Benchmarks" section to `README.md` linking `docs/specs/SPEC-compliance-eval.md` and `docs/evals/latest_benchmark.md`.

**Acceptance criteria:**
- [ ] `docs/evals/latest_benchmark.md` contains unedited, measured Tier-1 and Tier-2 results with model name, timestamp, accuracy/F1/grounding metrics, `p50`/`p95` latency, token counts, estimated USD cost, and fallback rate.
- [ ] Tier-2 gates meet spec targets (`field_accuracy >= 0.90`, `ghs_and_hcode_f1 >= 0.90`, `teco_cover_skip_rate == 1.00`, `spatial_bounds_validity == 1.00`, `e2e_finding_recall == 1.00`)—or real root causes are surfaced cleanly before fixing.
- [ ] `README.md` documents commands and links cleanly without exposing private prep artifacts.

**Verification:**
- [ ] Full backend suite: `cd backend && .\.venv\Scripts\pytest.exe -q`
- [ ] Hygiene check: `git status -sb` shows only public eval/spec/docs files and `git check-ignore -v` passes for fixtures.
- [ ] Manual check: inspect `docs/evals/latest_benchmark.md` values against raw `--json-out` output.

**Dependencies:** Task E4

**Files likely touched:**
- `docs/evals/latest_benchmark.md`
- `README.md`

**Estimated scope:** Small (2 files)

---

## Checkpoint 2: Complete (Ready for PR `develop` → `main`)
- [ ] All Tier-1 and Tier-2 acceptance criteria in `docs/specs/SPEC-compliance-eval.md` pass without skipped or relaxed assertions.
- [ ] Full `cd backend && .\.venv\Scripts\pytest.exe -q` passes after final edits.
- [ ] `graphify update .` executed to refresh `graphify-out/` after code changes.
- [ ] `develop` reviewed, committed cleanly, pushed, and merged to `main` so public GitHub displays live benchmark results and passing CI.
