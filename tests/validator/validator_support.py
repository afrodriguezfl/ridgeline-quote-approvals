"""Independent oracle and helpers for validating the Ridgeline Quote Approvals service.

Everything in this module is derived only from CHALLENGE.md, approval_rules.md, stock_api.md,
DATA_PACK.md, the data pack files and the interface contract agreed with the user. It never imports
or reads the service's code: the service is a black box driven through its CLI and HTTP API.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Iterable

import httpx

# --------------------------------------------------------------------------------------------
# Paths and constants
# --------------------------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[2]
REPORTING_DB = ROOT / "reporting_db"
SAMPLE_DRAFTS = ROOT / "draft_quotes.json"
STOCK_FIXTURE = ROOT / "stock_fixture.json"
MOCK_STOCK_API = ROOT / "mock_stock_api.py"
FLAKY_STOCK_SERVER = Path(__file__).resolve().parent / "flaky_stock_server.py"

DEFAULT_NOW = "2026-10-12T09:30:00-05:00"  # approval_rules.md: Monday 2026-10-12 09:30 Central
# The five agreed variables, plus DRAFTS_PATH/OUTPUT_PATH which the service also reads (see .env.example).
SERVICE_ENV_VARS = ("STOCK_API_URL", "REPORTING_DATA_DIR", "STATE_DB_PATH", "RULES_PATH", "BUSINESS_NOW", "DRAFTS_PATH", "OUTPUT_PATH")
REPORTING_FILES = ("products.csv", "customers.csv", "contract_prices.csv", "approvers.csv", "export_metadata.json")

RESULT_KEYS = {
    "draft_id",
    "status",
    "net_total",
    "effective_discount_pct",
    "approver_id",
    "specialist_review_flags",
    "duplicate_of",
}
ALLOWED_STATUSES = {"specialist_only", "approver_required", "duplicate"}

# approval_rules.md, as numbers
SPECIALIST_MAX_DISCOUNT_PCT = Decimal("15")  # "15% or less" -> specialist only
VP_ABOVE_DISCOUNT_PCT = Decimal("25")  # "over 25%" -> VP of Sales
MANAGER_NET_TOTAL = Decimal("25000")  # "$25,000 or more" -> regional manager
LOW_CONFIDENCE_BELOW = Decimal("0.85")  # rule 8: "below 0.85"
STOCK_MAX_AGE = timedelta(hours=24)  # rule 10: "older than 24 hours"
EXPORT_MAX_AGE = timedelta(hours=36)  # rule 10: "older than 36 hours"
DUPLICATE_WINDOW = timedelta(hours=24)  # rule 11: "in the last 24 hours"

CENT = Decimal("0.01")
HUNDRED = Decimal("100")


def _python() -> str:
    for candidate in (ROOT / ".venv" / "Scripts" / "python.exe", ROOT / ".venv" / "bin" / "python"):
        if candidate.exists():
            return str(candidate)
    return sys.executable


PYTHON = _python()


# --------------------------------------------------------------------------------------------
# Small parsing helpers
# --------------------------------------------------------------------------------------------
def money(x: Decimal | str | int | float) -> Decimal:
    """Round half-up to cents (the agreed money rule)."""
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_day(value: str | None) -> date | None:
    value = (value or "").strip()
    return date.fromisoformat(value) if value else None


def load_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_drafts(path: Path = SAMPLE_DRAFTS) -> list[dict]:
    return load_json(path)["drafts"]


def load_fixture(path: Path = STOCK_FIXTURE) -> dict:
    return load_json(path)


# --------------------------------------------------------------------------------------------
# Reporting data (read from a data dir shaped like reporting_db/)
# --------------------------------------------------------------------------------------------
@dataclass
class Reporting:
    products: dict[str, dict]
    customers: dict[str, dict]
    contracts: dict[tuple[str, str], list[dict]]
    approvers: dict[str, dict]
    exported_at: datetime


def _csv_rows(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def load_reporting(data_dir: Path = REPORTING_DB) -> Reporting:
    data_dir = Path(data_dir)
    products = {r["part_number"]: {**r, "list_price": Decimal(r["list_price"])} for r in _csv_rows(data_dir / "products.csv")}
    customers = {r["customer_id"]: r for r in _csv_rows(data_dir / "customers.csv")}
    contracts: dict[tuple[str, str], list[dict]] = {}
    for r in _csv_rows(data_dir / "contract_prices.csv"):
        contracts.setdefault((r["customer_id"], r["part_number"]), []).append(
            {"price": Decimal(r["contract_price"]), "from": parse_day(r["valid_from"]), "to": parse_day(r["valid_to"])}
        )
    approvers = {r["approver_id"]: r for r in _csv_rows(data_dir / "approvers.csv")}
    meta = load_json(data_dir / "export_metadata.json")
    return Reporting(products, customers, contracts, approvers, parse_ts(meta["exported_at"]))


# --------------------------------------------------------------------------------------------
# The oracle: pricing, flags, routing and duplicates computed from the written rules
# --------------------------------------------------------------------------------------------
def _is_out_of_office(row: dict, today: date) -> bool:
    start, end = parse_day(row.get("out_of_office_from")), parse_day(row.get("out_of_office_to"))
    if start is None:
        return False
    return start <= today and (end is None or today <= end)


def _approver_for(role: str, region: str | None, rep: Reporting, today: date) -> str:
    if role == "vp_sales":
        candidates = [a for a in rep.approvers.values() if a["role"] == "vp_sales"]
    else:
        candidates = [a for a in rep.approvers.values() if a["role"] == "regional_manager" and a["region"] == region]
    assert len(candidates) == 1, f"oracle: expected one {role} for region {region}, found {candidates}"
    person = candidates[0]
    # Rule 7: out of office today -> backup_approver_id (single hop; see ambiguities in VALIDATION_REPORT.md)
    if _is_out_of_office(person, today) and person.get("backup_approver_id"):
        return person["backup_approver_id"]
    return person["approver_id"]


def _line_price(rep: Reporting, customer_id: str, part_number: str, today: date) -> tuple[Decimal, Decimal, bool]:
    """Return (price used, list price, expired-contract flag) per rules 3 and 4."""
    list_price = rep.products[part_number]["list_price"]
    rows = rep.contracts.get((customer_id, part_number), [])
    valid = [r for r in rows if r["from"] <= today <= r["to"]]
    if valid:
        return valid[0]["price"], list_price, False
    expired = any(r["to"] < today for r in rows)
    return list_price, list_price, expired


def compute_quote(draft: dict, rep: Reporting, stock: dict | None, now: datetime) -> dict:
    """Expected routing result for one non-duplicate draft. stock=None means the stock API is unavailable."""
    today = now.date()
    discount = Decimal(str(draft["proposed_discount_pct"]))
    net = Decimal("0")
    list_total = Decimal("0")
    flags: list[tuple[int | None, str]] = []
    for ln in draft["lines"]:
        pn = ln["part_number"]
        qty = Decimal(str(ln["quantity"]))
        price, list_price, expired = _line_price(rep, draft["customer_id"], pn, today)
        net += money(price * qty * (Decimal("1") - discount / HUNDRED))
        list_total += list_price * qty
        if expired:
            flags.append((ln["line"], "expired contract price, list price used"))
        if Decimal(str(ln["extraction_confidence"])) < LOW_CONFIDENCE_BELOW:
            flags.append((ln["line"], f"extraction confidence {ln['extraction_confidence']}"))
        if stock is not None:
            item = stock.get(pn)
            if item is None:
                flags.append((ln["line"], "not found in stock API"))
            else:
                if all(v <= 0 for v in item["warehouses"].values()):
                    flags.append((ln["line"], "out of stock in all warehouses"))
                if now - parse_ts(item["as_of"]) > STOCK_MAX_AGE:
                    flags.append((ln["line"], "stock reading older than 24 h"))
    if stock is None:
        flags.append((None, "stock unavailable after retries"))
    if now - rep.exported_at > EXPORT_MAX_AGE:
        flags.append((None, "reporting export older than 36 h"))

    eff_pct = (Decimal("1") - net / list_total) * HUNDRED if list_total else Decimal("0")
    region = rep.customers[draft["customer_id"]]["region"]
    if eff_pct > VP_ABOVE_DISCOUNT_PCT:
        status, approver = "approver_required", _approver_for("vp_sales", None, rep, today)
    elif eff_pct > SPECIALIST_MAX_DISCOUNT_PCT or net >= MANAGER_NET_TOTAL:
        status, approver = "approver_required", _approver_for("regional_manager", region, rep, today)
    else:
        status, approver = "specialist_only", None
    return {
        "draft_id": draft["draft_id"],
        "status": status,
        "net_total": money(net),
        "effective_discount_pct": money(eff_pct),
        "effective_discount_unrounded": eff_pct,
        "approver_id": approver,
        "flags": flags,
        "flag_lines": {line for line, _ in flags},
        "duplicate_of": None,
    }


def _line_signature(draft: dict) -> Counter:
    return Counter((ln["part_number"], Decimal(str(ln["quantity"])), ln["unit"]) for ln in draft["lines"])


def _find_original(draft: dict, originals: list[tuple[dict, dict]]) -> tuple[dict, dict] | None:
    created = parse_ts(draft["created_at"])
    signature = _line_signature(draft)
    matches = []
    for orig, row in originals:
        if orig["draft_id"] == draft["draft_id"] or orig["rfq_id"] != draft["rfq_id"]:
            continue
        delta = created - parse_ts(orig["created_at"])
        if timedelta(0) <= delta <= DUPLICATE_WINDOW and _line_signature(orig) == signature:
            matches.append((orig, row))
    if not matches:
        return None
    return min(matches, key=lambda m: parse_ts(m[0]["created_at"]))


def expected_for(
    drafts: Iterable[dict],
    *,
    data_dir: Path = REPORTING_DB,
    stock: dict | None | str = "fixture",
    now: str = DEFAULT_NOW,
    history: Iterable[dict] = (),
) -> list[dict]:
    """Expected rows for `drafts`, processed after `history` (drafts already in the same state DB)."""
    rep = load_reporting(data_dir)
    stock_data = load_fixture() if stock == "fixture" else stock
    now_dt = parse_ts(now)
    history = list(history)
    by_id: dict[str, dict] = {}
    originals: list[tuple[dict, dict]] = []
    out: list[dict] = []
    for d in history + list(drafts):
        if d["draft_id"] in by_id:  # idempotent re-processing: same result, never a duplicate of itself
            out.append(by_id[d["draft_id"]])
            continue
        match = _find_original(d, originals)
        if match:
            orig, orig_row = match
            row = {
                "draft_id": d["draft_id"],
                "status": "duplicate",
                "net_total": orig_row["net_total"],
                "effective_discount_pct": orig_row["effective_discount_pct"],
                "approver_id": None,
                "flags": [],
                "flag_lines": set(),
                "duplicate_of": orig["draft_id"],
            }
        else:
            row = compute_quote(d, rep, stock_data, now_dt)
            originals.append((d, row))
        by_id[d["draft_id"]] = row
        out.append(row)
    return out[len(history):]


# --------------------------------------------------------------------------------------------
# Hand-computed expected table for the 10 sample drafts (worked by hand from the rules; the oracle
# above must agree with it, see test_v_oracle_selfcheck.py)
# --------------------------------------------------------------------------------------------
# (draft_id, status, net_total, effective_discount_pct, approver_id, flag lines, duplicate_of)
SAMPLE_EXPECTED: list[tuple] = [
    ("DQ-24101", "specialist_only", "435.23", "8.00", None, set(), None),
    ("DQ-24102", "approver_required", "132.46", "18.00", "U01", set(), None),
    ("DQ-24103", "approver_required", "728.80", "26.22", "U05", {3}, None),
    ("DQ-24104", "approver_required", "2191.00", "30.00", "U05", {1}, None),
    ("DQ-24105", "specialist_only", "471.20", "5.00", None, {3}, None),
    ("DQ-24106", "approver_required", "47652.00", "5.00", "U04", set(), None),
    ("DQ-24107", "approver_required", "456.54", "15.38", "U01", {1}, None),
    ("DQ-24108", "specialist_only", "1517.40", "10.00", None, {1}, None),
    ("DQ-24109", "approver_required", "1409.86", "18.36", "U04", {3, 6}, None),
    ("DQ-24110", "duplicate", "132.46", "18.00", None, set(), "DQ-24102"),
]


def sample_expected_rows() -> list[dict]:
    return [
        {
            "draft_id": d,
            "status": s,
            "net_total": Decimal(n),
            "effective_discount_pct": Decimal(e),
            "approver_id": a,
            "flag_lines": set(f),
            "duplicate_of": dup,
        }
        for d, s, n, e, a, f, dup in SAMPLE_EXPECTED
    ]


# --------------------------------------------------------------------------------------------
# Comparing service output with expectations
# --------------------------------------------------------------------------------------------
def is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def has_at_most_2_decimals(x: float) -> bool:
    return abs(x * 100 - round(x * 100)) < 1e-6


def flag_lines(row: dict) -> set:
    return {f.get("line") for f in row.get("specialist_review_flags") or [] if isinstance(f, dict)}


def as_output_row(exp: dict) -> dict:
    """Render an oracle row in the Deliverable 1 shape (used by the self-checks and the UI)."""
    return {
        "draft_id": exp["draft_id"],
        "status": exp["status"],
        "net_total": float(exp["net_total"]),
        "effective_discount_pct": float(exp["effective_discount_pct"]),
        "approver_id": exp["approver_id"],
        "specialist_review_flags": [{"line": line, "reason": reason} for line, reason in exp.get("flags", [])]
        or [{"line": line, "reason": "expected flag"} for line in sorted(exp["flag_lines"], key=str)],
        "duplicate_of": exp["duplicate_of"],
    }


def row_problems(actual: dict, exp: dict, fields: Iterable[str] = (
    "status", "net_total", "effective_discount_pct", "approver_id", "flag_lines", "duplicate_of")) -> list[str]:
    """Differences between a service row and an expected row (empty list = match)."""
    did = exp["draft_id"]
    problems: list[str] = []
    if actual.get("draft_id") != did:
        problems.append(f"{did}: draft_id is {actual.get('draft_id')!r}")
    for f in fields:
        if f == "net_total":
            got = actual.get("net_total")
            if not is_number(got) or abs(got - float(exp["net_total"])) > 0.0001:
                problems.append(f"{did}: net_total expected {exp['net_total']}, service returned {got!r}")
        elif f == "effective_discount_pct":
            got = actual.get("effective_discount_pct")
            if not is_number(got) or abs(got - float(exp["effective_discount_pct"])) > 0.0051:
                problems.append(f"{did}: effective_discount_pct expected {exp['effective_discount_pct']}, service returned {got!r}")
        elif f == "flag_lines":
            got = flag_lines(actual)
            if got != exp["flag_lines"]:
                problems.append(
                    f"{did}: specialist_review_flags lines expected {sorted(exp['flag_lines'], key=str)}, "
                    f"service returned {sorted(got, key=str)} (flags: {actual.get('specialist_review_flags')!r})"
                )
        else:
            if actual.get(f) != exp[f]:
                problems.append(f"{did}: {f} expected {exp[f]!r}, service returned {actual.get(f)!r}")
    return problems


def format_problems(rows: Any, drafts: list[dict], approver_ids: set[str]) -> list[str]:
    """Check Deliverable 1's shape: one object per draft, input order, field names and types."""
    problems: list[str] = []
    if not isinstance(rows, list):
        return [f"output is {type(rows).__name__}, expected a JSON list"]
    if len(rows) != len(drafts):
        problems.append(f"{len(rows)} objects, expected {len(drafts)}")
    ids = [r.get("draft_id") if isinstance(r, dict) else None for r in rows]
    if ids != [d["draft_id"] for d in drafts]:
        problems.append(f"draft_id order {ids} != input order {[d['draft_id'] for d in drafts]}")
    by_id = {d["draft_id"]: d for d in drafts}
    seen: list[str] = []
    for r in rows:
        if not isinstance(r, dict):
            problems.append(f"row is {type(r).__name__}, expected object")
            continue
        did = r.get("draft_id")
        keys = set(r.keys())
        if keys != RESULT_KEYS:
            problems.append(f"{did}: keys {sorted(keys)}; missing {sorted(RESULT_KEYS - keys)}, extra {sorted(keys - RESULT_KEYS)}")
        status = r.get("status")
        if status not in ALLOWED_STATUSES:
            problems.append(f"{did}: status {status!r} not in {sorted(ALLOWED_STATUSES)}")
        for f in ("net_total", "effective_discount_pct"):
            v = r.get(f)
            if not is_number(v):
                problems.append(f"{did}: {f} {v!r} is not a JSON number")
            elif not has_at_most_2_decimals(v):
                problems.append(f"{did}: {f} {v!r} has more than 2 decimals")
        approver = r.get("approver_id")
        if status == "approver_required":
            if approver not in approver_ids:
                problems.append(f"{did}: approver_id {approver!r} is not an approver_id from approvers.csv")
        elif approver is not None:
            problems.append(f"{did}: approver_id {approver!r} should be null for status {status}")
        flags = r.get("specialist_review_flags")
        if not isinstance(flags, list):
            problems.append(f"{did}: specialist_review_flags {flags!r} is not a list")
        else:
            line_numbers = {ln["line"] for ln in by_id.get(did, {}).get("lines", [])}
            for fl in flags:
                if not isinstance(fl, dict) or set(fl.keys()) != {"line", "reason"}:
                    problems.append(f"{did}: flag {fl!r} must be an object with exactly 'line' and 'reason'")
                    continue
                line = fl["line"]
                if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line not in line_numbers):
                    problems.append(f"{did}: flag line {line!r} is neither null nor a line number of the draft")
                if not isinstance(fl["reason"], str) or not fl["reason"].strip():
                    problems.append(f"{did}: flag reason {fl['reason']!r} must be a non-empty string")
        dup = r.get("duplicate_of")
        if status == "duplicate":
            if dup not in seen:
                problems.append(f"{did}: duplicate_of {dup!r} is not an earlier draft_id")
        elif dup is not None:
            problems.append(f"{did}: duplicate_of {dup!r} should be null for status {status}")
        seen.append(did)
    return problems


