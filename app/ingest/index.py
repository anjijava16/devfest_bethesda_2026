"""Vector side of ingestion: one named index per upload target.

Qdrant:   one collection per index, named docs__<index>
pgvector: one table, doc_chunks, with an index_name column
Both use the same embedder as the policy store, so scores from the two are comparable.
"""
from __future__ import annotations

import re
import uuid

from sqlalchemy import text

from app.config import get_settings
from app.rag.store import get_embedder, qdrant_client, rerank

INDEX_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
PREFIX = "docs__"


def valid_index(name: str) -> bool:
    return bool(INDEX_RE.match(name))


def _collection(index: str) -> str:
    return PREFIX + index


def _qdrant() -> bool:
    return get_settings().rag_backend != "pgvector"


def point_id(file_id: str, n: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{file_id}#{n}"))


async def upsert(index: str, file_id: str, filename: str, title: str, chunks: list[dict]) -> int:
    emb = get_embedder()
    vectors = emb.embed([f"{title}. {title}. {c['text']}" for c in chunks])
    payloads = [{"index": index, "file_id": file_id, "filename": filename, "title": title, "doc": filename,
                 "page": c.get("page"), "chunk": n, "text": c["text"]} for n, c in enumerate(chunks)]
    if _qdrant():
        from qdrant_client import models

        q, col = qdrant_client(), _collection(index)
        if not await q.collection_exists(col):
            await q.create_collection(col, vectors_config=models.VectorParams(size=emb.dim, distance=models.Distance.COSINE))
            await q.create_payload_index(col, "file_id", models.PayloadSchemaType.KEYWORD)
        await q.upsert(col, points=[models.PointStruct(id=point_id(file_id, p["chunk"]), vector=v, payload=p)
                                    for p, v in zip(payloads, vectors)])
        return len(payloads)

    from app.db import get_engine

    async with get_engine().begin() as conn:
        await _pg_table(conn, emb.dim)
        for p, v in zip(payloads, vectors):
            await conn.execute(text(
                "INSERT INTO doc_chunks (id, index_name, file_id, filename, title, page, body, embedding) "
                "VALUES (:id, :ix, :f, :fn, :t, :pg, :b, CAST(:e AS vector)) ON CONFLICT (id) DO NOTHING"),
                {"id": point_id(file_id, p["chunk"]), "ix": index, "f": file_id, "fn": filename, "t": title,
                 "pg": p["page"], "b": p["text"], "e": str(v)})
    return len(payloads)


async def _pg_table(conn, dim: int) -> None:
    await conn.execute(text("SELECT pg_advisory_xact_lock(424203)"))
    await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    await conn.execute(text(f"CREATE TABLE IF NOT EXISTS doc_chunks (id text PRIMARY KEY, index_name text, "
                            f"file_id text, filename text, title text, page int, body text, embedding vector({dim}))"))
    await conn.execute(text("CREATE INDEX IF NOT EXISTS doc_chunks_ix ON doc_chunks (index_name)"))


async def delete_file(index: str, file_id: str) -> None:
    if _qdrant():
        from qdrant_client import models

        q, col = qdrant_client(), _collection(index)
        if await q.collection_exists(col):
            await q.delete(col, points_selector=models.FilterSelector(filter=models.Filter(must=[
                models.FieldCondition(key="file_id", match=models.MatchValue(value=file_id))])))
        return
    from app.db import get_engine

    async with get_engine().begin() as conn:
        await _pg_table(conn, get_embedder().dim)
        await conn.execute(text("DELETE FROM doc_chunks WHERE file_id = :f"), {"f": file_id})


async def drop(index: str) -> None:
    if _qdrant():
        q = qdrant_client()
        if await q.collection_exists(_collection(index)):
            await q.delete_collection(_collection(index))
        return
    from app.db import get_engine

    async with get_engine().begin() as conn:
        await _pg_table(conn, get_embedder().dim)
        await conn.execute(text("DELETE FROM doc_chunks WHERE index_name = :ix"), {"ix": index})


async def search(indexes: list[str], query: str, k: int = 3) -> list[dict]:
    """Search one or several indexes; results from all of them are reranked together."""
    if not indexes or not query.strip():
        return []
    qv = get_embedder().embed([query])[0]
    hits: list[dict] = []
    if _qdrant():
        q = qdrant_client()
        for ix in indexes:
            if not await q.collection_exists(_collection(ix)):
                continue
            res = await q.query_points(_collection(ix), query=qv, limit=k * 4)
            hits += [{**{f: p.payload.get(f) for f in ("index", "filename", "title", "doc", "page", "text")},
                      "score": round(p.score, 3)} for p in res.points]
    else:
        from app.db import get_engine

        async with get_engine().begin() as conn:
            await _pg_table(conn, len(qv))
            rows = (await conn.execute(text(
                "SELECT index_name, filename, title, page, body, 1 - (embedding <=> CAST(:q AS vector)) "
                "FROM doc_chunks WHERE index_name = ANY(:ix) ORDER BY embedding <=> CAST(:q AS vector) LIMIT :n"),
                {"q": str(qv), "ix": indexes, "n": k * 4})).all()
        hits = [{"index": i, "filename": f, "title": t, "doc": f, "page": pg, "text": b, "score": round(float(s), 3)}
                for i, f, t, pg, b, s in rows]
    return rerank(query, hits, k)
