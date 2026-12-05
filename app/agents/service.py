"""What the API calls for every chat message: guardrails in, coordinator, guardrails out, session store."""
from __future__ import annotations

import logging

from app import identity, session_store
from app.config import get_settings
from app.guardrails import looks_like_injection, redact_pii
from app.trace import emit

log = logging.getLogger("shop.service")


class AgentService:
    def __init__(self, coordinator=None) -> None:
        if coordinator is None:
            from app.agents.coordinator import LlmCoordinator, ScriptedCoordinator

            coordinator = LlmCoordinator() if get_settings().resolved_mode == "llm" else ScriptedCoordinator()
        self.coordinator = coordinator
        self.mode = coordinator.mode

    async def handle(self, principal: identity.Identity, session_id: str, text: str) -> dict:
        ident = identity.sign(principal.customer_id, session_id, principal.scopes)  # bind identity to this session
        text = text.strip()[: get_settings().max_message_chars]
        clean, pii = redact_pii(text)
        await emit(session_id, "user", "user", clean, {"customer_id": ident.customer_id})
        await session_store.add_message(session_id, ident.customer_id, "user", clean)
        if pii:
            await emit(session_id, "pii_redaction", "guardrail", f"redacted {', '.join(pii)} before any model")
        if looks_like_injection(clean):
            await emit(session_id, "guardrail", "guardrail", "possible prompt injection, request blocked")
            return await self._reply(ident, "I can help with your orders, billing and service requests.")
        try:
            reply = await self.coordinator.run(ident, clean)
        except Exception as exc:
            log.exception("coordinator failed")
            await emit(session_id, "coordinator", "error", f"{type(exc).__name__}: {exc}")
            reply = "Something went wrong on my side. Nothing was changed on your account."
        reply, leaked = redact_pii(reply)  # output side too: nothing unmasked leaves the system
        if leaked:
            await emit(session_id, "pii_redaction", "guardrail", f"masked {', '.join(leaked)} in the reply")
        return await self._reply(ident, reply)

    async def _reply(self, ident: identity.Identity, reply: str) -> dict:
        await emit(ident.session_id, "coordinator", "message", reply)
        await session_store.add_message(ident.session_id, ident.customer_id, "assistant", reply, "coordinator")
        return {"session_id": ident.session_id, "reply": reply, "mode": self.mode}
