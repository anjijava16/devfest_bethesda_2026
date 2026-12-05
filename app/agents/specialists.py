"""The four specialist agents. Each one is its own A2A service with its own MCP server.

  billing_agent       -> billing-mcp       store credit, charges, charge refund requests
  orders_agent        -> orders-mcp        order history, details, invoices
  service_agent       -> service-mcp       address change, return labels, identity verification, status
  knowledge_agent     -> knowledge-mcp     RAG over policy documents (Qdrant or pgvector)

Two builds of each, same A2A contract:
  scripted (no model key): a BaseAgent that maps intents to MCP calls
  llm: an ADK LlmAgent whose McpToolset sends the caller's identity as a header on every tool call
Both read a signed envelope: {"identity": {...}, "intent": "...", "args": {...}, "request": "..."}
"""
from __future__ import annotations

import json
import re
from typing import Any, AsyncGenerator, Awaitable, Callable

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from google.adk.a2a.utils.agent_to_a2a import to_a2a
from google.adk.agents import BaseAgent, LlmAgent
from google.adk.events import Event
from google.genai import types
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app import identity
from app.agents import llm_common
from app.config import get_settings
from app.mesh import SERVICES, mesh
from app.trace import span

MODEL_OVERRIDE: Any = None  # tests put a fake model here

SPECS: dict[str, dict[str, str]] = {
    "billing_agent": {
        "mcp": "billing-mcp",
        "description": "Billing specialist: store credit and gift card balances, charges on orders (shipping, "
                       "restocking) and courtesy charge refund requests. Send what the customer asked in plain words.",
        "instruction": "You handle store credit, charges and charge refunds using your MCP tools. To refund, find the "
                       "charge with list_charges, then call request_charge_refund. Report the status the tool "
                       "returns, exactly.",
    },
    "orders_agent": {
        "mcp": "orders-mcp",
        "description": "Orders specialist: recent orders, details of one order, and monthly invoice requests.",
        "instruction": "You answer questions about orders with your MCP tools and request invoices. "
                       "Quote dates, items and amounts from tool results only.",
    },
    "service_agent": {
        "mcp": "service-mcp",
        "description": "Service specialist: change of address, prepaid return labels, identity verification "
                       "documents, and the status of service requests.",
        "instruction": "You file service requests with your MCP tools. Every change is a request: tell the "
                       "customer the status and reason the tool returns. Never claim a change is done if it "
                       "is pending_approval.",
    },
    "knowledge_agent": {
        "mcp": "knowledge-mcp",
        "description": "Knowledge specialist: answers questions about DemoShop policies and how things work "
                       "(shipping, charges and refunds, returns, invoices, address changes, identity verification, "
                       "store credit, security), and about any documents uploaded to the store's document indexes, with sources.",
        "instruction": "Answer only from tool results. Use search_policies for store policy questions and "
                       "search_documents for anything in uploaded files (list_indexes shows what exists); when "
                       "unsure, call both. Cite the document title or file name in brackets. If the results "
                       "don't answer the question, say so.",
    },
}


# ----------------------------------------------------------------- envelope ---
def read_envelope(text: str) -> tuple[dict[str, Any], identity.Identity]:
    start, end = text.index("{"), text.rindex("}") + 1
    env = json.loads(text[start:end])
    return env, identity.verify(env.get("identity"))


def _content(obj: dict) -> types.Content:
    return types.Content(role="model", parts=[types.Part(text=json.dumps(obj, default=str))])


def mcp_client(service: str, ident: identity.Identity) -> Client:
    transport = StreamableHttpTransport(mesh.url(service), headers={identity.HEADER: identity.to_header(ident)},
                                        httpx_client_factory=mesh.httpx_factory(service))
    return Client(transport)


def _data(result) -> Any:
    if result.data is not None:
        return result.data
    sc = result.structured_content or {}
    return sc.get("result", sc)


def money(x: float) -> str:
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


# ----------------------------------------------------------------- scripted ---
Call = Callable[[str, dict], Awaitable[Any]]


