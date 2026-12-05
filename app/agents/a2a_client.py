"""Calling a specialist over A2A: fetch its Agent Card, pin the endpoint, wrap it as an ADK RemoteA2aAgent."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from google.protobuf.json_format import ParseDict

from app.mesh import mesh

log = logging.getLogger("shop.a2a")
CARD_PATH = "/.well-known/agent-card.json"
CARD_WAIT_S = 90


class AgentClient:
    def __init__(self, service: str) -> None:
        self.service = service                       # e.g. billing-agent
        self.name = service.replace("-", "_")        # e.g. billing_agent
        self.http = None
        self.card = None
        self.card_json: dict[str, Any] = {}

    async def start(self) -> None:
        from a2a.types import AgentCard

        import httpx

        self.http = mesh.client(self.service, timeout=60)
        # In compose the agents boot alongside us, so the first few fetches can hit a closed port.
        # Keep trying for about a minute and a half before giving up.
        delay, waited = 0.5, 0.0
        while True:
            try:
                resp = await self.http.get(CARD_PATH)
                resp.raise_for_status()
                break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.HTTPStatusError) as exc:
                if waited >= CARD_WAIT_S:
                    raise RuntimeError(f"{self.service} never served its agent card: {exc}") from exc
                logging.getLogger("shop").info("waiting for %s (%s)", self.service, type(exc).__name__)
                await asyncio.sleep(delay)
                waited += delay
                delay = min(delay * 2, 5)
        card = resp.json()
        base = mesh.base_url(self.service)
        for iface in card.get("supportedInterfaces", []):   # pin: RPC goes where WE configured
            iface["url"] = base
        if "url" in card:
            card["url"] = base
        self.card_json = card
        self.card = ParseDict(card, AgentCard(), ignore_unknown_fields=True)

    async def stop(self) -> None:
        if self.http:
            await self.http.aclose()

    def remote_agent(self) -> RemoteA2aAgent:
        return RemoteA2aAgent(name=self.name, description=self.card_json.get("description", ""),
                              agent_card=self.card, httpx_client=self.http)

    async def send(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """One A2A message with a JSON envelope; returns the specialist's JSON answer."""
        runner = Runner(app_name="coordinator-a2a", agent=self.remote_agent(),
                        session_service=InMemorySessionService(), auto_create_session=True)
        msg = types.Content(role="user", parts=[types.Part(text=json.dumps(envelope))])
        text = ""
        async for ev in runner.run_async(user_id=envelope["identity"]["customer_id"],
                                         session_id=f"{envelope['identity']['session_id']}-{self.name}",
                                         new_message=msg):
            if ev.content and ev.content.parts:
                text = "".join(p.text or "" for p in ev.content.parts) or text
        try:
            return json.loads(text)
        except ValueError:
            return {"agent": self.name, "answer": text or "No answer from the specialist.", "data": None}


clients: dict[str, AgentClient] = {}


async def start_clients(services: list[str]) -> None:
    started = [AgentClient(svc) for svc in services]
    await asyncio.gather(*(c.start() for c in started))
    clients.update({c.service: c for c in started})


async def stop_clients() -> None:
    for c in clients.values():
        await c.stop()
    clients.clear()
