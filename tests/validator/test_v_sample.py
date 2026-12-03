"""Full sample run: draft_quotes.json + the real reporting_db + the original stock_fixture.json.

Checks Deliverable 1's format, every row against the hand-computed table, that the reporting data
is left unchanged, idempotent re-processing and the business clock (--now).
"""
import pytest

from validator_support import (
    DEFAULT_NOW,
    REPORTING_DB,
    SAMPLE_DRAFTS,
    SAMPLE_EXPECTED,
    flag_lines,
    format_problems,
    load_drafts,
    load_reporting,
    row_problems,
    run_cli,
    sample_expected_rows,
    sha256,
    snapshot_dir,
)


@pytest.fixture(scope="module")
def sample_run(tmp_path_factory, stock_url):
    work = tmp_path_factory.mktemp("sample")
    reporting_before = snapshot_dir(REPORTING_DB)
    drafts_before = sha256(SAMPLE_DRAFTS)
    run = run_cli(drafts=SAMPLE_DRAFTS, out=work / "routing_results.json", stock_url=stock_url, state_db=work / "state.db")
    return {
        "work": work,
        "run": run,
        "reporting_before": reporting_before,
        "reporting_after": snapshot_dir(REPORTING_DB),
        "drafts_before": drafts_before,
        "drafts_after": sha256(SAMPLE_DRAFTS),
    }


def _rows(sample_run):
    run = sample_run["run"]
    assert run.returncode == 0, f"CLI failed:\n{run.describe()}"
    assert isinstance(run.rows, list), f"no JSON list written to --out:\n{run.describe()}"
    return run.rows


@pytest.mark.rule("CHALLENGE.md Deliverable 1: the service processes the sample drafts and writes the results file")
def test_cli_exits_zero_and_writes_results(sample_run):
    """python -m app.process exits 0 and writes a JSON list to --out."""
    _rows(sample_run)


@pytest.mark.rule("CHALLENGE.md Deliverable 1 format: 10 objects in input order, exact field names, types, 2-decimal numbers, allowed status values, null when not applicable")
def test_output_format(sample_run):
    """The results file follows Deliverable 1's format exactly."""
    rows = _rows(sample_run)
    problems = format_problems(rows, load_drafts(), set(load_reporting().approvers))
    assert not problems, "format problems:\n" + "\n".join(problems)


@pytest.mark.rule("approval_rules.md rules 3-11 on the sample: each row matches the validator's hand-computed values")
@pytest.mark.parametrize("expected", sample_expected_rows(), ids=[r[0] for r in SAMPLE_EXPECTED])
def test_sample_row_matches_hand_computed(sample_run, expected):
    """One sample draft: status, net_total, effective_discount_pct, approver_id, flag lines and duplicate_of."""
    rows = {r.get("draft_id"): r for r in _rows(sample_run) if isinstance(r, dict)}
    actual = rows.get(expected["draft_id"])
    assert actual is not None, f"{expected['draft_id']} missing from output"
    problems = row_problems(actual, expected)
    assert not problems, "\n".join(problems)


@pytest.mark.rule("DATA_PACK.md / CHALLENGE.md: read-only reporting database; the service must not write to it")
def test_reporting_data_and_drafts_unchanged(sample_run):
    """reporting_db/ (every file, no new files) and draft_quotes.json are byte-identical after a run."""
    _rows(sample_run)
    before, after = sample_run["reporting_before"], sample_run["reporting_after"]
    assert after == before, (
        f"reporting_db changed: added {sorted(set(after) - set(before))}, removed {sorted(set(before) - set(after))}, "
        f"modified {sorted(k for k in before if k in after and before[k] != after[k])}"
    )
    assert sample_run["drafts_after"] == sample_run["drafts_before"], "draft_quotes.json was modified"


@pytest.mark.rule("Interface contract + rule 11: re-processing the same drafts is idempotent (no self-duplicates); --reset gives the same result")
def test_reprocessing_is_idempotent(sample_run, stock_url):
    """Processing the sample again with the same state DB (and again after --reset) gives identical rows."""
    first = _rows(sample_run)
    work = sample_run["work"]
    again = run_cli(drafts=SAMPLE_DRAFTS, out=work / "again.json", stock_url=stock_url, state_db=work / "state.db")
    assert again.returncode == 0, again.describe()
    assert again.rows == first, f"second run differs from first:\nfirst={first}\nsecond={again.rows}"
    reset = run_cli(drafts=SAMPLE_DRAFTS, out=work / "reset.json", stock_url=stock_url, state_db=work / "state.db", reset=True)
    assert reset.returncode == 0, reset.describe()
    assert reset.rows == first, f"run after --reset differs from first:\nfirst={first}\nreset={reset.rows}"


@pytest.mark.rule("approval_rules.md header: process the sample as of Monday 2026-10-12 09:30 Central (the default business clock)")
def test_default_business_clock(sample_run, stock_url, tmp_path):
    """Without --now the CLI uses 2026-10-12T09:30:00-05:00, so it gives the same rows as the explicit run."""
    first = _rows(sample_run)
    run = run_cli(drafts=SAMPLE_DRAFTS, out=tmp_path / "out.json", stock_url=stock_url, state_db=tmp_path / "state.db", now=None)
    assert run.returncode == 0, run.describe()
    assert run.rows == first, f"default clock gives different rows:\nexplicit={first}\ndefault={run.rows}"


@pytest.mark.rule("Rules 7 and 10 use the business clock (--now): a week later U02 is back in office and all data is stale")
def test_business_clock_drives_out_of_office_and_staleness(stock_url, tmp_path):
    """With --now 2026-10-19T09:30-05:00: Central quotes route to U02 (OOO ended 10-16), and every quote gets a whole-quote stale-export flag."""
    run = run_cli(drafts=SAMPLE_DRAFTS, out=tmp_path / "out.json", stock_url=stock_url, state_db=tmp_path / "state.db",
                  now="2026-10-19T09:30:00-05:00")
    assert run.returncode == 0, run.describe()
    rows = {r["draft_id"]: r for r in run.rows}
    problems = []
    for did, approver in (("DQ-24106", "U02"), ("DQ-24109", "U02"), ("DQ-24104", "U05"), ("DQ-24102", "U01")):
        if rows[did]["approver_id"] != approver:
            problems.append(f"{did}: approver_id {rows[did]['approver_id']!r}, expected {approver} on 2026-10-19")
    for did, row in rows.items():
        if row["status"] != "duplicate" and None not in flag_lines(row):
            problems.append(f"{did}: no whole-quote (line null) flag although the export is 8 days old: {row['specialist_review_flags']}")
    assert not problems, "\n".join(problems)