# --------------------------------------------------------------------------------------------
# Test data builders
# --------------------------------------------------------------------------------------------
_UNITS = {pn: p["unit"] for pn, p in load_reporting(REPORTING_DB).products.items()}


def make_draft(
    draft_id: str,
    customer_id: str,
    lines: list[tuple],
    discount: float | int,
    *,
    rfq_id: str | None = None,
    created_at: str = "2026-10-12T09:00:00-05:00",
    prepared_by: str = "S01",
) -> dict:
    """lines: (part_number, quantity) or (part_number, quantity, extraction_confidence)."""
    built = []
    for i, spec in enumerate(lines, start=1):
        pn, qty = spec[0], spec[1]
        conf = spec[2] if len(spec) > 2 else 0.97
        built.append(
            {
                "line": i,
                "part_number": pn,
                "description": f"validator test line {pn}",
                "quantity": qty,
                "unit": _UNITS[pn],
                "extraction_confidence": conf,
            }
        )
    return {
        "draft_id": draft_id,
        "rfq_id": rfq_id or f"RFQ-{draft_id}",
        "customer_id": customer_id,
        "created_at": created_at,
        "prepared_by": prepared_by,
        "proposed_discount_pct": discount,
        "lines": built,
    }


def write_drafts(path: Path, drafts: list[dict]) -> Path:
    path.write_text(json.dumps({"drafts": drafts}, indent=1), encoding="utf-8")
    return path


