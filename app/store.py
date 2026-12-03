"""The service's own state in SQLite: quotes, approval decisions and an append-only audit log."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id TEXT PRIMARY KEY,
    rfq_id TEXT NOT NULL,
    line_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    approval_state TEXT NOT NULL,
    result_json TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quotes_rfq ON quotes (rfq_id, line_key);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id TEXT NOT NULL,
    step TEXT NOT NULL,
    actor TEXT NOT NULL,
    decision TEXT NOT NULL,
    comment TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    draft_id TEXT,
    before_json TEXT,
    after_json TEXT
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path: Path, reset: bool = False):
        path.parent.mkdir(parents=True, exist_ok=True)
        if reset:
            path.unlink(missing_ok=True)
        self.con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)

    def close(self):
        self.con.close()

    # --- audit -------------------------------------------------------------
    def audit(self, actor: str, action: str, draft_id: str | None, before=None, after=None):
        self.con.execute(
            "INSERT INTO audit_log (at, actor, action, draft_id, before_json, after_json) VALUES (?,?,?,?,?,?)",
            (utcnow(), actor, action, draft_id,
             None if before is None else json.dumps(before), None if after is None else json.dumps(after)),
        )

    def audit_entries(self, draft_id: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM audit_log", ()
        if draft_id:
            q, args = q + " WHERE draft_id=?", (draft_id,)
        rows = self.con.execute(q + " ORDER BY id", args).fetchall()
        return [{"id": r["id"], "at": r["at"], "actor": r["actor"], "action": r["action"], "draft_id": r["draft_id"],
                 "before": json.loads(r["before_json"]) if r["before_json"] else None,
                 "after": json.loads(r["after_json"]) if r["after_json"] else None} for r in rows]

    # --- quotes ------------------------------------------------------------
    def get_quote(self, draft_id: str):
        return self.con.execute("SELECT * FROM quotes WHERE draft_id=?", (draft_id,)).fetchone()

    def list_quotes(self):
        return self.con.execute("SELECT * FROM quotes ORDER BY created_at").fetchall()

    def find_original(self, rfq_id: str, line_key: str, draft_id: str):
        """Earlier non-duplicate drafts with the same RFQ and lines (a different draft_id)."""
        return self.con.execute(
            "SELECT * FROM quotes WHERE rfq_id=? AND line_key=? AND draft_id<>? AND status<>'duplicate' ORDER BY created_at",
            (rfq_id, line_key, draft_id),
        ).fetchall()

    def save_quote(self, draft: dict, line_key: str, result: dict, detail: dict, approval_state: str):
        self.con.execute(
            "INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?)",
            (draft["draft_id"], draft["rfq_id"], line_key, draft["created_at"], result["status"], approval_state,
             json.dumps(result), json.dumps(detail)),
        )

    def set_approval_state(self, draft_id: str, state: str):
        self.con.execute("UPDATE quotes SET approval_state=? WHERE draft_id=?", (state, draft_id))

    def add_approval(self, draft_id: str, step: str, actor: str, decision: str, comment: str | None):
        self.con.execute("INSERT INTO approvals (draft_id, step, actor, decision, comment, at) VALUES (?,?,?,?,?,?)",
                         (draft_id, step, actor, decision, comment, utcnow()))

    def approvals(self, draft_id: str) -> list[dict]:
        rows = self.con.execute("SELECT * FROM approvals WHERE draft_id=? ORDER BY id", (draft_id,)).fetchall()
        return [{k: r[k] for k in ("step", "actor", "decision", "comment", "at")} for r in rows]
