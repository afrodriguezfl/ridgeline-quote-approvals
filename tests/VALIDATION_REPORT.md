# Validation report: Ridgeline Quote Approvals

Independent validator. The service was treated as a black box (CLI and HTTP API only). The expected
values come from my own calculation from `CHALLENGE.md`, `approval_rules.md`, `stock_api.md`,
`DATA_PACK.md`, the data pack and the agreed interface contract. I read `app/` and `README.md` only
after the suite had run, for the code review.

## Verdict: CORRECT

The implementation does what the approval rules, CHALLENGE.md (Deliverable 1, Deliverable 2 and
acceptance criteria) and the agreed interface contract specify:

- all 82 tests pass;
- `outputs/routing_results.json` matches my hand-computed table on all 10 rows;
- the approval workflow, roles, backup approver, duplicates, audit log, retries and stale/unavailable data behave as specified;
- the live UI simulation matches on 10/10 drafts and 9/9 approval steps, both normally and with the stock API failing.

I found no breach of a written rule on any input the rules or the contract cover. The problems below
are robustness gaps outside the specified behaviour (unknown customer, malformed input, time zone of
`--now`, CLI and API sharing one state DB). They do not change any sample result. The first four are
worth fixing before production.

**Version validated:** the code the builder declared frozen at 2026-12-03 06:46 UTC (no changes to
`app/`, `config/` or `README.md` after that). These are the first 16 hex characters of each file's
SHA-256:

| File | SHA-256 (first 16 hex) |
|---|---|
| app/__init__.py | e3b0c44298fc1c14 |
| app/api.py | 332cd515bc8e44e0 |
| app/config.py | 03a0f1638161d8af |
| app/process.py | ba792a8cef3b06d0 |
| app/reporting.py | f0c82a342cfbec1b |
| app/service.py | df42976aedcefcb4 |
| app/stock.py | f0eb7ec4abd9f049 |
| app/store.py | 6309b881c8a673d0 |
| config/approval_rules.toml | b4d4d5726fd5f5f2 |

The suite also passed 82/82 on the earlier 01:26 local build. The builder changed `app/` and
`config/` after announcing "build ready". While those edits were half done, the API failed to start
for about a minute (`'Rules' object has no attribute 'get'`). The frozen version starts cleanly.

## How to run

```bash
# The test suite (about 50 s; it starts its own mock stock API and service instances on free ports)
.venv/Scripts/python -m pytest tests -q

# The validation UI: http://127.0.0.1:8765 (another free port if 8765 is busy)
.venv/Scripts/python tests/validation_ui.py
```

The machine-readable results are written on every run:

- `tests/results/validation_results.json`: every test with its name, the rule it checks, its outcome, the failure message and details.
- `tests/results/simulation_results.json` and `tests/results/simulation_results_outage.json`: the last UI simulation in each mode.

`validation_results.json` holds the **last** pytest run, so a partial run (`-k ...`) overwrites it
with fewer tests.

## Expected values for the 10 sample drafts (hand-computed)

Business clock 2026-10-12 09:30 Central. The reporting export is 31.5 h old, so it is not stale.
Each line is rounded half-up to cents and the lines are summed. Effective discount = 1 − net / list
total, with contract prices counted as discount. The rounded value is only used for display.

