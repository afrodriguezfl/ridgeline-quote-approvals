"""HTTP API: processing, the approval workflow, role checks and the audit log (black box over HTTP).

Rules: approval_rules.md rule 1 (a person signs off every quote; a quote specialist gives final
approval on every quote), rule 7 (backup approver), rule 11 (no second approval request for a
duplicate), rule 12 (audit: who, what, when, before/after) and CHALLENGE.md ("No quote reaches a
customer without human approval", "Every action is recorded in an audit log").

Agreed workflow: pending_specialist -> (approver_required) pending_approver -> approved; reject at
any step -> rejected. 403 = unknown actor or not allowed at this step; 409 = duplicate, already
approved or rejected; 404 = unknown draft. The specialist used is never the draft's prepared_by,
so these tests do not depend on a self-approval rule either way.
"""
import json
from datetime import datetime

import httpx
import pytest

from validator_support import (
    REPORTING_DB,
    SAMPLE_DRAFTS,
    load_drafts,
    row_problems,
    sample_expected_rows,
    snapshot_dir,
    start_api,
)

AUDIT_KEYS = {"at", "actor", "action", "draft_id", "before", "after"}


@pytest.fixture(scope="module")
def api(tmp_path_factory, stock_url):
    work = tmp_path_factory.mktemp("api")
    before = snapshot_dir(REPORTING_DB)
    server = start_api(work, stock_url=stock_url, state_db=work / "state.db")
    client = httpx.Client(base_url=server.url, timeout=300)
    processed = client.post("/drafts/process", json={"drafts": load_drafts(SAMPLE_DRAFTS)})
    try:
        yield {"client": client, "processed": processed, "reporting_before": before, "server": server}
    finally:
        client.close()
        server.stop()


def _decide(client, draft_id, actor, decision, comment="validator test"):
    headers = {"X-Actor-Id": actor} if actor is not None else {}
    return client.post(f"/quotes/{draft_id}/decision", headers=headers, json={"decision": decision, "comment": comment})


def _state(client, draft_id):
    r = client.get(f"/quotes/{draft_id}")
    assert r.status_code == 200, f"GET /quotes/{draft_id} -> {r.status_code} {r.text}"
    return r.json().get("approval_state")


def _expect(response, code, what):
    assert response.status_code == code, f"{what}: expected HTTP {code}, got {response.status_code} {response.text[:300]}"
    return response


def _audit(client, draft_id):
    r = client.get("/audit", params={"draft_id": draft_id})
    assert r.status_code == 200, f"GET /audit?draft_id={draft_id} -> {r.status_code} {r.text[:300]}"
    entries = r.json()
    assert isinstance(entries, list), f"/audit returned {type(entries).__name__}, expected a list"
    return entries


def _mentions(value, text):
    return text in json.dumps(value, default=str)


@pytest.mark.rule("Interface contract: GET /health -> 200")
def test_health(api):
    """The service's health endpoint answers 200."""
    _expect(api["client"].get("/health"), 200, "GET /health")


@pytest.mark.rule("Interface contract + Deliverable 1: POST /drafts/process returns the same routing results as the hand-computed table")
def test_process_endpoint_matches_hand_table(api):
    """POST /drafts/process with the 10 sample drafts returns a list of 10 rows matching the expected table."""
    r = _expect(api["processed"], 200, "POST /drafts/process")
    rows = r.json()
    assert isinstance(rows, list) and len(rows) == 10, f"expected a list of 10 rows, got {str(rows)[:300]}"
    by_id = {row.get("draft_id"): row for row in rows}
    problems = []
    for exp in sample_expected_rows():
        problems += row_problems(by_id.get(exp["draft_id"], {}), exp)
    assert not problems, "\n".join(problems)


