"""FastAPI: the API, the coordinator (root agent) and the UI.

    uvicorn app.main:app --reload      # everything in one process
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select

from app import authz, cache, identity, observability, session_store
from app.agents.a2a_client import start_clients, stop_clients
from app.agents.service import AgentService
from app.config import get_settings
from app.db import AuditEvent, Customer, ServiceRequest, init_db, session_scope
from app.domain import actions
from app.edge import EdgeMiddleware, principal, reviewer
from app.mesh import AGENTS, SERVICES, mesh

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
for noisy in ("google_adk", "httpx", "mcp", "fastmcp", "a2a"):
    logging.getLogger(noisy).setLevel(logging.ERROR)
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db(seed=True)
    await mesh.start(list(SERVICES))       # only the services without a *_URL start here
    await start_clients(AGENTS)            # fetch + pin the 4 Agent Cards
    app.state.agents = AgentService()
    logging.getLogger("shop").info("ready: mode=%s remote=%s", app.state.agents.mode,
                                   [s for s in SERVICES if mesh.is_remote(s)] or "none (all in-process)")
    yield
    await stop_clients()
    await mesh.stop()


app = FastAPI(title="DemoShop multi-agent assistant", version="2.0.0", lifespan=lifespan)
app.add_middleware(EdgeMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=get_settings().allowed_origins.split(","),
                   allow_methods=["GET", "POST", "DELETE"], allow_headers=["authorization", "content-type"])
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class LoginIn(BaseModel):
    customer_id: str = Field(pattern=r"^(C-\d{4}|OPS)$")


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,64}$")


class ReviewIn(BaseModel):
    approve: bool
    note: str = ""


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/health")
async def health():
    from app.agents.a2a_client import clients

    return {"ok": True, "redis": bool(await cache.get_redis().ping()), "mode": app.state.agents.mode,
            "rag_backend": get_settings().rag_backend,
            "model": repr(get_settings().resolved_model) if app.state.agents.mode == "llm" else "none (scripted)",
            "agents": {s: c.card_json.get("name") for s, c in clients.items()},
            "remote": [s for s in SERVICES if mesh.is_remote(s)]}


@app.post("/api/login")
async def login(body: LoginIn):
    """Stand-in for your identity provider (OIDC in production). Returns a signed bearer token."""
    if body.customer_id == "OPS":
        scopes = ["ops:review", "knowledge:read", "knowledge:write"]
        return {"token": identity.issue_token("OPS", scopes), "scopes": scopes}
    scopes = authz.CUSTOMER_SCOPES.get(body.customer_id)
    if not scopes:
        raise HTTPException(404, "unknown customer")
    return {"token": identity.issue_token(body.customer_id, scopes), "scopes": scopes}


@app.get("/api/customers")
async def customers():
    async with session_scope() as s:
        rows = (await s.execute(select(Customer).order_by(Customer.id))).scalars().all()
    return [{"id": c.id, "name": c.name, "tier": c.tier, "tenure_months": c.tenure_months,
             "verification_status": c.verification_status} for c in rows]


@app.post("/api/chat")
async def chat(body: ChatIn, request: Request, who: identity.Identity = Depends(principal)):
    if not await cache.allow_request(f"cust:{who.customer_id}"):
        raise HTTPException(429, "too many messages, wait a minute")
    return await request.app.state.agents.handle(who, body.session_id or uuid.uuid4().hex, body.message)


@app.get("/api/sessions/{session_id}/stream")
async def stream(session_id: str, request: Request, last_id: str = "0-0"):
    """Server-Sent Events from the Redis trace stream. (EventSource can't send headers; the id is random.)"""
    async def gen():
        cursor = last_id
        while not await request.is_disconnected():
            try:
                events = await cache.trace_read(session_id, cursor)
            except (RedisTimeoutError, RedisConnectionError) as exc:
                # A blip on Redis should not kill the browser's stream; say so and try again.
                logging.getLogger("shop").warning("trace stream read failed (%s), retrying", exc)
                yield ": redis-retry\n\n"
                await asyncio.sleep(1)
                continue
            if not events:
                yield ": keep-alive\n\n"
                await asyncio.sleep(0.05)
                continue
            for entry_id, ev in events:
                cursor = entry_id
                yield f"id: {entry_id}\ndata: {json.dumps(ev)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/api/sessions/{session_id}/history")