| Draft | Status | Net total | Eff. % | Approver | Flag lines | Duplicate of | Why |
|---|---|---|---|---|---|---|---|
| DQ-24101 | specialist_only | 435.23 | 8.00 | null | – | null | 8%, net < 25k |
| DQ-24102 | approver_required | 132.46 | 18.00 | U01 | – | null | 18% → West manager |
| DQ-24103 | approver_required | 728.80 | 26.22 | U05 | 3 | null | 22% proposed + contract prices = 26.22% → VP; RL120374 not in stock API |
| DQ-24104 | approver_required | 2191.00 | 30.00 | U05 | 1 | null | 30% → VP; RL107944 stock 49.5 h old |
| DQ-24105 | specialist_only | 471.20 | 5.00 | null | 3 | null | confidence 0.62 |
| DQ-24106 | approver_required | 47652.00 | 5.00 | U04 | – | null | net ≥ 25k → Central manager U02, out of office 10-12..16 → backup U04 |
| DQ-24107 | approver_required | 456.54 | 15.38 | U01 | 1 | null | 12% proposed + contract price = 15.38% → West manager; C1003/RL171482 contract expired 2025-12-31 |
| DQ-24108 | specialist_only | 1517.40 | 10.00 | null | 1 | null | RL110322 out of stock everywhere |
| DQ-24109 | approver_required | 1409.86 | 18.36 | U04 | 3, 6 | null | 18.36% → Central → backup U04; confidence 0.79; RL107944 stale |
| DQ-24110 | duplicate | 132.46 | 18.00 | null | – | DQ-24102 | same RFQ-1010 and lines, 74 min after DQ-24102 |

