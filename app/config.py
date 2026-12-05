"""Every setting in one place. Env vars or .env override all of them.

Laptop: SQLite + fakeredis + Qdrant in memory, and all 8 services (4 MCP servers, 4 A2A agents)
        run inside the API process over in-memory ASGI transports. One command, zero infra.
Prod:   set the *_URL variables and each service is its own deployment.
"""
from __future__ import annotations

import os
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "local"

    # --- session store + system of record: SQLite locally, Postgres in prod -----
    database_url: str = "sqlite+aiosqlite:///./shop.db"
    redis_url: str = ""  # empty -> fakeredis (in-process only)

    # --- RAG ----------------------------------------------------------------------
    rag_backend: str = "qdrant"   # qdrant | pgvector
    qdrant_url: str = ""          # empty -> Qdrant local mode in memory
    qdrant_path: str = ""         # or a folder for Qdrant local mode on disk
    embedding_model: str = "hashing"  # hashing (offline) | openai/text-embedding-3-small | gemini-embedding-001
    embedding_dim: int = 1024
    upload_dir: str = "./data/uploads"   # where the ingestion service keeps the original files
    ingest_max_bytes: int = 20_000_000   # per upload request
    chunk_chars: int = 900               # target chunk size for uploaded documents

    # --- agents / models -------------------------------------------------------------
    agent_mode: str = "auto"      # auto | llm | scripted
    # empty = pick from whichever key is set: OPENAI_API_KEY -> gpt-4.1, ANTHROPIC_API_KEY -> claude-sonnet-5-5,
    # GOOGLE_API_KEY / Vertex -> gemini-2.5-flash. Or name one:
    #   MODEL=gpt-4.1 | gpt-4.1-mini | gpt-4o            (OpenAI, via LiteLLM)
    #   MODEL=claude-sonnet-5-5 | claude-haiku-5-5       (Anthropic, via LiteLLM)
    #   MODEL=azure/<your-deployment>                    (Azure OpenAI, via LiteLLM)
    #   MODEL=gemini-2.5-flash                           (Gemini, native ADK)
    #   MODEL=litellm/ollama_chat/llama3.1               (self-hosted, any LiteLLM route)
    model: str = ""

    # --- identity / security ---------------------------------------------------------
    signing_key: str = "dev-only-change-me"   # HMAC key for user tokens and agent envelopes
    token_ttl_s: int = 3600
    service_token: str = "dev-service-token"  # bearer between services (MCP + A2A)
    max_body_bytes: int = 64_000
    rate_limit_per_minute: int = 30
    max_message_chars: int = 2000
    allowed_origins: str = "http://localhost:8000,http://127.0.0.1:8000"

    # --- policy ----------------------------------------------------------------------
    auto_approve_limit: float = 35.0

    @property
    def resolved_model(self) -> "ModelChoice":
        return resolve_model(self.model)

    @property
    def resolved_mode(self) -> str:
        if self.agent_mode != "auto":
            return self.agent_mode
        return "llm" if self.resolved_model.has_credentials else "scripted"

    def service_url(self, name: str) -> str:
        """BILLING_AGENT_URL, BILLING_MCP_URL, ... empty means run it in-process."""
        return os.getenv(name.upper().replace("-", "_") + "_URL", "").rstrip("/")


class ModelChoice:
    """What the agents run on. `adk_model` is what LlmAgent(model=...) gets: a Gemini name (native) or a LiteLLM route."""

    def __init__(self, provider: str, name: str, route: str) -> None:
        self.provider, self.name, self.route = provider, name, route

    @property
    def native(self) -> bool:
        return self.provider == "google"

    @property
    def has_credentials(self) -> bool:
        env = os.environ
        return {
            "openai": bool(env.get("OPENAI_API_KEY")),
            "anthropic": bool(env.get("ANTHROPIC_API_KEY")),
            "azure": bool(env.get("AZURE_API_KEY") and env.get("AZURE_API_BASE")),
            "google": bool(env.get("GOOGLE_API_KEY")) or env.get("GOOGLE_GENAI_USE_VERTEXAI", "").lower() in ("1", "true"),
            "self-hosted": False,  # nothing to detect: set AGENT_MODE=llm yourself
        }.get(self.provider, False)

    def __repr__(self) -> str:
        return f"{self.provider}:{self.name}"


def resolve_model(model: str) -> ModelChoice:
    m = (model or "").strip()
    if not m:  # auto: first provider with a key wins
        if os.getenv("OPENAI_API_KEY"):
            m = "gpt-4.1"
        elif os.getenv("ANTHROPIC_API_KEY"):
            m = "claude-sonnet-5-5"
        elif os.getenv("AZURE_API_KEY") and os.getenv("AZURE_DEPLOYMENT"):
            m = f"azure/{os.getenv('AZURE_DEPLOYMENT')}"
        else:
            m = "gemini-2.5-flash"
    if m.startswith("litellm/"):
        route = m.removeprefix("litellm/")
        prefix = route.split("/", 1)[0]
        provider = prefix if prefix in ("openai", "anthropic", "azure") else "self-hosted"
        return ModelChoice(provider, route.split("/", 1)[-1], route)
    if m.startswith("openai/"):
        return ModelChoice("openai", m.split("/", 1)[1], m)
    if m.startswith("anthropic/"):
        return ModelChoice("anthropic", m.split("/", 1)[1], m)
    if m.startswith("azure/"):
        return ModelChoice("azure", m.split("/", 1)[1], m)
    if m.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")):
        return ModelChoice("openai", m, f"openai/{m}")
    if m.startswith("claude"):
        return ModelChoice("anthropic", m, f"anthropic/{m}")
    return ModelChoice("google", m, m)


# Prices per 1M tokens (input, output) in USD, used by the cost tracker. These are published list prices as I
# last knew them - check your provider's price page and your contract, then edit. A model missing here is
# still tracked (tokens), priced at $0, with a warning in the log.
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4o": (2.50, 10.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "self-hosted": (0.0, 0.0),
}


@lru_cache
def get_settings() -> Settings:
    return Settings()
