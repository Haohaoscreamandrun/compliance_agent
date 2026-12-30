# Security & Hardening Ledger

Tracks implemented security controls, trust boundaries, and operational requirements across `compliance_agent`.

---

## 1. Edge Authentication & Header Trust Boundary (`src/accessAuth.ts`, `src/worker.ts`)

- **Cloudflare Access RS256 JWT Verification (`extractCloudflareAccessJwt`, `verifyCloudflareAccessJwt`):**
  - Verifies `Cf-Access-Jwt-Assertion` header (preferred) or `CF_Authorization` cookie (fallback for Bypass routes after `/api/auth/login`) via WebCrypto (`RSASSA-PKCS1-v1_5` / `SHA-256`) against `https://<CF_ACCESS_TEAM_DOMAIN>/cdn-cgi/access/certs`.
  - Validates `alg === "RS256"`, `kid`, `exp`, `nbf`, mandatory `aud` (supports comma-separated `CF_ACCESS_AUD` tags), `iss` (`https://<CF_ACCESS_TEAM_DOMAIN>`), and non-empty `email`.
  - **DoS mitigation:** Caches JWKS for 5 minutes with a 30-second minimum refresh cooldown (`JWKS_MIN_REFRESH_INTERVAL_MS`) so unknown `kid` floods cannot amplify outbound fetches.
- **Anti-CSRF Write Guard (`isSameOriginWrite`):**
  - Rejects non-webhook state-changing `/api/*` requests with `403` when `Sec-Fetch-Site: cross-site` or `Origin` does not match `url.origin`, protecting cookie-authenticated writes.
- **Anti-Spoofing Header Sanitization (`prepareContainerRequest`):**
  - Always strips any client-supplied `X-Auth-User-Email` header before forwarding `/api/*` requests to `ComplianceBackend`, injecting `X-Auth-User-Email` **only** when JWT verification succeeds.
- **Fail-Closed Write Gate (`isAuthorizedWrite`):**
  - When `WRITE_ACCESS_TOKEN` is set, compares `X-Write-Token` / `Authorization: Bearer` in constant time (`SHA-256` + XOR).
  - When `REQUIRE_CF_ACCESS=true`, writes strictly require `verifiedIdentity !== null` (no fallback to raw header presence).