**`outputs/routing_results.json` (builder's file): 10/10 rows match.** It has the exact keys, the
right types, numbers written with 2 decimals, statuses from the allowed set, input order and null
where a value doesn't apply. My oracle code (`expected_for`) and this hand table also agree
(`test_oracle_reproduces_hand_computed_sample_table`).

## PASS/FAIL per test

The suite run on the frozen version: **82 passed, 0 failed** (CLI run, and again through the UI's
"Run validation" button).

| # | Test | Rule or requirement it checks | Result |
|---|---|---|---|
| 1 | `test_v_api.py::test_health` | Interface contract: GET /health -> 200 | PASS |
| 2 | `test_v_api.py::test_process_endpoint_matches_hand_table` | Interface contract + Deliverable 1: POST /drafts/process returns the same routing results as the hand-computed table | PASS |
| 3 | `test_v_api.py::test_quotes_start_pending_specialist` | Rule 1 / CHALLENGE.md: no quote is approved without a person; every non-duplicate quote starts pending_specialist | PASS |
| 4 | `test_v_api.py::test_unknown_draft_404` | Interface contract: GET /quotes/{unknown} -> 404 and a decision on an unknown draft -> 404 | PASS |
| 5 | `test_v_api.py::test_specialist_only_flow` | Rule 1 + roles: specialist-only quote (DQ-24101) needs a quote specialist; a manager or unknown actor is refused (403); after approval further decisions are 409 | PASS |
| 6 | `test_v_api.py::test_backup_approver_flow` | Rules 1 and 7: DQ-24106 (net 47,652, Central) needs specialist then backup U04; the out-of-office manager U02, the VP and specialists are refused at the approver step (403) | PASS |
| 7 | `test_v_api.py::test_regional_manager_flow` | Approval table: DQ-24107 (effective 15.38%, West) needs regional manager U01; the East manager U03 is refused | PASS |
| 8 | `test_v_api.py::test_vp_rejects_at_approver_step` | Agreed workflow: reject at the approver step -> rejected; later decisions -> 409 (DQ-24104, VP U05) | PASS |
| 9 | `test_v_api.py::test_specialist_rejects` | Agreed workflow: reject at the specialist step -> rejected; the manager can no longer approve (409) | PASS |
| 10 | `test_v_api.py::test_duplicate_cannot_be_decided` | Rule 11: a duplicate gets no approval request; any decision on it -> 409 | PASS |
| 11 | `test_v_api.py::test_bad_decision_requests_are_refused` | Stubbed authentication: a decision without X-Actor-Id or with an invalid decision value is refused and changes nothing | PASS |
| 12 | `test_v_api.py::test_audit_log_records_processing_and_decisions` | Rule 12 + CHALLENGE.md 'every action is recorded in an audit log': processing and each decision recorded with who, what, when, before/after approval_state | PASS |
| 13 | `test_v_api.py::test_audit_log_specialist_only_decision` | Rule 12: a specialist-only approval is audited with actor and before/after state | PASS |
| 14 | `test_v_api.py::test_reprocess_single_draft_is_idempotent` | Interface contract + rule 11: re-posting a draft is idempotent (same row, not a duplicate of itself) | PASS |
| 15 | `test_v_api.py::test_api_did_not_modify_reporting_db` | DATA_PACK.md: the API run must not write to the reporting database | PASS |
| 16 | `test_v_duplicates.py::test_duplicate_with_lines_in_other_order` | Rule 11 + agreed decision: same rfq_id and same lines in a different order, 1 h later -> duplicate row copying the original's totals, approver null, flags [], duplicate_of original | PASS |
| 17 | `test_v_duplicates.py::test_different_quantity_is_not_duplicate` | Rule 11: different quantity on one line -> not the same lines -> not a duplicate | PASS |
| 18 | `test_v_duplicates.py::test_different_rfq_is_not_duplicate` | Rule 11: same lines under a different rfq_id -> not a duplicate | PASS |
| 19 | `test_v_duplicates.py::test_outside_24h_window_is_not_duplicate` | Rule 11 window: an identical draft created 25 h after the original is not a duplicate | PASS |
| 20 | `test_v_duplicates.py::test_inside_24h_window_is_duplicate` | Rule 11 window: an identical draft created 23 h after the original is a duplicate | PASS |
| 21 | `test_v_duplicates.py::test_duplicate_detected_across_runs` | Rule 11 across runs: the state DB remembers drafts, so a resubmission in a later run is still a duplicate | PASS |
| 22 | `test_v_duplicates.py::test_reset_forgets_previous_drafts` | Interface contract: --reset wipes the state DB, so the earlier original is forgotten | PASS |
| 23 | `test_v_duplicates.py::test_same_draft_twice_is_not_its_own_duplicate` | Interface contract + rule 11: processing the same draft_id again is idempotent, never a duplicate of itself | PASS |
| 24 | `test_v_flags.py::test_flag_cases_selfcheck` | Validator self-check: hand-computed flag cases == oracle | PASS |
| 25 | `test_v_flags.py::test_flag_case[F1-low-confidence]` | approval_rules.md Rule 8: extraction_confidence below 0.85 is flagged (0.84 yes, 0.85 no) | PASS |
| 26 | `test_v_flags.py::test_flag_case[F2-out-of-stock-everywhere]` | approval_rules.md Rule 9: part with 0 in every warehouse is flagged; 0 in only one warehouse is not | PASS |
| 27 | `test_v_flags.py::test_flag_case[F3-not-found-in-stock-api]` | approval_rules.md Rule 9: part not found in the stock API (404 / not_found) is flagged | PASS |
| 28 | `test_v_flags.py::test_flag_case[F4-stale-stock-reading]` | approval_rules.md Rule 10: stock reading older than 24 h is flagged (25.5 h yes, 23.5 h no) | PASS |
| 29 | `test_v_flags.py::test_flag_case[F5-stale-stock-utc-timestamps]` | approval_rules.md Rule 10 with as_of in UTC 'Z' notation: 26.5 h flagged, 22.5 h not | PASS |
| 30 | `test_v_flags.py::test_flag_case[F6-clean-quote-no-flags]` | approval_rules.md Negative control: fresh, in-stock, high-confidence lines -> specialist_review_flags [] | PASS |
| 31 | `test_v_flags.py::test_flag_case[F7-flag-does-not-change-routing]` | approval_rules.md Agreed decision: flags never change status (out-of-stock line on a 20% quote stays with manager U01) | PASS |
| 32 | `test_v_flags.py::test_reporting_export_staleness[E1-export-36.5h-old]` | approval_rules.md Rule 10: reporting export older than 36 h -> whole-quote flag (line null) | PASS |
| 33 | `test_v_flags.py::test_reporting_export_staleness[E2-export-35.5h-old]` | approval_rules.md Rule 10: reporting export 35.5 h old is not stale -> no whole-quote flag | PASS |
| 34 | `test_v_oracle_selfcheck.py::test_oracle_reproduces_hand_computed_sample_table` | Validator self-check: oracle code == hand-computed table for the 10 sample drafts (rules 3-11) | PASS |
| 35 | `test_v_routing_rules.py::test_routing_cases_selfcheck` | Validator self-check: hand-computed routing cases == oracle | PASS |
| 36 | `test_v_routing_rules.py::test_routing_case[T01-specialist-10pct]` | approval_rules.md: Tier 1: discount <= 15% and net < 25,000 -> quote specialist only | PASS |
| 37 | `test_v_routing_rules.py::test_routing_case[T02-specialist-exactly-15pct]` | approval_rules.md: Tier 1 boundary: exactly 15.00% is '15% or less' -> specialist only | PASS |
| 38 | `test_v_routing_rules.py::test_routing_case[T03-manager-discount-20pct]` | approval_rules.md: Tier 2: discount over 15% up to 25% -> regional manager (West = U01) | PASS |
| 39 | `test_v_routing_rules.py::test_routing_case[T04-manager-exactly-25pct]` | approval_rules.md: Tier 2 boundary: exactly 25.00% is 'up to 25%' -> regional manager, not VP | PASS |
| 40 | `test_v_routing_rules.py::test_routing_case[T05-vp-26pct]` | approval_rules.md: Tier 3: discount over 25% -> VP of Sales (U05) | PASS |
| 41 | `test_v_routing_rules.py::test_routing_case[T06-vp-30pct]` | approval_rules.md: Tier 3: discount over 25% -> VP of Sales (U05) | PASS |
| 42 | `test_v_routing_rules.py::test_routing_case[T07-manager-net-over-25000]` | approval_rules.md: Tier 2 via net total: net >= 25,000 with a low discount -> regional manager | PASS |
| 43 | `test_v_routing_rules.py::test_routing_case[T08-manager-net-exactly-25000]` | approval_rules.md: Tier 2 boundary: net exactly 25,000.00 is '$25,000 or more' -> regional manager | PASS |
| 44 | `test_v_routing_rules.py::test_routing_case[T09-specialist-net-24996.80]` | approval_rules.md: Tier 1 boundary: net just under 25,000 with 0% -> specialist only | PASS |
| 45 | `test_v_routing_rules.py::test_routing_case[T10-vp-wins-over-net]` | approval_rules.md: Highest tier wins: net >= 25,000 and discount > 25% -> VP | PASS |
| 46 | `test_v_routing_rules.py::test_routing_case[T11-backup-central-discount]` | approval_rules.md: Rule 7: Central manager U02 is out of office today -> backup U04 | PASS |
| 47 | `test_v_routing_rules.py::test_routing_case[T12-backup-central-net]` | approval_rules.md: Rule 7 via the net-total route: U02 out of office -> backup U04 | PASS |
| 48 | `test_v_routing_rules.py::test_routing_case[T13-central-specialist-no-approver]` | approval_rules.md: Tier 1 in Central: specialist only, approver_id null (no backup involved) | PASS |
| 49 | `test_v_routing_rules.py::test_routing_case[T14-east-manager]` | approval_rules.md: Tier 2 in East -> regional manager U03 | PASS |
| 50 | `test_v_routing_rules.py::test_routing_case[T15-central-vp-not-backed-up]` | approval_rules.md: Tier 3 for a Central customer -> VP U05 (the manager's absence is irrelevant) | PASS |
| 51 | `test_v_routing_rules.py::test_routing_case[T16-contract-savings-count]` | approval_rules.md: Rules 3+6: contract price (9.53 vs list 11.21) counts in the effective discount: 1% proposed -> 15.83% -> manager (U02 out -> U04) | PASS |
| 52 | `test_v_routing_rules.py::test_routing_case[T17-contract-price-specialist]` | approval_rules.md: Rules 3+6: contract price alone gives 14.99% -> specialist only | PASS |
| 53 | `test_v_routing_rules.py::test_routing_case[T18-round-half-up]` | approval_rules.md: Money rule: line 2.90 x 1 x 0.85 = 2.465 rounds half-up to 2.47 (14.83% -> specialist; 2.46 would give 15.17% -> manager) | PASS |
| 54 | `test_v_routing_rules.py::test_routing_case[T19-round-per-line-then-sum]` | approval_rules.md: Money rule: each line rounded half-up then summed: 8.835->8.84 + 2.755->2.76 = 11.60 | PASS |
| 55 | `test_v_routing_rules.py::test_backup_approver_window[B1-manager-in-office]` | approval_rules.md Rule 7: no absence -> the regional manager (no backup) | PASS |
| 56 | `test_v_routing_rules.py::test_backup_approver_window[B2-absence-ends-today]` | approval_rules.md Rule 7: absence window includes today when it ends today -> backup | PASS |
| 57 | `test_v_routing_rules.py::test_backup_approver_window[B3-absence-starts-tomorrow]` | approval_rules.md Rule 7: absence starting tomorrow does not apply today -> manager | PASS |
| 58 | `test_v_routing_rules.py::test_backup_approver_window[B4-west-manager-absent]` | approval_rules.md Rule 7: West manager U01 absent today -> backup U04 | PASS |
| 59 | `test_v_routing_rules.py::test_contract_validity[K1-contract-ends-today]` | approval_rules.md Rule 3: valid_to == today is still valid -> contract price 8.00, no flag | PASS |
| 60 | `test_v_routing_rules.py::test_contract_validity[K2-contract-starts-today]` | approval_rules.md Rule 3: valid_from == today is valid -> contract price 8.00, no flag | PASS |
| 61 | `test_v_routing_rules.py::test_contract_validity[K3-contract-expired-yesterday]` | approval_rules.md Rule 4: contract expired yesterday -> list price 9.30 and the line is flagged | PASS |
| 62 | `test_v_routing_rules.py::test_contract_validity[K4-contract-not-started]` | approval_rules.md Rule 3: contract starting tomorrow is not valid today -> list price | PASS |
| 63 | `test_v_routing_rules.py::test_contract_validity[K5-expired-row-superseded]` | approval_rules.md Rule 3: an old expired row does not hide a valid current contract -> 8.00 | PASS |
| 64 | `test_v_sample.py::test_cli_exits_zero_and_writes_results` | CHALLENGE.md Deliverable 1: the service processes the sample drafts and writes the results file | PASS |
| 65 | `test_v_sample.py::test_output_format` | CHALLENGE.md Deliverable 1 format: 10 objects in input order, exact field names, types, 2-decimal numbers, allowed status values, null when not applicable | PASS |
| 66 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24101]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 67 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24102]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 68 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24103]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 69 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24104]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 70 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24105]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 71 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24106]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 72 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24107]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 73 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24108]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 74 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24109]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 75 | `test_v_sample.py::test_sample_row_matches_hand_computed[DQ-24110]` | approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values | PASS |
| 76 | `test_v_sample.py::test_reporting_data_and_drafts_unchanged` | DATA_PACK.md / CHALLENGE.md: read-only reporting database; the service must not write to it | PASS |
| 77 | `test_v_sample.py::test_reprocessing_is_idempotent` | Interface contract + rule 11: re-processing the same drafts is idempotent (no self-duplicates); --reset gives the same result | PASS |
| 78 | `test_v_sample.py::test_default_business_clock` | approval_rules.md header: process the sample as of Monday 2026-10-12 09:30 Central (the default business clock) | PASS |
| 79 | `test_v_sample.py::test_business_clock_drives_out_of_office_and_staleness` | Rules 7 and 10 use the business clock (--now): a week later U02 is back in office and all data is stale | PASS |
| 80 | `test_v_stock_reliability.py::test_transient_503s_are_retried` | CHALLENGE.md acceptance: stock API calls are retried; 2 transient 503s must not mark anything unavailable | PASS |
| 81 | `test_v_stock_reliability.py::test_persistent_503_is_retried_then_flagged` | CHALLENGE.md acceptance + Deliverable 1 example: stock API always 503 -> retried, then flagged 'unavailable' with line null; pricing/routing still done | PASS |
| 82 | `test_v_stock_reliability.py::test_unreachable_stock_api_is_flagged` | CHALLENGE.md acceptance: stock API unreachable (connection refused) -> flagged 'unavailable' with line null, run still succeeds | PASS |

