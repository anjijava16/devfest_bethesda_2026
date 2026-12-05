"""The only code that changes customer data. MCP write tools call in here; agents never touch it directly.

Every write: identity check -> policy -> request row -> (auto | human review) -> idempotent execution.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select

from app import cache
from app.config import get_settings
from app.db import Charge, Customer, ServiceRequest, session_scope, utcnow
from app.domain import policy
from app.trace import emit

OPEN = ("pending_approval", "auto_approved", "approved", "completed")


def _rid() -> str:
    return f"SR-{uuid.uuid4().hex[:8].upper()}"


async def _record(session_id: str, customer_id: str, kind: str, decision: policy.Decision,
                  payload: dict[str, Any], amount: float = 0.0, auto_status: str = "auto_approved") -> ServiceRequest:
    status = "denied" if not decision.allowed else ("pending_approval" if decision.needs_human else auto_status)
    req = ServiceRequest(id=_rid(), session_id=session_id, customer_id=customer_id, kind=kind, payload=payload,
                         amount=amount, status=status, reason=decision.reason,
                         decided_by="awaiting_reviewer" if status == "pending_approval" else "decision_engine")
    if status != "pending_approval":
        req.decided_at = utcnow()
    async with session_scope() as s:
        s.add(req)
        await s.commit()
    if status in ("auto_approved", "completed"):
        await execute(req.id, actor="decision_engine")
    await emit(session_id, "decision_engine", "decision", f"{req.id} {kind}: {status} - {decision.reason}",
               {"request_id": req.id, "kind": kind, "status": status, "amount": amount})
    return req


def _out(req: ServiceRequest) -> dict[str, Any]:
    return {"request_id": req.id, "kind": req.kind, "status": req.status, "reason": req.reason,
            "amount": req.amount}


# ---------------------------------------------------------------- writes -------
async def request_charge_refund(session_id: str, customer_id: str, charge_id: str) -> dict[str, Any]:
    async with session_scope() as s:
        charge, cust = await s.get(Charge, charge_id), await s.get(Customer, customer_id)
        if not charge or not cust or charge.customer_id != customer_id:
            await emit(session_id, "decision_engine", "guardrail", f"blocked: {charge_id} is not {customer_id}'s charge")
            return {"status": "blocked", "reason": "That charge isn't on this customer's orders."}
        dup = (await s.execute(select(ServiceRequest).where(
            ServiceRequest.kind == "charge_refund", ServiceRequest.status.in_(OPEN),
            ServiceRequest.payload["charge_id"].as_string() == charge_id))).scalars().first()
        if dup:
            return _out(dup) | {"note": "existing request"}
        since = utcnow() - timedelta(days=365)
        used = (await s.execute(select(func.count()).where(
            ServiceRequest.customer_id == customer_id, ServiceRequest.kind == "charge_refund",
            ServiceRequest.status.in_(["approved", "auto_approved"]), ServiceRequest.created_at >= since))).scalar_one()
        decision = policy.charge_refund(charge_type=charge.charge_type, amount=charge.amount,
                                        charge_status=charge.status, tier=cust.tier,
                                        tenure_months=cust.tenure_months, refunds_last_12m=used,
                                        auto_limit=get_settings().auto_approve_limit)
        payload = {"charge_id": charge.id, "charge_type": charge.charge_type, "description": charge.description,
                   "order_id": charge.order_id}
        amount = charge.amount
    return _out(await _record(session_id, customer_id, "charge_refund", decision, payload, amount))


async def request_address_change(session_id: str, customer_id: str, new_address: str) -> dict[str, Any]:
    return _out(await _record(session_id, customer_id, "address_change", policy.address_change(new_address),
                              {"new_address": new_address.strip()[:300]}))


async def request_return_label(session_id: str, customer_id: str, order_id: str = "") -> dict[str, Any]:
    month_start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    async with session_scope() as s:
        cust = await s.get(Customer, customer_id)
        recent = (await s.execute(select(func.count()).where(
            ServiceRequest.customer_id == customer_id, ServiceRequest.kind == "return_label",
            ServiceRequest.status.in_(OPEN), ServiceRequest.created_at >= month_start))).scalar_one()
    decision = policy.return_label(recent, cust.verification_status if cust else "pending")
    return _out(await _record(session_id, customer_id, "return_label", decision, {"order_id": order_id}))


async def submit_id_verification(session_id: str, customer_id: str, document_type: str) -> dict[str, Any]:
    doc = document_type.lower().replace("'", "").replace(" ", "_")
    doc = {"drivers_licence": "drivers_license", "driver_license": "drivers_license", "id": "state_id"}.get(doc, doc)
    return _out(await _record(session_id, customer_id, "id_verification", policy.id_verification(doc),
                              {"document_type": doc}))


async def request_invoice(session_id: str, customer_id: str, month: str) -> dict[str, Any]:
    decision = policy.Decision(True, False, f"Invoice for {month} will be emailed within the hour.")
    return _out(await _record(session_id, customer_id, "invoice", decision, {"month": month},
                              auto_status="completed"))


async def list_requests(customer_id: str, limit: int = 10) -> list[dict[str, Any]]:
    async with session_scope() as s:
        rows = (await s.execute(select(ServiceRequest).where(ServiceRequest.customer_id == customer_id)
                                .order_by(ServiceRequest.created_at.desc()).limit(limit))).scalars().all()
    return [_out(r) | {"created_at": r.created_at.isoformat()} for r in rows]


# ---------------------------------------------------------------- execution ----
async def execute(request_id: str, actor: str) -> bool:
    """Apply the change. Redis SET NX makes it run once even if two workers race."""
    if not await cache.claim_once(f"exec:{request_id}"):
        return False
    async with session_scope() as s:
        req = await s.get(ServiceRequest, request_id)
        if not req:
            return False
        if req.kind == "charge_refund":
            (await s.get(Charge, req.payload["charge_id"])).status = "refunded"  # back to the original payment method
        elif req.kind == "address_change":
            (await s.get(Customer, req.customer_id)).address = req.payload["new_address"]
        elif req.kind == "id_verification":
            (await s.get(Customer, req.customer_id)).verification_status = "verified"
        if req.status == "pending_approval":
            req.status = "approved"
        req.decided_by, req.decided_at = actor, utcnow()
        await s.commit()
    return True


async def review(request_id: str, reviewer: str, approve: bool, note: str = "") -> dict[str, Any]:
    async with session_scope() as s:
        req = await s.get(ServiceRequest, request_id)
        if not req or req.status != "pending_approval":
            return {"ok": False, "message": "Request is not waiting for review."}
        session_id, kind = req.session_id, req.kind
        if not approve:
            req.status, req.decided_by, req.decided_at = "rejected", reviewer, utcnow()
            req.reason = (f"{req.reason} Reviewer: {note}" if note else req.reason)[:400]
            await s.commit()
    if approve:
        await execute(request_id, actor=reviewer)
    status = "approved" if approve else "rejected"
    await emit(session_id, "human_reviewer", "approval", f"{request_id} {status} by {reviewer}",
               {"request_id": request_id, "status": status, "note": note})
    await emit(session_id, "coordinator", "message",
               f"Update on {request_id} ({kind.replace('_', ' ')}): a specialist {status} it.")
    return {"ok": True, "status": status}
