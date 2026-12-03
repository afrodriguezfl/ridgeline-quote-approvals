"""Stock API reliability: retries before giving up, and a visible "unavailable" flag (line null).

CHALLENGE.md acceptance criteria: "Failures of the stock API or stale data are handled visibly, and
stock API calls are retried before being marked unavailable." stock_api.md: any endpoint may return
503 {"error": "service_unavailable", "retry_after_seconds": 2}.

These tests use flaky_stock_server.py (same fixture and 503 body as the data pack's mock, but with a
deterministic failure count and a request counter) and a closed port. They take tens of seconds
because the service honours retry_after_seconds.
"""
import pytest

from validator_support import (
    SAMPLE_DRAFTS,
    flag_lines,
    free_port,
    load_drafts,
    make_draft,
    row_problems,
    rows_by_id,
    sample_expected_rows,
    start_flaky_stock,
)

PROBE = make_draft("DQ-R-PROBE", "C1002", [("RL104165", 10)], 20)  # 74.40, 20.00%, West manager U01


def _assert_unavailable_but_priced(row):
    problems = []
    if flag_lines(row) != {None}:
        problems.append(f"expected exactly one kind of flag, the whole-quote stock-unavailable flag (line null); got {row['specialist_review_flags']}")
    got = (row["status"], row["approver_id"], row["net_total"], row["effective_discount_pct"])
    if got != ("approver_required", "U01", 74.40, 20.0):
        problems.append(f"pricing/routing must not depend on stock: expected approver_required/U01/74.40/20.0, got {got}")
    assert not problems, "\n".join(problems)


@pytest.mark.slow
@pytest.mark.rule("CHALLENGE.md acceptance: stock API calls are retried; 2 transient 503s must not mark anything unavailable")
def test_transient_503s_are_retried(service, tmp_path):
    """The first two stock API requests fail with 503; the full sample still matches the hand-computed table."""
    flaky = start_flaky_stock(tmp_path / "flaky", fail_first_n=2)
    try:
        run = service.run(load_drafts(SAMPLE_DRAFTS), stock_url=flaky.url, timeout=600)
        stats = flaky.stats()
    finally:
        flaky.stop()
    rows = rows_by_id(run)
    problems = []
    for exp in sample_expected_rows():
        problems += row_problems(rows[exp["draft_id"]], exp)
    assert stats["failed"] == 2 and stats["requests"] > 2, f"stock API stats {stats}: the service did not retry after the 503s"
    assert not problems, "after 2 transient 503s:\n" + "\n".join(problems)


@pytest.mark.slow
@pytest.mark.rule("CHALLENGE.md acceptance + Deliverable 1 example: stock API always 503 -> retried, then flagged 'unavailable' with line null; pricing/routing still done")
def test_persistent_503_is_retried_then_flagged(service, tmp_path):
    """Every stock API request returns 503: the service retries (more than one request) and flags the quote with line null."""
    flaky = start_flaky_stock(tmp_path / "flaky", fail_first_n=-1)
    try:
        run = service.run([PROBE], stock_url=flaky.url, timeout=600)
        stats = flaky.stats()
    finally:
        flaky.stop()
    row = rows_by_id(run)["DQ-R-PROBE"]
    assert stats["requests"] >= 2, f"the stock API was called {stats['requests']} time(s): no retry before giving up"
    _assert_unavailable_but_priced(row)


@pytest.mark.slow
@pytest.mark.rule("CHALLENGE.md acceptance: stock API unreachable (connection refused) -> flagged 'unavailable' with line null, run still succeeds")
def test_unreachable_stock_api_is_flagged(service):
    """--stock-url points at a closed port: exit 0, quote priced and routed, one line-null flag."""
    run = service.run([PROBE], stock_url=f"http://127.0.0.1:{free_port()}", timeout=600)
    _assert_unavailable_but_priced(rows_by_id(run)["DQ-R-PROBE"])
