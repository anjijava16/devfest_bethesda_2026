"""Billing MCP server: store credit and gift card balances, charges on orders, and charge refund *requests*."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastmcp import FastMCP
from sqlalchemy import select

from app.db import Charge, Wallet, aware, session_scope, utcnow
from app.domain import actions
from app.mcp_servers.common import caller, http_app, init_data, mask_number


@asynccontextmanager
async def lifespan(_):
    await init_data()
    yield

mcp = FastMCP("billing-mcp", instructions="Store credit, gift cards, charges and refunds for the signed-in customer.",
              lifespan=lifespan)


@mcp.tool
async def get_store_credit() -> list[dict]:
    """Store credit and gift card balances, with masked gift card numbers."""
    who = caller("billing:read")
    async with session_scope() as s:
        rows = (await s.execute(select(Wallet).where(Wallet.customer_id == who.customer_id))).scalars().all()
    return [{"wallet_id": w.id, "kind": w.kind, "number": mask_number(w.number), "balance": w.balance}
            for w in rows]


@mcp.tool
async def list_charges(include_refunded: bool = False) -> list[dict]:
    """Extra charges on the customer's orders (shipping, restocking...), newest first: charge_id, charge_type,
    amount, order_id, status, days_ago."""
    who = caller("billing:read")
    async with session_scope() as s:
        q = select(Charge).where(Charge.customer_id == who.customer_id).order_by(Charge.posted_at.desc())
        if not include_refunded:
            q = q.where(Charge.status == "posted")
        rows = (await s.execute(q)).scalars().all()
    now = utcnow()
    return [{"charge_id": c.id, "charge_type": c.charge_type, "amount": c.amount, "description": c.description,
             "order_id": c.order_id, "status": c.status, "days_ago": (now - aware(c.posted_at)).days} for c in rows]


@mcp.tool
async def request_charge_refund(charge_id: str) -> dict:
    """Ask for a courtesy refund of one charge. Store policy decides: auto_approved, pending_approval or denied."""
    who = caller("billing:refund")
    return await actions.request_charge_refund(who.session_id, who.customer_id, charge_id)


def build_app():
    return http_app(mcp)