async def history(session_id: str, who: identity.Identity = Depends(principal)):
    rows = await session_store.history(session_id)
    return {"messages": rows, "shared_state": await session_store.get_state(session_id)}


@app.get("/api/sessions/{session_id}/trace")
async def trace(session_id: str, who: identity.Identity = Depends(principal)):
    async with session_scope() as s:
        rows = (await s.execute(select(AuditEvent).where(AuditEvent.session_id == session_id)
                                .order_by(AuditEvent.id))).scalars().all()
    return [{"ts": e.ts.isoformat(), "agent": e.agent, "kind": e.kind, "summary": e.summary,
             "latency_ms": e.latency_ms, "payload": e.payload} for e in rows]


@app.get("/api/approvals")
async def approvals(status: str = "pending_approval", who: identity.Identity = Depends(reviewer)):
    async with session_scope() as s:
        q = (select(ServiceRequest, Customer.name).select_from(ServiceRequest)
             .join(Customer, Customer.id == ServiceRequest.customer_id).order_by(ServiceRequest.created_at.desc()))
        if status != "all":
            q = q.where(ServiceRequest.status == status)
        rows = (await s.execute(q.limit(50))).all()
    return [{"request_id": r.id, "customer": name, "kind": r.kind, "payload": r.payload, "amount": r.amount,
             "status": r.status, "reason": r.reason, "decided_by": r.decided_by,
             "created_at": r.created_at.isoformat()} for r, name in rows]


@app.post("/api/approvals/{request_id}")
async def review(request_id: str, body: ReviewIn, who: identity.Identity = Depends(reviewer)):
    result = await actions.review(request_id, "ops.reviewer", body.approve, body.note)
    if not result["ok"]:
        raise HTTPException(409, result["message"])
    return result


# ---- ingestion: the API checks who you are, the ingestion service does the work ----------------
async def to_ingest(request: Request, who: identity.Identity, path: str) -> Response:
    """Pass the request through to the ingestion service, with the caller's signed identity attached."""
    body = await request.body()
    headers = {identity.HEADER: identity.to_header(who)}
    if request.headers.get("content-type"):
        headers["content-type"] = request.headers["content-type"]
    async with mesh.client("ingest", timeout=300) as c:
        r = await c.request(request.method, path, params=dict(request.query_params), content=body, headers=headers)
    return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


@app.get("/api/indexes")
async def indexes(request: Request, who: identity.Identity = Depends(principal)):
    return await to_ingest(request, who, "/indexes")


@app.post("/api/indexes/{index}/files")
async def upload_files(index: str, request: Request, who: identity.Identity = Depends(principal)):
    return await to_ingest(request, who, f"/indexes/{index}/files")


@app.get("/api/indexes/{index}/files")
async def index_files(index: str, request: Request, who: identity.Identity = Depends(principal)):
    return await to_ingest(request, who, f"/indexes/{index}/files")


@app.get("/api/indexes/{index}/search")
async def index_search(index: str, request: Request, who: identity.Identity = Depends(principal)):
    return await to_ingest(request, who, f"/indexes/{index}/search")


@app.delete("/api/indexes/{index}/files/{file_id}")
async def delete_index_file(index: str, file_id: str, request: Request, who: identity.Identity = Depends(principal)):
    return await to_ingest(request, who, f"/indexes/{index}/files/{file_id}")


@app.delete("/api/indexes/{index}")
async def delete_index(index: str, request: Request, who: identity.Identity = Depends(principal)):
    return await to_ingest(request, who, f"/indexes/{index}")


@app.get("/api/metrics")
async def metrics():
    return {"mode": app.state.agents.mode, **(await observability.app_metrics()),
            "system": observability.system_snapshot(), "cost": await observability.cost_summary()}
