"""Scripted provider for tests and the Compose CI stack (FRAUDLENS_LLM_PROVIDER=fake)."""

from __future__ import annotations

import copy
from collections.abc import Sequence

from fraudlens.agent.providers.base import (
    AssistantTurn,
    Message,
    ToolCall,
    ToolSpec,
    Usage,
)


class FakeProvider:
    """Returns scripted turns in order; an exception in the script is raised instead.

    Every call is recorded in `calls` as {"system", "messages", "tools"} (a snapshot), so tests
    can check exactly what the model was shown.
    """

    def __init__(
        self,
        script: Sequence[AssistantTurn | BaseException],
        *,
        name: str = "fake",
        model: str = "fake-1",
    ):
        self.script = list(script)
        self.name = name
        self.model = model
        self.calls: list[dict] = []
        self._next = 0

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn:
        self.calls.append(
            {"system": system, "messages": copy.deepcopy(messages), "tools": list(tools)}
        )
        if self._next >= len(self.script):
            raise RuntimeError(f"FakeProvider script exhausted after {self._next} turns")
        item = self.script[self._next]
        self._next += 1
        if isinstance(item, BaseException):
            raise item
        return item


def _call(i: int, name: str, **arguments) -> ToolCall:
    return ToolCall(id=f"fake-{i}", name=name, arguments=arguments)


def _turn(*calls: ToolCall, text: str = "") -> AssistantTurn:
    return AssistantTurn(
        text=text, tool_calls=list(calls), stop="tool_use" if calls else "end",
        usage=Usage(0, 0), provider="fake", model="fake-1",
    )


def default_script() -> list[AssistantTurn]:
    """A fixed investigation for the Compose stack: evidence, regulations, a cautious report.

    The report recommends needs_more_info with no citations, so it validates against the
    CaseReport schema without depending on corpus text. If draft_report is missing (P3 not yet
    on the tool server) or rejects it, the loop records a needs_more_info report itself.
    """
    report = {
        "summary": "Automated test investigation (FakeProvider): evidence was collected but no "
                   "model reviewed it.",
        "timeline": [],
        "network": {"nodes": ["SUBJECT"], "edges": [], "highlighted_patterns": []},
        "typology": "UNCLEAR",
        "typology_rationale": "Not assessed: scripted test provider.",
        "kyc_mismatch": {"observed": "not assessed", "declared": "not assessed",
                         "assessment": "not assessed"},
        "citations": [],
        "recommendation": "needs_more_info",
        "mule_hold_suggested": False,
        "confidence": "low",
        "confidence_score": 0.0,
        "evidence_refs": [],
    }
    return [
        _turn(
            _call(1, "get_transactions", account="SUBJECT", window_hours=72, direction="both"),
            _call(2, "get_network", account="SUBJECT", hops=2, window_hours=168),
            _call(3, "get_customer_profile", account="SUBJECT"),
            text="Collecting evidence for the subject.",
        ),
        _turn(_call(4, "search_regulations", query="suspicious transaction report timing", k=3)),
        _turn(_call(5, "draft_report", report=report)),
        # Reached only if draft_report failed: the loop nudges once, then gives up.
        _turn(text="Report drafted."),
        _turn(text="No further evidence available."),
    ]
