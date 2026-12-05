"""RAG: embeddings + a vector store, Qdrant or Postgres/pgvector. Same interface for both.

RAG_BACKEND=qdrant   QDRANT_URL empty -> Qdrant local mode in memory (or QDRANT_PATH on disk)
RAG_BACKEND=pgvector uses DATABASE_URL (Postgres with the vector extension)
"""
from __future__ import annotations

import hashlib
import math
import re
import uuid
from pathlib import Path
from typing import Protocol

from sqlalchemy import text

from app.config import get_settings

KNOWLEDGE_DIR = Path(__file__).resolve().parents[2] / "knowledge"
STOP = set("a an and are as at be by can for from has have i if in is it its my of on or our so the this to us we "
           "what when where which who will with you your do does how much many".split())


# ------------------------------------------------------------- embeddings -----
class HashingEmbedder:
    """Offline, deterministic: hashed unigrams + bigrams. Good enough for a small policy corpus and CI.
    Swap for a real model (EMBEDDING_MODEL=gemini-embedding-001) in production."""

    def __init__(self, dim: int) -> None:
        self.dim = dim

    def _tokens(self, text_: str) -> list[str]:
        words = [w for w in re.findall(r"[a-z0-9$]+", text_.lower()) if w not in STOP]
        stems = [w[:-1] if w.endswith("s") and len(w) > 3 else w for w in words]
        return stems + [f"{a}_{b}" for a, b in zip(stems, stems[1:])]

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for tok in self._tokens(t):
                h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
                v[h % self.dim] += 1.0 if (h >> 8) & 1 else -1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


class GeminiEmbedder:
    def __init__(self, model: str, dim: int) -> None:
        from google import genai

        self.client, self.model, self.dim = genai.Client(), model, dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        from google.genai import types

        res = self.client.models.embed_content(model=self.model, contents=texts,
                                               config=types.EmbedContentConfig(output_dimensionality=self.dim))
        return [e.values for e in res.embeddings]


class LiteLlmEmbedder:
    """OpenAI / Azure / any LiteLLM embedding route, e.g. EMBEDDING_MODEL=openai/text-embedding-3-small."""

    def __init__(self, model: str, dim: int) -> None:
        self.model, self.dim = model, dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        import litellm

        res = litellm.embedding(model=self.model, input=texts, dimensions=self.dim)
        return [d["embedding"] for d in res.data]


def get_embedder():
    s = get_settings()
    if s.embedding_model == "hashing":
        return HashingEmbedder(s.embedding_dim)
    if s.embedding_model.startswith("gemini"):
        return GeminiEmbedder(s.embedding_model, s.embedding_dim)
    return LiteLlmEmbedder(s.embedding_model, s.embedding_dim)


# ------------------------------------------------------------- chunking -------
def load_chunks() -> list[dict]:
    chunks = []
    for path in sorted(KNOWLEDGE_DIR.glob("*.md")):
        raw = path.read_text()
        title = raw.splitlines()[0].lstrip("# ").strip()
        for i, para in enumerate(p.strip() for p in raw.split("\n\n")[1:] if p.strip()):
            chunks.append({"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{path.name}#{i}")),
                           "doc": path.stem, "title": title, "text": para})
    return chunks


def doc_text(c: dict) -> str:
    """Title counted twice: short policy docs are mostly *about* their title."""
    return f"{c['title']}. {c['title']}. {c['text']}"


def rerank(query: str, hits: list[dict], k: int) -> list[dict]:
    """Hybrid step: blend vector score with plain keyword overlap. Cheap, and it fixes most misses."""
    q = set(HashingEmbedder(8)._tokens(query))
    for h in hits:
        words = set(HashingEmbedder(8)._tokens(f"{h['title']} {h['text']}"))
        h["keyword"] = round(len(q & words) / (len(q) or 1), 3)
        h["score"] = round(0.6 * h["score"] + 0.4 * h["keyword"], 3)
    return sorted(hits, key=lambda h: h["score"], reverse=True)[:k]


