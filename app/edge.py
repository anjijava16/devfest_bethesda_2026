"""Edge layer, in-app. In production the heavy lifting sits in front of the app:
Cloud Armor (WAF rules, DDoS protection) -> API Gateway / Apigee or a load balancer -> this service.
These middlewares are the last line, and what you get on a laptop."""
from __future__ import annotations

import re
import uuid

from fastapi import Header, HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app import cache, identity
from app.config import get_settings


UPLOAD_PATH = re.compile(r"^/api/indexes/[a-z0-9_-]+/files$")


class EdgeMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        size = int(request.headers.get("content-length") or 0)
        upload = request.method == "POST" and UPLOAD_PATH.match(request.url.path)
        limit = get_settings().ingest_max_bytes if upload else get_settings().max_body_bytes
        if size > limit:
            return JSONResponse({"error": "request too large"}, status_code=413)
        if request.url.path.startswith("/api/") and request.method == "POST":
            who = request.client.host if request.client else "unknown"
            if not await cache.allow_request(f"ip:{who}", get_settings().rate_limit_per_minute * 3):
                return JSONResponse({"error": "rate limit"}, status_code=429)
        resp = await call_next(request)
        resp.headers.update({
            "x-request-id": rid, "x-content-type-options": "nosniff", "x-frame-options": "DENY",
            "referrer-policy": "no-referrer",
            "content-security-policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:",
        })
        return resp


def principal(authorization: str | None = Header(default=None)) -> identity.Identity:
    """Authentication: verify the bearer token your identity provider issued."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    try:
        return identity.read_token(authorization.split(" ", 1)[1])
    except PermissionError as exc:
        raise HTTPException(401, str(exc)) from exc


def reviewer(authorization: str | None = Header(default=None)) -> identity.Identity:
    ident = principal(authorization)
    if not ident.has("ops:review"):
        raise HTTPException(403, "reviewer role required")
    return ident
