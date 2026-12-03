"""Stock API client (read-only) with retries.

Retries 503s, timeouts and connection errors, honouring retry_after_seconds (capped).
Never retries a definitive answer: a part listed in not_found is a real result.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx


@dataclass
class StockResult:
    ok: bool                                   # False = unavailable after retries
    items: dict = field(default_factory=dict)  # part_number -> {"warehouses": {...}, "as_of": "..."}
    not_found: set = field(default_factory=set)
    attempts: int = 0
    errors: list = field(default_factory=list)


class StockClient:
    def __init__(self, base_url: str, cfg: dict, sleep=time.sleep):
        self.base_url = base_url
        self.max_attempts = int(cfg.get("max_attempts", 4))
        self.timeout = float(cfg.get("timeout_seconds", 3))
        self.backoff = float(cfg.get("backoff_seconds", 0.5))
        self.max_wait = float(cfg.get("max_wait_seconds", 2))
        self.batch_size = int(cfg.get("batch_size", 50))
        self.sleep = sleep

    def lookup(self, part_numbers: list[str]) -> StockResult:
        result = StockResult(ok=True)
        unique = list(dict.fromkeys(part_numbers))
        for i in range(0, len(unique), self.batch_size):
            chunk = unique[i:i + self.batch_size]
            ok, body, attempts, errors = self._get_with_retries("/v1/stock", {"part_numbers": ",".join(chunk)})
            result.attempts += attempts
            result.errors += errors
            if not ok:
                return StockResult(ok=False, attempts=result.attempts, errors=result.errors)
            for item in body.get("items", []):
                result.items[item["part_number"]] = item
            result.not_found.update(body.get("not_found", []))
        return result

    def _get_with_retries(self, path: str, params: dict):
        errors = []
        for attempt in range(1, self.max_attempts + 1):
            wait = self.backoff * (2 ** (attempt - 1))
            try:
                r = httpx.get(self.base_url + path, params=params, timeout=self.timeout)
                if r.status_code == 200:
                    return True, r.json(), attempt, errors
                errors.append(f"attempt {attempt}: HTTP {r.status_code}")
                if r.status_code != 503 and r.status_code < 500:
                    return False, None, attempt, errors          # 4xx other than not_found: do not retry
                try:
                    wait = float(r.json().get("retry_after_seconds", wait))
                except Exception:
                    pass
            except httpx.HTTPError as e:
                errors.append(f"attempt {attempt}: {type(e).__name__}")
            if attempt < self.max_attempts:
                self.sleep(min(wait, self.max_wait))
        return False, None, self.max_attempts, errors
