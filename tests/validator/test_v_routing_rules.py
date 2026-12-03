"""Approval tiers, boundaries, backup approver, contract pricing and money rounding.

Deliverable 2 asks for at least one test per tier, the backup approver and a duplicate (duplicates
are in test_v_duplicates.py). Each case below is a small purpose-built draft; the expected values
were worked by hand and are also cross-checked against the validator's oracle.

Customers used (reporting_db/customers.csv): C1002 West standard (no contracts), C1004 Central
standard, C1006 East standard, C1007 Central contract (RL178907 at 9.53 vs list 11.21).
Approvers: U01 West, U02 Central (out of office 2026-10-12..16, backup U04), U03 East, U05 VP.
"""
from decimal import Decimal

import pytest

from validator_support import (
    as_output_row,
    expected_for,
    make_data_dir,
    make_draft,
    row_problems,
    rows_by_id,
)

ROUTING_FIELDS = ("status", "net_total", "effective_discount_pct", "approver_id", "duplicate_of")

# (case id, rule it checks, customer, lines, discount %, status, approver, net_total, effective %)
CASES = [
    ("T01-specialist-10pct", "Tier 1: discount <= 15% and net < 25,000 -> quote specialist only",
     "C1002", [("RL104165", 10)], 10, "specialist_only", None, "83.70", "10.00"),
    ("T02-specialist-exactly-15pct", "Tier 1 boundary: exactly 15.00% is '15% or less' -> specialist only",
     "C1002", [("RL104165", 10)], 15, "specialist_only", None, "79.05", "15.00"),
    ("T03-manager-discount-20pct", "Tier 2: discount over 15% up to 25% -> regional manager (West = U01)",
     "C1002", [("RL104165", 10)], 20, "approver_required", "U01", "74.40", "20.00"),
    ("T04-manager-exactly-25pct", "Tier 2 boundary: exactly 25.00% is 'up to 25%' -> regional manager, not VP",
     "C1002", [("RL104165", 10)], 25, "approver_required", "U01", "69.75", "25.00"),
    ("T05-vp-26pct", "Tier 3: discount over 25% -> VP of Sales (U05)",
     "C1002", [("RL104165", 10)], 26, "approver_required", "U05", "68.82", "26.00"),
    ("T06-vp-30pct", "Tier 3: discount over 25% -> VP of Sales (U05)",
     "C1002", [("RL104165", 10)], 30, "approver_required", "U05", "65.10", "30.00"),
    ("T07-manager-net-over-25000", "Tier 2 via net total: net >= 25,000 with a low discount -> regional manager",
     "C1002", [("RL109071", 25)], 10, "approver_required", "U01", "26415.00", "10.00"),
    ("T08-manager-net-exactly-25000", "Tier 2 boundary: net exactly 25,000.00 is '$25,000 or more' -> regional manager",
     "C1002", [("RL109071", 20), ("RL124050", 475)], 0, "approver_required", "U01", "25000.00", "0.00"),
    ("T09-specialist-net-24996.80", "Tier 1 boundary: net just under 25,000 with 0% -> specialist only",
     "C1002", [("RL109071", 20), ("RL124050", 474)], 0, "specialist_only", None, "24996.80", "0.00"),
    ("T10-vp-wins-over-net", "Highest tier wins: net >= 25,000 and discount > 25% -> VP",
     "C1002", [("RL109071", 40)], 30, "approver_required", "U05", "32872.00", "30.00"),
    ("T11-backup-central-discount", "Rule 7: Central manager U02 is out of office today -> backup U04",
     "C1004", [("RL104165", 10)], 20, "approver_required", "U04", "74.40", "20.00"),
    ("T12-backup-central-net", "Rule 7 via the net-total route: U02 out of office -> backup U04",
     "C1004", [("RL109071", 25)], 10, "approver_required", "U04", "26415.00", "10.00"),
    ("T13-central-specialist-no-approver", "Tier 1 in Central: specialist only, approver_id null (no backup involved)",
     "C1004", [("RL104165", 10)], 10, "specialist_only", None, "83.70", "10.00"),
    ("T14-east-manager", "Tier 2 in East -> regional manager U03",
     "C1006", [("RL104165", 10)], 20, "approver_required", "U03", "74.40", "20.00"),
    ("T15-central-vp-not-backed-up", "Tier 3 for a Central customer -> VP U05 (the manager's absence is irrelevant)",
     "C1004", [("RL104165", 10)], 30, "approver_required", "U05", "65.10", "30.00"),
    ("T16-contract-savings-count", "Rules 3+6: contract price (9.53 vs list 11.21) counts in the effective discount: 1% proposed -> 15.83% -> manager (U02 out -> U04)",
     "C1007", [("RL178907", 10)], 1, "approver_required", "U04", "94.35", "15.83"),
    ("T17-contract-price-specialist", "Rules 3+6: contract price alone gives 14.99% -> specialist only",
     "C1007", [("RL178907", 10)], 0, "specialist_only", None, "95.30", "14.99"),
    ("T18-round-half-up", "Money rule: line 2.90 x 1 x 0.85 = 2.465 rounds half-up to 2.47 (14.83% -> specialist; 2.46 would give 15.17% -> manager)",
     "C1002", [("RL177128", 1)], 15, "specialist_only", None, "2.47", "14.83"),
    ("T19-round-per-line-then-sum", "Money rule: each line rounded half-up then summed: 8.835->8.84 + 2.755->2.76 = 11.60",
     "C1002", [("RL104165", 1), ("RL177128", 1)], 5, "specialist_only", None, "11.60", "4.92"),
]


