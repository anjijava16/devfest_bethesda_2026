"""Shared plumbing for every LlmAgent: model choice, tracing callbacks, cost tracking."""
from __future__ import annotations

import time
from typing import Any

from app.config import get_settings
from app.trace import emit, record_cost

_started: dict[str, float] = {}


def model() -> Any:
    """GPT (OpenAI / Azure OpenAI) and Claude go through ADK's LiteLlm wrapper; Gemini stays native.
    Every agent - coordinator and the four specialists - gets the same choice."""
    choice = get_settings().resolved_model
    if choice.native:
        return choice.route
    from google.adk.models.lite_llm import LiteLlm  # pip install litellm (in requirements.txt)

    return LiteLlm(model=choice.route)


def price_key() -> str:
    choice = get_settings().resolved_model
    return "self-hosted" if choice.provider == "self-hosted" else choice.name


def _sid(ctx: Any) -> str:
    try:
        return ctx.state.get("app_session_id") or "unknown"
    except Exception:
        return "unknown"


def _label(tool: Any) -> tuple[str, str, str]:
    if tool.name.endswith("_agent"):
        return "a2a_call", "a2a_result", f"A2A -> {tool.name}"
    if type(tool).__name__.lower().startswith("mcp"):
        return "tool_call", "tool_result", f"MCP {tool.name}"
    return "tool_call", "tool_result", f"{tool.name}()"


async def before_tool(tool, args, tool_context):
    sid = _sid(tool_context)
    _started[f"{sid}:{tool_context.agent_name}:{tool.name}"] = time.perf_counter()
    call_kind, _, label = _label(tool)
    shown = {k: (v[:300] if isinstance(v, str) else v) for k, v in args.items()}
    await emit(sid, tool_context.agent_name, call_kind, label, shown)
    return None


async def after_tool(tool, args, tool_context, tool_response):
    sid = _sid(tool_context)
    t0 = _started.pop(f"{sid}:{tool_context.agent_name}:{tool.name}", time.perf_counter())
    _, result_kind, _ = _label(tool)
    payload = tool_response if isinstance(tool_response, dict) else {"result": str(tool_response)[:1500]}
    await emit(sid, tool_context.agent_name, result_kind, f"{tool.name} returned", payload,
               latency_ms=(time.perf_counter() - t0) * 1000)
    return None


async def after_model(callback_context, llm_response):
    usage = getattr(llm_response, "usage_metadata", None)
    if usage:
        await record_cost(_sid(callback_context), callback_context.agent_name, price_key(),
                          usage.prompt_token_count or 0, usage.candidates_token_count or 0)
    return None


def callbacks() -> dict[str, Any]:
    return dict(before_tool_callback=before_tool, after_tool_callback=after_tool, after_model_callback=after_model)
