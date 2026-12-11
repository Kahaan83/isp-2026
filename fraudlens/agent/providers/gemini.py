"""Google Gemini adapter (google-genai SDK, Gemini API free tier)."""

from __future__ import annotations

import itertools
import uuid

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

PROVIDER = "gemini"
_REFUSAL_REASONS = {
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY",
    "LANGUAGE",
}
_MALFORMED_REASONS = {"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS"}


def to_gemini_tools(specs: list[ToolSpec]) -> list[dict]:
    """One Tool holding every function. Schemas go in parameters_json_schema with $refs
    inlined (Gemini's function schemas do not resolve $defs)."""
    if not specs:
        return []
    return [{
        "function_declarations": [
            {"name": s.name, "description": s.description,
             "parameters_json_schema": inline_refs(s.input_schema)}
            for s in specs
        ]
    }]


def to_gemini_contents(messages: list[Message]):
    """Neutral history -> list[types.Content]. Gemini's own turns are replayed verbatim (thought
    signatures); other providers' tool calls and their results become plain text."""
    from google.genai import types

    foreign = foreign_call_ids(messages, PROVIDER)
    contents: list = []
    pending_responses: list = []

    def flush() -> None:
        if pending_responses:
            contents.append(types.Content(role="user", parts=list(pending_responses)))
            pending_responses.clear()

    for m in messages:
        role = m["role"]
        if role == "tool":
            if m["tool_call_id"] in foreign:
                flush()
                contents.append(types.Content(
                    role="user", parts=[types.Part(text=flattened_result_text(m))]))
            else:
                key = "error" if m.get("is_error") else "result"
                pending_responses.append(types.Part(function_response=types.FunctionResponse(
                    id=m["tool_call_id"] if not m["tool_call_id"].startswith("gm-") else None,
                    name=m["name"], response={key: m["content"]},
                )))
            continue
        flush()
        if role == "user":
            contents.append(types.Content(role="user", parts=[types.Part(text=m["content"])]))
        elif m.get("provider") == PROVIDER and m.get("raw") is not None:
            contents.append(m["raw"])
        else:
            contents.append(types.Content(
                role="model", parts=[types.Part(text=flattened_call_text(m))]))
    flush()
    return contents


def parse_gemini_response(response, model: str) -> AssistantTurn:
    usage_md = response.usage_metadata
    usage = Usage(
        (usage_md.prompt_token_count or 0) if usage_md else 0,
        ((usage_md.candidates_token_count or 0) + (usage_md.thoughts_token_count or 0))
        if usage_md else 0,
    )
    if not response.candidates:
        return AssistantTurn("", [], "refusal", usage, PROVIDER, model)
    candidate = response.candidates[0]
    content = candidate.content
    parts = (content.parts if content else None) or []
    texts, calls = [], []
    counter = itertools.count(1)
    for part in parts:
        if part.function_call is not None:
            fc = part.function_call
            calls.append(ToolCall(
                id=fc.id or f"gm-{uuid.uuid4().hex[:8]}-{next(counter)}",
                name=fc.name or "", arguments=dict(fc.args or {}),
            ))
        elif part.text and not part.thought:
            texts.append(part.text)
    reason = candidate.finish_reason.name if candidate.finish_reason else "STOP"
    if calls:
        stop = "tool_use"
    elif reason in _MALFORMED_REASONS:
        detail = candidate.finish_message or reason
        return AssistantTurn(detail, [], "malformed_call", usage, PROVIDER, model, raw=content)
    elif reason == "MAX_TOKENS":
        stop = "max_tokens"
    elif reason in _REFUSAL_REASONS:
        stop = "refusal"
    else:
        stop = "end"
    return AssistantTurn("".join(texts), calls, stop, usage, PROVIDER, model, raw=content)


def _retry_delay(error) -> float | None:
    details = ((error.details or {}).get("error") or {}).get("details") or []
    for d in details:
        delay = d.get("retryDelay") if isinstance(d, dict) else None
        if isinstance(delay, str) and delay.endswith("s"):
            try:
                return float(delay[:-1])
            except ValueError:
                return None
    return None


def map_gemini_error(error: Exception) -> ProviderError:
    from google.genai import errors

    if isinstance(error, errors.APIError):
        if error.code == 429:
            return ProviderRateLimited(_retry_delay(error), f"gemini 429: {error.message}")
        return ProviderUnavailable(f"gemini {error.code}: {error.message}")
    return ProviderUnavailable(f"gemini {type(error).__name__}: {error}")


class GeminiProvider:
    name = PROVIDER

    def __init__(self, api_key: str, model: str, timeout_s: float = 120.0):
        from google import genai
        from google.genai import types

        self.model = model
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_s * 1000))
        )

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AssistantTurn:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            tools=to_gemini_tools(tools) or None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        try:
            response = self._client.models.generate_content(
                model=self.model, contents=to_gemini_contents(messages), config=config
            )
        except Exception as e:  # SDK, HTTP and timeout errors all mean "try the next provider"
            raise map_gemini_error(e) from e
        return parse_gemini_response(response, self.model)
