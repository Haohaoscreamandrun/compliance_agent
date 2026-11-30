# Implementation Plan: Automated Evaluation & Regression Harness

## Overview

Build a reproducible, Two-Tier Evaluation & Regression Harness for `Compliance Agent` matching [docs/specs/SPEC-compliance-eval.md](../docs/specs/SPEC-compliance-eval.md). **Tier 1 (Offline CI Gate)** validates `cascade_diff.py`, `CopilotToolset`, `run_compliance_audit`, window/bounds validators, and metric computation across 7 deterministic scenarios at `$0` API cost in `< 5s` inside `pytest`. **Tier 2 (Opt-In Live Multimodal Benchmark)** runs the 4 verified synthetic `農藥進99001` PDFs end-to-end through `preprocess_upload_in_memory` → `parse_document_pages` → deterministic diff/audit against ground truth, logging real accuracy, F1, TECO cover-page skip rate, `[0–1000]` spatial validity, `p50`/`p95` latency, token usage, estimated USD cost, and fallback rate to `docs/evals/latest_benchmark.md`.

## Architecture Decisions

- **Two-Tier Separation (`pytest` Offline CI vs. `--mode live` CLI):** Keep `pytest -q` completely offline and `$0` with deterministic mocks so CI never incurs flaky network calls or Gemini spend, while exposing `python -m app.evals.runner --mode live` for reproducible real-model benchmarking.
- **Zero New Dependencies:** Reuse Python 3.12 stdlib (`argparse`, `dataclasses`, `json`, `statistics`, `time`) alongside existing project packages (`pytest`, `pydantic`, `pymupdf`, `pillow`, `google-genai`).
- **Strictly Synthetic Public Fixtures:** Copy the 4 synthetic `農藥進99001` (`綠安寧 / Verdantizole`) PDFs from `demo_fixtures/99001/` into `backend/tests/fixtures/evals/99001/` (already allowlisted by `.gitignore` via `!backend/tests/fixtures/**`) alongside `ground_truth.json` and `golden_cases.json`.
- **Single-Source Token Cost Calculation:** Import `calculate_cost_micros(..., markup=1.0)` from `backend/app/services/billing.py` inside `backend/app/evals/metrics.py` instead of duplicating per-model token pricing tables.
- **Non-Invasive Rollout:** Do not modify production code in `backend/app/services/` or prompts in `backend/app/prompts/` unless Tier-2 live measurements uncover a verified defect that requires a scoped follow-up fix.

## Dependency Graph

```text
E1: Synthetic 99001 Fixtures + ground_truth.json + golden_cases.json
 │
 ├──────────────────────┐
 │                      ▼
 │            E2: Pure Eval Metrics (metrics.py) + edge-case unit tests
 │                      │
 ▼                      ▼
E3: Offline Runner (runner.py --mode offline) + 7 Tier-1 CI tests (test_eval_regression.py)
 │
 ▼
[Checkpoint 1: Tier-1 CI Gate Green & Offline CLI Verified]
 │
 ▼
E4: Live Multimodal VLM + E2E Runner (runner.py --mode live) + mocked contract test
 │
 ▼
E5: Initial Local Tier-2 Run -> docs/evals/latest_benchmark.md + README Benchmarks section
 │
 ▼
[Checkpoint 2: Full Suite, Public-Repo Hygiene Check, Graphify Update & PR to main]
```

## Task List

Full task cards, acceptance criteria, and verification commands are tracked in [`tasks/todo-eval.md`](todo-eval.md).

### Phase 1: Foundation & Tier-1 Offline CI Gate
- [ ] **Task E1:** Copy synthetic `99001` PDFs into `backend/tests/fixtures/evals/99001/` and create `ground_truth.json` + `golden_cases.json`.
- [ ] **Task E2:** Implement `backend/app/evals/__init__.py` and `backend/app/evals/metrics.py` with unit tests.
- [ ] **Task E3:** Implement `--mode offline` in `backend/app/evals/runner.py` and all 7 CI-enforced tests in `backend/tests/test_eval_regression.py`.

### Checkpoint 1: Tier-1 Offline Gate
- [ ] `cd backend && .\.venv\Scripts\pytest.exe tests/test_eval_regression.py -v` passes with `1.00` recall/precision/status/tool/grounding/schema gates in `< 5s`.
- [ ] Full backend suite (`.\.venv\Scripts\pytest.exe -q`) passes with zero regressions.
- [ ] `.\.venv\Scripts\python.exe -m app.evals.runner --mode offline` outputs valid JSON and Markdown summary.

### Phase 2: Tier-2 Live Multimodal Benchmark & Documentation
- [ ] **Task E4:** Implement `--mode live` VLM + E2E evaluation in `backend/app/evals/runner.py` and add mocked contract coverage in `backend/tests/test_eval_regression.py`.
- [ ] **Task E5:** Execute `--mode live --out ../docs/evals/latest_benchmark.md` locally against Paid-tier Gemini, inspect real metrics honestly, and document benchmarks in `README.md`.

### Checkpoint 2: Complete
- [ ] All acceptance criteria in `docs/specs/SPEC-compliance-eval.md` verified.
- [ ] `git check-ignore -v` confirms fixtures are allowlisted and no secrets/confidential docs are tracked.
- [ ] `graphify update .` run after code changes and PR merged `develop` → `main`.

## Parallelization Opportunities

- **Safe to parallelize:** Drafting `E1` (`golden_cases.json` / `ground_truth.json` fixtures) and `E2` (`metrics.py` pure scoring functions) once the JSON schema contract is fixed.
- **Must be sequential:** `E3` (offline runner + Tier-1 tests) depends on `E1` + `E2`; `E4` (`--mode live`) builds on `E2` + `E3`; `E5` (live run + `README.md` update) must run after `E4`.

## Risks and Mitigations

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| Live Gemini `503` / timeout spikes during Tier-2 run | Med | Reuse `_generate_with_5xx_fallback` inside `parse_document_pages` and `run_compliance_audit`; record actual `used_fallback` rate and latency percentiles. |
| Minor wording/formatting variance on VLM output at `temperature=0` | Med | Normalize whitespace/units in field comparators, gate overall `field_accuracy >= 0.90` and `ghs_and_hcode_f1 >= 0.90`, and enforce `1.00` strictly on TECO skip, spatial bounds, and E2E recall. |
| Tier-2 uncovers a real prompt/parser bug on `99001` | High | Do **not** relax thresholds; log the concrete defect in `tasks/todo-eval.md` and ask before modifying production code/prompts. |
| Live Paid-tier API calls accidentally triggered in CI | High | Keep `--mode live` strictly opt-in via CLI entrypoint; never call live Gemini clients inside `pytest` test files. |
| Confidential documents committed under fixtures | High | Use strictly synthetic `demo_fixtures/99001/*.pdf` and verify via `git check-ignore -v` and `git status` before staging. |

## Open Questions

None — all specification assumptions and output targets are resolved in `docs/specs/SPEC-compliance-eval.md`.
