"""Self-check of the validator itself (no service needed).

The hand-computed table in validator_support.SAMPLE_EXPECTED was worked out by hand from
approval_rules.md and the data pack. The oracle (expected_for) computes the same rows by code.
If the two disagree, the validator is wrong, not the service.
"""
import pytest

from validator_support import as_output_row, expected_for, load_drafts, row_problems, sample_expected_rows


@pytest.mark.rule("Validator self-check: oracle code == hand-computed table for the 10 sample drafts (rules 3-11)")
def test_oracle_reproduces_hand_computed_sample_table():
    """The validator's oracle and its hand-computed table agree on all 10 sample drafts."""
    oracle = expected_for(load_drafts())
    problems = []
    for exp_row, hand_row in zip(oracle, sample_expected_rows(), strict=True):
        problems += row_problems(as_output_row(exp_row), hand_row)
    assert not problems, "validator oracle disagrees with its own hand table:\n" + "\n".join(problems)
