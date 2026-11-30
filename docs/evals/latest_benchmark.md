# Compliance Agent Evaluation Benchmark

- **Generated (UTC):** `2026-11-30T14:53:39Z`
- **Configured Model:** `gemini-3.8-flash`
- **Models Used:** `gemini-3.5-flash-lite, gemini-3.8-flash`
- **Tier-2 Gates Passed:** `PASS`

## Tier 2: Live Multimodal VLM + E2E Benchmark (`99001/`)

| Metric | Measured | Gate |
| :--- | :--- | :--- |
| Field Extraction Accuracy | 0.9167 | >= 0.90 |
| GHS Pictogram & H-Code F1 | 1.0000 | >= 0.90 |
| TECO Cover-Page Skip Rate | 1.0000 | == 1.00 |
| Spatial Bounds Validity (`0-1000`) | 1.0000 | == 1.00 |
| E2E Finding Recall | 1.0000 | == 1.00 |
| E2E Finding Precision / F1 | 0.6250 / 0.7692 | - |
| E2E Overall Status | `pending_moa_approval` | `pending_moa_approval` |
| Latency p50 / p95 (ms) | 38299.13 / 40967.64 | - |
| Tokens (Prompt / Output) | 16980 / 7170 | - |
| Estimated Cost (USD) | $0.0056 | - |
| Model Fallback Rate | 0.7500 | - |

### Per-Document Live Extraction Results

| Document | Model | Fields | GHS/H-Code F1 | TECO Skip | Spatial Valid | Latency (ms) | Tokens (in/out) | Cost (USD) | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `01_label_99001.pdf` | `gemini-3.5-flash-lite` | 9/9 (1.00) | 1.00 | n/a | 34/34 | 41299 | 5671/3016 | $0.0013 | - |
| `02_msds_99001_v5.pdf` | `gemini-3.8-flash` | 4/4 (1.00) | 1.00 | n/a | 10/10 | 9704 | 5662/999 | $0.0029 | - |
| `03_change_cert_99001.pdf` | `gemini-3.5-flash-lite` | 6/6 (1.00) | n/a | PASS | 19/19 | 37509 | 4572/1781 | $0.0009 | - |
| `04_official_letter_99001.pdf` | `gemini-3.5-flash-lite` | 3/5 (0.60) | n/a | n/a | 12/12 | 39090 | 1075/1374 | $0.0005 | reg(農藥進99001); mandate(水生生物) |

### E2E Emitted Findings (8)

- `factory_source_change` -> `pending_moa_approval`
- `moa_registry_sync` -> `pending_moa_approval`
- `factory_source_change` -> `pending_moa_approval`
- `ghs_hazard_drift` -> `must_update`
- `ghs_hazard_drift` -> `must_update`
- `official_letter_mandate` -> `must_update`
- `official_letter_mandate` -> `must_update`
- `official_letter_mandate` -> `must_update`

---

# Compliance Agent Evaluation Report (`mode=offline`)

| Metric | Value |
| :--- | :--- |
| Passed Cases | 7 / 7 |
| Finding Precision | 1.0000 |
| Finding Recall | 1.0000 |
| Finding F1 | 1.0000 |
| Overall Status Accuracy | 1.0000 |
| Tool Coverage Rate | 1.0000 |
| Citation Grounding Rate | 1.0000 |
| Schema Validity Rate | 1.0000 |
| Latency p50 / p95 (ms) | 173.84 / 235.85 |
| Tokens (Prompt / Output) | 0 / 0 |
| Estimated Cost (USD) | $0.0000 |
| Fallback Rate | 0.0000 |

## Per-Case Results

| Case ID | Kind | Result | F1 | Citation Grounding | Latency (ms) | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `case_99001_full_cascade` | `audit` | **PASS** | 1.00 | 1.00 | 258.40 | - |
| `case_clean_compliant` | `audit` | **PASS** | 1.00 | 1.00 | 183.25 | - |
| `case_entity_alias_confirmed` | `audit` | **PASS** | 1.00 | 1.00 | 174.74 | - |
| `case_msds_version_selection` | `audit` | **PASS** | 1.00 | 1.00 | 173.01 | - |
| `case_citation_grounding_guardrail` | `audit` | **PASS** | 1.00 | 1.00 | 172.57 | - |
| `case_stale_moa_and_missing_label` | `audit` | **PASS** | 1.00 | 1.00 | 173.84 | - |
| `case_window_and_bbox_bounds` | `window_bounds` | **PASS** | n/a | 1.00 | 0.08 | - |
