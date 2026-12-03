"""Duplicates (approval_rules.md rule 11) and the agreed duplicate decisions.

Agreed definition: same rfq_id and the same lines (part_number, quantity, unit; order ignored) as a
DIFFERENT draft created within the previous 24 hours. The duplicate row copies net_total and
effective_discount_pct from the original, approver_id null, specialist_review_flags [], duplicate_of
= the original draft_id. Detection persists in the state DB across runs; --reset wipes it.
"""
import pytest

from validator_support import make_draft, rows_by_id

ORIG_LINES = [("RL104165", 10), ("RL134671", 4)]
# Original: list 93.00 + 51.04 = 144.04; net 74.40 + 40.83 = 115.23; effective 20.00% -> U01
ORIG_NET, ORIG_EFF = 115.23, 20.00


def _orig(draft_id="DQ-D-ORIG", rfq="RFQ-D1", created="2026-10-12T08:00:00-05:00"):
    return make_draft(draft_id, "C1002", ORIG_LINES, 20, rfq_id=rfq, created_at=created)


BATCH = [
    _orig(),
    make_draft("DQ-D-REORDERED", "C1002", [("RL134671", 4), ("RL104165", 10)], 20, rfq_id="RFQ-D1",
               created_at="2026-10-12T09:00:00-05:00"),
    make_draft("DQ-D-OTHER-QTY", "C1002", [("RL104165", 11), ("RL134671", 4)], 20, rfq_id="RFQ-D1",
               created_at="2026-10-12T09:05:00-05:00"),
    make_draft("DQ-D-OTHER-RFQ", "C1002", ORIG_LINES, 20, rfq_id="RFQ-D2", created_at="2026-10-12T09:10:00-05:00"),
    _orig("DQ-D-OLD", "RFQ-D3", "2026-10-11T08:00:00-05:00"),
    _orig("DQ-D-25H-LATER", "RFQ-D3", "2026-10-12T09:00:00-05:00"),
    _orig("DQ-D-W-ORIG", "RFQ-D4", "2026-10-11T10:00:00-05:00"),
    _orig("DQ-D-23H-LATER", "RFQ-D4", "2026-10-12T09:00:00-05:00"),
]


@pytest.fixture(scope="module")
def batch_rows(module_service):
    return rows_by_id(module_service.run(BATCH))


def _assert_duplicate(row, original_id):
    expected = {"status": "duplicate", "net_total": ORIG_NET, "effective_discount_pct": ORIG_EFF,
                "approver_id": None, "specialist_review_flags": [], "duplicate_of": original_id}
    got = {k: row.get(k) for k in expected}
    assert got == expected, f"expected duplicate row {expected}, got {got}"


def _assert_not_duplicate(row):
    assert row["status"] != "duplicate" and row["duplicate_of"] is None, (
        f"{row['draft_id']} should not be a duplicate, got status={row['status']} duplicate_of={row['duplicate_of']}"
    )


@pytest.mark.rule("Rule 11 + agreed decision: same rfq_id and same lines in a different order, 1 h later -> duplicate row copying the original's totals, approver null, flags [], duplicate_of original")
def test_duplicate_with_lines_in_other_order(batch_rows):
    """DQ-D-REORDERED is a duplicate of DQ-D-ORIG (line order ignored)."""
    _assert_not_duplicate(batch_rows["DQ-D-ORIG"])
    _assert_duplicate(batch_rows["DQ-D-REORDERED"], "DQ-D-ORIG")


@pytest.mark.rule("Rule 11: different quantity on one line -> not the same lines -> not a duplicate")
def test_different_quantity_is_not_duplicate(batch_rows):
    """DQ-D-OTHER-QTY is routed normally."""
    _assert_not_duplicate(batch_rows["DQ-D-OTHER-QTY"])


@pytest.mark.rule("Rule 11: same lines under a different rfq_id -> not a duplicate")
def test_different_rfq_is_not_duplicate(batch_rows):
    """DQ-D-OTHER-RFQ is routed normally (approver_required, U01)."""
    row = batch_rows["DQ-D-OTHER-RFQ"]
    _assert_not_duplicate(row)
    assert (row["status"], row["approver_id"], row["net_total"]) == ("approver_required", "U01", ORIG_NET)


@pytest.mark.rule("Rule 11 window: an identical draft created 25 h after the original is not a duplicate")
def test_outside_24h_window_is_not_duplicate(batch_rows):
    """DQ-D-25H-LATER is routed normally."""
    _assert_not_duplicate(batch_rows["DQ-D-OLD"])
    _assert_not_duplicate(batch_rows["DQ-D-25H-LATER"])


@pytest.mark.rule("Rule 11 window: an identical draft created 23 h after the original is a duplicate")
def test_inside_24h_window_is_duplicate(batch_rows):
    """DQ-D-23H-LATER is a duplicate of DQ-D-W-ORIG."""
    _assert_duplicate(batch_rows["DQ-D-23H-LATER"], "DQ-D-W-ORIG")


@pytest.mark.rule("Rule 11 across runs: the state DB remembers drafts, so a resubmission in a later run is still a duplicate")
def test_duplicate_detected_across_runs(service, tmp_path):
    """Run 1 processes the original, run 2 (same state DB) only the resubmission."""
    state = tmp_path / "state.db"
    first = rows_by_id(service.run([_orig()], state_db=state))
    _assert_not_duplicate(first["DQ-D-ORIG"])
    resubmission = make_draft("DQ-D-RESUB", "C1002", ORIG_LINES, 20, rfq_id="RFQ-D1", created_at="2026-10-12T09:25:00-05:00")
    second = rows_by_id(service.run([resubmission], state_db=state))
    _assert_duplicate(second["DQ-D-RESUB"], "DQ-D-ORIG")


@pytest.mark.rule("Interface contract: --reset wipes the state DB, so the earlier original is forgotten")
def test_reset_forgets_previous_drafts(service, tmp_path):
    """After --reset the resubmission is routed as a new quote."""
    state = tmp_path / "state.db"
    rows_by_id(service.run([_orig()], state_db=state))
    resubmission = make_draft("DQ-D-RESUB", "C1002", ORIG_LINES, 20, rfq_id="RFQ-D1", created_at="2026-10-12T09:25:00-05:00")
    second = rows_by_id(service.run([resubmission], state_db=state, reset=True))
    row = second["DQ-D-RESUB"]
    _assert_not_duplicate(row)
    assert (row["status"], row["approver_id"]) == ("approver_required", "U01")


@pytest.mark.rule("Interface contract + rule 11: processing the same draft_id again is idempotent, never a duplicate of itself")
def test_same_draft_twice_is_not_its_own_duplicate(service, tmp_path):
    """The original processed in two runs with the same state DB gives the same row both times."""
    state = tmp_path / "state.db"
    first = rows_by_id(service.run([_orig()], state_db=state))
    second = rows_by_id(service.run([_orig()], state_db=state))
    _assert_not_duplicate(second["DQ-D-ORIG"])
    assert second["DQ-D-ORIG"] == first["DQ-D-ORIG"], f"first {first['DQ-D-ORIG']} != second {second['DQ-D-ORIG']}"
