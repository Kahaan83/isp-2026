"""Provider-neutral types for the agent loop (spec §5.7).

Messages use our own format, so a case can move between providers mid-investigation:

    {"role": "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [ToolCall...], "provider": str, "raw": Any}
    {"role": "tool", "tool_call_id": str, "name": str, "content": str, "is_error": bool}

`raw` is the provider's native assistant content (Gemini thought signatures, Anthropic thinking
blocks). An adapter replays it only for its own turns; turns from another provider are rebuilt
from text and tool calls.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Message = dict[str, Any]
# malformed_call: the provider rejected the model's own tool call (Gemini MALFORMED_FUNCTION_CALL);
# the loop answers with a correction instead of a tool result.
Stop = Literal["tool_use", "end", "max_tokens", "refusal", "malformed_call"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    # Set when the provider returned arguments that are not a JSON object.
    parse_error: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class AssistantTurn:
    text: str
    tool_calls: list[ToolCall]
    stop: Stop
    usage: Usage
    provider: str
    model: str
    raw: Any = field(default=None, repr=False)


class LLMProvider(Protocol):
    name: str
    model: str

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn: ...


class ProviderError(Exception):
    """Base for errors the fallback chain acts on."""


class ProviderRateLimited(ProviderError):
    def __init__(self, retry_after: float | None = None, message: str = "rate limited"):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderUnavailable(ProviderError):
    pass


def assistant_message(turn: AssistantTurn) -> Message:
    return {
        "role": "assistant",
        "content": turn.text,
        "tool_calls": list(turn.tool_calls),
        "provider": turn.provider,
        "raw": turn.raw,
    }


def tool_message(call: ToolCall, content: str, *, is_error: bool) -> Message:
    return {
        "role": "tool",
        "tool_call_id": call.id,
        "name": call.name,
        "content": content,
        "is_error": is_error,
    }


def args_json(arguments: dict) -> str:
    return json.dumps(arguments, ensure_ascii=False)


def flattened_call_text(message: Message) -> str:
    """Text stand-in for another provider's tool-calling turn."""
    calls = "; ".join(f"{c.name}({args_json(c.arguments)}) [id {c.id}]"
                      for c in message.get("tool_calls") or [])
    parts = [message.get("content") or "", f"(Earlier step) I called: {calls}" if calls else ""]
    return "\n".join(p for p in parts if p) or "(no text)"


def flattened_result_text(message: Message) -> str:
    label = "error" if message.get("is_error") else "result"
    return f"(Earlier step) {message['name']} [id {message['tool_call_id']}] {label}:\n" \
           f"{message['content']}"


def foreign_call_ids(messages: list[Message], provider: str) -> set[str]:
    """Ids of tool calls made by a provider other than `provider` (or with no native content)."""
    ids: set[str] = set()
    for m in messages:
        if m["role"] == "assistant" and (m.get("provider") != provider or m.get("raw") is None):
            ids.update(c.id for c in m.get("tool_calls") or [])
    return ids


def inline_refs(schema: dict) -> dict:
    """Copy of a JSON Schema with every local $ref replaced by its $defs entry, $defs dropped."""
    defs = schema.get("$defs") or schema.get("definitions") or {}

    def resolve(node: Any, seen: tuple[str, ...]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith(("#/$defs/", "#/definitions/")):
                name = ref.rsplit("/", 1)[1]
                if name in seen:
                    raise ValueError(f"recursive schema reference {name!r} cannot be inlined")
                target = resolve(copy.deepcopy(defs[name]), (*seen, name))
                extra = {k: resolve(v, seen) for k, v in node.items() if k != "$ref"}
                return {**target, **extra}
            return {k: resolve(v, seen) for k, v in node.items()
                    if k not in ("$defs", "definitions")}
        if isinstance(node, list):
            return [resolve(v, seen) for v in node]
        return node

    return resolve(schema, ())


def estimate_tokens(system: str, messages: list[Message], tools: list[ToolSpec]) -> int:
    """Rough request size (4 characters per token) for the rate limiter."""
    size = len(system) + sum(len(json.dumps(t.input_schema)) + len(t.description) for t in tools)
    for m in messages:
        size += len(m.get("content") or "")
        size += sum(len(args_json(c.arguments)) for c in m.get("tool_calls") or [])
    return size // 4 + 1
