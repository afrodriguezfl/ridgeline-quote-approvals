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
    EXT["RFQ extraction service<br/>(other team)"]
    SAP[("SAP on premises<br/>system of record")]
    SSO["Company workspace login<br/>(SSO)"]
    NOTIF["Slack / Mattermost / email<br/>approval requests + reminders"]
    SPEC["Quote specialist"]
    MGR["Regional manager / VP<br/>or backup"]
    OPS["Sales reps / Ops team"]

    subgraph AWS["Ridgeline infrastructure (AWS), private network, no public access"]
        subgraph HOST["Server next to the reporting DB replica"]
            SVC["Quote routing service<br/>(Docker container)"]
            PG[("Postgres<br/>quotes, approvals, audit")]
        end
        RDB[("Reporting DB replica<br/>read-only user")]
        STOCK["Stock API<br/>hourly, read-only"]
        MON["Monitoring + alerts<br/>dashboards"]
    end

    SAP -. "nightly export" .-> RDB
    EXT -->|"draft quotes"| SVC
    SVC -->|"SELECT only"| RDB
    SVC -->|"GET only, retries"| STOCK
    SVC --> PG
    SVC -->|"metrics + logs"| MON
    SVC -->|"notify"| NOTIF
    SSO -. "login" .-> SVC
    SPEC -->|"review + approve"| SVC
    MGR -->|"approve / reject"| SVC
    SVC -->|"approved quote only"| OPS
    OPS -. "SAP integration built later by Ops, outside this service" .-> SAP
```

- **How we run it at Ridgeline**
  - The extraction service sends each draft to the routing service.
  - The service prices it, checks stock, flags it and routes it.
  - The specialist, then the manager or VP (or their backup), approve in the service. They log in with the company workspace account.
  - Ridgeline IT runs the server; Sales Operations owns `config/approval_rules.toml` (changed through a reviewed pull request).
  - Every action lands in the audit log, so Ridgeline has the full record of who approved what, and when.
- **How it is deployed**
  - One Docker container plus Postgres, inside Ridgeline's own infrastructure (most likely AWS).
  - It runs on the same server, or at least the same private network, as the reporting DB replica and the stock API, so read access stays internal. It has no public endpoint.
  - Secrets (the DB password) come from the environment or the cloud secret store, never from the repo.
  - Postgres replaces SQLite. In production the service reads the replica directly instead of the CSV export.
- **How it connects without ever writing to SAP**
  - The reporting replica is read through a database user that has **SELECT only**, so a write is impossible at the database level as well as in the code (today it is opened `mode=ro`).
  - The stock API is called with GET only.
  - The service has no SAP credentials at all.
  - An approved quote goes to the sales rep or Ops team as a package (quote, approvals, audit trail). The Ops team builds the SAP integration later, outside this service.
- **What we monitor**
  - **Draft-to-approval time** (the main metric), from the audit timestamps, by tier, region and approver, at p50 and p90. Today about 30% of quotes wait 4 to 6 hours for a manager; the goal is to cut that wait, with an alert when a quote has waited too long.
  - **Stock API health:** failure rate, retries per call, the share of quotes flagged "stock unavailable", and an alert on an outage.
  - **Data freshness:** an alert when the reporting export is older than 36 hours.
  - **Approver load:** the share of quotes per manager and per tier, and how often backups are used. If managers are overloaded, Sales leadership can decide whether the discount thresholds are too strict and give the specialists more.
  - **Quality signals:** low-confidence lines, duplicates from the extraction team, refused approval attempts, and rules changes.
- **Release**
  - CI builds the Docker image and runs the validator test suite as a gate. Releases are tagged, and each release records the version of the rules file.
  - **Pilot in one region, in shadow mode first:**
    - The service routes every draft in parallel, while the current manual process stays in charge and no approver is notified.
    - We compare its routing and timings with what actually happened.
  - Then it goes live in that region, and then to the other regions.
  - **Rollback** means switching the service off and going back to the manual process. Nothing in SAP changes either way.
- **What we can do in 2 more weeks**
  - **Notifications and reminders** in the company channels (Slack, Mattermost and email): an approval request with a link, a reminder when a quote waits, and escalation to the backup.
  - **Company login (SSO)** replacing the `X-Actor-Id` stub; roles come from the directory.
  - **Postgres** on the same server, with migrations.
  - **A simple approval screen** for specialists and managers.
  - **Approved-quote handoff to Ops:** an export or webhook that the Ops team can build its SAP integration on.
  - **A draft-to-approval dashboard,** plus a circuit breaker on the stock API so an outage fails fast.
- **Independent validation, and the gaps still to close before shipping (not done yet)**
  - **How it was validated:** a second AI agent, a separate Claude Code session run as an Orca worker, wrote its own test suite (`tests/validator/`, 82 tests) and a localhost validation page (`tests/validation_ui.py`). It worked only from `approval_rules.md`, the `CHALLENGE.md` output format and the agreed CLI/API contract, without reading our code. It then ran that evaluation through our solution as a black box.
  - **Verdict on the submitted version: CORRECT.**
    - All 82 tests pass.
    - `outputs/routing_results.json` matches the agent's own hand-computed values on 10/10 drafts.
    - The live simulation matches 10/10 drafts and all 9 approval steps, both normally and with the stock API down.
    - Full report: [`tests/VALIDATION_REPORT.md`](tests/VALIDATION_REPORT.md).
  - **Run it:** `.venv/Scripts/python -m pytest tests -q`, or `.venv/Scripts/python tests/validation_ui.py` and open http://127.0.0.1:8765 for the **Run validation** and **Run simulation** buttons (with an outage toggle).
  - **Gaps the validator found that we have not fixed yet.** None of them breaks a written rule or changes a sample result, but all of them must be completed before the solution ships:
    1. **Unknown customer:** it is routed to an arbitrary regional manager (U01). It should get no approver and a whole-quote flag, or be refused.
    2. **Process request without a `drafts` list:** it falls back to the default file and overwrites `outputs/routing_results.json`. It should return 422.
    3. **Business date:** "today" follows the offset of `--now`; a UTC time gives the UTC date. It should use Ridgeline's business time zone (Central).
    4. **Shared state database:** running the CLI and the API on the same one crashes on Windows while the reporting copy is rebuilt. Use a per-process copy, or skip the rebuild when the export is unchanged.
    5. **Changed draft, same `draft_id`:** it is silently ignored (the old result is returned). It should be detected with a content hash and reported (409 or a flag).
    6. **No input validation:** empty lines, negative quantities, a discount over 100% and a missing extraction confidence are accepted. Validate the draft schema (pydantic) and reject or flag bad drafts.
    7. **Self-approval:** a specialist can approve a quote they prepared. Add a four-eyes rule (specialist ≠ `prepared_by`), using the specialist backups in `approvers.csv`.
    8. **Not atomic:** a decision and its audit entry are not one database transaction. Wrap each decision, and each processed draft, in a single transaction.
    9. **Duplicate window:** it looks both ways (±24 h). It should only match an original received in the previous 24 hours.
  - **Questions for Ridgeline, from the same review:**
    - **Partial stock:** DQ-24101 needs 30 of a part, but no single warehouse has 30 (25 + 28). Rule 9 does not flag this.
    - **Duplicate with a different discount:** is it a duplicate or a new version of the quote?
    - **Who changed the rules:** rules edits are audited as the system user. Who edited the file should come from git and pull-request review.
