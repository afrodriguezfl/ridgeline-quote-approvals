"""Specialist review flags (approval_rules.md rules 4, 8, 9, 10) and "flags never change status".

The stock API for this module is the data pack's mock serving a modified copy of stock_fixture.json
with four readings moved back in time (two stale, two fresh, half of them in UTC "Z" notation).
Assertions are on flag line values only (line number, or null for the whole quote), never on wording.
"""
import copy

import pytest

from validator_support import (
    as_output_row,
    expected_for,
    flag_lines,
    load_fixture,
    make_data_dir,
    make_draft,
    row_problems,
    rows_by_id,
    start_mock_stock,
)


def _modified_fixture():
    fx = copy.deepcopy(load_fixture())
    fx["RL171482"]["as_of"] = "2026-10-11T08:00:00-05:00"  # 25.5 h before now -> stale
    fx["RL112676"]["as_of"] = "2026-10-11T10:00:00-05:00"  # 23.5 h -> fresh
    fx["RL165435"]["as_of"] = "2026-10-11T12:00:00Z"  # = 07:00 Central, 26.5 h -> stale
    fx["RL125203"]["as_of"] = "2026-10-11T16:00:00Z"  # = 11:00 Central, 22.5 h -> fresh
    return fx


# (case id, rule, lines, discount, expected flag lines, expected status, expected approver)
FLAG_CASES = [
    ("F1-low-confidence", "Rule 8: extraction_confidence below 0.85 is flagged (0.84 yes, 0.85 no)",
     [("RL104165", 1, 0.85), ("RL134671", 1, 0.84), ("RL159429", 1, 0.97)], 10, {2}, "specialist_only", None),
    ("F2-out-of-stock-everywhere", "Rule 9: part with 0 in every warehouse is flagged; 0 in only one warehouse is not",
     [("RL110322", 1), ("RL185717", 1)], 10, {1}, "specialist_only", None),
    ("F3-not-found-in-stock-api", "Rule 9: part not found in the stock API (404 / not_found) is flagged",
     [("RL104165", 1), ("RL120374", 1)], 10, {2}, "specialist_only", None),
    ("F4-stale-stock-reading", "Rule 10: stock reading older than 24 h is flagged (25.5 h yes, 23.5 h no)",
     [("RL171482", 1), ("RL112676", 1)], 10, {1}, "specialist_only", None),
    ("F5-stale-stock-utc-timestamps", "Rule 10 with as_of in UTC 'Z' notation: 26.5 h flagged, 22.5 h not",
     [("RL165435", 1), ("RL125203", 1)], 10, {1}, "specialist_only", None),
    ("F6-clean-quote-no-flags", "Negative control: fresh, in-stock, high-confidence lines -> specialist_review_flags []",
     [("RL104165", 1), ("RL134671", 1)], 10, set(), "specialist_only", None),
    ("F7-flag-does-not-change-routing", "Agreed decision: flags never change status (out-of-stock line on a 20% quote stays with manager U01)",
     [("RL110322", 1)], 20, {1}, "approver_required", "U01"),
]


def _draft(case):
    return make_draft(f"DQ-{case[0]}", "C1002", case[2], case[3])


@pytest.fixture(scope="module")
def flag_rows(module_service, tmp_path_factory):
    mock = start_mock_stock(tmp_path_factory.mktemp("stock_flags"), fixture=_modified_fixture())
    try:
        yield rows_by_id(module_service.run([_draft(c) for c in FLAG_CASES], stock_url=mock.url))
    finally:
        mock.stop()


@pytest.mark.rule("Validator self-check: hand-computed flag cases == oracle")
def test_flag_cases_selfcheck():
    """The expected flag lines and routing of every flag case agree with the validator's oracle."""
    oracle = expected_for([_draft(c) for c in FLAG_CASES], stock=_modified_fixture())
    problems = []
    for case, exp in zip(FLAG_CASES, oracle, strict=True):
        hand = {"draft_id": f"DQ-{case[0]}", "status": case[5], "approver_id": case[6], "flag_lines": case[4]}
        problems += row_problems(as_output_row(exp), hand, fields=("status", "approver_id", "flag_lines"))
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("case", [pytest.param(c, id=c[0], marks=pytest.mark.rule(f"approval_rules.md {c[1]}")) for c in FLAG_CASES])
def test_flag_case(flag_rows, case):
    """Flag line values, status and approver for one purpose-built draft."""
    cid, rule, _lines, _d, lines, status, approver = case
    row = flag_rows.get(f"DQ-{cid}")
    assert row is not None, f"DQ-{cid} missing from output"
    problems = []
    if flag_lines(row) != lines:
        problems.append(f"flag lines {sorted(flag_lines(row), key=str)} != expected {sorted(lines)} (flags: {row['specialist_review_flags']})")
    if (row["status"], row["approver_id"]) != (status, approver):
        problems.append(f"status/approver {row['status']}/{row['approver_id']} != expected {status}/{approver}")
    assert not problems, f"[{rule}] " + "; ".join(problems)


EXPORT_CASES = [
    ("E1-export-36.5h-old", "2026-10-10T21:00:00-05:00", True, "Rule 10: reporting export older than 36 h -> whole-quote flag (line null)"),
    ("E2-export-35.5h-old", "2026-10-10T22:00:00-05:00", False, "Rule 10: reporting export 35.5 h old is not stale -> no whole-quote flag"),
]


@pytest.mark.parametrize("case", [pytest.param(c, id=c[0], marks=pytest.mark.rule(f"approval_rules.md {c[3]}")) for c in EXPORT_CASES])
def test_reporting_export_staleness(service, tmp_path, case):
    """A specialist-only and a manager quote, both get (or both do not get) a line-null flag; routing unchanged."""
    cid, exported_at, stale, rule = case
    data_dir = make_data_dir(tmp_path, exported_at=exported_at)
    drafts = [
        make_draft(f"DQ-{cid}-a", "C1002", [("RL104165", 10)], 10),
        make_draft(f"DQ-{cid}-b", "C1002", [("RL104165", 10)], 20),
    ]
    rows = rows_by_id(service.run(drafts, data_dir=data_dir))
    problems = []
    for d, status, approver in ((drafts[0], "specialist_only", None), (drafts[1], "approver_required", "U01")):
        row = rows[d["draft_id"]]
        if (None in flag_lines(row)) != stale:
            problems.append(f"{d['draft_id']}: line-null flag present={None in flag_lines(row)}, expected {stale} ({row['specialist_review_flags']})")
        if (row["status"], row["approver_id"]) != (status, approver):
            problems.append(f"{d['draft_id']}: status/approver {row['status']}/{row['approver_id']} != {status}/{approver}")
    assert not problems, f"[{rule}]\n" + "\n".join(problems)