def _draft(case):
    cid, _rule, customer, lines, discount, *_ = case
    return make_draft(f"DQ-{cid}", customer, lines, discount)


def _expected(case):
    cid, _rule, _c, _l, _d, status, approver, net, eff = case
    return {"draft_id": f"DQ-{cid}", "status": status, "approver_id": approver, "net_total": Decimal(net),
            "effective_discount_pct": Decimal(eff), "duplicate_of": None, "flag_lines": set()}


@pytest.fixture(scope="module")
def routing_rows(module_service):
    return rows_by_id(module_service.run([_draft(c) for c in CASES]))


@pytest.mark.rule("Validator self-check: hand-computed routing cases == oracle")
def test_routing_cases_selfcheck():
    """The hand-computed values of every routing case agree with the validator's oracle."""
    oracle = expected_for([_draft(c) for c in CASES])
    problems = []
    for case, exp in zip(CASES, oracle, strict=True):
        problems += row_problems(as_output_row(exp), _expected(case), fields=ROUTING_FIELDS)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("case", [pytest.param(c, id=c[0], marks=pytest.mark.rule(f"approval_rules.md: {c[1]}")) for c in CASES])
def test_routing_case(routing_rows, case):
    """Status, approver, net total and effective discount for one purpose-built draft."""
    exp = _expected(case)
    actual = routing_rows.get(exp["draft_id"])
    assert actual is not None, f"{exp['draft_id']} missing from output"
    problems = row_problems(actual, exp, fields=ROUTING_FIELDS)
    assert not problems, f"[{case[1]}]\n" + "\n".join(problems)


# ----------------------------------------------------------------------------------------------
# Backup approver: the out-of-office window is read from approvers.csv and compared with --now
# ----------------------------------------------------------------------------------------------
BACKUP_CASES = [
    ("B1-manager-in-office", {"U02": {"out_of_office_from": "", "out_of_office_to": ""}}, "C1004", "U02",
     "Rule 7: no absence -> the regional manager (no backup)"),
    ("B2-absence-ends-today", {"U02": {"out_of_office_from": "2026-10-05", "out_of_office_to": "2026-10-12"}}, "C1004", "U04",
     "Rule 7: absence window includes today when it ends today -> backup"),
    ("B3-absence-starts-tomorrow", {"U02": {"out_of_office_from": "2026-10-13", "out_of_office_to": "2026-10-16"}}, "C1004", "U02",
     "Rule 7: absence starting tomorrow does not apply today -> manager"),
    ("B4-west-manager-absent", {"U01": {"out_of_office_from": "2026-10-12", "out_of_office_to": "2026-10-12"}}, "C1002", "U04",
     "Rule 7: West manager U01 absent today -> backup U04"),
]


