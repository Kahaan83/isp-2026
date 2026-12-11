"""Groq adapter (its OpenAI-compatible SDK, free tier)."""

from __future__ import annotations

from fraudlens.agent.providers.base import (
    AssistantTurn,
    Message,
    ProviderError,
    ProviderRateLimited,
    ProviderUnavailable,
    ToolSpec,
)
from fraudlens.agent.providers.openai_compat import (
    parse_openai_response,
    to_openai_messages,
    to_openai_tools,
)

PROVIDER = "groq"


def _retry_after(response) -> float | None:
    value = response.headers.get("retry-after") if response is not None else None
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def map_groq_error(error: Exception) -> ProviderError:
    import groq

    if isinstance(error, groq.RateLimitError):
        return ProviderRateLimited(_retry_after(error.response), f"groq 429: {error}")
    return ProviderUnavailable(f"groq {type(error).__name__}: {error}")


class GroqProvider:
    name = PROVIDER

    def __init__(self, api_key: str, model: str, timeout_s: float = 120.0):
        import groq

        self.model = model
        # No SDK retries: a 429 should reach the fallback chain at once.
        self._client = groq.Groq(api_key=api_key, timeout=timeout_s, max_retries=0)

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn:
        kwargs = {"tools": to_openai_tools(tools), "tool_choice": "auto"} if tools else {}
        try:
            response = self._client.chat.completions.create(
                model=self.model, messages=to_openai_messages(system, messages), **kwargs
            )
        except Exception as e:
            raise map_groq_error(e) from e
        return parse_openai_response(response, provider=PROVIDER, model=self.model)
