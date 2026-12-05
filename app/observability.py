"""Platform metrics (the CPU / memory / disk half of the Observability box) and the cost tracker summary."""
from __future__ import annotations

import os

import psutil
from sqlalchemy import func, select

from app.db import AuditEvent, CostEvent, ServiceRequest, session_scope

_proc = psutil.Process(os.getpid())


def system_snapshot() -> dict:
    vm = psutil.virtual_memory()
    return {
        "process_cpu_percent": _proc.cpu_percent(interval=None),
        "process_rss_mb": round(_proc.memory_info().rss / 1_048_576, 1),
        "system_cpu_percent": psutil.cpu_percent(interval=None),
        "system_memory_percent": vm.percent,
        "disk_percent": psutil.disk_usage("/").percent,
    }


async def cost_summary() -> dict:
    async with session_scope() as s:
        rows = (await s.execute(select(CostEvent.agent, func.count(), func.sum(CostEvent.input_tokens),
                                       func.sum(CostEvent.output_tokens), func.sum(CostEvent.cost_usd))
                                .group_by(CostEvent.agent))).all()
    by_agent = {a: {"calls": c, "input_tokens": int(i or 0), "output_tokens": int(o or 0),
                    "cost_usd": round(float(usd or 0), 6)} for a, c, i, o, usd in rows}
    return {"by_agent": by_agent, "total_usd": round(sum(v["cost_usd"] for v in by_agent.values()), 6)}


async def app_metrics() -> dict:
    async with session_scope() as s:
        by_status = dict((await s.execute(select(ServiceRequest.status, func.count())
                                          .group_by(ServiceRequest.status))).all())
        by_kind = dict((await s.execute(select(ServiceRequest.kind, func.count())
                                        .group_by(ServiceRequest.kind))).all())
        lat = (await s.execute(select(AuditEvent.agent, func.avg(AuditEvent.latency_ms), func.count()).where(
            AuditEvent.kind.in_(["tool_result", "a2a_result"])).group_by(AuditEvent.agent))).all()
    return {"requests_by_status": by_status, "requests_by_kind": by_kind,
            "latency_ms_by_agent": {a: {"avg": round(v or 0, 1), "calls": n} for a, v, n in lat}}