@pytest.mark.parametrize("case", [pytest.param(c, id=c[0], marks=pytest.mark.rule(f"approval_rules.md {c[4]}")) for c in BACKUP_CASES])
def test_backup_approver_window(service, tmp_path, case):
    """Regional-manager quote (20% discount) routed to the manager or the backup depending on the absence window."""
    cid, approvers, customer, expected_approver, rule = case
    data_dir = make_data_dir(tmp_path, approvers=approvers)
    draft = make_draft(f"DQ-{cid}", customer, [("RL104165", 10)], 20)
    rows = rows_by_id(service.run([draft], data_dir=data_dir))
    row = rows[draft["draft_id"]]
    assert (row["status"], row["approver_id"]) == ("approver_required", expected_approver), (
        f"[{rule}] expected approver_required/{expected_approver}, got {row['status']}/{row['approver_id']}"
    )


# ----------------------------------------------------------------------------------------------
# Contract validity (rules 3 and 4): valid_from <= today <= valid_to, inclusive
# ----------------------------------------------------------------------------------------------
CONTRACT_ROWS = [
    {"customer_id": "C1002", "part_number": "RL104165", "contract_price": "8.00", "valid_from": "2026-01-01", "valid_to": "2026-10-12"},
    {"customer_id": "C1004", "part_number": "RL104165", "contract_price": "8.00", "valid_from": "2026-10-12", "valid_to": "2026-12-31"},
    {"customer_id": "C1006", "part_number": "RL104165", "contract_price": "8.00", "valid_from": "2026-01-01", "valid_to": "2026-10-11"},
    {"customer_id": "C1001", "part_number": "RL104165", "contract_price": "8.00", "valid_from": "2026-10-13", "valid_to": "2026-12-31"},
    {"customer_id": "C1008", "part_number": "RL104165", "contract_price": "7.00", "valid_from": "2025-01-01", "valid_to": "2025-12-31"},
    {"customer_id": "C1008", "part_number": "RL104165", "contract_price": "8.00", "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
]
# (case id, customer, expected net, expected flag lines or None = not asserted, rule)
CONTRACT_CASES = [
    ("K1-contract-ends-today", "C1002", "80.00", set(), "Rule 3: valid_to == today is still valid -> contract price 8.00, no flag"),
    ("K2-contract-starts-today", "C1004", "80.00", set(), "Rule 3: valid_from == today is valid -> contract price 8.00, no flag"),
    ("K3-contract-expired-yesterday", "C1006", "93.00", {1}, "Rule 4: contract expired yesterday -> list price 9.30 and the line is flagged"),
    ("K4-contract-not-started", "C1001", "93.00", None, "Rule 3: contract starting tomorrow is not valid today -> list price"),
    ("K5-expired-row-superseded", "C1008", "80.00", None, "Rule 3: an old expired row does not hide a valid current contract -> 8.00"),
]


@pytest.fixture(scope="module")
def contract_rows(module_service, tmp_path_factory):
    data_dir = make_data_dir(tmp_path_factory.mktemp("contracts"), extra_contracts=CONTRACT_ROWS)
    drafts = [make_draft(f"DQ-{c[0]}", c[1], [("RL104165", 10)], 0) for c in CONTRACT_CASES]
    return rows_by_id(module_service.run(drafts, data_dir=data_dir))


@pytest.mark.parametrize("case", [pytest.param(c, id=c[0], marks=pytest.mark.rule(f"approval_rules.md {c[4]}")) for c in CONTRACT_CASES])
def test_contract_validity(contract_rows, case):
    """Contract vs list price and the expired-contract flag for one customer/part."""
    cid, _customer, net, lines, rule = case
    row = contract_rows[f"DQ-{cid}"]
    problems = []
    if abs(row["net_total"] - float(net)) > 0.0001:
        problems.append(f"net_total {row['net_total']} != expected {net}")
    got_lines = {f.get("line") for f in row["specialist_review_flags"]}
    if lines is not None and got_lines != lines:
        problems.append(f"flag lines {sorted(got_lines, key=str)} != expected {sorted(lines)} ({row['specialist_review_flags']})")
    assert not problems, f"[{rule}] " + "; ".join(problems)
