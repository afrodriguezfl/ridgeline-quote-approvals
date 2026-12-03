# Ridgeline Quote Approvals

## Repository

https://github.com/afrodriguezfl/ridgeline-quote-approvals

## How to Run

Python 3.11+ (Windows paths shown; on macOS/Linux use `.venv/bin/python`).

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt

# 1. Start the mock stock API (terminal 1). Default: 10% of calls fail with 503.
.venv/Scripts/python mock_stock_api.py

# 2. Process the 10 sample drafts -> outputs/routing_results.json (terminal 2)
.venv/Scripts/python -m app.process --reset

# 3. Start the service (HTTP API + approvals), then open http://127.0.0.1:8000/docs
.venv/Scripts/python -m uvicorn app.api:app --port 8000
#    POST /drafts/process                      process draft_quotes.json (or a {"drafts": [...]} body)
#    GET  /quotes, /quotes/{draft_id}          routing result + approval_state + approvals
#    POST /quotes/{draft_id}/decision          header X-Actor-Id: S01, body {"decision": "approve"|"reject", "comment": "..."}
#    GET  /audit?draft_id=DQ-24106             audit log

# 4. Tests (written independently from approval_rules.md and CHALLENGE.md by a second agent)
.venv/Scripts/python -m pytest tests -q

# Demo: stock API outage (every call 503) -> quotes still routed, flagged "stock unavailable after 4 attempts"
PORT=8081 MOCK_FAILURE_RATE=1 .venv/Scripts/python mock_stock_api.py
.venv/Scripts/python -m app.process --reset --stock-url http://127.0.0.1:8081 --state-db data/outage.db --out data/outage_demo.json
```

CLI flags (`--drafts --out --data-dir --rules --now --stock-url --state-db --reset`) mirror the variables in `.env.example`.

## Approach

**Flow per draft:** duplicate check → pricing from the reporting DB → stock check via the API → specialist flags → approval tier → approver (backup applied) → saved with `approval_state = pending_specialist` → audit entry for every step.

- **Pricing (`app/service.py`):** the nightly export is loaded into a SQLite copy (`app/reporting.py`) and then opened **read-only** (`mode=ro`), so the service cannot write to it. Contract price if valid on the business date, otherwise list price (expired contract → flag). `proposed_discount_pct` is applied on top. Each line is rounded to cents, then summed. Effective discount = 1 − net / list total.
- **Stock (`app/stock.py`):** one batch call per draft (`/v1/stock?part_numbers=`, ≤ 50 parts), with retries (see Reliability). Flags: not found, out of stock in every warehouse, reading older than 24 h.
- **Routing:** tiers are evaluated most senior first, from `config/approval_rules.toml`: > 25% → VP of Sales; > 15% or net ≥ $25,000 → regional manager of the customer's region; otherwise specialist only. If the approver is out of office on the business date, the `backup_approver_id` chain is followed.
- **Approvals (`POST /quotes/{id}/decision`):** a quote specialist always reviews first. Then the routed approver decides, if one is needed. Approve or reject; anyone else gets 403, and a closed quote or a duplicate gets 409. `approved` means *ready to send*; the service never sends anything and never writes to SAP.
- **Where the rules live:** `config/approval_rules.toml` holds thresholds, tiers, roles, the duplicate window, retry settings and the business clock. People and out-of-office dates come from `approvers.csv` in the reporting export.
- **Changing the rules (no code, no restart):**
  1. **Versioned:** the file has a `version` label. Every `routed` / `duplicate_detected` audit entry, every approval decision and the quote detail record that version plus a SHA-256 of the file, so an auditor can see which rules routed each quote. `GET /rules` shows the active version.
  2. **Hot reload:** the service re-reads the file when it changes, before its next process or decision. Each reload is audited (`rules_reloaded`, with before/after versions).
  3. **Validated:** the service checks for unknown keys (typos), missing keys, wrong types and ranges, tiers not listed most senior first, and roles no one in `approvers.csv` holds. At startup a bad file stops the service with the list of problems (CLI exit code 2). On a live reload the bad file is rejected (`rules_reload_rejected`) and the previous rules stay active.

  Who may change the file is controlled outside the service: in production it lives in git, and Sales Ops approves each change in a pull request.
- **Stubbed:**
  - Authentication: the `X-Actor-Id` header names the person.
  - Notifications to approvers: written to the audit log only.
  - Sending to the customer: none; the quote ends at "approved".
  - SAP: no integration; nothing is written.
  - Reporting DB: a SQLite copy of the CSV export.
  - Stock API: the provided mock.
- **The decision that matters most:** route on the **effective discount against list price**, not on the proposed discount. Contract prices count as discount: DQ-24103 is proposed at 22% but is really 26.22% (VP), and DQ-24107 is proposed at 12% but is really 15.38% (regional manager).
- **Business clock:** every rule uses `--now` (default Monday 2026-10-12 09:30 Central, as the policy says). Audit timestamps use the real UTC time.

## Reliability

- **Stock API retries:** 503s, timeouts and connection errors are retried: 4 attempts, waiting `retry_after_seconds` (capped at 2 s) or exponential backoff. A `not_found` is a real answer and is never retried. When the attempts run out, the quote still gets priced and routed, but it is flagged `{"line": null, "reason": "stock unavailable after 4 attempts; ..."}`. Every attempt and error is recorded in the `stock_checked` audit entry.
- **Stale or unavailable data:** these never block routing; they are flags for the specialist:
  - a stock reading older than 24 h, flagged per line;
  - a reporting export older than 36 h, flagged on the whole quote;
  - an expired contract, flagged per line with the list price used;
  - a part missing from the reporting DB or the stock API, flagged per line.
- **Duplicates:** a different `draft_id` with the same `rfq_id` and the same lines (part, quantity, unit; order ignored) within 24 h gets `status: duplicate` and `duplicate_of` set. It creates no approval request, and decisions on it return 409. Re-submitting the **same** `draft_id` is idempotent: the stored result comes back.
- **Roles:**
  - Only a `quote_specialist` can do the specialist step.
  - Only the routed `approver_id` (backup already applied) can do the approver step; the out-of-office manager is refused.
  - Unknown actors get 403. Refusals are audited too.
- **Audit:** the `audit_log` table in SQLite is append-only: triggers reject UPDATE and DELETE. Each entry records who, action, when, and before/after JSON.

## Production

```mermaid
flowchart LR
    X[RFQ extraction service] -->|draft quotes| Q[(Queue)]
    Q --> R[Quote routing service]
    R -->|read-only| RDB[(Reporting DB replica<br/>nightly export from SAP)]
    R -->|read-only, retries| S[Stock API<br/>hourly]
    R --> DB[(Service DB<br/>quotes, approvals, audit)]
    R -->|notify| N[Teams / email]
    SP[Quote specialist] -->|review + approve| UI[Approval UI / API]
    M[Regional manager / VP<br/>or backup] -->|approve / reject| UI
    UI --> R
    R -->|approved quotes only| OUT[Send to customer]
    SAP[(SAP - system of record)] -.->|nightly export| RDB
```

- **Deploy and run:** a container behind company SSO (replacing `X-Actor-Id`). Postgres instead of SQLite. A queue between extraction and routing so resubmissions are absorbed.
- **Reliability:** a circuit breaker on the stock API, alerts when the reporting export is older than 36 h, and a dead-letter queue for drafts that fail.
- **Audit and security:** an append-only audit store with retention. Secrets come from a vault, never from the repo.
- **Still no SAP writes:** approved quotes go out through the existing sending channel; SAP stays read-only through the reporting replica.
