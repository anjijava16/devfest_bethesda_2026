"""Orders MCP server: order history, one order's details, invoice requests."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastmcp import FastMCP
from sqlalchemy import select

from app.db import Order, session_scope
from app.domain import actions
from app.mcp_servers.common import caller, http_app, init_data


@asynccontextmanager
async def lifespan(_):
    await init_data()
    yield

mcp = FastMCP("orders-mcp", instructions="Order history and invoices for the signed-in customer.", lifespan=lifespan)


def _row(o: Order) -> dict:
    return {"order_id": o.id, "date": o.placed_at.date().isoformat(), "item": o.item,
            "category": o.category, "amount": o.amount, "status": o.status}


@mcp.tool
async def list_orders(limit: int = 5, category: str = "") -> list[dict]:
    """Recent orders, newest first. Optionally filter by category (groceries, electronics, fitness...)."""
    who = caller("orders:read")
    async with session_scope() as s:
        q = select(Order).where(Order.customer_id == who.customer_id)
        if category:
            q = q.where(Order.category == category)
        rows = (await s.execute(q.order_by(Order.placed_at.desc()).limit(min(limit, 50)))).scalars().all()
    return [_row(o) for o in rows]


@mcp.tool
async def get_order(order_id: str) -> dict:
    """Full details of one order by id, for example O-9001."""
    who = caller("orders:read")
    async with session_scope() as s:
        o = await s.get(Order, order_id)
    if not o or o.customer_id != who.customer_id:
        return {"error": "order not found for this customer"}
    return _row(o)


@mcp.tool
async def request_invoice(month: str) -> dict:
    """Email the monthly invoice for a month like 2026-11 to the address on file."""
    who = caller("orders:read")
    return await actions.request_invoice(who.session_id, who.customer_id, month)


def build_app():
    return http_app(mcp)
