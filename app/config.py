"""Settings from CLI flags / environment variables, and the approval rules file (validated, versioned)."""
from __future__ import annotations

import hashlib
import os
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class RulesError(ValueError):
    """The rules file is invalid. The message lists every problem found."""


# Allowed keys per section: anything else is reported as a probable typo.
_TOP = {"version", "owner", "default_now", "review", "duplicates", "tiers", "specialist", "stock_api"}
_SECTIONS = {
    "review": {"low_confidence_below": float, "stock_max_age_hours": float, "export_max_age_hours": float,
               "flag_expired_contract": bool},
    "duplicates": {"window_hours": float},
    "specialist": {"role": str},
    "stock_api": {"max_attempts": int, "timeout_seconds": float, "backoff_seconds": float,
                  "max_wait_seconds": float, "batch_size": int},
}
_TIER = {"name": str, "role": str, "region_scoped": bool, "discount_over": float, "net_total_at_least": float}
_OPTIONAL = {"review": {"flag_expired_contract"}}


def _type_ok(value, expected) -> bool:
    if expected is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, expected)


def validate_rules(rules: dict) -> list[str]:
    """Return every problem found (empty list = valid)."""
    p: list[str] = []
    for k in sorted(set(rules) - _TOP):
        p.append(f"unknown top-level key '{k}' (typo?)")
    for k in ("version", "default_now", "review", "duplicates", "tiers", "specialist", "stock_api"):
        if k not in rules:
            p.append(f"missing '{k}'")
    if isinstance(rules.get("default_now"), str):
        try:
            if datetime.fromisoformat(rules["default_now"]).tzinfo is None:
                p.append("default_now must include a UTC offset")
        except ValueError:
            p.append(f"default_now '{rules['default_now']}' is not an ISO 8601 date-time")
    for sec, fields in _SECTIONS.items():
        body = rules.get(sec)
        if body is None:
            continue
        if not isinstance(body, dict):
            p.append(f"[{sec}] must be a table")
            continue
        for k in sorted(set(body) - set(fields)):
            p.append(f"[{sec}] unknown key '{k}' (typo?)")
        for k, t in fields.items():
            if k not in body:
                if k not in _OPTIONAL.get(sec, set()):
                    p.append(f"[{sec}] missing '{k}'")
            elif not _type_ok(body[k], t):
                p.append(f"[{sec}] '{k}' must be {t.__name__}, got {body[k]!r}")
    r = rules.get("review", {})
    if _type_ok(r.get("low_confidence_below"), float) and not 0 < r["low_confidence_below"] <= 1:
        p.append("[review] low_confidence_below must be between 0 and 1")
    for k in ("stock_max_age_hours", "export_max_age_hours"):
        if _type_ok(r.get(k), float) and r[k] <= 0:
            p.append(f"[review] {k} must be > 0")
    if _type_ok(rules.get("duplicates", {}).get("window_hours"), float) and rules["duplicates"]["window_hours"] <= 0:
        p.append("[duplicates] window_hours must be > 0")
    s = rules.get("stock_api", {})
    if _type_ok(s.get("max_attempts"), int) and s["max_attempts"] < 1:
        p.append("[stock_api] max_attempts must be >= 1")
    if _type_ok(s.get("batch_size"), int) and not 1 <= s["batch_size"] <= 50:
        p.append("[stock_api] batch_size must be between 1 and 50 (API maximum)")

    tiers = rules.get("tiers")
    if tiers is not None:
        if not isinstance(tiers, list) or not tiers:
            p.append("[[tiers]] must be a non-empty list")
            tiers = []
        last_disc = None
        for i, t in enumerate(tiers, 1):
            label = f"[[tiers]] #{i} ({t.get('name', '?')})"
            for k in sorted(set(t) - set(_TIER)):
                p.append(f"{label} unknown key '{k}' (typo?)")
            for k in ("name", "role", "region_scoped"):
                if k not in t:
                    p.append(f"{label} missing '{k}'")
            for k, typ in _TIER.items():
                if k in t and not _type_ok(t[k], typ):
                    p.append(f"{label} '{k}' must be {typ.__name__}, got {t[k]!r}")
            if "discount_over" not in t and "net_total_at_least" not in t:
                p.append(f"{label} needs discount_over and/or net_total_at_least")
            d = t.get("discount_over")
            if _type_ok(d, float):
                if not 0 <= d <= 100:
                    p.append(f"{label} discount_over must be between 0 and 100")
                if last_disc is not None and d >= last_disc:
                    p.append(f"{label} discount_over {d} must be lower than the tier above ({last_disc}): "
                             "list tiers most senior first")
                last_disc = d
            if _type_ok(t.get("net_total_at_least"), float) and t["net_total_at_least"] < 0:
                p.append(f"{label} net_total_at_least must be >= 0")
    return p


