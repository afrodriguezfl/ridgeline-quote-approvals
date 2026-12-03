"""Localhost validation UI for the Ridgeline Quote Approvals service.

Start:  .venv/Scripts/python tests/validation_ui.py [--port 8765]
Open:   http://127.0.0.1:8765

Two buttons:
- Run validation: runs the pytest suite (`python -m pytest tests -q`) in a subprocess and streams each
  test's result (running / PASS / FAIL, the rule it checks, expected vs actual) to the page.
- Run simulation: starts its own mock stock API and its own instance of the service (fresh temp state DB,
  free ports), sends the 10 sample drafts one at a time over HTTP, shows the audit trail of each draft as
  it happens next to the validator's own expected values, then plays the approval flow (403 / 200 / 409).
  A toggle runs the same with the stock API failing (MOCK_FAILURE_RATE=1).

Independence: this file never imports or reads the service's code (app/). It talks to the service only
over HTTP, and the expected values come from tests/validator/validator_support.py (the same oracle the
tests use), never from the service's output. Standard library + httpx only.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "validator"))

import httpx  # noqa: E402

from validator_support import (  # noqa: E402
    PYTHON,
    ROOT,
    SAMPLE_DRAFTS,
    as_output_row,
    expected_for,
    load_drafts,
    row_problems,
    start_api,
    start_mock_stock,
)

INDEX_HTML = HERE / "ui" / "index.html"
RESULTS_FILE = HERE / "results" / "validation_results.json"
SIM_RESULTS_FILE = HERE / "results" / "simulation_results.json"


# ----------------------------------------------------------------------------------------------
# Jobs: a list of events the page polls with ?since=<index>
# ----------------------------------------------------------------------------------------------
class Job:
    def __init__(self, kind: str):
        self.kind = kind
        self.events: list[dict] = []
        self.running = False
        self.lock = threading.Lock()

    def emit(self, **event) -> None:
        event.setdefault("t", time.time())
        with self.lock:
            self.events.append(event)

    def snapshot(self, since: int) -> dict:
        with self.lock:
            return {"running": self.running, "total": len(self.events), "events": self.events[since:]}

    def start(self, target, *args) -> bool:
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.events = []

        def runner():
            try:
                target(self, *args)
            except Exception as exc:  # surface any crash in the page
                self.emit(type="error", text=f"{type(exc).__name__}: {exc}", details=traceback.format_exc())
            finally:
                with self.lock:
                    self.running = False
                self.emit(type="job_end")

        threading.Thread(target=runner, daemon=True).start()
        return True


VALIDATION = Job("validation")
SIMULATION = Job("simulation")
LIVE_PROCESSES: set = set()  # stopped on exit, whatever happens


# ----------------------------------------------------------------------------------------------
# Run validation: pytest in a subprocess, events streamed from tests/validator/conftest.py
# ----------------------------------------------------------------------------------------------
def run_validation(job: Job) -> None:
    workdir = Path(tempfile.mkdtemp(prefix="ridgeline_validation_"))
    events_path = workdir / "events.jsonl"
    events_path.touch()
    log_path = workdir / "pytest.log"
    cmd = [PYTHON, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"]
    job.emit(type="phase", text="Running: " + " ".join([Path(PYTHON).name] + cmd[1:]) + "  (from the project folder)")
    env = dict(os.environ, VALIDATOR_EVENTS=str(events_path))
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
        LIVE_PROCESSES.add(proc)
        position = 0
        try:
            while True:
                done = proc.poll() is not None
                with open(events_path, "rb") as fh:  # read only complete lines, by byte offset
                    fh.seek(position)
                    data = fh.read()
                cut = data.rfind(b"\n") + 1
                for line in data[:cut].splitlines():
                    if line.strip():
                        ev = json.loads(line.decode("utf-8"))
                        ev["type"] = "pytest_" + ev.pop("event")
                        job.emit(**ev)
                position += cut
                if done:
                    break
                time.sleep(0.3)
        finally:
            LIVE_PROCESSES.discard(proc)
            if proc.poll() is None:
                proc.kill()
    tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
    results = json.loads(RESULTS_FILE.read_text(encoding="utf-8")) if RESULTS_FILE.exists() else None
    job.emit(type="validation_end", exit_code=proc.returncode, log_tail=tail,
             summary=(results or {}).get("summary"), verdict=(results or {}).get("suite_verdict"),
             results_file=str(RESULTS_FILE))
    shutil.rmtree(workdir, ignore_errors=True)


# ----------------------------------------------------------------------------------------------
# Run simulation: own mock + own service instance, drafts one at a time, then the approval flow
# ----------------------------------------------------------------------------------------------
APPROVAL_STEPS = [
    # (title, draft_id, actor, decision, expected HTTP status, why)
    ("Manager tries before the specialist", "DQ-24106", "U04", "approve", 403,
     "Rule 1: a quote specialist reviews every quote first"),
    ("Specialist approves", "DQ-24106", "S02", "approve", 200,
     "Rule 1: specialist review done -> pending_approver (net 47,652 needs a regional manager)"),
    ("Out-of-office manager U02 tries", "DQ-24106", "U02", "approve", 403,
     "Rule 7: U02 is out of office 2026-10-12..16; the quote is routed to backup U04"),
    ("Backup U04 approves", "DQ-24106", "U04", "approve", 200,
     "Rule 7: the backup approver gives the manager approval -> approved (ready to send; nothing is sent)"),
    ("Decision on the duplicate", "DQ-24110", "S01", "approve", 409,
     "Rule 11: a duplicate gets no second approval request"),
    ("Specialist approves the VP quote", "DQ-24104", "S01", "approve", 200,
     "Rule 1: specialist first -> pending_approver (effective 30% needs the VP)"),
    ("VP rejects", "DQ-24104", "U05", "reject", 200,
     "Agreed workflow: a reject at any step -> rejected"),
    ("Decision after the reject", "DQ-24104", "U05", "approve", 409,
     "Agreed workflow: a rejected quote cannot be decided again"),
    ("Specialist approves a specialist-only quote", "DQ-24101", "S02", "approve", 200,
     "Approval table: 8% and net < 25,000 -> specialist only -> approved"),
]


def _audit(client: httpx.Client, draft_id: str) -> list:
    try:
        r = client.get("/audit", params={"draft_id": draft_id}, timeout=10)
        data = r.json() if r.status_code == 200 else []
        return data if isinstance(data, list) else []
    except (httpx.HTTPError, ValueError):
        return []


def run_simulation(job: Job, outage: bool) -> None:
    workdir = Path(tempfile.mkdtemp(prefix="ridgeline_simulation_"))
    mock = service = None
    drafts = load_drafts(SAMPLE_DRAFTS)
    expected = expected_for(drafts, stock=None if outage else "fixture")
    report = {"outage": outage, "drafts": [], "steps": []}
    try:
        rate = 1.0 if outage else 0.0
        job.emit(type="phase", text=f"Starting the data pack's mock stock API (MOCK_FAILURE_RATE={rate:g}, latency 0) on a free port")
        mock = start_mock_stock(workdir / "stock", failure_rate=rate)
        LIVE_PROCESSES.add(mock)
        job.emit(type="phase", text=f"Mock stock API at {mock.url}" + ("  - every call returns 503 retry_after_seconds=2" if outage else ""))
        job.emit(type="phase", text="Starting the service (uvicorn app.api:app) with a fresh temp state DB, the real reporting_db and BUSINESS_NOW=2026-10-12T09:30:00-05:00")
        service = start_api(workdir, stock_url=mock.url, state_db=workdir / "state.db")
        LIVE_PROCESSES.add(service)
        job.emit(type="phase", text=f"Service at {service.url} (black box: HTTP only)")
        client = httpx.Client(base_url=service.url, timeout=600)

        matched = 0
        for i, (draft, exp) in enumerate(zip(drafts, expected), start=1):
            did = draft["draft_id"]
            job.emit(type="draft_start", index=i, total=len(drafts), draft_id=did, customer_id=draft["customer_id"],
                     rfq_id=draft["rfq_id"], discount=draft["proposed_discount_pct"], lines=len(draft["lines"]),
                     expected=as_output_row(exp))
            result: dict = {}

            def post():
                try:
                    r = client.post("/drafts/process", json={"drafts": [draft]})
                    result["status"], result["body"] = r.status_code, r.json()
                except Exception as exc:  # noqa: BLE001
                    result["error"] = repr(exc)

            started = time.time()
            worker = threading.Thread(target=post, daemon=True)
            worker.start()
            seen = 0
            while worker.is_alive():
                entries = _audit(client, did)
                for e in entries[seen:]:
                    job.emit(type="audit", draft_id=did, entry=e)
                seen = max(seen, len(entries))
                job.emit(type="progress", draft_id=did, elapsed=round(time.time() - started, 1))
                worker.join(timeout=0.5)
            entries = _audit(client, did)
            for e in entries[seen:]:
                job.emit(type="audit", draft_id=did, entry=e)
            if "error" in result or result.get("status") != 200:
                problems = [f"POST /drafts/process failed: {result.get('error') or (result.get('status'), result.get('body'))}"]
                actual = None
            else:
                body = result["body"]
                actual = body[0] if isinstance(body, list) and body else body
                problems = row_problems(actual if isinstance(actual, dict) else {}, exp)
            matched += not problems
            job.emit(type="draft_result", draft_id=did, actual=actual, expected=as_output_row(exp),
                     match=not problems, problems=problems, seconds=round(time.time() - started, 1))
            report["drafts"].append({"draft_id": did, "match": not problems, "problems": problems, "actual": actual,
                                     "expected": as_output_row(exp)})

        job.emit(type="phase", text="Approval flow (X-Actor-Id is the stubbed identity of the person deciding)")
        steps_ok = 0
        for n, (title, did, actor, decision, want, why) in enumerate(APPROVAL_STEPS, start=1):
            before = _audit(client, did)
            r = client.post(f"/quotes/{did}/decision", headers={"X-Actor-Id": actor},
                            json={"decision": decision, "comment": f"simulation step {n}: {title}"})
            try:
                body = r.json()
            except ValueError:
                body = r.text
            after = _audit(client, did)
            ok = r.status_code == want
            steps_ok += ok
            state = body.get("approval_state") if isinstance(body, dict) else None
            job.emit(type="step", n=n, title=title, draft_id=did, actor=actor, decision=decision, why=why,
                     expected_status=want, status=r.status_code, match=ok, approval_state=state, body=body,
                     audit=after[len(before):])
            report["steps"].append({"title": title, "draft_id": did, "actor": actor, "decision": decision,
                                    "expected_status": want, "status": r.status_code, "match": ok, "approval_state": state})
        client.close()
        verdict = "CORRECT" if matched == len(drafts) and steps_ok == len(APPROVAL_STEPS) else "NOT CORRECT"
        report.update(drafts_matched=matched, steps_matched=steps_ok, verdict=verdict)
        job.emit(type="simulation_end", drafts_matched=matched, drafts_total=len(drafts), steps_matched=steps_ok,
                 steps_total=len(APPROVAL_STEPS), verdict=verdict, outage=outage)
    finally:
        for proc in (service, mock):
            if proc is not None:
                proc.stop()
                LIVE_PROCESSES.discard(proc)
        job.emit(type="phase", text="Stopped the service and the mock stock API")
        SIM_RESULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        name = SIM_RESULTS_FILE.with_name("simulation_results_outage.json" if outage else SIM_RESULTS_FILE.name)
        name.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        shutil.rmtree(workdir, ignore_errors=True)


# ----------------------------------------------------------------------------------------------
# HTTP server for the page
# ----------------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, body) -> None:
        data = json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        since = int(parse_qs(url.query).get("since", ["0"])[0] or 0)
        if url.path in ("/", "/index.html"):
            data = INDEX_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif url.path == "/api/validation":
            self._json(200, VALIDATION.snapshot(since))
        elif url.path == "/api/simulation":
            self._json(200, SIMULATION.snapshot(since))
        elif url.path == "/api/last-results":
            self._json(200, json.loads(RESULTS_FILE.read_text(encoding="utf-8")) if RESULTS_FILE.exists() else None)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        if url.path == "/api/validation/start":
            self._json(200, {"started": VALIDATION.start(run_validation)})
        elif url.path == "/api/simulation/start":
            self._json(200, {"started": SIMULATION.start(run_simulation, bool(body.get("outage")))})
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    port = args.port if _port_free(args.port) else 0
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Validation UI on http://127.0.0.1:{server.server_address[1]}  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for proc in list(LIVE_PROCESSES):
            try:
                proc.stop() if hasattr(proc, "stop") else proc.kill()
            except Exception:  # noqa: BLE001
                pass
        server.server_close()


if __name__ == "__main__":
    main()