@pytest.mark.rule("Rule 1 / CHALLENGE.md: no quote is approved without a person; every non-duplicate quote starts pending_specialist")
def test_quotes_start_pending_specialist(api):
    """GET /quotes/{id} after processing: routing fields present, approval_state pending_specialist, approvals is a list."""
    client = api["client"]
    problems = []
    for exp in sample_expected_rows():
        if exp["status"] == "duplicate":
            continue
        r = client.get(f"/quotes/{exp['draft_id']}")
        if r.status_code != 200:
            problems.append(f"GET /quotes/{exp['draft_id']} -> {r.status_code}")
            continue
        q = r.json()
        problems += row_problems(q, exp)
        if q.get("approval_state") != "pending_specialist":
            problems.append(f"{exp['draft_id']}: approval_state {q.get('approval_state')!r}, expected 'pending_specialist'")
        if not isinstance(q.get("approvals"), list):
            problems.append(f"{exp['draft_id']}: approvals {q.get('approvals')!r} is not a list")
    assert not problems, "\n".join(problems)


@pytest.mark.rule("Interface contract: GET /quotes/{unknown} -> 404 and a decision on an unknown draft -> 404")
def test_unknown_draft_404(api):
    """Unknown draft ids are 404 for both reading and deciding."""
    client = api["client"]
    _expect(client.get("/quotes/DQ-NOPE"), 404, "GET /quotes/DQ-NOPE")
    _expect(_decide(client, "DQ-NOPE", "S01", "approve"), 404, "decision on DQ-NOPE")


@pytest.mark.rule("Rule 1 + roles: specialist-only quote (DQ-24101) needs a quote specialist; a manager or unknown actor is refused (403); after approval further decisions are 409")
def test_specialist_only_flow(api):
    """DQ-24101: U01 -> 403, X99 -> 403, S02 approve -> approved, S03 approve again -> 409."""
    client = api["client"]
    _expect(_decide(client, "DQ-24101", "U01", "approve"), 403, "regional manager at the specialist step")
    _expect(_decide(client, "DQ-24101", "X99", "approve"), 403, "unknown actor X99")
    assert _state(client, "DQ-24101") == "pending_specialist", "refused attempts must not change the state"
    r = _expect(_decide(client, "DQ-24101", "S02", "approve"), 200, "specialist S02 approves")
    assert r.json().get("approval_state") == "approved", f"specialist-only quote after specialist approval: {r.json()}"
    _expect(_decide(client, "DQ-24101", "S03", "approve"), 409, "decision on an already approved quote")
    q = client.get("/quotes/DQ-24101").json()
    assert q.get("approval_state") == "approved" and len(q.get("approvals") or []) >= 1, f"after approval: {q}"


@pytest.mark.rule("Rules 1 and 7: DQ-24106 (net 47,652, Central) needs specialist then backup U04; the out-of-office manager U02, the VP and specialists are refused at the approver step (403)")
def test_backup_approver_flow(api):
    """DQ-24106: U04 before specialist -> 403; S02 -> pending_approver; U02/U05/S01 -> 403; U04 -> approved; again -> 409."""
    client = api["client"]
    _expect(_decide(client, "DQ-24106", "U04", "approve"), 403, "approver acting before the specialist")
    r = _expect(_decide(client, "DQ-24106", "S02", "approve"), 200, "specialist S02 approves")
    assert r.json().get("approval_state") == "pending_approver", f"after specialist: {r.json()}"
    _expect(_decide(client, "DQ-24106", "U02", "approve"), 403, "out-of-office original manager U02")
    _expect(_decide(client, "DQ-24106", "U05", "approve"), 403, "VP U05 (not the routed approver)")
    _expect(_decide(client, "DQ-24106", "S01", "approve"), 403, "a specialist at the approver step")
    assert _state(client, "DQ-24106") == "pending_approver", "refused attempts must not change the state"
    r = _expect(_decide(client, "DQ-24106", "U04", "approve"), 200, "backup U04 approves")
    q = r.json()
    assert q.get("approval_state") == "approved", f"after backup approval: {q}"
    assert (q.get("approver_id"), q.get("net_total")) == ("U04", 47652.0), f"routing fields changed by decisions: {q}"
    _expect(_decide(client, "DQ-24106", "U04", "approve"), 409, "decision on an already approved quote")


