"""Settings read from FRAUDLENS_* environment variables and the repo's .env file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FRAUDLENS_",
        env_file=REPO / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Paths (defaults live inside the repo's gitignored folders).
    data_dir: Path = REPO / "data"
    work_dir: Path = REPO / "work"
    models_dir: Path = REPO / "models"

    # Stores. The defaults are local development values, not secrets.
    database_url: str = "postgresql://postgres:postgres@localhost:5432/fraudlens"
    redis_url: str = "redis://localhost:6379/0"
    supabase_url: str | None = None
    supabase_jwks_url: str | None = None

    # Auth.
    auth_mode: Literal["supabase", "test"] = "supabase"
    test_jwt_secret: str | None = None

    # LLM providers.
    llm_provider: Literal["gemini", "groq", "anthropic", "ollama", "fake"] = "gemini"
    llm_fallbacks: list[str] = ["groq"]
    llm_timeout_s: float = 120.0
    # Model ids and free-tier budgets checked 11 Dec 2026 (gemini-2.5-flash shut down 1 Dec
    # 2026; Groq retired llama-3.3-70b-versatile 16 Aug 2026). Confirm the per-minute numbers
    # in AI Studio and the Groq console: providers publish them per project, not in the docs.
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_rpm: int = 15
    gemini_tpm: int = 250_000
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_rpm: int = 30
    groq_tpm: int = 8_000
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    anthropic_rpm: int = 50
    anthropic_tpm: int = 400_000
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"

    # Investigation loop.
    agent_max_tool_calls: int = 12
    agent_timeout_s: int = 300

    # Evidence tools.
    pseudonym_secret: str = "dev-only-pseudonym-secret-change-me"
    duckdb_memory_limit: str = "4GB"
    duckdb_threads: int = 4

    # Embeddings and the MCP tool server.
    embedder: Literal["fastembed", "fake"] = "fastembed"
    embed_cache_dir: Path = REPO / "work" / "fastembed"
    toolserver_url: str = "http://toolserver:8100/mcp"


@lru_cache
def get_settings() -> Settings:
    return Settings()
