"""One way to record what the agents did: emit() -> Redis stream (live UI) + audit table (record).

Kinds: user, agent_start, tool_call, tool_result, a2a_call, a2a_result, decision, approval, message, guardrail, error
"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from app import cache
from app.db import AuditEvent, session_scope, utcnow

log = logging.getLogger("shop.trace")


async def emit(session_id: str, agent: str, kind: str, summary: str,
               payload: dict[str, Any] | None = None, latency_ms: float = 0.0) -> dict[str, Any]:
    event = {
        "ts": utcnow().isoformat(), "agent": agent, "kind": kind,
        "summary": summary[:400], "payload": payload or {}, "latency_ms": round(latency_ms, 1),
    }
    await cache.trace_append(session_id, event)
    async with session_scope() as s:
        s.add(AuditEvent(session_id=session_id, agent=agent, kind=kind, summary=event["summary"],
                         payload=event["payload"], latency_ms=event["latency_ms"]))
        await s.commit()
    log.info("%s %s %s %s", session_id[:8], agent, kind, event["summary"])
    return event


class Timer:
    def __init__(self) -> None:
        self.start = time.perf_counter()

    @property
    def ms(self) -> float:
        return (time.perf_counter() - self.start) * 1000


@asynccontextmanager
async def span(session_id: str, agent: str, call_kind: str, result_kind: str,
               summary: str, payload: dict[str, Any] | None = None) -> AsyncIterator[dict[str, Any]]:
    """Emit a *_call event, run the block, then emit the matching *_result with latency."""
    await emit(session_id, agent, call_kind, summary, payload)
    t = Timer()
    box: dict[str, Any] = {"summary": "done", "payload": {}}
    try:
        yield box
    except Exception as exc:  # the trace should show failures too
        await emit(session_id, agent, "error", f"{summary} failed: {exc}", latency_ms=t.ms)
        raise
    await emit(session_id, agent, result_kind, box["summary"], box["payload"], latency_ms=t.ms)


async def record_cost(session_id: str, agent: str, model: str, input_tokens: int, output_tokens: int) -> float:
    """Cost tracker: one row per model call, priced from MODEL_PRICES (edit those to your contract)."""
    from app.config import MODEL_PRICES
    from app.db import CostEvent

    if model not in MODEL_PRICES:
        log.warning("no price configured for %s; tokens recorded at $0 (edit MODEL_PRICES)", model)
    price_in, price_out = MODEL_PRICES.get(model, (0.0, 0.0))
    cost = (input_tokens * price_in + output_tokens * price_out) / 1_000_000
    async with session_scope() as s:
        s.add(CostEvent(session_id=session_id, agent=agent, model=model, input_tokens=input_tokens,
                        output_tokens=output_tokens, cost_usd=cost))
        await s.commit()
    return cost