@pytest.mark.rule("Approval table: DQ-24107 (effective 15.38%, West) needs regional manager U01; the East manager U03 is refused")
def test_regional_manager_flow(api):
    """DQ-24107: S02 -> pending_approver; U03 -> 403; U01 -> approved."""
    client = api["client"]
    _expect(_decide(client, "DQ-24107", "S02", "approve"), 200, "specialist S02 approves")
    _expect(_decide(client, "DQ-24107", "U03", "approve"), 403, "wrong regional manager U03")
    r = _expect(_decide(client, "DQ-24107", "U01", "approve"), 200, "regional manager U01 approves")
    assert r.json().get("approval_state") == "approved", r.json()


@pytest.mark.rule("Agreed workflow: reject at the approver step -> rejected; later decisions -> 409 (DQ-24104, VP U05)")
def test_vp_rejects_at_approver_step(api):
    """DQ-24104: S01 -> pending_approver; U01 -> 403; U05 reject -> rejected; U05 approve -> 409."""
    client = api["client"]
    _expect(_decide(client, "DQ-24104", "S01", "approve"), 200, "specialist S01 approves")
    _expect(_decide(client, "DQ-24104", "U01", "approve"), 403, "regional manager on a VP quote")
    r = _expect(_decide(client, "DQ-24104", "U05", "reject"), 200, "VP U05 rejects")
    assert r.json().get("approval_state") == "rejected", r.json()
    _expect(_decide(client, "DQ-24104", "U05", "approve"), 409, "decision on a rejected quote")


@pytest.mark.rule("Agreed workflow: reject at the specialist step -> rejected; the manager can no longer approve (409)")
def test_specialist_rejects(api):
    """DQ-24102: S03 reject -> rejected; U01 approve -> 409; S01 approve -> 409."""
    client = api["client"]
    r = _expect(_decide(client, "DQ-24102", "S03", "reject"), 200, "specialist S03 rejects")
    assert r.json().get("approval_state") == "rejected", r.json()
    _expect(_decide(client, "DQ-24102", "U01", "approve"), 409, "manager after a specialist rejection")
    _expect(_decide(client, "DQ-24102", "S01", "approve"), 409, "specialist after a rejection")


@pytest.mark.rule("Rule 11: a duplicate gets no approval request; any decision on it -> 409")
def test_duplicate_cannot_be_decided(api):
    """DQ-24110 is shown as duplicate of DQ-24102 and every decision on it is 409."""
    client = api["client"]
    r = _expect(client.get("/quotes/DQ-24110"), 200, "GET /quotes/DQ-24110")
    q = r.json()
    assert (q.get("status"), q.get("duplicate_of")) == ("duplicate", "DQ-24102"), q
    _expect(_decide(client, "DQ-24110", "S01", "approve"), 409, "specialist decision on a duplicate")
    _expect(_decide(client, "DQ-24110", "U01", "approve"), 409, "manager decision on a duplicate")


@pytest.mark.rule("Stubbed authentication: a decision without X-Actor-Id or with an invalid decision value is refused and changes nothing")
def test_bad_decision_requests_are_refused(api):
    """DQ-24105: no X-Actor-Id -> 4xx; decision 'maybe' -> 4xx; state stays pending_specialist."""
    client = api["client"]
    r = _decide(client, "DQ-24105", None, "approve")
    assert r.status_code in (400, 401, 403, 422), f"missing X-Actor-Id: expected 401/403/422, got {r.status_code} {r.text[:200]}"
    r = _decide(client, "DQ-24105", "S01", "maybe")
    assert r.status_code in (400, 422), f"invalid decision value: expected 400/422, got {r.status_code} {r.text[:200]}"
    assert _state(client, "DQ-24105") == "pending_specialist"


