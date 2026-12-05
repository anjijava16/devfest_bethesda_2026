"""The real ADK LLM path at both levels, with a fake model: coordinator LlmAgent -> AgentTool(RemoteA2aAgent)
-> A2A -> specialist LlmAgent -> McpToolset (identity header) -> MCP server -> decision engine. Plus cost tracking."""
from tests.fake_llm import FakeGemini


async def test_llm_coordinator_and_specialists(fresh_env):
    from app import cache, identity, observability
    from app.agents import specialists
    from app.agents.a2a_client import start_clients, stop_clients
    from app.agents.coordinator import LlmCoordinator
    from app.db import init_db
    from app.mesh import AGENTS, SERVICES, mesh

    specialists.MODEL_OVERRIDE = FakeGemini()
    try:
        await init_db()
        await mesh.start(list(SERVICES))
        await start_clients(AGENTS)
        coord = LlmCoordinator(model=FakeGemini())
        ident = identity.sign("C-1001", "llm-sess", ["billing:read", "billing:refund", "knowledge:read"])
        reply = await coord.run(ident, "Refund my express shipping charge and tell me what it costs")
        assert "refunded" in reply
        events = [e for _, e in await cache.trace_read("llm-sess", "0-0", block_ms=10)]
        text = " | ".join(f"{e['agent']}:{e['summary']}" for e in events)
        assert "coordinator:A2A -> billing_agent" in text and "coordinator:A2A -> knowledge_agent" in text
        assert "billing_agent:MCP request_charge_refund" in text
        assert any(e["kind"] == "decision" and "auto_approved" in e["summary"] for e in events)
        cost = await observability.cost_summary()
        assert cost["total_usd"] > 0 and {"coordinator", "billing_agent"} <= set(cost["by_agent"])
    finally:
        specialists.MODEL_OVERRIDE = None
        await stop_clients()
        await mesh.stop()