async def h_billing(intent: str, args: dict, call: Call) -> dict:
    if intent == "credit":
        wallets = await call("get_store_credit", {})
        parts = [f"{w['kind'].replace('_', ' ')} {w['number']}: {money(w['balance'])}" for w in wallets]
        return {"answer": "Your balances: " + "; ".join(parts) + ".", "data": wallets}
    charges = await call("list_charges", {})
    if intent == "charges":
        if not charges:
            return {"answer": "There are no open charges on your orders.", "data": []}
        lines = [f"{c['charge_id']}: {c['description']} {money(c['amount'])} on {c['order_id']}, {c['days_ago']} days ago"
                 for c in charges]
        return {"answer": "Open charges: " + "; ".join(lines) + ".", "data": charges}
    # refund
    if args.get("charge_id"):
        charge = next((c for c in charges if c["charge_id"] == args["charge_id"]), None)
    elif args.get("charge_type"):
        charge = next((c for c in charges if c["charge_type"] == args["charge_type"]), None)
    else:
        charge = charges[0] if charges else None
    if not charge:  # never fall back to refunding a different charge than the one asked about
        what = args.get("charge_id") or (args.get("charge_type") or "").replace("_", " ") or "open"
        return {"answer": f"I couldn't find an open {what} charge to refund; it may already be refunded.", "data": None}
    res = await call("request_charge_refund", {"charge_id": charge["charge_id"]})
    status = res.get("status")
    lead = {"auto_approved": f"Done: the {money(charge['amount'])} {charge['description'].lower()} charge is refunded",
            "pending_approval": f"Your {money(charge['amount'])} refund request is with a specialist",
            "denied": f"I can't refund the {money(charge['amount'])} {charge['description'].lower()} charge"}.get(
        status, f"Refund request status: {status}")
    return {"answer": f"{lead} ({res.get('request_id', '')}). {res.get('reason', '')}".strip(), "data": res}


async def h_orders(intent: str, args: dict, call: Call) -> dict:
    if intent == "detail":
        o = await call("get_order", {"order_id": args.get("order_id", "")})
        if "error" in o:
            return {"answer": "I couldn't find that order on your account.", "data": o}
        return {"answer": f"{o['order_id']} on {o['date']}: {o['item']}, {money(o['amount'])}, {o['status']}.",
                "data": o}
    if intent == "invoice":
        r = await call("request_invoice", {"month": args.get("month", "")})
        return {"answer": f"{r['reason']} ({r['request_id']})", "data": r}
    rows = await call("list_orders", {"limit": args.get("limit", 5), "category": args.get("category", "")})
    if not rows:
        return {"answer": "No matching orders.", "data": []}
    lines = [f"{o['date']} {o['item']} {money(o['amount'])} ({o['status']})" for o in rows]
    return {"answer": "Recent orders: " + "; ".join(lines) + ".", "data": rows}


async def h_service(intent: str, args: dict, call: Call) -> dict:
    if intent == "status":
        rows = await call("list_service_requests", {"limit": 5})
        if not rows:
            return {"answer": "You have no service requests yet.", "data": []}
        lines = [f"{r['request_id']} {r['kind'].replace('_', ' ')}: {r['status'].replace('_', ' ')}" for r in rows]
        return {"answer": "Your requests: " + "; ".join(lines) + ".", "data": rows}
    tool, targs = {
        "address": ("request_address_change", {"new_address": args.get("new_address", "")}),
        "return_label": ("request_return_label", {"order_id": args.get("order_id", "")}),
        "verify": ("submit_id_verification", {"document_type": args.get("document_type", "")}),
    }[intent]
    r = await call(tool, targs)
    label = {"address": "address change", "return_label": "return label", "verify": "identity document"}[intent]
    status = r["status"].replace("_", " ")
    return {"answer": f"Your {label} request {r['request_id']} is {status}. {r['reason']}", "data": r}


async def h_knowledge(intent: str, args: dict, call: Call) -> dict:
    """Built-in policies and uploaded documents are searched side by side; the best passage wins."""
    query = args.get("query", "")
    res = await call("search_policies", {"query": query, "k": 3})
    hits = [{**h, "source": "policies"} for h in res.get("hits", [])]
    try:
        docs = await call("search_documents", {"query": query, "k": 3})
        hits += [{**h, "source": f"index:{h['index']}"} for h in docs.get("hits", [])]
    except Exception:  # no uploads yet, or the tool is unavailable: policies alone still answer
        docs = {}
    hits = sorted((h for h in hits if h["score"] >= 0.08), key=lambda h: h["score"], reverse=True)[:3]
    if not hits:
        return {"answer": "I couldn't find that in our policy documents or the uploaded files.", "data": res}
    top = hits[0]
    body = "\n".join(line for line in top["text"].splitlines() if not line.lstrip().startswith("#"))
    sentences = re.split(r"(?<=[.!?])\s+", body.strip())
    cite = top["title"] if top["source"] == "policies" else f"{top['filename']} · {top['index']}" + (
        f" p.{top['page']}" if top.get("page") else "")
    return {"answer": " ".join(sentences[:2]) + f" [{cite}]",
            "data": {"sources": [{"title": h.get("filename") or h["title"], "source": h["source"],
                                  "score": h["score"]} for h in hits],
                     "backend": res.get("backend"), "indexes": docs.get("indexes", [])}}


