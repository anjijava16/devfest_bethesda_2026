"""Knowledge MCP server: RAG search over the built-in store policies and over documents people
uploaded through the ingestion service (Qdrant or Postgres/pgvector)."""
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

mcp = FastMCP("knowledge-mcp", instructions="Search DemoShop's policy documents and any uploaded document indexes.", lifespan=lifespan)


@mcp.tool
async def search_policies(query: str, k: int = 3) -> dict:
    """Find the policy passages that answer a question. Returns title, text and a relevance score."""
    caller("knowledge:read")
    hits = await (await get_store()).search(query, k=min(k, 5))
    return {"backend": get_settings().rag_backend, "hits": hits}


@mcp.tool
async def list_indexes() -> dict:
    """The document indexes people have uploaded to, besides the built-in store policies."""
    caller("knowledge:read")
    from app.ingest.service import all_indexes

    return {"indexes": sorted(await all_indexes())}


@mcp.tool
async def search_documents(query: str, index: str = "", k: int = 3) -> dict:
    """Search uploaded documents. index: one index name, or empty to search every uploaded index.
    Returns filename, index, page, text and a relevance score."""
    caller("knowledge:read")
    from app.ingest import index as vx
    from app.ingest.service import all_indexes

    names = [index] if index else await all_indexes()
    names = [n for n in names if vx.valid_index(n)]
    return {"backend": get_settings().rag_backend, "indexes": names,
            "hits": await vx.search(names, query, k=min(k, 5))}


def build_app():
    return http_app(mcp)
