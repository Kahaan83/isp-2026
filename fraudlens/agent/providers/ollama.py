"""Ollama adapter (stretch, spec §4.2): its OpenAI-compatible /v1/chat/completions endpoint."""

from __future__ import annotations

import httpx

from fraudlens.agent.providers.base import (
    AssistantTurn,
    Message,
    ProviderRateLimited,
    ProviderUnavailable,
    ToolSpec,
)
from fraudlens.agent.providers.openai_compat import (
    parse_openai_response,
    to_openai_messages,
    to_openai_tools,
)

PROVIDER = "ollama"


class OllamaProvider:
    name = PROVIDER

    def __init__(self, base_url: str, model: str, timeout_s: float = 300.0):
        self.model = model
        self._url = base_url.rstrip("/") + "/v1/chat/completions"
        self._timeout = timeout_s

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn:
        body = {"model": self.model, "messages": to_openai_messages(system, messages),
                "stream": False}
        if tools:
            body["tools"] = to_openai_tools(tools)
        try:
            r = httpx.post(self._url, json=body, timeout=self._timeout)
        except httpx.HTTPError as e:
            raise ProviderUnavailable(f"ollama: {e}") from e
        if r.status_code == 429:
            raise ProviderRateLimited(None, "ollama 429")
        if r.status_code >= 400:
            raise ProviderUnavailable(f"ollama {r.status_code}: {r.text[:200]}")
        return parse_openai_response(r.json(), provider=PROVIDER, model=self.model)
