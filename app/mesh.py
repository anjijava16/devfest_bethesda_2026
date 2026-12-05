"""Service registry for the 9 services (4 MCP, 4 A2A agents, ingestion) behind the coordinator.

Each service is reachable one of two ways, decided per service:
  * <NAME>_URL set (e.g. BILLING_AGENT_URL=https://billing-agent-xyz.run.app) -> real network call
  * not set -> the service's ASGI app runs inside this process and we talk to it over httpx's
    ASGI transport. Same protocol bytes, no port. That's how `make dev` and the tests run.
"""
from __future__ import annotations

import importlib
import logging
from contextlib import AsyncExitStack
from typing import Any, Callable

import httpx

from app.config import get_settings

log = logging.getLogger("shop.mesh")

# name -> (factory "module:function", local port, path prefix)
SERVICES: dict[str, tuple[str, int, str]] = {
    "billing-mcp": ("app.mcp_servers.billing:build_app", 8101, "/mcp"),
    "orders-mcp": ("app.mcp_servers.orders:build_app", 8102, "/mcp"),
    "service-mcp": ("app.mcp_servers.service:build_app", 8103, "/mcp"),
    "knowledge-mcp": ("app.mcp_servers.knowledge:build_app", 8104, "/mcp"),
    "billing-agent": ("app.agents.specialists:build_billing_app", 8201, ""),
    "orders-agent": ("app.agents.specialists:build_orders_app", 8202, ""),
    "service-agent": ("app.agents.specialists:build_service_app", 8203, ""),
    "knowledge-agent": ("app.agents.specialists:build_knowledge_app", 8204, ""),
    "ingest": ("app.ingest.service:build_app", 8300, ""),
}
AGENTS = ["billing-agent", "orders-agent", "service-agent", "knowledge-agent"]


def factory(name: str) -> Callable[[], Any]:
    module, fn = SERVICES[name][0].split(":")
    return getattr(importlib.import_module(module), fn)


class Mesh:
    def __init__(self) -> None:
        self._apps: dict[str, Any] = {}
        self._stack: AsyncExitStack | None = None

    def is_remote(self, name: str) -> bool:
        return bool(get_settings().service_url(name))

    def base_url(self, name: str) -> str:
        return get_settings().service_url(name) or f"http://127.0.0.1:{SERVICES[name][1]}"

    def url(self, name: str) -> str:
        return self.base_url(name) + SERVICES[name][2]

    async def _local_app(self, name: str):
        if name not in self._apps:
            if self._stack is None:
                self._stack = AsyncExitStack()
            app = factory(name)()
            await self._stack.enter_async_context(app.router.lifespan_context(app))
            self._apps[name] = app
            log.info("in-process service started: %s", name)
        return self._apps[name]

    async def start(self, names: list[str]) -> None:
        """Start the local ones, MCP servers before the agents that call them."""
        for name in sorted(names, key=lambda n: SERVICES[n][1]):
            if not self.is_remote(name):
                await self._local_app(name)

    async def stop(self) -> None:
        if self._stack:
            await self._stack.aclose()
        self._apps.clear()
        self._stack = None

    def client(self, name: str, headers: dict[str, str] | None = None, timeout: float = 30.0) -> httpx.AsyncClient:
        h = {"authorization": f"Bearer {get_settings().service_token}", **(headers or {})}
        if self.is_remote(name):
            return httpx.AsyncClient(base_url=self.base_url(name), headers=h, timeout=timeout)
        if name not in self._apps:
            raise RuntimeError(f"{name} is not started in this process; call mesh.start() first")
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self._apps[name]),
                                 base_url=self.base_url(name), headers=h, timeout=timeout)

    def httpx_factory(self, name: str):
        """For MCP clients (fastmcp and ADK's McpToolset), which build their own httpx client."""
        def make(headers: dict[str, str] | None = None, timeout: Any = None, auth: Any = None, **_: Any):
            c = self.client(name, headers=headers)
            if timeout is not None:
                c.timeout = timeout if isinstance(timeout, httpx.Timeout) else httpx.Timeout(timeout)
            if auth is not None:
                c.auth = auth
            return c
        return make


mesh = Mesh()
