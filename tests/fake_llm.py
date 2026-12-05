"""A scripted stand-in for Gemini so tests drive the real ADK wiring end to end:
LLM coordinator -> AgentTool(RemoteA2aAgent) -> A2A -> LLM specialist -> McpToolset -> MCP server -> decision engine.
It also reports token usage, so the cost tracker is exercised."""
from __future__ import annotations

from typing import AsyncGenerator

from google.adk.models import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

USAGE = types.GenerateContentResponseUsageMetadata(prompt_token_count=1200, candidates_token_count=80)


def _done(req: LlmRequest) -> list[str]:
    return [p.function_response.name for c in req.contents or [] for p in c.parts or [] if p.function_response]


def _call(name: str, args: dict) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[
        types.Part(function_call=types.FunctionCall(name=name, args=args))]), usage_metadata=USAGE)


def _say(text: str) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]), usage_metadata=USAGE)


PLANS = {
    "billing_agent": [("billing_agent", {"request": "Refund my express shipping charge"}),
                      ("knowledge_agent", {"request": "How much is express shipping?"})],
    "request_charge_refund": [("list_charges", {}), ("request_charge_refund", {"charge_id": "CH-501"})],
    "search_policies": [("search_policies", {"query": "express shipping cost"})],
}


class FakeGemini(BaseLlm):
    model: str = "fake-gemini"

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False
                                     ) -> AsyncGenerator[LlmResponse, None]:
        tools, done = set(llm_request.tools_dict), _done(llm_request)
        plan = next((p for key, p in PLANS.items() if key in tools), [])
        for name, args in plan:
            if name not in done:
                yield _call(name, args)
                return
        yield _say("Your express shipping charge is refunded.")
