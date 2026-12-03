"""Test-only stock API double (standard library only).

Serves a stock fixture exactly like the data pack's mock_stock_api.py, but answers the first
FAIL_FIRST_N requests to /v1/* with the mock's own 503 body (every request when FAIL_FIRST_N < 0),
and counts requests so a test can prove the service retried. GET /_stats is not counted.

Env: PORT, STOCK_FIXTURE (path to the fixture JSON), FAIL_FIRST_N.
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

with open(os.environ["STOCK_FIXTURE"], encoding="utf-8") as fh:
    STOCK = json.load(fh)
FAIL_FIRST_N = int(os.environ.get("FAIL_FIRST_N", "0"))
LOCK = threading.Lock()
STATS = {"requests": 0, "failed": 0, "paths": []}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        if parts == ["_stats"]:
            with LOCK:
                return self._send(200, {"requests": STATS["requests"], "failed": STATS["failed"], "paths": STATS["paths"][-200:]})
        with LOCK:
            STATS["requests"] += 1
            STATS["paths"].append(self.path)
            fail = FAIL_FIRST_N < 0 or STATS["requests"] <= FAIL_FIRST_N
            if fail:
                STATS["failed"] += 1
        if fail:
            return self._send(503, {"error": "service_unavailable", "retry_after_seconds": 2})
        if parts == ["v1", "health"]:
            return self._send(200, {"status": "ok"})
        if len(parts) == 3 and parts[:2] == ["v1", "stock"]:
            item = STOCK.get(parts[2])
            return self._send(200, item) if item else self._send(404, {"error": "not_found", "part_number": parts[2]})
        if parts == ["v1", "stock"]:
            pns = [p for p in parse_qs(url.query).get("part_numbers", [""])[0].split(",") if p][:50]
            if not pns:
                return self._send(400, {"error": "part_numbers query parameter required (max 50)"})
            return self._send(200, {"items": [STOCK[p] for p in pns if p in STOCK], "not_found": [p for p in pns if p not in STOCK]})
        self._send(404, {"error": "unknown_route"})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
