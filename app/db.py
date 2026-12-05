"""System of record + session store. SQLite locally, Postgres in production: only DATABASE_URL changes.

Session store tables (the "Session Store" box in the diagram):
  conversation_messages  - conversation history, every user and agent message
  shared_state           - inter-agent shared state, one row per (session, key)
  + ADK's own sessions/events tables when the LLM coordinator runs (same database)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    pass


class IngestedFile(Base):
    """One uploaded document. The original sits on disk (UPLOAD_DIR), its chunks in the vector store."""
    __tablename__ = "ingested_files"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    index_name: Mapped[str] = mapped_column(String(48), index=True)
    filename: Mapped[str] = mapped_column(String(200))
    stored_path: Mapped[str] = mapped_column(String(500))
    content_type: Mapped[str] = mapped_column(String(100), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    chunks: Mapped[int] = mapped_column(Integer, default=0)
    quarantined: Mapped[int] = mapped_column(Integer, default=0)   # chunks held back by the injection check
    status: Mapped[str] = mapped_column(String(20), default="indexed")  # indexed | failed
    error: Mapped[str] = mapped_column(String(500), default="")
    uploaded_by: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    tier: Mapped[str] = mapped_column(String(20))            # standard | plus
    tenure_months: Mapped[int] = mapped_column(Integer)
    email: Mapped[str] = mapped_column(String(200))
    address: Mapped[str] = mapped_column(String(300))
    verification_status: Mapped[str] = mapped_column(String(20), default="verified")  # verified | review_due | pending


class Wallet(Base):
    """Store credit and gift cards: the "balance" a customer can ask about."""
    __tablename__ = "wallets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))      # store_credit | gift_card
    number: Mapped[str] = mapped_column(String(32))    # gift card number: never leaves the MCP server unmasked
    balance: Mapped[float] = mapped_column(Float)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    item: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(40))
    amount: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(20), default="delivered")  # processing | shipped | delivered | returned


class Charge(Base):
    """Extra charges on an order: shipping, restocking, late return... the things people ask to have refunded."""
    __tablename__ = "charges"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"))
    charge_type: Mapped[str] = mapped_column(String(40))
    amount: Mapped[float] = mapped_column(Float)
    description: Mapped[str] = mapped_column(String(200))
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="posted")  # posted | refunded


class ServiceRequest(Base):
    """Every write the agents can trigger is a *request* first: refunds, address, return labels, verification, invoices."""
    __tablename__ = "service_requests"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))     # charge_refund | address_change | return_label | id_verification | invoice
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    # completed | auto_approved | pending_approval | approved | rejected | denied
    status: Mapped[str] = mapped_column(String(24), index=True)
    reason: Mapped[str] = mapped_column(String(400), default="")
    decided_by: Mapped[str] = mapped_column(String(60), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    customer_id: Mapped[str] = mapped_column(String(32), index=True)
    role: Mapped[str] = mapped_column(String(12))      # user | assistant | agent
    agent: Mapped[str] = mapped_column(String(60), default="")
    content: Mapped[str] = mapped_column(String(4000))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SharedState(Base):
    __tablename__ = "shared_state"
    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_by: Mapped[str] = mapped_column(String(60))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    agent: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(30))
    summary: Mapped[str] = mapped_column(String(400))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)


class CostEvent(Base):
    __tablename__ = "cost_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    agent: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(80))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine, _sessionmaker
    if _engine is None:
        url = get_settings().database_url
        kwargs: dict[str, Any] = {"pool_pre_ping": True}
        if url.startswith("postgresql"):
            kwargs.update(pool_size=10, max_overflow=20)
        _engine = create_async_engine(url, **kwargs)
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def session_scope() -> AsyncSession:
    get_engine()
    assert _sessionmaker is not None
    return _sessionmaker()


def reset_engine() -> None:
    global _engine, _sessionmaker
    _engine, _sessionmaker = None, None


async def init_db(seed: bool = True) -> None:
    """Many services (and replicas) start at once against one Postgres: serialise schema + seed with an
    advisory lock. In a real deployment run Alembic migrations as a one-off job instead."""
    engine = get_engine()
    pg = engine.dialect.name == "postgresql"
    async with engine.connect() as lock:
        if pg:
            await lock.execute(text("SELECT pg_advisory_lock(424201)"))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            if seed:
                await seed_demo_data()
        finally:
            if pg:
                await lock.execute(text("SELECT pg_advisory_unlock(424201)"))


async def seed_demo_data() -> None:
    async with session_scope() as s:
        if (await s.execute(select(Customer).limit(1))).first():
            return
        now = utcnow()
        d = lambda days: now - timedelta(days=days)  # noqa: E731
        s.add_all([
            Customer(id="C-1001", name="Maya Patel", tier="plus", tenure_months=72, email="maya@example.com",
                     address="12 Elm Street, Bethesda, MD 20814", verification_status="verified"),
            Customer(id="C-1002", name="Jordan Lee", tier="standard", tenure_months=26, email="jordan@example.com",
                     address="400 Wisconsin Ave, Apt 5, Bethesda, MD 20814", verification_status="review_due"),
            Customer(id="C-1003", name="Sam Rivera", tier="standard", tenure_months=2, email="sam@example.com",
                     address="88 Old Georgetown Rd, Bethesda, MD 20814", verification_status="pending"),
        ])
        await s.flush()
        s.add_all([
            Wallet(id="W-1", customer_id="C-1001", kind="store_credit", number="SC-0000004120", balance=48.20),
            Wallet(id="W-2", customer_id="C-1001", kind="gift_card", number="6035711229381", balance=125.00),
            Wallet(id="W-3", customer_id="C-1002", kind="store_credit", number="SC-0000007720", balance=12.40),
            Wallet(id="W-4", customer_id="C-1003", kind="store_credit", number="SC-0000003104", balance=0.0),
        ])
        orders = [
            ("O-9001", "C-1001", 1, "Running shoes", "apparel", 129.99, "shipped"),
            ("O-9002", "C-1001", 3, "Coffee grinder", "kitchen", 89.00, "delivered"),
            ("O-9003", "C-1001", 6, "Organic coffee beans", "groceries", 24.50, "delivered"),
            ("O-9004", "C-1001", 9, "Desk lamp", "home", 45.99, "delivered"),
            ("O-9005", "C-1001", 14, "Yoga mat", "fitness", 32.00, "returned"),
            ("O-9101", "C-1002", 2, "Noise-cancelling headphones", "electronics", 249.00, "shipped"),
            ("O-9102", "C-1002", 5, "Olive oil set", "groceries", 38.75, "delivered"),
            ("O-9103", "C-1002", 8, "Phone case", "electronics", 19.99, "delivered"),
            ("O-9201", "C-1003", 1, "Backpack", "travel", 74.99, "processing"),
            ("O-9202", "C-1003", 2, "Water bottle", "fitness", 18.00, "delivered"),
        ]
        s.add_all([Order(id=i, customer_id=c, placed_at=d(days), item=it, category=cat, amount=amt, status=st)
                   for i, c, days, it, cat, amt, st in orders])
        await s.flush()
        s.add_all([
            Charge(id="CH-501", customer_id="C-1001", order_id="O-9001", charge_type="express_shipping", amount=34.0,
                   description="Express shipping", posted_at=d(1)),
            Charge(id="CH-502", customer_id="C-1001", order_id="O-9005", charge_type="restocking", amount=15.0,
                   description="Restocking charge", posted_at=d(12)),
            Charge(id="CH-601", customer_id="C-1002", order_id="O-9101", charge_type="international_shipping",
                   amount=45.0, description="International shipping", posted_at=d(2)),
            Charge(id="CH-701", customer_id="C-1003", order_id="O-9201", charge_type="express_shipping", amount=34.0,
                   description="Express shipping", posted_at=d(1)),
        ])
        await s.commit()
