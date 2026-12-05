"""Knowledge MCP server: RAG search over store policy documents (Qdrant or Postgres/pgvector)."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastmcp import FastMCP

from app.config import get_settings
from app.mcp_servers.common import caller, http_app, init_data
from app.rag.store import get_store


@asynccontextmanager
async def lifespan(_):
    await init_data()
    await get_store()  # build the index on startup, not on the first question
    yield

mcp = FastMCP("knowledge-mcp", instructions="Search DemoShop's policy documents.", lifespan=lifespan)


@mcp.tool
async def search_policies(query: str, k: int = 3) -> dict:
    """Find the policy passages that answer a question. Returns title, text and a relevance score."""
    caller("knowledge:read")
    hits = await (await get_store()).search(query, k=min(k, 5))
    return {"backend": get_settings().rag_backend, "hits": hits}


def build_app():
    return http_app(mcp)