## What I checked by hand (beyond the suite)

**HTTP approval flow and audit**, through the UI simulation and direct probes. Every step returned
the expected HTTP status:

- A manager acting before the specialist gets 403.
- The specialist moves the quote to `pending_approver`.
- The out-of-office manager U02, the VP and a specialist at the approver step get 403.
- The backup U04 approves: `approved`, plus a `ready_to_send` audit entry with `{"sent": false, "sap_write": false}`.
- A decision on the duplicate gets 409; a decision after approve or reject gets 409; an unknown draft gets 404.

Refused attempts are audited too (`decision_refused`). Each draft's audit trail shows:
`draft_received → priced (line detail) → stock_checked (attempts, errors) → routed (tier,
required approver, backup applied, rules version) → flagged_for_specialist → approval_requested`.
Each decision records the actor, the approval_state before and after, and the comment.

**Reliability:**

- Stock 503s are retried 4 times, about 2 s apart (honouring `retry_after_seconds`). The quote is then priced and routed with `{"line": null, "reason": "stock unavailable after 4 attempts; ..."}`.
- Two transient 503s leave no trace in the results.
- A closed port is handled the same way as a 503.
- Drafts with more than 50 parts are split into batches of 50, so the batch limit doesn't lose parts. A 57-line probe flagged the right lines.
- Stale stock and stale export data are flagged, and the boundaries are right (23.5 h vs 25.5 h; 35.5 h vs 36.5 h; `as_of` written in UTC is handled correctly).
- Re-processing is idempotent, and `--reset` wipes the state.
- The reporting files and `draft_quotes.json` are byte-identical after CLI and API runs. The reporting copy is opened with SQLite `mode=ro`.
- Nothing calls SAP; there is no SAP client in the code.

