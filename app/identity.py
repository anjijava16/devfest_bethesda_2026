"""Identity that travels with every hop.

1. The edge verifies the user's bearer token (issued by your identity provider; /api/login stands in for it).
2. The coordinator wraps every A2A request in an *envelope* that carries a signed identity.
3. Specialists verify the signature, then send the identity to their MCP server as a header.
4. MCP tools read the customer from that header. The model never chooses whose data it reads.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import asdict, dataclass, field

from app.config import get_settings

ALL_SCOPES = ["billing:read", "billing:refund", "orders:read", "service:write", "knowledge:read"]


@dataclass
class Identity:
    customer_id: str
    session_id: str = ""
    scopes: list[str] = field(default_factory=list)
    exp: int = 0
    sig: str = ""

    def payload(self) -> str:
        return f"{self.customer_id}|{self.session_id}|{','.join(sorted(self.scopes))}|{self.exp}"

    def has(self, scope: str) -> bool:
        return scope in self.scopes

    def to_dict(self) -> dict:
        return asdict(self)


def _mac(text: str) -> str:
    key = get_settings().signing_key.encode()
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def sign(customer_id: str, session_id: str, scopes: list[str], ttl_s: int | None = None) -> Identity:
    ident = Identity(customer_id, session_id, sorted(scopes),
                     int(time.time()) + (ttl_s or get_settings().token_ttl_s))
    ident.sig = _mac(ident.payload())
    return ident


def verify(data: dict | Identity | None) -> Identity:
    if data is None:
        raise PermissionError("missing identity")
    ident = data if isinstance(data, Identity) else Identity(**{k: data.get(k) for k in
                                                               ("customer_id", "session_id", "scopes", "exp", "sig")})
    if not ident.sig or not hmac.compare_digest(ident.sig, _mac(ident.payload())):
        raise PermissionError("bad identity signature")
    if ident.exp < time.time():
        raise PermissionError("identity expired")
    return ident


# ---- user bearer tokens (what the browser holds) -------------------------------
def issue_token(customer_id: str, scopes: list[str]) -> str:
    ident = sign(customer_id, "", scopes)
    return base64.urlsafe_b64encode(json.dumps(ident.to_dict()).encode()).decode()


def read_token(token: str) -> Identity:
    try:
        data = json.loads(base64.urlsafe_b64decode(token.encode()))
    except Exception as exc:
        raise PermissionError("malformed token") from exc
    return verify(data)


# ---- header form, for MCP calls -------------------------------------------------
HEADER = "x-identity"


def to_header(ident: Identity) -> str:
    return base64.urlsafe_b64encode(json.dumps(ident.to_dict()).encode()).decode()


def from_header(value: str | None) -> Identity:
    if not value:
        raise PermissionError("missing x-identity header")
    return read_token(value)
