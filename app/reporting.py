"""Reporting database: SQLite copy of the nightly export, opened read-only for every query.

Stub: in production this would be a read-only connection to Ridgeline's reporting replica.
Here we load the CSV export into SQLite once per run; the CSV files are never modified.
"""
from __future__ import annotations

import csv
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

TABLES = {
    "products": "part_number TEXT PRIMARY KEY, description TEXT, category TEXT, unit TEXT, list_price TEXT, status TEXT, replaced_by TEXT, primary_warehouse TEXT",
    "customers": "customer_id TEXT PRIMARY KEY, name TEXT, region TEXT, pricing_tier TEXT",
    "contract_prices": "customer_id TEXT, part_number TEXT, contract_price TEXT, valid_from TEXT, valid_to TEXT",
    "approvers": "approver_id TEXT PRIMARY KEY, name TEXT, role TEXT, region TEXT, backup_approver_id TEXT, out_of_office_from TEXT, out_of_office_to TEXT",
}


def build(data_dir: Path, db_path: Path) -> None:
    """Load the export into a fresh SQLite file (our replica). Reads the CSVs only."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    with con:
        for table, cols in TABLES.items():
            con.execute(f"CREATE TABLE {table} ({cols})")
            with open(data_dir / f"{table}.csv", newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            if rows:
                names = list(rows[0].keys())
                con.executemany(
                    f"INSERT INTO {table} ({','.join(names)}) VALUES ({','.join('?' * len(names))})",
                    [tuple(r[n] for n in names) for r in rows],
                )
        meta = json.loads((data_dir / "export_metadata.json").read_text(encoding="utf-8"))
        con.execute("CREATE TABLE export_metadata (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO export_metadata VALUES ('exported_at', ?)", (meta["exported_at"],))
    con.close()
    tmp.replace(db_path)


class ReportingDB:
    """Read-only access (sqlite URI mode=ro): any write raises."""

    def __init__(self, db_path: Path):
        self.con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
        self.con.row_factory = sqlite3.Row

    def close(self):
        self.con.close()

    def exported_at(self) -> datetime:
        row = self.con.execute("SELECT value FROM export_metadata WHERE key='exported_at'").fetchone()
        return datetime.fromisoformat(row["value"])

    def product(self, part_number: str):
        return self.con.execute("SELECT * FROM products WHERE part_number=?", (part_number,)).fetchone()

    def customer(self, customer_id: str):
        return self.con.execute("SELECT * FROM customers WHERE customer_id=?", (customer_id,)).fetchone()

    def contracts(self, customer_id: str, part_number: str):
        return self.con.execute(
            "SELECT * FROM contract_prices WHERE customer_id=? AND part_number=? ORDER BY valid_to DESC",
            (customer_id, part_number),
        ).fetchall()

    def approver(self, approver_id: str):
        return self.con.execute("SELECT * FROM approvers WHERE approver_id=?", (approver_id,)).fetchone()

    def approvers_with_role(self, role: str, region: str | None = None):
        if region is None:
            return self.con.execute("SELECT * FROM approvers WHERE role=? ORDER BY approver_id", (role,)).fetchall()
        return self.con.execute(
            "SELECT * FROM approvers WHERE role=? AND region=? ORDER BY approver_id", (role, region)
        ).fetchall()

    @staticmethod
    def is_out_of_office(approver, today: date) -> bool:
        f, t = approver["out_of_office_from"], approver["out_of_office_to"]
        if not f:
            return False
        return date.fromisoformat(f) <= today <= date.fromisoformat(t or f)
