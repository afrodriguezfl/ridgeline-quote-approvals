"""Fixtures and result reporting for the independent validator suite.

- Starts one mock stock API (the data pack's mock_stock_api.py, failure rate 0) for the session.
- Records every test's outcome, the rule it checks (from @pytest.mark.rule) and the failure reason
  in tests/results/validation_results.json.
- If VALIDATOR_EVENTS is set, appends one JSON line per test start/finish to that file, so the
  validation UI can show the run live.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from validator_support import Service, start_mock_stock

RESULTS_DIR = Path(__file__).resolve().parents[1] / "results"
RESULTS_FILE = RESULTS_DIR / "validation_results.json"
_RESULTS: dict[str, dict] = {}
_STARTED = time.time()


def pytest_configure(config):
    config.addinivalue_line("markers", "rule(text): the approval rule or CHALLENGE.md requirement the test checks")
    config.addinivalue_line("markers", "slow: waits on stock API retries (tens of seconds)")


def _emit(event: dict) -> None:
    path = os.environ.get("VALIDATOR_EVENTS")
    if not path:
        return
    event["t"] = time.time()
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\n")


def pytest_collection_modifyitems(session, config, items):
    for item in items:
        marker = item.get_closest_marker("rule")
        rule = marker.args[0] if marker else ""
        doc = (getattr(item, "obj", None).__doc__ or "").strip() if getattr(item, "obj", None) else ""
        item.user_properties.append(("rule", rule))
        item.user_properties.append(("doc", " ".join(doc.split())))
    _emit({"event": "collected", "nodeids": [i.nodeid for i in items],
           "rules": {i.nodeid: dict(i.user_properties).get("rule", "") for i in items}})


def pytest_runtest_logstart(nodeid, location):
    _emit({"event": "start", "nodeid": nodeid})


def _short_message(report) -> str:
    crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
    if crash is not None and getattr(crash, "message", None):
        return crash.message
    return str(getattr(report, "longrepr", "") or "")[-2000:]


def pytest_runtest_logreport(report):
    props = dict(report.user_properties)
    entry = _RESULTS.setdefault(report.nodeid, {
        "nodeid": report.nodeid,
        "name": report.nodeid.split("::", 1)[-1],
        "file": report.nodeid.split("::", 1)[0],
        "rule": props.get("rule", ""),
        "description": props.get("doc", ""),
        "outcome": "passed",
        "duration_s": 0.0,
        "message": "",
        "details": "",
    })
    entry["duration_s"] = round(entry["duration_s"] + report.duration, 3)
    failed_now = report.failed
    if report.when == "call":
        entry["outcome"] = "failed" if report.failed else ("skipped" if report.skipped else "passed")
    elif report.when == "setup" and report.skipped:
        entry["outcome"] = "skipped"
    elif failed_now:  # setup or teardown error
        entry["outcome"] = "error"
    if failed_now or report.skipped:
        entry["message"] = _short_message(report)
        entry["details"] = (report.longreprtext or "")[-6000:]
    if report.when == "teardown" or (report.when == "setup" and (report.failed or report.skipped)):
        _emit({"event": "finish", "nodeid": report.nodeid, "outcome": entry["outcome"], "rule": entry["rule"],
               "message": entry["message"], "details": entry["details"][-3000:], "duration_s": entry["duration_s"]})


def pytest_sessionfinish(session, exitstatus):
    if not _RESULTS:
        return
    tests = list(_RESULTS.values())
    summary = {k: sum(1 for t in tests if t["outcome"] == k) for k in ("passed", "failed", "error", "skipped")}
    verdict = "CORRECT" if summary["failed"] == 0 and summary["error"] == 0 and summary["passed"] > 0 else "NOT CORRECT"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "command": " ".join([Path(sys.executable).name, "-m", "pytest"] + list(session.config.invocation_params.args)),
        "duration_s": round(time.time() - _STARTED, 1),
        "summary": summary,
        "suite_verdict": verdict,
        "tests": tests,
    }
    RESULTS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    _emit({"event": "session_finish", "summary": summary, "verdict": verdict, "results_file": str(RESULTS_FILE)})


# ----------------------------------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------------------------------
@pytest.fixture(scope="session")
def stock_url(tmp_path_factory):
    """The data pack's own mock stock API, original fixture, no failures, no latency."""
    mock = start_mock_stock(tmp_path_factory.mktemp("stock_default"))
    yield mock.url
    mock.stop()


@pytest.fixture
def service(tmp_path, stock_url) -> Service:
    return Service(tmp_path, stock_url)


@pytest.fixture(scope="module")
def module_service(tmp_path_factory, stock_url) -> Service:
    return Service(tmp_path_factory.mktemp("module_service"), stock_url)
