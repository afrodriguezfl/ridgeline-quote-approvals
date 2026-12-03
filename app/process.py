"""CLI: process a drafts file and write the routing results.

python -m app.process [--drafts PATH] [--out PATH] [--data-dir DIR] [--rules PATH] [--now ISO8601]
                      [--stock-url URL] [--state-db PATH] [--reset]
"""
from __future__ import annotations

import argparse
import json
import sys

from .config import RulesError, load_settings
from .service import Service, dump_results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Route Ridgeline draft quotes for approval")
    for flag in ("drafts", "out", "data-dir", "rules", "now", "stock-url", "state-db"):
        ap.add_argument(f"--{flag}")
    ap.add_argument("--reset", action="store_true", help="wipe the state DB (quotes, audit) first")
    a = ap.parse_args(argv)
    try:
        s = load_settings(drafts=a.drafts, out=a.out, data_dir=a.data_dir, rules=a.rules, now=a.now,
                          stock_url=a.stock_url, state_db=a.state_db)
        svc = Service(s, reset=a.reset)
    except RulesError as e:
        print("Invalid approval rules, nothing processed.", e, sep="\n", file=sys.stderr)
        return 2
    drafts = json.loads(s.drafts_path.read_text(encoding="utf-8"))["drafts"]
    try:
        results = svc.process_drafts(drafts)
    finally:
        svc.close()
    s.out_path.parent.mkdir(parents=True, exist_ok=True)
    s.out_path.write_text(dump_results(results) + "\n", encoding="utf-8")
    for r in results:
        flags = "; ".join(f"L{f['line'] if f['line'] is not None else '-'} {f['reason']}" for f in r["specialist_review_flags"])
        print(f"{r['draft_id']}  {r['status']:<17} net={r['net_total']:>10.2f}  eff={r['effective_discount_pct']:>6.2f}%  "
              f"approver={r['approver_id'] or '-':<4} dup={r['duplicate_of'] or '-':<8} {flags}")
    print(f"rules {s.rules.version} (sha256 {s.rules.sha256}) from {s.rules.path}")
    print(f"wrote {s.out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