# ------------------------------------------------------------- stores ---------
class VectorStore(Protocol):
    async def ensure(self) -> int: ...
    async def search(self, query: str, k: int = 3) -> list[dict]: ...


_qdrant = None


def qdrant_client():
    """One client per process. In local mode (memory or a folder) that matters: two clients would be
    two separate databases, and the ingestion service and the knowledge MCP server must see the same one."""
    global _qdrant
    if _qdrant is None:
        from qdrant_client import AsyncQdrantClient

        s = get_settings()
        _qdrant = (AsyncQdrantClient(url=s.qdrant_url) if s.qdrant_url
                   else AsyncQdrantClient(path=s.qdrant_path) if s.qdrant_path
                   else AsyncQdrantClient(location=":memory:"))
    return _qdrant


class QdrantStore:
    COLLECTION = "store_policies"

    def __init__(self) -> None:
        from qdrant_client import AsyncQdrantClient

        self.client = qdrant_client()
        self.embedder = get_embedder()

    async def ensure(self) -> int:
        from qdrant_client import models

        if await self.client.collection_exists(self.COLLECTION):
            return (await self.client.count(self.COLLECTION)).count
        await self.client.create_collection(self.COLLECTION, vectors_config=models.VectorParams(
            size=self.embedder.dim, distance=models.Distance.COSINE))
        chunks = load_chunks()
        vectors = self.embedder.embed([doc_text(c) for c in chunks])
        await self.client.upsert(self.COLLECTION, points=[
            models.PointStruct(id=c["id"], vector=v, payload=c) for c, v in zip(chunks, vectors)])
        return len(chunks)

    async def search(self, query: str, k: int = 3) -> list[dict]:
        res = await self.client.query_points(self.COLLECTION, query=self.embedder.embed([query])[0], limit=k * 4)
        return rerank(query, [{"title": p.payload["title"], "doc": p.payload["doc"], "text": p.payload["text"],
                               "score": round(p.score, 3)} for p in res.points], k)


class PgVectorStore:
    def __init__(self) -> None:
        from app.db import get_engine

        self.engine, self.embedder = get_engine(), get_embedder()

    async def ensure(self) -> int:
        dim = self.embedder.dim
        async with self.engine.begin() as conn:
            await conn.execute(text("SELECT pg_advisory_xact_lock(424202)"))  # one indexer at a time
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.execute(text(f"CREATE TABLE IF NOT EXISTS rag_chunks (id text PRIMARY KEY, doc text, "
                                    f"title text, body text, embedding vector({dim}))"))
            n = (await conn.execute(text("SELECT count(*) FROM rag_chunks"))).scalar_one()
            if n:
                return n
            chunks = load_chunks()
            vectors = self.embedder.embed([doc_text(c) for c in chunks])
            for c, v in zip(chunks, vectors):
                await conn.execute(text("INSERT INTO rag_chunks VALUES (:id, :doc, :title, :body, CAST(:emb AS vector))"),
                                   {"id": c["id"], "doc": c["doc"], "title": c["title"], "body": c["text"],
                                    "emb": str(v)})
            return len(chunks)

    async def search(self, query: str, k: int = 3) -> list[dict]:
        q = str(self.embedder.embed([query])[0])
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(
                "SELECT title, doc, body, 1 - (embedding <=> CAST(:q AS vector)) AS score FROM rag_chunks "
                "ORDER BY embedding <=> CAST(:q AS vector) LIMIT :k"), {"q": q, "k": k * 4})).all()
        return rerank(query, [{"title": t, "doc": d, "text": b, "score": round(float(s), 3)}
                              for t, d, b, s in rows], k)


_store: VectorStore | None = None


async def get_store() -> VectorStore:
    global _store
    if _store is None:
        _store = PgVectorStore() if get_settings().rag_backend == "pgvector" else QdrantStore()
        await _store.ensure()
    return _store


def reset_store() -> None:
    global _store, _qdrant
    _store = None
    _qdrant = None
