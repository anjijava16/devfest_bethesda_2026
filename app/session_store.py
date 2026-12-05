"""Session store: conversation history and inter-agent shared state, in SQL (SQLite or Postgres)."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.db import ConversationMessage, SharedState, session_scope, utcnow


async def add_message(session_id: str, customer_id: str, role: str, content: str, agent: str = "") -> None:
    async with session_scope() as s:
        s.add(ConversationMessage(session_id=session_id, customer_id=customer_id, role=role,
                                  agent=agent, content=content[:4000]))
        await s.commit()


async def history(session_id: str, limit: int = 20) -> list[dict[str, Any]]:
    async with session_scope() as s:
        rows = (await s.execute(select(ConversationMessage).where(ConversationMessage.session_id == session_id)
                                .order_by(ConversationMessage.id.desc()).limit(limit))).scalars().all()
    return [{"role": m.role, "agent": m.agent, "content": m.content, "ts": m.ts.isoformat()} for m in reversed(rows)]


async def put_state(session_id: str, key: str, value: Any, agent: str) -> None:
    async with session_scope() as s:
        row = await s.get(SharedState, (session_id, key))
        if row:
            row.value, row.updated_by, row.updated_at = value, agent, utcnow()
        else:
            s.add(SharedState(session_id=session_id, key=key, value=value, updated_by=agent))
        await s.commit()


async def get_state(session_id: str) -> dict[str, Any]:
    async with session_scope() as s:
        rows = (await s.execute(select(SharedState).where(SharedState.session_id == session_id))).scalars().all()
    return {r.key: r.value for r in rows}