def make_data_dir(
    base: Path,
    *,
    approvers: dict[str, dict] | None = None,
    extra_contracts: list[dict] | None = None,
    exported_at: str | None = None,
) -> Path:
    """Copy reporting_db/ to base/reporting_db with the given changes (the original is never touched)."""
    target = Path(base) / "reporting_db"
    shutil.copytree(REPORTING_DB, target)
    if approvers:
        path = target / "approvers.csv"
        with open(path, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            header = reader.fieldnames
            rows = list(reader)
        for row in rows:
            row.update(approvers.get(row["approver_id"], {}))
        with open(path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=header, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    if extra_contracts:
        path = target / "contract_prices.csv"
        text = path.read_text(encoding="utf-8")
        if not text.endswith("\n"):
            text += "\n"
        for c in extra_contracts:
            text += f"{c['customer_id']},{c['part_number']},{c['contract_price']},{c['valid_from']},{c['valid_to']}\n"
        path.write_text(text, encoding="utf-8")
    if exported_at:
        path = target / "export_metadata.json"
        meta = load_json(path)
        meta["exported_at"] = exported_at
        path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return target


def snapshot_dir(path: Path) -> dict[str, str]:
    """Relative file name -> sha256, for every file under path."""
    path = Path(path)
    return {
        str(p.relative_to(path)).replace("\\", "/"): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --------------------------------------------------------------------------------------------
# Processes: mock stock API, flaky stock API, the service's HTTP API, the service's CLI
# --------------------------------------------------------------------------------------------
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SERVICE_ENV_VARS}
    env.update({k: str(v) for k, v in overrides.items()})
    return env


class ManagedProcess:
    def __init__(self, args: list[str], cwd: Path, env: dict[str, str], log_path: Path, url: str):
        self.url = url
        self.log_path = log_path
        self._log = open(log_path, "wb")
        self.proc = subprocess.Popen(args, cwd=str(cwd), env=env, stdout=self._log, stderr=subprocess.STDOUT)

    def log(self) -> str:
        try:
            self._log.flush()
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            return ""

    def wait_ready(self, path: str, timeout: float = 40.0, any_status: bool = False) -> None:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"process exited with {self.proc.returncode} before it was ready:\n{self.log()}")
            try:
                r = httpx.get(self.url + path, timeout=2.0)
                if any_status or r.status_code == 200:
                    return
                last = f"HTTP {r.status_code}"
            except httpx.HTTPError as exc:  # not listening yet
                last = repr(exc)
            time.sleep(0.2)
        raise RuntimeError(f"{self.url}{path} not ready after {timeout}s (last: {last}):\n{self.log()}")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self._log.close()


def start_mock_stock(workdir: Path, fixture: dict | None = None, failure_rate: float = 0.0) -> ManagedProcess:
    """Run the data pack's mock_stock_api.py from a copy in workdir (with the original or a modified fixture)."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(MOCK_STOCK_API, workdir / "mock_stock_api.py")
    if fixture is None:
        shutil.copy2(STOCK_FIXTURE, workdir / "stock_fixture.json")
    else:
        (workdir / "stock_fixture.json").write_text(json.dumps(fixture, indent=1), encoding="utf-8")
    port = free_port()
    env = clean_env(PORT=str(port), MOCK_FAILURE_RATE=str(failure_rate), MOCK_LATENCY_MS="0")
    mp = ManagedProcess([PYTHON, "mock_stock_api.py"], workdir, env, workdir / "mock.log", f"http://127.0.0.1:{port}")
    mp.wait_ready("/v1/health", any_status=failure_rate > 0)
    return mp


class FlakyStock(ManagedProcess):
    def stats(self) -> dict:
        return httpx.get(self.url + "/_stats", timeout=5).json()


def start_flaky_stock(workdir: Path, fail_first_n: int, fixture: dict | None = None) -> FlakyStock:
    """Stock API double that answers 503 to the first N /v1 requests (all of them when N < 0) and counts calls."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    fixture_path = workdir / "stock_fixture.json"
    if fixture is None:
        shutil.copy2(STOCK_FIXTURE, fixture_path)
    else:
        fixture_path.write_text(json.dumps(fixture, indent=1), encoding="utf-8")
    port = free_port()
    env = clean_env(PORT=str(port), FAIL_FIRST_N=str(fail_first_n), STOCK_FIXTURE=str(fixture_path))
    mp = FlakyStock([PYTHON, str(FLAKY_STOCK_SERVER)], workdir, env, workdir / "flaky.log", f"http://127.0.0.1:{port}")
    mp.wait_ready("/_stats")
    return mp


def start_api(workdir: Path, *, stock_url: str, state_db: Path, data_dir: Path = REPORTING_DB, now: str = DEFAULT_NOW) -> ManagedProcess:
    """Start the service's HTTP API (black box) with uvicorn, configured only through the agreed env vars."""
    port = free_port()
    # OUTPUT_PATH points at the temp folder so that the API can never overwrite the project's
    # outputs/routing_results.json (a body without "drafts" makes the service write its --out file).
    env = clean_env(STOCK_API_URL=stock_url, REPORTING_DATA_DIR=str(data_dir), STATE_DB_PATH=str(state_db), BUSINESS_NOW=now,
                    OUTPUT_PATH=str(Path(workdir) / "api_output.json"))
    mp = ManagedProcess(
        [PYTHON, "-m", "uvicorn", "app.api:app", "--host", "127.0.0.1", "--port", str(port)],
        ROOT,
        env,
        Path(workdir) / "api.log",
        f"http://127.0.0.1:{port}",
    )
    mp.wait_ready("/health", timeout=60)
    return mp


@dataclass
class CliRun:
    returncode: int
    stdout: str
    stderr: str
    rows: Any  # parsed output file, or None if it was not written / not JSON
    out_path: Path

    def describe(self) -> str:
        return f"exit {self.returncode}\n--- stdout ---\n{self.stdout[-3000:]}\n--- stderr ---\n{self.stderr[-3000:]}"


def run_cli(
    *,
    drafts: Path,
    out: Path,
    stock_url: str,
    state_db: Path,
    data_dir: Path = REPORTING_DB,
    now: str | None = DEFAULT_NOW,
    reset: bool = False,
    timeout: float = 300,
) -> CliRun:
    """Run `python -m app.process` from the project root with explicit arguments and a clean env."""
    args = [
        PYTHON, "-m", "app.process",
        "--drafts", str(drafts),
        "--out", str(out),
        "--data-dir", str(data_dir),
        "--stock-url", stock_url,
        "--state-db", str(state_db),
    ]
    if now is not None:
        args += ["--now", now]
    if reset:
        args.append("--reset")
    if out.exists():
        out.unlink()
    proc = subprocess.run(args, cwd=str(ROOT), env=clean_env(), capture_output=True, timeout=timeout)
    rows = None
    if out.exists():
        try:
            rows = json.loads(out.read_text(encoding="utf-8"))
        except ValueError:
            rows = None
    return CliRun(
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
        rows,
        out,
    )


class Service:
    """Convenience wrapper: write drafts to a temp file and run the CLI, returning rows keyed by draft_id."""

    def __init__(self, workdir: Path, stock_url: str):
        self.workdir = Path(workdir)
        self.stock_url = stock_url
        self._n = 0

    def run(self, drafts: list[dict], *, state_db: Path | None = None, data_dir: Path = REPORTING_DB,
            stock_url: str | None = None, now: str | None = DEFAULT_NOW, reset: bool = False, timeout: float = 300) -> CliRun:
        self._n += 1
        drafts_path = write_drafts(self.workdir / f"drafts_{self._n}.json", drafts)
        return run_cli(
            drafts=drafts_path,
            out=self.workdir / f"out_{self._n}.json",
            stock_url=stock_url or self.stock_url,
            state_db=state_db or (self.workdir / f"state_{self._n}.db"),
            data_dir=data_dir,
            now=now,
            reset=reset,
            timeout=timeout,
        )


def rows_by_id(run: CliRun) -> dict[str, dict]:
    assert run.returncode == 0, f"CLI failed:\n{run.describe()}"
    assert isinstance(run.rows, list), f"CLI wrote no JSON list to {run.out_path}:\n{run.describe()}"
    return {r["draft_id"]: r for r in run.rows}
