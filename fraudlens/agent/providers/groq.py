"""Groq adapter (its OpenAI-compatible SDK, free tier)."""

from __future__ import annotations

import itertools
import re

from fraudlens.agent.providers.base import (
    AssistantTurn,
    Message,
    ProviderError,
    ProviderRateLimited,
    ProviderUnavailable,
    ToolCall,
    ToolSpec,
    Usage,
)
from fraudlens.agent.providers.openai_compat import (
    parse_openai_response,
    to_openai_messages,
    to_openai_tools,
)

PROVIDER = "groq"
_bad_ids = itertools.count(1)


def _retry_after(response) -> float | None:
    value = response.headers.get("retry-after") if response is not None else None
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def bad_tool_call_turn(error: Exception, model: str) -> AssistantTurn | None:
    """Groq validates tool-call JSON itself and answers 400 tool_use_failed when the model wrote
    a broken call. That is the model's mistake, not an outage: turn it into a call with
    parse_error so the loop returns an is_error result and the model retries."""
    import groq

    if not isinstance(error, groq.BadRequestError) or not isinstance(error.body, dict):
        return None
    detail = error.body.get("error", error.body)
    if not isinstance(detail, dict) or detail.get("code") != "tool_use_failed":
        return None
    generation = str(detail.get("failed_generation") or detail.get("message") or "")
    match = re.search(r"<function=([\w-]+)", generation) or re.search(
        r'"name"\s*:\s*"([\w-]+)"', generation)
    call = ToolCall(
        id=f"groq-bad-{next(_bad_ids)}", name=match.group(1) if match else "unknown_tool",
        arguments={}, parse_error=f"the tool call was not valid JSON: {generation[:500]}",
    )
    return AssistantTurn("", [call], "tool_use", Usage(0, 0), PROVIDER, model)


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
            turn = bad_tool_call_turn(e, self.model)
            if turn is not None:
                return turn
            raise map_groq_error(e) from e
        return parse_openai_response(response, provider=PROVIDER, model=self.model)
