"""OpenAI chat-completions format, shared by Groq and Ollama."""

from __future__ import annotations

import json
from typing import Any

from fraudlens.agent.providers.base import (
    AssistantTurn,
    Message,
    ToolCall,
    ToolSpec,
    Usage,
    args_json,
    inline_refs,
)

_STOPS = {"tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}


def to_openai_tools(specs: list[ToolSpec]) -> list[dict]:
    return [
        {"type": "function",
         "function": {"name": s.name, "description": s.description,
                      "parameters": inline_refs(s.input_schema)}}
        for s in specs
    ]


def to_openai_messages(system: str, messages: list[Message]) -> list[dict]:
    out: list[dict] = [{"role": "system", "content": system}]
    for m in messages:
        if m["role"] == "user":
            out.append({"role": "user", "content": m["content"]})
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"],
                        "content": m["content"]})
        else:
            msg: dict[str, Any] = {"role": "assistant", "content": m.get("content") or None}
            if m.get("tool_calls"):
                msg["tool_calls"] = [
                    {"id": c.id, "type": "function",
                     "function": {"name": c.name, "arguments": args_json(c.arguments)}}
                    for c in m["tool_calls"]
                ]
            out.append(msg)
    return out


def _parse_args(raw: str | None) -> tuple[dict, str | None]:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError as e:
        return {}, f"arguments are not valid JSON: {e.msg}"
    if not isinstance(value, dict):
        return {}, "arguments JSON is not an object"
    return value, None


def parse_openai_response(response: Any, *, provider: str, model: str) -> AssistantTurn:
    """Parse a chat.completion (an SDK object or its dict)."""
    data = response if isinstance(response, dict) else response.model_dump()
    choice = data["choices"][0]
    message = choice.get("message") or {}
    calls = []
    for i, tc in enumerate(message.get("tool_calls") or []):
        fn = tc.get("function") or {}
        args, error = _parse_args(fn.get("arguments"))
        calls.append(ToolCall(id=tc.get("id") or f"{provider}-{i}", name=fn.get("name") or "",
                              arguments=args, parse_error=error))
    stop = "tool_use" if calls else _STOPS.get(choice.get("finish_reason") or "stop", "end")
    if stop == "tool_use" and not calls:
        stop = "end"
    usage = data.get("usage") or {}
    return AssistantTurn(
        text=message.get("content") or "", tool_calls=calls, stop=stop,
        usage=Usage(usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0),
        provider=provider, model=data.get("model") or model,
    )