HANDLERS = {"billing_agent": h_billing, "orders_agent": h_orders,
            "service_agent": h_service, "knowledge_agent": h_knowledge}


class ScriptedSpecialist(BaseAgent):
    mcp_service: str
    handler_key: str

    async def _run_async_impl(self, ctx) -> AsyncGenerator[Event, None]:
        text = " ".join(p.text or "" for p in (ctx.user_content.parts if ctx.user_content else []))
        try:
            env, ident = read_envelope(text)
        except Exception as exc:
            yield Event(author=self.name, invocation_id=ctx.invocation_id,
                        content=_content({"agent": self.name, "answer": f"Request refused: {exc}", "data": None}))
            return
        sid = ident.session_id
        async with mcp_client(self.mcp_service, ident) as client:
            async def call(tool: str, targs: dict) -> Any:
                async with span(sid, self.name, "tool_call", "tool_result", f"MCP {tool}", targs) as box:
                    out = _data(await client.call_tool(tool, targs))
                    box["payload"] = out if isinstance(out, dict) else {"result": out}
                    box["summary"] = f"{tool} -> " + (out.get("status", "ok") if isinstance(out, dict)
                                                       else f"{len(out)} rows")
                return out
            try:
                result = await HANDLERS[self.handler_key](env.get("intent", ""), env.get("args", {}), call)
            except Exception as exc:  # a tool refused (scope) or failed: say so, don't crash the mesh
                result = {"answer": f"I couldn't complete that: {exc}", "data": None}
        yield Event(author=self.name, invocation_id=ctx.invocation_id,
                    content=_content({"agent": self.name, **result}))


# ----------------------------------------------------------------- llm --------
def build_llm_specialist(name: str, model: Any) -> LlmAgent:
    from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams

    spec = SPECS[name]
    svc = spec["mcp"]

    async def envelope_to_state(callback_context):
        text = " ".join(p.text or "" for p in (callback_context.user_content.parts or []))
        try:
            env, ident = read_envelope(text)
        except Exception as exc:
            return types.Content(role="model", parts=[types.Part(text=json.dumps(
                {"agent": name, "answer": f"Request refused: {exc}"}))])
        callback_context.state["identity_header"] = identity.to_header(ident)
        callback_context.state["app_session_id"] = ident.session_id
        callback_context.state["customer_request"] = env.get("request", "")
        return None

    def headers(readonly_context) -> dict[str, str]:
        return {identity.HEADER: readonly_context.state.get("identity_header", "")}

    return LlmAgent(
        name=name, model=model, description=spec["description"],
        instruction=spec["instruction"] + " The customer's request: {customer_request}",
        generate_content_config=types.GenerateContentConfig(temperature=0.1),
        tools=[McpToolset(connection_params=StreamableHTTPConnectionParams(
            url=mesh.url(svc), headers={"authorization": f"Bearer {get_settings().service_token}"},
            httpx_client_factory=mesh.httpx_factory(svc)), header_provider=headers)],
        before_agent_callback=envelope_to_state, **llm_common.callbacks(),
    )


# ----------------------------------------------------------------- A2A apps ---
class ServiceAuth(BaseHTTPMiddleware):
    """Agent Card is public (discovery); the RPC endpoint needs our service token."""

    async def dispatch(self, request, call_next):
        token = get_settings().service_token
        if request.url.path.startswith("/.well-known/") or not token:
            return await call_next(request)
        if request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def build_agent(name: str) -> BaseAgent:
    spec = SPECS[name]
    if get_settings().resolved_mode == "llm" or MODEL_OVERRIDE is not None:
        return build_llm_specialist(name, MODEL_OVERRIDE or llm_common.model())
    return ScriptedSpecialist(name=name, description=spec["description"], mcp_service=spec["mcp"],
                              handler_key=name)


def _app(service: str):
    from contextlib import asynccontextmanager

    name = service.replace("-", "_")
    agent = build_agent(name)

    @asynccontextmanager
    async def lifespan(_app):
        from app.db import init_db

        await init_db(seed=True)
        await mesh.start([SPECS[name]["mcp"]])  # its MCP server, if that runs in this process
        yield

    app = to_a2a(agent, host="127.0.0.1", port=SERVICES[service][1], lifespan=lifespan)
    app.add_middleware(ServiceAuth)
    return app


def build_billing_app():
    return _app("billing-agent")


def build_orders_app():
    return _app("orders-agent")


def build_service_app():
    return _app("service-agent")


def build_knowledge_app():
    return _app("knowledge-agent")
