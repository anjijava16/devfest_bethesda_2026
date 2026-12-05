"""Service MCP server: change of address, return labels, identity verification, request status."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastmcp import FastMCP

from app.db import Customer, session_scope
from app.domain import actions
from app.mcp_servers.common import caller, http_app, init_data


@asynccontextmanager
async def lifespan(_):
    await init_data()
    yield

mcp = FastMCP("service-mcp", instructions="Customer service requests. Every change is a request that store "
              "policy or a specialist approves.", lifespan=lifespan)


@mcp.tool
async def get_profile() -> dict:
    """The customer's name, address on file and identity verification status."""
    who = caller("service:write")
    async with session_scope() as s:
        c = await s.get(Customer, who.customer_id)
    return {"name": c.name, "address": c.address, "verification_status": c.verification_status}


@mcp.tool
async def request_address_change(new_address: str) -> dict:
    """Ask to change the mailing address. A specialist verifies it before it takes effect."""
    who = caller("service:write")
    return await actions.request_address_change(who.session_id, who.customer_id, new_address)


@mcp.tool
async def request_return_label(order_id: str = "") -> dict:
    """Email a prepaid return label for an order."""
    who = caller("service:write")
    return await actions.request_return_label(who.session_id, who.customer_id, order_id)


@mcp.tool
async def submit_id_verification(document_type: str) -> dict:
    """Submit an identity document for verification: passport, drivers_license, state_id or utility_bill."""
    who = caller("service:write")
    return await actions.submit_id_verification(who.session_id, who.customer_id, document_type)


@mcp.tool
async def list_service_requests(limit: int = 5) -> list[dict]:
    """The customer's recent requests and their status."""
    who = caller("service:write")
    return await actions.list_requests(who.customer_id, limit)


def build_app():
    return http_app(mcp)
