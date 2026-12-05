"""Redis: hot, short-lived, shared. (Durable session state lives in SQL - see app/session_store.py.)

1. Live trace stream   trace:{session}        stream - the UI tails this over SSE
2. Idempotency         idem:{key}             SET NX - a write executes once, ever
3. Rate limiting       rl:{who}:{minute}      INCR   - per caller, enforced at the edge

Local dev without Redis falls back to fakeredis, which speaks the same protocol in memory.
"""
from __future__ import annotations

import json
import time
from typing import Any

import redis.asyncio as aioredis

from app.config import get_settings

_client: aioredis.Redis | None = None
TRACE_BLOCK_MS = 5000


def get_redis() -> aioredis.Redis:
    global _client
    if _client is None:
        url = get_settings().redis_url
        if url:
            # redis-py 8 gives every read a 5 s socket timeout. The trace stream blocks on XREAD,
            # so the socket timeout has to sit above the longest block we ask for.
            _client = aioredis.from_url(
                url, decode_responses=True,
                socket_timeout=TRACE_BLOCK_MS / 1000 + 10, socket_connect_timeout=5,
                health_check_interval=30, retry_on_timeout=True,
            )
        else:
            import fakeredis

            _client = fakeredis.FakeAsyncRedis(decode_responses=True)
    return _client


def reset_redis() -> None:
    global _client
    _client = None


TRACE_MAXLEN = 500


# ---- 1. trace stream --------------------------------------------------------
async def trace_append(session_id: str, event: dict[str, Any]) -> str:
    return await get_redis().xadd(
        f"trace:{session_id}", {"data": json.dumps(event, default=str)},
        maxlen=TRACE_MAXLEN, approximate=True,
    )


async def trace_read(session_id: str, last_id: str = "0-0", block_ms: int = TRACE_BLOCK_MS) -> list[tuple[str, dict]]:
    block_ms = min(block_ms, TRACE_BLOCK_MS)
    resp = await get_redis().xread({f"trace:{session_id}": last_id}, block=block_ms, count=50)
    out: list[tuple[str, dict]] = []
    for _stream, entries in resp or []:
        for entry_id, fields in entries:
            out.append((entry_id, json.loads(fields["data"])))
    return out


# ---- 2. idempotency ---------------------------------------------------------
async def claim_once(key: str, ttl_s: int = 60 * 60 * 24 * 30) -> bool:
    """True the first time a key is claimed, False on every retry after that."""
    return bool(await get_redis().set(f"idem:{key}", "1", nx=True, ex=ttl_s))


# ---- 3. rate limiting -------------------------------------------------------
async def allow_request(who: str, limit: int | None = None) -> bool:
    limit = limit or get_settings().rate_limit_per_minute
    key = f"rl:{who}:{int(time.time() // 60)}"
    r = get_redis()
    count = await r.incr(key)
    if count == 1:
        await r.expire(key, 70)
    return count <= limit