**Deliverables:**

- `README.md` has exactly the 6 required headings in order, a Mermaid diagram and Part 4 bullets.
- `.env.example` lists variable names with no values; `.gitignore` excludes `.env`; there is no `.env` file.
- `outputs/routing_results.json` and `.chat-history/` exist.
- I did not open the repository link (`## Repository`), to avoid an external request; it is not verified.

## Discrepancies and findings

None of these changes a sample result or breaks a written rule on the inputs the rules cover.
They are listed by severity, each with the rule or requirement it touches and a concrete fix.

1. **Unknown customer is routed to an arbitrary manager (medium).** Rule: the approval table says
   "Regional manager for **the customer's region**". A draft for `C9999` at 20% returns
   `approver_required`, `approver_id: "U01"`, with a "customer not found" flag. `_route` passes
   `region=None`, and `approvers_with_role(role, None)` returns every regional manager, so the first
   one (U01, West) is picked. **Fix:** when the tier is region-scoped and the customer is unknown,
   return `approver_id: null` with a whole-quote flag ("customer not found, no regional manager"),
   or refuse the draft.
2. **A body without `"drafts"` is treated as no body (medium-low).** Contract: "With no body it
   processes the default drafts file and also writes the --out file". `POST /drafts/process` with
   `{"nope": 1}` (or a typo such as `{"draft": [...]}`) returns 200, processes `draft_quotes.json`
   and **overwrites `outputs/routing_results.json`**. **Fix:** return 422 when a body is present
   but has no `drafts` list; only an empty body should mean "use the default file".
   *Incident:* my own probe hit this path once (01:47:30 local), so the API rewrote
   `outputs/routing_results.json`. Only its modification time changed. The content is byte-identical
   to a fresh CLI run (checked), so the deliverable is intact. The test harness now sets
   `OUTPUT_PATH` to a temp file for every API it starts.
