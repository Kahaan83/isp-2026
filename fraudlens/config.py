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
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-2.5-flash"
    groq_api_key: str | None = None
    groq_model: str = "llama-3.3-70b-versatile"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-opus-5-5"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"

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
