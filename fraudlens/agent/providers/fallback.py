"""Provider fallback chain (spec §5.14: Gemini, then Groq) and `build_provider(settings)`."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from fraudlens.agent.providers.base import (
    AssistantTurn,
    LLMProvider,
    Message,
    ProviderRateLimited,
    ProviderUnavailable,
    ToolSpec,
)
from fraudlens.agent.providers.ratelimit import RateLimitedProvider, RateLimiter
from fraudlens.config import Settings

log = logging.getLogger(__name__)

DEFAULT_COOLDOWN_S = 60.0
# One limiter per (provider, model) per process, shared by every investigation, so a new case
# does not start with a fresh per-minute budget. Separate worker processes do not share it.
_LIMITERS: dict[tuple[str, str], RateLimiter] = {}
_LIMITERS_LOCK = threading.Lock()


def shared_limiter(name: str, model: str, rpm: int, tpm: int) -> RateLimiter:
    with _LIMITERS_LOCK:
        limiter = _LIMITERS.get((name, model))
        if limiter is None or (limiter.rpm, limiter.tpm) != (rpm, tpm):
            limiter = _LIMITERS[(name, model)] = RateLimiter(rpm, tpm)
        return limiter


class FallbackProvider:
    """Tries each provider in order. On ProviderRateLimited or ProviderUnavailable it records the
    failure, cools that provider down (retry_after, else 60 s) and moves on.

    Ready providers are tried first, then cooling ones (soonest first). If every provider fails, it
    raises ProviderRateLimited (all were rate limited; retry_after = the shortest) or
    ProviderUnavailable.
    """

    name = "fallback"

    def __init__(self, providers: list[LLMProvider], clock: Callable[[], float] = time.monotonic):
        if not providers:
            raise ValueError("FallbackProvider needs at least one provider")
        self.providers = providers
        self._clock = clock
        self._cool_until: dict[int, float] = {}
        self.last_provider: str | None = None
        self.events: list[dict] = []

    @property
    def model(self) -> str:
        for p in self.providers:
            if p.name == self.last_provider:
                return p.model
        return self.providers[0].model

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn:
        now = self._clock()
        ready = [i for i in range(len(self.providers)) if self._cool_until.get(i, 0) <= now]
        cooling = sorted((i for i in range(len(self.providers)) if i not in ready),
                         key=lambda i: self._cool_until.get(i, 0))
        order = ready + cooling  # cooling ones last, soonest first, rather than not at all
        failures: list[Exception] = []
        for i in order:
            provider = self.providers[i]
            try:
                turn = provider.complete(system, messages, tools)
            except ProviderRateLimited as e:
                self._fail(i, provider, "rate_limited", e, e.retry_after)
                failures.append(e)
            except ProviderUnavailable as e:
                self._fail(i, provider, "unavailable", e, None)
                failures.append(e)
            else:
                self.last_provider = provider.name
                self._cool_until.pop(i, None)
                return turn
        if all(isinstance(e, ProviderRateLimited) for e in failures):
            waits = [e.retry_after for e in failures if e.retry_after is not None]
            raise ProviderRateLimited(min(waits) if waits else None,
                                      "every provider is rate limited")
        raise ProviderUnavailable(
            "every provider failed: " + "; ".join(f"{type(e).__name__}: {e}" for e in failures)
        )

    def _fail(self, i: int, provider: LLMProvider, kind: str, error: Exception,
              retry_after: float | None) -> None:
        self._cool_until[i] = self._clock() + (retry_after or DEFAULT_COOLDOWN_S)
        self.events.append({"provider": provider.name, "error": kind, "detail": str(error)[:200]})
        log.warning("provider %s %s: %s", provider.name, kind, error)


def _make(name: str, s: Settings) -> LLMProvider | None:
    """One limited provider, or None when its key is missing."""
    if name == "gemini":
        if not s.gemini_api_key:
            return None
        from fraudlens.agent.providers.gemini import GeminiProvider

        inner, rpm, tpm = (GeminiProvider(s.gemini_api_key, s.gemini_model, s.llm_timeout_s),
                           s.gemini_rpm, s.gemini_tpm)
    elif name == "groq":
        if not s.groq_api_key:
            return None
        from fraudlens.agent.providers.groq import GroqProvider

        inner, rpm, tpm = (GroqProvider(s.groq_api_key, s.groq_model, s.llm_timeout_s),
                           s.groq_rpm, s.groq_tpm)
    elif name == "anthropic":
        if not s.anthropic_api_key:
            return None
        from fraudlens.agent.providers.anthropic import AnthropicProvider

        inner, rpm, tpm = (AnthropicProvider(s.anthropic_api_key, s.anthropic_model,
                                             s.llm_timeout_s, effort=s.anthropic_effort),
                           s.anthropic_rpm, s.anthropic_tpm)
    elif name == "ollama":
        from fraudlens.agent.providers.ollama import OllamaProvider

        inner, rpm, tpm = (OllamaProvider(s.ollama_url, s.ollama_model, s.llm_timeout_s),
                           1_000, 10_000_000)
    else:
        raise ValueError(f"unknown LLM provider {name!r}")
    return RateLimitedProvider(inner, shared_limiter(name, inner.model, rpm, tpm))


def build_provider(settings: Settings) -> LLMProvider:
    """The configured primary plus `llm_fallbacks`, each behind its own RateLimiter.

    `fake` returns a FakeProvider with the default investigation script (Compose CI). Providers
    without an API key are skipped; it raises ValueError if none is left.
    """
    if settings.llm_provider == "fake":
        from fraudlens.agent.providers.fake import FakeProvider, default_script

        return FakeProvider(default_script())
    names = list(dict.fromkeys([settings.llm_provider, *settings.llm_fallbacks]))
    providers = []
    for name in names:
        p = _make(name, settings)
        if p is None:
            log.warning("LLM provider %s skipped: no API key configured", name)
        else:
            providers.append(p)
    if not providers:
        raise ValueError(f"no usable LLM provider among {names}: set an API key")
    return FallbackProvider(providers)