3. **The business date follows the offset of `--now` (low).** Rules: "today" for rules 3, 7 and 10
   is the Central business day. `--now 2026-10-12T03:00:00Z` is 2026-10-11 22:00 Central, but the
   service uses the UTC date 2026-10-12, so U02 counts as out of office and the quote goes to U04
   (with `-05:00` it correctly goes to U02). **Fix:** convert `now` to `America/Chicago` (or a
   configured business time zone) before taking `.date()`.
4. **CLI and API on the same state DB crash on Windows (low, operational).** Running
   `python -m app.process` with the `--state-db` of a running API fails with
   `PermissionError [WinError 5]` while rebuilding `<state>_reporting.db`, which the API has open.
   The API keeps working. **Fix:** build the reporting copy under a unique, per-process name, or
   skip the rebuild when the export is unchanged.
5. **A changed draft under the same `draft_id` is silently ignored (low).** Contract: same
   `draft_id` = idempotent. If the extraction service resubmits DQ-24106 with 35% instead of 5%, the
   service returns the old result. The change is audited (`draft_resubmitted_same_id`), but the
   caller isn't told. This is safe (an approved price never changes), but silent. **Fix:** store a
   hash of the draft content; return 409 or add a flag when the same id comes back with different
   content.
6. **No validation of draft input (low).** These are all accepted without error:
   - an empty `lines` list gives net 0.00, `specialist_only`, no flags;
   - a negative quantity gives a negative net with no flag;
   - `proposed_discount_pct` 120 gives a negative net, routed to the VP with no flag;
   - a part missing from the reporting DB is priced 0 and left out of the list total (it is flagged);
   - a missing `extraction_confidence` counts as 1.0, so it is never flagged.

   **Fix:** validate the draft schema on input (pydantic model): quantities > 0, 0 ≤ discount < 100,
   at least one line, confidence required. Flag or reject anything else.
