"""Anthropic adapter (spec §5.7): built, off by default, used if credits exist.

claude-opus-5-5 with adaptive thinking and explicit effort, tool_choice auto (forced tool use
is a 400 on this model) plus a strict draft_report tool, prompt caching of system + tools, and
server-side refusal fallbacks. stop_reason is checked before content is read; thinking blocks
are kept as raw content and replayed unchanged on the next request.
"""

from __future__ import annotations

from typing import Any

from fraudlens.agent.providers.base import (
    AssistantTurn,
    Message,
    ProviderError,
    ProviderRateLimited,
    ProviderUnavailable,
    ToolCall,
    ToolSpec,
    Usage,
    flattened_call_text,
    flattened_result_text,
    foreign_call_ids,
    inline_refs,
)

PROVIDER = "anthropic"
STRICT_TOOLS = frozenset({"draft_report"})
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16_000
# Keywords strict tool schemas do not accept; draft_report validates them server-side anyway.
_STRICT_UNSUPPORTED = {
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
    "maxItems", "multipleOf",
}
_STOPS = {"tool_use": "tool_use", "max_tokens": "max_tokens", "refusal": "refusal"}


def _strictify(node: Any) -> Any:
    if isinstance(node, dict):
        out = {k: _strictify(v) for k, v in node.items() if k not in _STRICT_UNSUPPORTED}
        if out.get("type") == "object":
            out["additionalProperties"] = False
        return out
    if isinstance(node, list):
        return [_strictify(v) for v in node]
    return node


def to_anthropic_tools(specs: list[ToolSpec]) -> list[dict]:
    tools = []
    for s in specs:
        schema = inline_refs(s.input_schema)
        tool: dict[str, Any] = {"name": s.name, "description": s.description}
        if s.name in STRICT_TOOLS:
            tool["input_schema"] = _strictify(schema)
            tool["strict"] = True
        else:
            tool["input_schema"] = schema
        tools.append(tool)
    if tools:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
    return tools


def to_anthropic_messages(messages: list[Message]) -> list[dict]:
    foreign = foreign_call_ids(messages, PROVIDER)
    out: list[dict] = []

    def add_user_block(block: dict) -> None:
        if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
            out[-1]["content"].append(block)
        else:
            out.append({"role": "user", "content": [block]})

    for m in messages:
        if m["role"] == "user":
            add_user_block({"type": "text", "text": m["content"]})
        elif m["role"] == "tool":
            if m["tool_call_id"] in foreign:
                add_user_block({"type": "text", "text": flattened_result_text(m)})
            else:
                add_user_block({"type": "tool_result", "tool_use_id": m["tool_call_id"],
                                "content": m["content"], "is_error": bool(m.get("is_error"))})
        elif m.get("provider") == PROVIDER and m.get("raw") is not None:
            out.append({"role": "assistant", "content": m["raw"]})
        else:
            out.append({"role": "assistant",
                        "content": [{"type": "text", "text": flattened_call_text(m)}]})
    return out


def parse_anthropic_response(response: Any) -> AssistantTurn:
    data = response if isinstance(response, dict) else response.model_dump(exclude_none=True)
    usage = data.get("usage") or {}
    model = data.get("model") or ""
    stop = _STOPS.get(data.get("stop_reason") or "end_turn", "end")
    blocks = data.get("content") or []
    if stop == "refusal":
        return AssistantTurn("", [], "refusal",
                             Usage(usage.get("input_tokens") or 0, usage.get("output_tokens") or 0),
                             PROVIDER, model, raw=blocks)
    texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
    calls = [ToolCall(b["id"], b["name"], dict(b.get("input") or {}))
             for b in blocks if b.get("type") == "tool_use"]
    if calls:
        stop = "tool_use"
    return AssistantTurn(
        "".join(texts), calls, stop,
        Usage(usage.get("input_tokens") or 0, usage.get("output_tokens") or 0),
        PROVIDER, model, raw=blocks,
    )


def map_anthropic_error(error: Exception) -> ProviderError:
    import anthropic

    if isinstance(error, anthropic.RateLimitError):
        value = error.response.headers.get("retry-after") if error.response else None
        try:
            retry = float(value) if value is not None else None
        except ValueError:
            retry = None
        return ProviderRateLimited(retry, f"anthropic 429: {error}")
    return ProviderUnavailable(f"anthropic {type(error).__name__}: {error}")


class AnthropicProvider:
    name = PROVIDER

    def __init__(self, api_key: str, model: str = "claude-opus-5-5", timeout_s: float = 120.0,
                 effort: str = "high"):
        import anthropic

        self.model = model
        self.effort = effort
        self._client = anthropic.Anthropic(api_key=api_key, timeout=timeout_s, max_retries=1)

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn:
        kwargs: dict[str, Any] = {}
        if tools:
            kwargs = {"tools": to_anthropic_tools(tools), "tool_choice": {"type": "auto"}}
        try:
            response = self._client.beta.messages.create(
                model=self.model,
                max_tokens=MAX_TOKENS,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=to_anthropic_messages(messages),
                thinking={"type": "adaptive"},
                output_config={"effort": self.effort},
                betas=[FALLBACK_BETA],
                fallbacks="default",
                **kwargs,
            )
        except Exception as e:
            raise map_anthropic_error(e) from e
        return parse_anthropic_response(response)
