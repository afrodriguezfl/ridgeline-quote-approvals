"""Core: price drafts, check stock, flag lines for the specialist, route for approval, record everything.

Nothing here writes to SAP or to the reporting database. "approved" means ready to send; sending is
out of scope (stub), so no quote can reach a customer without the human approvals recorded here.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from . import reporting
from .config import Rules, RulesError, Settings, load_rules
from .reporting import ReportingDB
from .stock import StockClient
from .store import Store

SYSTEM = "system:quote-router"
CENT = Decimal("0.01")


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_HALF_UP)


def line_key(draft: dict) -> str:
    """Identity of a draft's lines for duplicate detection: part, quantity, unit; order ignored."""
    return json.dumps(sorted((l["part_number"], l["quantity"], l.get("unit", "")) for l in draft["lines"]))


class DecisionError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class Service:
    def __init__(self, settings: Settings, reset: bool = False, stock_client: StockClient | None = None):
        self.s = settings
        reporting.build(settings.data_dir, settings.reporting_db)
        self.rdb = ReportingDB(settings.reporting_db)
        self._check_roles(settings.rules)          # refuse to start on roles nobody holds
        self._rules: Rules = settings.rules
        self.store = Store(settings.state_db, reset=reset)
        self._custom_stock = stock_client is not None
        self.stock = stock_client or StockClient(settings.stock_url, self.rules.get("stock_api", {}))
        self.lock = threading.Lock()
        self.store.audit(SYSTEM, "rules_loaded", None, after=self._rules.meta())

    def close(self):
        self.rdb.close()
        self.store.close()

    # ------------------------------------------------------------------ rules (versioned, hot reload)
    @property
    def rules(self) -> dict:
        return self._rules.data

    def rules_info(self) -> dict:
        return {**self._rules.meta(), "rules": self._rules.data}

    def _check_roles(self, rules: Rules) -> None:
        missing = [r for r in [t["role"] for t in rules.data["tiers"]] + [rules.data["specialist"]["role"]]
                   if not self.rdb.approvers_with_role(r)]
        if missing:
            raise RulesError(f"{rules.path}: no person in approvers.csv has role(s) {sorted(set(missing))}")

    def reload_rules_if_changed(self) -> None:
        """Pick up a saved change to the rules file. A bad file is rejected and the current rules stay."""
        try:
            mtime = self._rules.path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime == self._rules.mtime:
            return
        before = self._rules.meta()
        try:
            new = load_rules(self._rules.path)
            self._check_roles(new)
        except RulesError as e:
            self._rules.mtime = mtime    # don't retry the same bad save on every call
            self.store.audit(SYSTEM, "rules_reload_rejected", None, before=before,
                             after={"error": str(e), "still_active": before["version"]})
            return
        self._rules = new
        if not self._custom_stock:
            self.stock = StockClient(self.s.stock_url, self.rules.get("stock_api", {}))
        self.store.audit(SYSTEM, "rules_reloaded", None, before=before, after=new.meta())

    @property
    def now(self) -> datetime:
        return self.s.now_override or datetime.fromisoformat(self.rules["default_now"])

    @property
    def today(self) -> date:
        return self.now.date()

    def _rules_ref(self) -> dict:
        return {"version": self._rules.version, "sha256": self._rules.sha256}

    # ------------------------------------------------------------------ processing
    def process_drafts(self, drafts: list[dict]) -> list[dict]:
        with self.lock:
            self.reload_rules_if_changed()
            return [self._process(d) for d in drafts]

    def _process(self, d: dict) -> dict:
        did = d["draft_id"]
        existing = self.store.get_quote(did)
        if existing:  # idempotent: same draft_id again returns the recorded result
            self.store.audit(SYSTEM, "draft_resubmitted_same_id", did, after={"result": "returned existing record"})
            return json.loads(existing["result_json"])

        self.store.audit(SYSTEM, "draft_received", did, after={
            "rfq_id": d["rfq_id"], "customer_id": d["customer_id"], "prepared_by": d.get("prepared_by"),
            "proposed_discount_pct": d["proposed_discount_pct"], "lines": len(d["lines"])})
        key = line_key(d)

        # Rule 11: duplicates (checked first, so no second approval request and no stock calls)
        created = datetime.fromisoformat(d["created_at"])
        window = timedelta(hours=self.rules["duplicates"]["window_hours"])
        for orig in self.store.find_original(d["rfq_id"], key, did):
            if abs(created - datetime.fromisoformat(orig["created_at"])) <= window:
                o = json.loads(orig["result_json"])
                result = {"draft_id": did, "status": "duplicate", "net_total": o["net_total"],
                          "effective_discount_pct": o["effective_discount_pct"], "approver_id": None,
                          "specialist_review_flags": [], "duplicate_of": orig["draft_id"]}
                self.store.save_quote(d, key, result, {"note": d.get("note"), "rules": self._rules_ref()}, "not_routed")
                self.store.audit(SYSTEM, "duplicate_detected", did, after={"duplicate_of": orig["draft_id"],
                                 "approval_request": "not created", "rules": self._rules_ref()})
                return result

        flags: list[dict] = []
        review = self.rules["review"]
        customer = self.rdb.customer(d["customer_id"])
        if customer is None:
            flags.append({"line": None, "reason": f"customer {d['customer_id']} not found in reporting database"})

        # Rule 10: reporting export freshness
        export_age = (self.now - self.rdb.exported_at()).total_seconds() / 3600
        if export_age > review["export_max_age_hours"]:
            flags.append({"line": None, "reason": f"reporting database export is {export_age:.1f} h old "
                                                  f"(limit {review['export_max_age_hours']} h); prices must be confirmed"})

        # Pricing (rules 3-6)
        disc = Decimal(str(d["proposed_discount_pct"])) / 100
        net_total = list_total = Decimal(0)
        lines_detail = []
        for ln in d["lines"]:
            n, pn, qty = ln["line"], ln["part_number"], Decimal(str(ln["quantity"]))
            # Rule 8: extraction confidence
            if ln.get("extraction_confidence", 1) < review["low_confidence_below"]:
                flags.append({"line": n, "reason": f"extraction confidence {ln['extraction_confidence']:.2f}"})
            p = self.rdb.product(pn)
            if p is None:
                flags.append({"line": n, "reason": f"part {pn} not found in reporting database; no price"})
                lines_detail.append({"line": n, "part_number": pn, "price_source": "none"})
                continue
            list_price = Decimal(p["list_price"])
            price, source = list_price, "list"
            for c in self.rdb.contracts(d["customer_id"], pn):
                vf, vt = date.fromisoformat(c["valid_from"]), date.fromisoformat(c["valid_to"])
                if vf <= self.today <= vt:
                    price, source = Decimal(c["contract_price"]), "contract"
                    break
            else:
                expired = [c for c in self.rdb.contracts(d["customer_id"], pn)
                           if date.fromisoformat(c["valid_to"]) < self.today]
                if expired and review.get("flag_expired_contract", True):
                    flags.append({"line": n, "reason": f"contract price expired {expired[0]['valid_to']}; list price used"})
                    source = "list (contract expired)"
            if p["status"] != "active":
                flags.append({"line": n, "reason": f"part is {p['status']}"
                              + (f"; replaced by {p['replaced_by']}" if p["replaced_by"] else "")})
            line_net = money(price * qty * (1 - disc))
            net_total += line_net
            list_total += list_price * qty
            lines_detail.append({"line": n, "part_number": pn, "quantity": ln["quantity"], "list_price": str(list_price),
                                 "unit_price": str(price), "price_source": source, "line_net": str(line_net)})

        net_total = money(net_total)
        eff = (1 - net_total / list_total) * 100 if list_total else Decimal(0)
        self.store.audit(SYSTEM, "priced", d["draft_id"], after={
            "net_total": str(net_total), "list_total": str(money(list_total)),
            "effective_discount_pct": str(eff.quantize(CENT, ROUND_HALF_UP)), "lines": lines_detail})

        # Rules 9-10: stock
        flags += self._stock_flags(d)

        # Routing (rule table + rule 7)
        status, approver_id, routing = self._route(eff, net_total, customer)
        flags += routing.pop("flags", [])
        flags.sort(key=lambda f: (f["line"] is None, f["line"] or 0))

        result = {"draft_id": did, "status": status, "net_total": float(net_total),
                  "effective_discount_pct": float(eff.quantize(CENT, ROUND_HALF_UP)), "approver_id": approver_id,
                  "specialist_review_flags": flags, "duplicate_of": None}
        self.store.save_quote(d, key, result, {"lines": lines_detail, "routing": routing, "rules": self._rules_ref()}, "pending_specialist")
        self.store.audit(SYSTEM, "routed", did, after={"status": status, "approver_id": approver_id, **routing, "rules": self._rules_ref()})
        if flags:
            self.store.audit(SYSTEM, "flagged_for_specialist", did, after={"flags": flags})
        # Stub: a real system would notify the specialist queue / approver (email, Teams).
        self.store.audit(SYSTEM, "approval_requested", did, after={"approval_state": "pending_specialist",
                                                                    "next_approver": approver_id})
        return result

    def _stock_flags(self, d: dict) -> list[dict]:
        flags = []
        res = self.stock.lookup([l["part_number"] for l in d["lines"]])
        self.store.audit(SYSTEM, "stock_checked", d["draft_id"], after={
            "ok": res.ok, "attempts": res.attempts, "errors": res.errors,
            "not_found": sorted(res.not_found)})
        if not res.ok:
            return [{"line": None, "reason": f"stock unavailable after {res.attempts} attempts; confirm stock manually"}]
        max_age = self.rules["review"]["stock_max_age_hours"]
        for ln in d["lines"]:
            n, pn = ln["line"], ln["part_number"]
            item = res.items.get(pn)
            if item is None:
                flags.append({"line": n, "reason": f"part {pn} not found in stock API"})
                continue
            if sum(item["warehouses"].values()) <= 0:
                flags.append({"line": n, "reason": "out of stock in all warehouses (backorder, substitute or remove)"})
            age = (self.now - datetime.fromisoformat(item["as_of"])).total_seconds() / 3600
            if age > max_age:
                flags.append({"line": n, "reason": f"stock reading is {age:.1f} h old (limit {max_age} h)"})
        return flags

    def _route(self, eff: Decimal, net_total: Decimal, customer):
        for tier in self.rules["tiers"]:
            hit = ("discount_over" in tier and eff > Decimal(str(tier["discount_over"]))) or \
                  ("net_total_at_least" in tier and net_total >= Decimal(str(tier["net_total_at_least"])))
            if not hit:
                continue
            region = customer["region"] if (tier.get("region_scoped") and customer) else None
            cands = self.rdb.approvers_with_role(tier["role"], region)
            if not cands:
                return "approver_required", None, {"tier": tier["name"], "flags": [
                    {"line": None, "reason": f"no {tier['role']} found for region {region}"}]}
            required = cands[0]
            a, seen = required, set()
            while self.rdb.is_out_of_office(a, self.today) and a["backup_approver_id"] and a["approver_id"] not in seen:
                seen.add(a["approver_id"])
                nxt = self.rdb.approver(a["backup_approver_id"])
                if nxt is None:
                    break
                a = nxt
            routing = {"tier": tier["name"], "required_approver": required["approver_id"],
                       "backup_applied": a["approver_id"] != required["approver_id"]}
            if self.rdb.is_out_of_office(a, self.today):
                routing["flags"] = [{"line": None, "reason": f"approver {a['approver_id']} out of office and no available backup"}]
            return "approver_required", a["approver_id"], routing
        return "specialist_only", None, {"tier": "specialist_only"}

    # ------------------------------------------------------------------ approvals
    def decide(self, draft_id: str, actor_id: str | None, decision: str, comment: str | None = None) -> dict:
        with self.lock:
            self.reload_rules_if_changed()
            q = self.store.get_quote(draft_id)
            if q is None:
                raise DecisionError(404, f"unknown draft {draft_id}")
            if decision not in ("approve", "reject"):
                raise DecisionError(422, "decision must be 'approve' or 'reject'")
            actor = self.rdb.approver(actor_id) if actor_id else None
            state = q["approval_state"]
            result = json.loads(q["result_json"])
            denied = None
            if q["status"] == "duplicate":
                denied = (409, f"{draft_id} is a duplicate of {result['duplicate_of']}; no approval request exists")
            elif state in ("approved", "rejected"):
                denied = (409, f"{draft_id} is already {state}")
            elif actor is None:
                denied = (403, f"unknown actor {actor_id!r}")
            elif state == "pending_specialist" and actor["role"] != self.rules["specialist"]["role"]:
                denied = (403, f"{actor_id} ({actor['role']}) cannot do the specialist review")
            elif state == "pending_approver" and actor_id != result["approver_id"]:
                denied = (403, f"{actor_id} is not the routed approver ({result['approver_id']})")
            if denied:
                self.store.audit(actor_id or "anonymous", "decision_refused", draft_id,
                                 before={"approval_state": state}, after={"decision": decision, "reason": denied[1]})
                raise DecisionError(*denied)
            if decision == "reject":
                new_state = "rejected"
            elif state == "pending_specialist" and result["status"] == "approver_required":
                new_state = "pending_approver"
            else:
                new_state = "approved"
            step = "specialist" if state == "pending_specialist" else "approver"
            self.store.add_approval(draft_id, step, actor_id, decision, comment)
            self.store.set_approval_state(draft_id, new_state)
            self.store.audit(actor_id, "approval_decision", draft_id, before={"approval_state": state},
                             after={"approval_state": new_state, "step": step, "decision": decision, "comment": comment,
                                    "rules_active": self._rules_ref(),
                                    "rules_at_routing": json.loads(q["detail_json"]).get("rules")})
            if new_state == "approved":
                # Stub: sending to the customer is out of scope; nothing is written to SAP.
                self.store.audit(SYSTEM, "ready_to_send", draft_id, after={"sent": False, "sap_write": False})
            return self.quote(draft_id)

    def quote(self, draft_id: str) -> dict | None:
        q = self.store.get_quote(draft_id)
        if q is None:
            return None
        return {**json.loads(q["result_json"]), "approval_state": q["approval_state"],
                "approvals": self.store.approvals(draft_id), "detail": json.loads(q["detail_json"])}


def dump_results(results: list[dict]) -> str:
    """JSON text with net_total and effective_discount_pct always shown with 2 decimals."""
    text = json.dumps(results, indent=2)
    return re.sub(r'("(?:net_total|effective_discount_pct)": )(-?\d+(?:\.\d+)?)',
                  lambda m: m.group(1) + f"{float(m.group(2)):.2f}", text)