7. **Self-approval is allowed (design, by agreement).** S01 approved DQ-24101, which S01 prepared.
   The agreed contract allows any quote specialist, so this is not a defect. **Recommendation:**
   apply a four-eyes rule (specialist ≠ `prepared_by`); the specialist backup in `approvers.csv`
   (S01→S02 and so on) suggests Ridgeline expects it.
8. **A decision is not one database transaction (low).** `add_approval`, `set_approval_state` and
   `audit` are separate autocommits, so a crash between them could leave the state changed without
   its audit entry. **Fix:** wrap each decision (and each processed draft) in one transaction.
9. **The duplicate window is symmetric (note).** `abs(created - orig_created) <= 24 h` also marks a
   draft created up to 24 h *before* an already-stored one. The rule says "received in the last 24
   hours", so the original should come first. **Fix:** require
   `0 <= created - orig_created <= window`.

## The builder's rules additions (versioning, hot reload, validation)

I checked them on a copy of the rules file (`RULES_PATH`). The builder's file was never touched.

- A typo in the rules makes the CLI exit with code 2, list the problems and write no output.
- A valid edit is picked up without a restart. Lowering the manager tier to `discount_over = 20`
  makes a 20% quote `specialist_only`. This is audited as `rules_reloaded` (version before/after),
  `GET /rules` shows the new version, and an already-routed quote keeps its approver.
- An edit with a typo, or with tiers in the wrong order, is rejected (`rules_reload_rejected`) and
  the previous version stays active.

Do they break or weaken what I test?

- **Audit:** not weakened. `GET /audit?draft_id=` is unchanged. `rules_*` entries have
  `draft_id: null` and appear only in the unfiltered list, so a consumer that assumes every entry
  has a draft must handle null. One gap: a rules change is audited as `system:quote-router`, so
  **who** edited the file is not recorded. The README hands that to git and pull-request review,
  which is reasonable, but it should be stated as a control.
- **Roles:** not weakened. The specialist role now comes from the rules file and is validated
  against `approvers.csv`. The routed approver is fixed when the quote is routed.
- **Business clock:** `--now` / `BUSINESS_NOW` still override, verified by
  `test_business_clock_drives_out_of_office_and_staleness`. Without them the clock comes from
  `default_now` in the rules file, verified by `test_default_business_clock`. Because the file is
  hot-reloaded, editing `default_now` changes "today" for a running API that has no `BUSINESS_NOW`.
  That is fine for the demo; in production the business clock should be the real clock.
- **Output format:** unchanged. The sample output is byte-identical, and the format test passes.

## Ambiguities in the rules the user should know about

- **Effective discount includes contract savings** (rule 6 read literally). That is why DQ-24103
  goes from 22% to the VP and DQ-24107 from 12% to a manager. It is the most consequential reading,
  and the builder's README names it as its key decision.
