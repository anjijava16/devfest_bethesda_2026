"""Ingestion service: upload documents into a named index, then search them.

    POST   /indexes/{index}/files            multipart, one or more files (field name "files")
    GET    /indexes                          every index with file and chunk counts
    GET    /indexes/{index}/files            the files in one index
    GET    /indexes/{index}/search?q=...&k=3 search one index ("all" searches every index)
    DELETE /indexes/{index}/files/{file_id}  remove one file (disk + vectors)
    DELETE /indexes/{index}                  remove the whole index

What happens to an upload: validate -> keep the original on disk -> extract text -> chunk ->
injection check (suspicious chunks are held back, not indexed) -> embed -> upsert -> one row in
ingested_files. The same bytes uploaded twice to one index are a no-op; the same file name with new
bytes replaces the old version.

Like the MCP servers it only answers our own services (service token), and it reads who the user is
from the signed x-identity header the API forwards.
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from sqlalchemy import delete, func, select
from starlette.middleware import Middleware

from app import identity
from app.config import get_settings
from app.db import IngestedFile, init_db, session_scope
from app.guardrails import looks_like_injection
from app.ingest import extract, index as vx
from app.mcp_servers.common import ServiceAuth

log = logging.getLogger("shop.ingest")
MAX_FILES = 20


@asynccontextmanager
async def lifespan(_):
    await init_db(seed=True)
    Path(get_settings().upload_dir).mkdir(parents=True, exist_ok=True)
    yield


def caller(x_identity: str | None = Header(default=None)) -> identity.Identity:
    try:
        return identity.from_header(x_identity)
    except Exception as exc:
        raise HTTPException(401, f"bad identity: {exc}") from exc


def writer(who: identity.Identity = Depends(caller)) -> identity.Identity:
    if not who.has("knowledge:write"):
        raise HTTPException(403, "knowledge:write required to change an index")
    return who


def index_name(index: str) -> str:
    if not vx.valid_index(index):
        raise HTTPException(422, "index name: 2-40 chars, lowercase letters, digits, - or _, starting with a letter or digit")
    return index


def safe_name(name: str) -> str:
    base = Path(name or "upload").name
    return re.sub(r"[^A-Za-z0-9._-]+", "_", base)[:120] or "upload"


def file_row(f: IngestedFile) -> dict:
    return {"file_id": f.id, "index": f.index_name, "filename": f.filename, "size_bytes": f.size_bytes,
            "chunks": f.chunks, "quarantined": f.quarantined, "status": f.status, "error": f.error,
            "uploaded_by": f.uploaded_by, "created_at": f.created_at.isoformat() if f.created_at else None}


async def ingest_one(index: str, up: UploadFile, who: identity.Identity) -> dict:
    s = get_settings()
    name = safe_name(up.filename or "")
    data = await up.read()
    digest = hashlib.sha256(data).hexdigest()
    async with session_scope() as db:
        same = (await db.execute(select(IngestedFile).where(
            IngestedFile.index_name == index, IngestedFile.sha256 == digest))).scalars().first()
        if same:
            return {**file_row(same), "duplicate": True}
        older = (await db.execute(select(IngestedFile).where(
            IngestedFile.index_name == index, IngestedFile.filename == name))).scalars().all()

    try:
        sections = extract.extract(name, data)
    except extract.UnsupportedFile as exc:
        raise HTTPException(415, str(exc)) from exc
    except Exception as exc:  # a corrupt PDF or docx
        raise HTTPException(422, f"could not read {name}: {exc}") from exc

    file_id = uuid.uuid4().hex[:16]
    folder = Path(s.upload_dir) / index
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{file_id}__{name}"
    path.write_bytes(data)

    chunks = extract.chunk(sections, size=s.chunk_chars)
    clean = [c for c in chunks if not looks_like_injection(c["text"])]
    held = len(chunks) - len(clean)
    row = IngestedFile(id=file_id, index_name=index, filename=name, stored_path=str(path),
                       content_type=up.content_type or "", size_bytes=len(data), sha256=digest,
                       quarantined=held, uploaded_by=who.customer_id)
    try:
        if not clean:
            raise ValueError("no text found in the file" if not chunks else "every chunk failed the injection check")
        row.chunks = await vx.upsert(index, file_id, name, extract.title_of(name, sections), clean)
    except Exception as exc:
        row.status, row.error = "failed", str(exc)[:500]
        log.warning("ingest failed for %s/%s: %s", index, name, exc)

    for old in older:  # a new version of the same file name replaces the old one
        await vx.delete_file(index, old.id)
        Path(old.stored_path).unlink(missing_ok=True)
    async with session_scope() as db:
        if older:
            await db.execute(delete(IngestedFile).where(IngestedFile.id.in_([o.id for o in older])))
        db.add(row)
        await db.commit()
    log.info("ingested %s/%s: %d chunks, %d held back", index, name, row.chunks, held)
    return {**file_row(row), "replaced": [o.id for o in older]}


def build_app() -> FastAPI:
    app = FastAPI(title="DemoShop ingestion service", lifespan=lifespan, middleware=[Middleware(ServiceAuth)])

    @app.get("/health")
    async def health():
        return {"ok": True, "backend": get_settings().rag_backend, "upload_dir": get_settings().upload_dir}

    @app.post("/indexes/{index}/files")
    async def upload(index: str = Depends(index_name), files: list[UploadFile] = File(...),
                     who: identity.Identity = Depends(writer)):
        if len(files) > MAX_FILES:
            raise HTTPException(413, f"at most {MAX_FILES} files per upload")
        return {"index": index, "files": [await ingest_one(index, f, who) for f in files]}

    @app.get("/indexes")
    async def list_indexes(who: identity.Identity = Depends(caller)):
        async with session_scope() as db:
            rows = (await db.execute(select(
                IngestedFile.index_name, func.count(IngestedFile.id), func.sum(IngestedFile.chunks),
                func.sum(IngestedFile.size_bytes), func.max(IngestedFile.created_at))
                .group_by(IngestedFile.index_name).order_by(IngestedFile.index_name))).all()
        return [{"index": ix, "files": n, "chunks": int(c or 0), "size_bytes": int(b or 0),
                 "updated_at": t.isoformat() if t else None} for ix, n, c, b, t in rows]

    @app.get("/indexes/{index}/files")
    async def list_files(index: str = Depends(index_name), who: identity.Identity = Depends(caller)):
        async with session_scope() as db:
            rows = (await db.execute(select(IngestedFile).where(IngestedFile.index_name == index)
                                     .order_by(IngestedFile.created_at.desc()))).scalars().all()
        return [file_row(f) for f in rows]

    @app.get("/indexes/{index}/search")
    async def search(index: str, q: str = Query(min_length=1, max_length=500), k: int = Query(3, ge=1, le=10),
                     who: identity.Identity = Depends(caller)):
        if index == "all":
            names = await all_indexes()
        else:
            names = [index_name(index)]
        return {"index": index, "query": q, "hits": await vx.search(names, q, k)}

    @app.delete("/indexes/{index}/files/{file_id}")
    async def delete_file(file_id: str, index: str = Depends(index_name), who: identity.Identity = Depends(writer)):
        async with session_scope() as db:
            row = await db.get(IngestedFile, file_id)
            if not row or row.index_name != index:
                raise HTTPException(404, "no such file in this index")
            await vx.delete_file(index, file_id)
            Path(row.stored_path).unlink(missing_ok=True)
            await db.delete(row)
            await db.commit()
        return {"deleted": file_id}

    @app.delete("/indexes/{index}")
    async def drop_index(index: str = Depends(index_name), who: identity.Identity = Depends(writer)):
        async with session_scope() as db:
            rows = (await db.execute(select(IngestedFile).where(IngestedFile.index_name == index))).scalars().all()
            for r in rows:
                Path(r.stored_path).unlink(missing_ok=True)
            await db.execute(delete(IngestedFile).where(IngestedFile.index_name == index))
            await db.commit()
        await vx.drop(index)
        return {"dropped": index, "files": len(rows)}

    return app


async def all_indexes() -> list[str]:
    async with session_scope() as db:
        return list((await db.execute(select(IngestedFile.index_name).distinct())).scalars().all())
