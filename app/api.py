"""HTTP API. Start: python -m uvicorn app.api:app --port 8000

X-Actor-Id stands in for real authentication (stub): it names a person in approvers.csv.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, Header, HTTPException, Request

from .config import load_settings
from .service import DecisionError, Service, dump_results


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.settings = load_settings()
    app.state.svc = Service(app.state.settings)
    yield
    app.state.svc.close()


app = FastAPI(title="Ridgeline Quote Approvals", lifespan=lifespan)


def svc(request: Request) -> Service:
    return request.app.state.svc


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/drafts/process")
def process(request: Request, body: dict | None = Body(default=None)):
    s = request.app.state.settings
    if body and "drafts" in body:
        return svc(request).process_drafts(body["drafts"])
    drafts = json.loads(s.drafts_path.read_text(encoding="utf-8"))["drafts"]
    results = svc(request).process_drafts(drafts)
    s.out_path.parent.mkdir(parents=True, exist_ok=True)
    s.out_path.write_text(dump_results(results) + "\n", encoding="utf-8")
    return results


@app.get("/quotes")
def quotes(request: Request):
    return [svc(request).quote(q["draft_id"]) for q in svc(request).store.list_quotes()]


@app.get("/quotes/{draft_id}")
def quote(draft_id: str, request: Request):
    q = svc(request).quote(draft_id)
    if q is None:
        raise HTTPException(404, f"unknown draft {draft_id}")
    return q


@app.post("/quotes/{draft_id}/decision")
def decision(draft_id: str, request: Request, body: dict = Body(...),
             x_actor_id: str | None = Header(default=None)):
    try:
        return svc(request).decide(draft_id, x_actor_id, body.get("decision"), body.get("comment"))
    except DecisionError as e:
        raise HTTPException(e.status_code, e.message)


@app.get("/rules")
def rules(request: Request):
    """Active approval rules: version label, file hash, when loaded, and the rules themselves."""
    svc(request).reload_rules_if_changed()
    return svc(request).rules_info()


@app.get("/audit")
def audit(request: Request, draft_id: str | None = None):
    return svc(request).store.audit_entries(draft_id)
