"""GPT and Claude through ADK's LiteLlm wrapper.

The fake sits at LiteLLM's completion call, below ADK. So everything above it is real: ADK turning the
coordinator's AgentTools and the specialists' MCP tools into OpenAI-style function schemas, LiteLLM's
response format coming back, A2A, MCP with the identity header, the decision engine and the cost tracker.
"""
import json

import pytest
from fastapi.testclient import TestClient

from app.config import resolve_model
from tests.conftest import auth


@pytest.mark.parametrize("model,provider,route", [
    ("gpt-4.1", "openai", "openai/gpt-4.1"),
    ("gpt-4.1-mini", "openai", "openai/gpt-4.1-mini"),
    ("openai/gpt-4o", "openai", "openai/gpt-4o"),
    ("claude-sonnet-5-5", "anthropic", "anthropic/claude-sonnet-5-5"),
    ("anthropic/claude-haiku-5-5", "anthropic", "anthropic/claude-haiku-5-5"),
    ("azure/my-gpt41", "azure", "azure/my-gpt41"),
    ("gemini-2.5-flash", "google", "gemini-2.5-flash"),
    ("litellm/ollama_chat/llama3.1", "self-hosted", "ollama_chat/llama3.1"),
])
def test_resolve_model(model, provider, route):
    choice = resolve_model(model)
    assert (choice.provider, choice.route) == (provider, route)


def test_auto_pick_from_keys(monkeypatch):
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert resolve_model("").route == "anthropic/claude-sonnet-5-5"
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert resolve_model("").route == "openai/gpt-4.1"  # OpenAI wins when both are set


# ------------------------------------------------------------------ fake LiteLLM ------
PLANS = {
    "billing_agent": [("billing_agent", {"request": "Refund my express shipping charge"}),
                      ("knowledge_agent", {"request": "How much is express shipping?"})],
    "request_charge_refund": [("list_charges", {}), ("request_charge_refund", {"charge_id": "CH-501"})],
    "search_policies": [("search_policies", {"query": "express shipping cost"})],
}


def _get(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def fake_completion(calls: list):
    from litellm import ModelResponse

    async def acompletion(self, model, messages, tools, **kwargs):
        names = {t["function"]["name"] for t in (tools or [])}
        calls.append({"model": model, "tools": sorted(names)})
        done = [tc["function"]["name"] if isinstance(tc, dict) else tc.function.name
                for m in messages if _get(m, "role") == "assistant"
                for tc in (_get(m, "tool_calls") or [])]
        plan = next((p for key, p in PLANS.items() if key in names), [])
        usage = {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}
        for name, args in plan:
            if name not in done:
                return ModelResponse(model=model, usage=usage, choices=[{"index": 0, "finish_reason": "tool_calls",
                    "message": {"role": "assistant", "content": None, "tool_calls": [{
                        "id": f"call_{len(calls)}", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}}]}}])
        return ModelResponse(model=model, usage=usage, choices=[{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": "Your express shipping charge is refunded."}}])

    return acompletion


@pytest.mark.parametrize("key,expected_route,priced", [
    ("OPENAI_API_KEY", "openai/gpt-4.1", True),
    ("ANTHROPIC_API_KEY", "anthropic/claude-sonnet-5-5", False),
])
def test_full_mesh_on_gpt_or_claude(fresh_env, monkeypatch, key, expected_route, priced):
    from google.adk.models import lite_llm

    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("MODEL", "")
    monkeypatch.setenv(key, "test-key")
    from app.config import get_settings
    get_settings.cache_clear()

    calls: list = []
    monkeypatch.setattr(lite_llm.LiteLLMClient, "acompletion", fake_completion(calls))

    from app.main import app
    with TestClient(app) as c:
        assert c.get("/health").json()["mode"] == "llm"
        r = c.post("/api/chat", json={"message": "Refund my express shipping charge and tell me what it costs"},
                   headers=auth(c, "C-1001")).json()
        assert "refunded" in r["reply"]
        trace = c.get(f"/api/sessions/{r['session_id']}/trace", headers=auth(c, "C-1001")).json()
        text = " | ".join(f"{e['agent']}:{e['summary']}" for e in trace)
        assert "billing_agent:MCP request_charge_refund" in text
        assert any(e["kind"] == "decision" and "auto_approved" in e["summary"] for e in trace)
        cost = c.get("/api/metrics").json()["cost"]

    assert {call["model"] for call in calls} == {expected_route}          # all five agents on one model
    assert any("request_charge_refund" in call["tools"] for call in calls)   # MCP tools reached the model as functions
    assert any("knowledge_agent" in call["tools"] for call in calls)      # remote A2A agents too
    assert {"coordinator", "billing_agent", "knowledge_agent"} <= set(cost["by_agent"])
    assert (cost["total_usd"] > 0) == priced                              # gpt-4.1 priced; unpriced model -> $0