def _is_timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    try:
        datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


@pytest.mark.rule("Rule 12 + CHALLENGE.md 'every action is recorded in an audit log': processing and each decision recorded with who, what, when, before/after approval_state")
def test_audit_log_records_processing_and_decisions(api):
    """DQ-24109 (routed to backup U04): audit has processing entries, then S01 and U04 decisions with before/after states."""
    client = api["client"]
    initial = _audit(client, "DQ-24109")
    assert len(initial) >= 1, "no audit entry for processing DQ-24109"
    _expect(_decide(client, "DQ-24109", "S01", "approve", "specialist ok"), 200, "specialist S01 approves")
    _expect(_decide(client, "DQ-24109", "U04", "approve", "backup ok"), 200, "backup U04 approves")
    entries = _audit(client, "DQ-24109")
    problems = []
    for e in entries:
        missing = AUDIT_KEYS - set(e)
        if missing:
            problems.append(f"audit entry missing {sorted(missing)}: {e}")
            continue
        if e["draft_id"] != "DQ-24109":
            problems.append(f"/audit?draft_id=DQ-24109 returned an entry for {e['draft_id']}")
        if not _is_timestamp(e["at"]):
            problems.append(f"audit 'at' is not a timestamp: {e['at']!r}")
        if not e["actor"] or not e["action"]:
            problems.append(f"audit entry without actor/action: {e}")
    if len(entries) < len(initial) + 2:
        problems.append(f"expected at least {len(initial) + 2} entries after two decisions, got {len(entries)}")
    by_s01 = [e for e in entries if e.get("actor") == "S01"]
    by_u04 = [e for e in entries if e.get("actor") == "U04"]
    if not any(_mentions(e.get("before"), "pending_specialist") and _mentions(e.get("after"), "pending_approver") for e in by_s01):
        problems.append(f"no S01 entry with before pending_specialist / after pending_approver: {by_s01}")
    if not any(_mentions(e.get("before"), "pending_approver") and _mentions(e.get("after"), "approved") for e in by_u04):
        problems.append(f"no U04 entry with before pending_approver / after approved: {by_u04}")
    assert not problems, "\n".join(problems)


@pytest.mark.rule("Rule 12: a specialist-only approval is audited with actor and before/after state")
def test_audit_log_specialist_only_decision(api):
    """DQ-24108: S01 approves; audit has an S01 entry pending_specialist -> approved."""
    client = api["client"]
    _expect(_decide(client, "DQ-24108", "S01", "approve"), 200, "specialist S01 approves")
    entries = _audit(client, "DQ-24108")
    ok = any(e.get("actor") == "S01" and _mentions(e.get("before"), "pending_specialist") and _mentions(e.get("after"), "approved")
             for e in entries)
    assert ok, f"no S01 audit entry pending_specialist -> approved: {entries}"


@pytest.mark.rule("Interface contract + rule 11: re-posting a draft is idempotent (same row, not a duplicate of itself)")
def test_reprocess_single_draft_is_idempotent(api):
    """POST /drafts/process with DQ-24103 alone gives the same row as in the full run."""
    client = api["client"]
    draft = next(d for d in load_drafts(SAMPLE_DRAFTS) if d["draft_id"] == "DQ-24103")
    first = {r["draft_id"]: r for r in api["processed"].json()}["DQ-24103"]
    r = _expect(client.post("/drafts/process", json={"drafts": [draft]}), 200, "re-POST DQ-24103")
    again = r.json()
    assert isinstance(again, list) and again and again[0] == first, f"first {first} != again {again}"


@pytest.mark.rule("DATA_PACK.md: the API run must not write to the reporting database")
def test_api_did_not_modify_reporting_db(api):
    """reporting_db/ is byte-identical after all API calls in this module."""
    assert snapshot_dir(REPORTING_DB) == api["reporting_before"], "reporting_db changed during the API run"
