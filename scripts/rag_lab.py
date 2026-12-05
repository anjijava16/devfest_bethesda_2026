"""Poke at the RAG layer without going through the agents.

    python -m scripts.rag_lab "how do I change my address"       # one query, scores shown
    python -m scripts.rag_lab --eval                             # hit@1 / hit@3 over a small question set
    python -m scripts.rag_lab --eval --collection lab_openai --reindex   # try a setting in its own collection
    python -m scripts.rag_lab --index ops-handbook "furniture returns"   # search an uploaded index

The store settings come from the same env vars as the app (RAG_BACKEND, QDRANT_URL, EMBEDDING_MODEL,
EMBEDDING_DIM). With --collection you get a side collection, so the live `store_policies` stays untouched.
"""
from __future__ import annotations

import argparse
import asyncio
import time

from app.rag import store as rag

# question -> the knowledge/*.md file that should answer it
QUESTIONS = [
    ("how do I change my shipping address", "address-change"),
    ("what documents do you need to verify my identity", "identity-verification"),
    ("can I get a refund on express shipping", "shipping-and-charges"),
    ("where do I download an invoice for my order", "invoices"),
    ("how do I return an item and get a label", "returns-and-labels"),
    ("does my gift card balance expire", "store-credit"),
    ("someone asked for my password on the phone", "security"),
    ("why was I charged a restocking fee", "shipping-and-charges"),
    ("international shipping fee refund", "shipping-and-charges"),
    ("is a utility bill ok as proof", "identity-verification"),
]


async def open_store(collection: str | None, reindex: bool):
    s = await rag.get_store()
    if collection and isinstance(s, rag.QdrantStore):
        s.COLLECTION = collection
    if reindex:
        if isinstance(s, rag.QdrantStore):
            if await s.client.collection_exists(s.COLLECTION):
                await s.client.delete_collection(s.COLLECTION)
        else:
            print("--reindex only drops Qdrant collections; for pgvector truncate the table yourself")
    t = time.perf_counter()
    n = await s.ensure()
    print(f"store={type(s).__name__} collection={getattr(s, 'COLLECTION', '-')} "
          f"embedder={type(s.embedder).__name__} chunks={n} ({time.perf_counter() - t:.1f}s)\n")
    return s


async def one(s, query: str, k: int) -> None:
    hits = await s.search(query, k=k)
    for i, h in enumerate(hits, 1):
        print(f"{i}. [{h['doc']}] score={h['score']} keyword={h.get('keyword')}")
        print(f"   {h['text'][:160]}")


async def evaluate(s, k: int) -> None:
    h1 = hk = 0
    for q, want in QUESTIONS:
        docs = [h["doc"] for h in await s.search(q, k=k)]
        h1 += docs[:1] == [want]
        hk += want in docs
        mark = "ok " if docs[:1] == [want] else ("~  " if want in docs else "MISS")
        print(f"{mark} {q!r:55} -> {docs}")
    n = len(QUESTIONS)
    print(f"\nhit@1 {h1}/{n}   hit@{k} {hk}/{n}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="?")
    ap.add_argument("-k", type=int, default=3)
    ap.add_argument("--eval", action="store_true")
    ap.add_argument("--collection")
    ap.add_argument("--reindex", action="store_true")
    ap.add_argument("--index", help="search an uploaded index (from the Documents tab) instead of the policies")
    a = ap.parse_args()

    if a.index:
        from app.ingest import index as vx

        async def run_index():
            for i, h in enumerate(await vx.search([a.index], a.query or "", a.k), 1):
                print(f"{i}. [{h['filename']} p.{h['page'] or '-'}] score={h['score']} keyword={h.get('keyword')}")
                print(f"   {h['text'][:160]}")
        asyncio.run(run_index())
        return

    async def run():
        s = await open_store(a.collection, a.reindex)
        if a.query:
            await one(s, a.query, a.k)
        if a.eval or not a.query:
            await evaluate(s, a.k)

    asyncio.run(run())


if __name__ == "__main__":
    main()