@dataclass
class Rules:
    data: dict
    version: str      # human label from the file, e.g. "2026-10-12.1"
    sha256: str       # hash of the exact file content
    path: Path
    mtime: float
    loaded_at: str

    def meta(self) -> dict:
        return {"version": self.version, "sha256": self.sha256, "path": str(self.path), "loaded_at": self.loaded_at}


def load_rules(path: Path) -> Rules:
    """Read, parse and validate the rules file. Raises RulesError listing every problem."""
    try:
        raw = path.read_bytes()
        mtime = path.stat().st_mtime
    except OSError as e:
        raise RulesError(f"cannot read rules file {path}: {e}") from e
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise RulesError(f"{path}: not valid TOML: {e}") from e
    problems = validate_rules(data)
    if problems:
        raise RulesError(f"{path}: {len(problems)} problem(s):\n  - " + "\n  - ".join(problems))
    return Rules(data=data, version=str(data["version"]), sha256=hashlib.sha256(raw).hexdigest()[:16],
                 path=path, mtime=mtime, loaded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


@dataclass
class Settings:
    drafts_path: Path
    out_path: Path
    data_dir: Path
    rules_path: Path
    stock_url: str
    state_db: Path
    now_override: datetime | None   # --now / BUSINESS_NOW; otherwise the rules' default_now
    rules: Rules

    @property
    def reporting_db(self) -> Path:
        # The service's own SQLite copy of the nightly reporting export (read-only after load).
        return self.state_db.with_name(self.state_db.stem + "_reporting.db")


def _path(value: str | None, default: str) -> Path:
    p = Path(value or default)
    return p if p.is_absolute() else ROOT / p


def load_settings(**overrides) -> Settings:
    """Overrides (from CLI) win over environment variables, which win over defaults."""
    def pick(key: str, env: str):
        v = overrides.get(key)
        return v if v not in (None, "") else os.environ.get(env)

    rules_path = _path(pick("rules", "RULES_PATH"), "config/approval_rules.toml")
    rules = load_rules(rules_path)
    now_raw = pick("now", "BUSINESS_NOW")
    now = datetime.fromisoformat(now_raw) if now_raw else None
    if now is not None and now.tzinfo is None:
        raise RulesError("--now / BUSINESS_NOW must include a UTC offset, e.g. 2026-10-12T09:30:00-05:00")
    return Settings(
        drafts_path=_path(pick("drafts", "DRAFTS_PATH"), "draft_quotes.json"),
        out_path=_path(pick("out", "OUTPUT_PATH"), "outputs/routing_results.json"),
        data_dir=_path(pick("data_dir", "REPORTING_DATA_DIR"), "reporting_db"),
        rules_path=rules_path,
        stock_url=(pick("stock_url", "STOCK_API_URL") or "http://127.0.0.1:8080").rstrip("/"),
        state_db=_path(pick("state_db", "STATE_DB_PATH"), "data/state.db"),
        now_override=now,
        rules=rules,
    )
