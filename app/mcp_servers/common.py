"""Shared bits for the four MCP servers: service auth on the transport, identity + scope check per tool."""
from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app import identity
from app.config import get_settings
from app.guardrails import mask_number  # noqa: F401  (re-exported for the servers)


class ServiceAuth(BaseHTTPMiddleware):
    """Only our own services may call an MCP server. Prod: Cloud Run IAM / mTLS instead of a shared token."""

    async def dispatch(self, request, call_next):
        token = get_settings().service_token
        if request.url.path == "/health":  # liveness probes carry no token
            return await call_next(request)
        if token and request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def caller(scope: str) -> identity.Identity:
    """Whose data is this call about? Read from the signed x-identity header, never from tool arguments."""
    ident = identity.from_header(get_http_request().headers.get(identity.HEADER))
    if not ident.has(scope):
        raise PermissionError(f"scope {scope} required")
    return ident


def http_app(mcp: FastMCP):
    return mcp.http_app(path="/mcp", stateless_http=True, json_response=True, middleware=[Middleware(ServiceAuth)])


async def init_data() -> None:
    from app.db import init_db

    await init_db(seed=True)
