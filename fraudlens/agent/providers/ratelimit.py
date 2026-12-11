"""Client-side request and token budget per provider (free tiers count per minute)."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable

from fraudlens.agent.providers.base import (
    AssistantTurn,
    LLMProvider,
    Message,
    ToolSpec,
    estimate_tokens,
)

WINDOW_S = 60.0


class RateLimiter:
    """Sliding one-minute window of requests and estimated tokens. `acquire` blocks.

    A request larger than the whole token budget still goes through once the window is empty,
    so it fails at the provider (and falls back) instead of waiting forever.
    """

    def __init__(
        self,
        rpm: int,
        tpm: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.rpm = rpm
        self.tpm = tpm
        self._clock = clock
        self._sleep = sleep
        self._events: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()

    def _expire(self, now: float) -> None:
        while self._events and self._events[0][0] <= now - WINDOW_S:
            self._events.popleft()

    def acquire(self, estimated_tokens: int) -> None:
        while True:
            with self._lock:
                now = self._clock()
                self._expire(now)
                used = sum(t for _, t in self._events)
                fits = len(self._events) < self.rpm and used + estimated_tokens <= self.tpm
                if fits or not self._events:
                    self._events.append((now, estimated_tokens))
                    return
                wait = self._events[0][0] + WINDOW_S - now
            self._sleep(max(wait, 0.01))


class RateLimitedProvider:
    """An LLMProvider that waits for its RateLimiter before each request."""

    def __init__(self, inner: LLMProvider, limiter: RateLimiter):
        self.inner = inner
        self.limiter = limiter
        self.name = inner.name
        self.model = inner.model

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn:
        self.limiter.acquire(estimate_tokens(system, messages, tools))
        return self.inner.complete(system, messages, tools)
