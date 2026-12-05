"""Calling a specialist over A2A: fetch its Agent Card, pin the endpoint, wrap it as an ADK RemoteA2aAgent."""
from __future__ import annotations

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


class AgentClient:
    def __init__(self, service: str) -> None:
        self.service = service                       # e.g. billing-agent
        self.name = service.replace("-", "_")        # e.g. billing_agent
        self.http = None
        self.card = None
        self.card_json: dict[str, Any] = {}

    async def start(self) -> None:
        from a2a.types import AgentCard

        self.http = mesh.client(self.service, timeout=60)
        resp = await self.http.get(CARD_PATH)
        resp.raise_for_status()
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
    for svc in services:
        c = AgentClient(svc)
        await c.start()
        clients[svc] = c


async def stop_clients() -> None:
    for c in clients.values():
        await c.stop()
    clients.clear()