- **Security Headers (`withSecurityHeaders`):**
  - Sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: strict-origin-when-cross-origin` on all Worker responses.
- **Production Requirement:** In Cloudflare Dashboard → `compliance-agent` → **Variables and Secrets**, set `REQUIRE_CF_ACCESS=true`, `CF_ACCESS_TEAM_DOMAIN`, and `CF_ACCESS_AUD`.

---

## 2. Database Tenancy & Integrity (`backend/app/db/models.py`, `backend/alembic/versions/003_company_tenancy.py`)

- **Explicit Company Allowlist (`company_users`):**
  - Maps verified lowercase `email` → `company_id` (`member` | `admin`). Never auto-maps email domains (preventing public domains like `gmail.com` from sharing data).
- **Path-Safe Tenant IDs (`ck_company_id_safe_path`):**
  - Rejects `/`, `\`, and `..` in `companies.company_id` so `companies/{company_id}/pages/...` storage prefixes cannot traverse paths.
- **Lowercase Email Enforcement (`ck_company_user_email_lower`, `ck_access_request_email_lower`):**
  - Enforces `email = lower(email)` in PostgreSQL to match normalized JWT emails and prevent case-mismatch authorization bypasses or `403`s.
- **Access Request Flood Prevention (`uq_access_requests_pending_email`):**
  - Partial unique index on `company_access_requests(email) WHERE status = 'pending'` limits each user to one active pending join request.
- **Scoped Uniqueness:**
  - `uq_documents_active_baseline` scoped to `(company_id, reg_no, doc_type, volume_tag)`.
  - `uq_entity_alias_pair` scoped to `(company_id, zh_name, en_name)`.
  - `chemical_evaluations` PK scoped to `(company_id, common_name)`.

---

## 3. Supply Chain & Secrets Hygiene

- **Secret Storage:** Runtime secrets (`DATABASE_URL`, `GEMINI_API_KEY`, R2 credentials) live in Cloudflare Worker **Variables and Secrets**; CI/CD uses only `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, and `DATABASE_URL` in GitHub Secrets.
- **Root npm Audit:** `npm audit --omit=dev` verified `0 vulnerabilities` (Task 11.1).
- **Frontend npm Audit:** `npm audit --omit=dev` reported advisories in `@angular/* <=19.2.25` and `@angular/cdk@19.2.19` (`parse5` `GHSA-wp8c-jm64-5g84`, schematic/build-time dep not bundled in CSR runtime; plus SSR hydration, SSR router DoS `GHSA-ff3f-86qr-9cv3`/`GHSA-62vg-58rm-qff7`, `HttpTransferCache`, `formatDate`, i18n/two-way attribute binding — non-reachable in this CSR app; fix requires breaking upgrade to Angular 22, deferred).
- **Automated CI DevSecOps Gates (`.github/workflows/ci-cd.yml`, `.github/workflows/codeql.yml`, `.gitleaks.toml`):**
  - **SAST:** `bandit -c pyproject.toml -r app -ll -ii` (Medium/High severity + confidence) and GitHub **CodeQL** (`python`, `javascript-typescript`).
  - **SCA:** `pip-audit --desc --ignore-vuln CVE-2026-137940` for Python dependencies (temporary waiver: `pillow 13.0.0` `ImageMath` `DIV_I`/`MOD_I` has no upstream fix on PyPI yet, and `ImageMath` is never imported or called in this repo), `npm audit --omit=dev --audit-level=high` for the root Worker package, and a strict GHSA-allowlisted `npm audit --omit=dev --json` check for the frontend (fails on any `critical` advisory or any `high` advisory outside the 12 triaged Angular 19 CSR-non-reachable GHSAs above).
  - **Secret Scanning:** Pinned MIT **Gitleaks** CLI (`v8.30.1`, SHA-256 checksum verified) running `gitleaks git --redact --verbose --config .gitleaks.toml` with a single narrow allowlist for the synthetic AES test key in `backend/tests/test_billing.py`. Production `deploy` depends on `security-scan`.

---

## 4. Planned Controls (Tasks 11.3–11.7)

- [x] **Task 11.3:** Enforced `company_id` ownership on `/api/documents*` (`deps.py`, `routes_documents.py`), namespaced R2 keys under `companies/{company_id}/pages/{doc_id}/...` with `validate_company_id` (`storage.py`), removed the unauthenticated R2 page-image shortcut in `src/worker.ts`, forwarded `REQUIRE_CF_ACCESS` to `ComplianceBackend`, and set `Cache-Control: private` for company page images (`public` only for `public_demo`).
- [x] **Task 11.4:** Scoped `/api/copilot/*` (`CopilotToolset`, `_compute_audit_cache_key`, `AuditReportCache`), `/api/entity-aliases`, and `ChemicalEvaluation` (`(company_id, common_name)`) to `company_id`; `GET /api/copilot/audit/{reg_no}` allows unauthenticated reads **only** for `PUBLIC_DEMO_REG_NO` (`農藥進99001`, `company_id='public_demo'`).
- [x] **Task 11.6:** Enforced `role == 'admin'` (`require_admin_user`) on `GET /api/admin/access-requests` and `POST /api/admin/company-users`, with email normalization, `validate_company_id`, and a guard blocking assignment into `public_demo`.
- [x] **Task 11.7:** Add Cloudflare Workers `ratelimits` binding keyed by verified email on Gemini `POST` routes.
- [x] **Public Demo Workspace Switcher (`deps.py`, `routes_documents.py`, `routes_copilot.py`):** Only `default`-company `admin` users (`can_manage_public_demo=True`) may send `X-Workspace-Company-Id: public_demo` to upload/audit synthetic demo files into `public_demo` (non-default admins and members receive `403`, invalid targets receive `400`). While in `public_demo` mode, uploads and audits reject any non-empty `reg_no != 農藥進99001`, `content_sha256` dedup is strictly scoped by `company_id`, and frontend workspace state stays in-memory only (resets to `default` on reload) with a prominent public-exposure banner.
