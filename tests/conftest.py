import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def fresh_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("AGENT_MODE", "scripted")
    for var in ("REDIS_URL", "QDRANT_URL"):
        monkeypatch.setenv(var, "")
    from app import cache, db
    from app.config import get_settings
    from app.rag import store
    get_settings.cache_clear()
    cache.reset_redis()
    db.reset_engine()
    store.reset_store()
    yield
    get_settings.cache_clear()
    db.reset_engine()
    store.reset_store()


@pytest.fixture()
def client(fresh_env):
    from app.main import app
    with TestClient(app) as c:
        yield c


def auth(client, customer):
    token = client.post("/api/login", json={"customer_id": customer}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def chat(client, customer, message, session_id=None):
    body = {"message": message, **({"session_id": session_id} if session_id else {})}
    r = client.post("/api/chat", json=body, headers=auth(client, customer))
    assert r.status_code == 200, r.text
    return r.json()
