"""Authorisation: may this customer ask this agent to do this? Checked by the coordinator before any A2A call,
and again by the MCP server on every tool call (defence in depth)."""
from __future__ import annotations

from app.identity import Identity

RULES: dict[tuple[str, str], str] = {
    ("billing_agent", "credit"): "billing:read",
    ("billing_agent", "charges"): "billing:read",
    ("billing_agent", "refund"): "billing:refund",
    ("orders_agent", "*"): "orders:read",
    ("service_agent", "*"): "service:write",
    ("knowledge_agent", "*"): "knowledge:read",
}

# what each demo customer's token carries; your identity provider / entitlement service decides this in real life
CUSTOMER_SCOPES = {
    "C-1001": ["billing:read", "billing:refund", "orders:read", "service:write", "knowledge:read"],
    "C-1002": ["billing:read", "billing:refund", "orders:read", "service:write", "knowledge:read"],
    # new customer: can look and verify identity, can't ask for refunds yet
    "C-1003": ["billing:read", "orders:read", "service:write", "knowledge:read"],
}


def required_scope(agent: str, intent: str) -> str:
    return RULES.get((agent, intent)) or RULES.get((agent, "*")) or "deny"


def check(ident: Identity, agent: str, intent: str) -> tuple[bool, str]:
    scope = required_scope(agent, intent)
    return (ident.has(scope), scope)