- **A backup who is also out of office:** the rules name one backup. The service follows the chain
  (U02 → U04 → U05) and flags the quote if nobody is available. My tests only use one hop.
- **Partial stock:** rule 9 flags only "out of stock in all warehouses". DQ-24101 asks for 30 ×
  RL104165, but no single warehouse has 30 (DAL 25, PHX 28; 53 in total), and nothing is flagged.
- **Duplicates with a different discount** but the same RFQ and lines are still duplicates (agreed
  definition); a revised discount may really be a new version of the quote.
- **Discontinued parts:** `products.csv` has `status` and `replaced_by` (RL150432 → RL120374). The
  rules are silent; the service flags non-active parts, which is sensible. No sample draft uses one.
- **Four-eyes and time zone:** see findings 7 and 3.

## My own tests: anything I would challenge?

No test was weakened after I saw the results.

- `test_bad_decision_requests_are_refused` accepts 401, 403 or 422 for a missing `X-Actor-Id`,
  because the contract doesn't say which; the service answers 403.
- The rounding cases T18 and T19 are strict on purpose. The agreed rule is per-line half-up, and a
  float implementation would route T18 to a manager (2.46 → 15.17%) instead of the specialist
  (2.47 → 14.83%).

Two harness changes, neither of which weakens anything:

- The API env now sets `OUTPUT_PATH` to a temp file (protective).
- `DRAFTS_PATH` and `OUTPUT_PATH` are removed from the inherited environment, like the five agreed
  variables.

## The validation UI

Start it with `.venv/Scripts/python tests/validation_ui.py` and open http://127.0.0.1:8765.

I checked the page by clicking its real buttons in headless Chrome (the Claude-in-Chrome extension
was not connected, so I drove Chrome over the DevTools protocol with a temporary profile):

- **Run validation:** results stream test by test (20 PASS after 8 s), ending with
  "Suite verdict: CORRECT - 82 passed, 0 failed". A failure shows the rule, the message
  ("approver_id expected 'U04', service returned 'U02'") and the full assertion. I checked this with
  a deliberately failing test in a scratch copy, which the results file recorded as NOT CORRECT.
- **Run simulation, normal:** the UI starts its own mock stock API and its own service on free ports
  with a fresh state DB. It sends the 10 drafts one at a time and shows each draft's audit trail
  next to my expected values. Result: 10/10 match, 9/9 approval steps as expected (403 manager
  before specialist, specialist approves, 403 U02 out of office, U04 approves, 409 duplicate,
  specialist approves the VP quote, VP rejects, 409 after the reject, specialist-only approval).
  All processes are stopped at the end.
- **Run simulation with the stock outage toggle** (`MOCK_FAILURE_RATE=1`): 10/10 and 9/9. Each draft
  takes about 6 s and shows "processing Ns" while it waits. Its audit shows
  `stock_checked {"ok": false, "attempts": 4, "errors": [...503...]}` and the line-null flag.

What did not work or is limited:

- The number formatting in the comparison table showed `47652` instead of `47652.00` (cosmetic;
  fixed).
- Individual retry attempts are not visible *live*: the service writes all attempts in one
  `stock_checked` entry when they are done, so the UI shows elapsed seconds while waiting, then all
  attempts.
- A partial pytest run overwrites `validation_results.json` with fewer tests.
- One mock process from an aborted probe of mine (port 51220) stayed running until I found and
  stopped it. The UI's own runs clean up after themselves.

## Files (all under tests/)

- `tests/validator/validator_support.py`: the oracle (pricing, flags, routing, duplicates), the
  hand table, data builders, and process helpers for the mock, the flaky stock API, uvicorn and the
  CLI.
- `tests/validator/conftest.py`: fixtures, `tests/results/validation_results.json` and the live
  event stream.
- `tests/validator/flaky_stock_server.py`: a stock API double that fails the first N calls (or all of
  them) and counts calls.
- `tests/validator/test_v_*.py`: the 82 tests.
- `tests/validation_ui.py` and `tests/ui/index.html`: the UI.
