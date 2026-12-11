"""Model-agnostic providers, rate limiting and fallback (Task 4.1). No network."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from fraudlens.agent.providers.base import (
    AssistantTurn,
    ProviderRateLimited,
    ProviderUnavailable,
    ToolCall,
    ToolSpec,
    Usage,
    assistant_message,
    inline_refs,
    tool_message,
)
from fraudlens.agent.providers.fake import FakeProvider
from fraudlens.agent.providers.fallback import FallbackProvider, build_provider
from fraudlens.agent.providers.ratelimit import RateLimiter
from tests.p3_fakes import CaseReport

FIXTURES = Path(__file__).parent / "fixtures" / "providers"
TYPOLOGIES = {
    "FAN-OUT", "FAN-IN", "GATHER-SCATTER", "SCATTER-GATHER", "CYCLE", "RANDOM", "BIPARTITE",
    "STACK", "NONE", "UNCLEAR",
}


def _draft_report_spec() -> ToolSpec:
    schema = {
        "type": "object",
        "properties": {"report": {"$ref": "#/$defs/CaseReport"}},
        "required": ["report"],
        "$defs": {"CaseReport": CaseReport.model_json_schema(ref_template="#/$defs/{model}")},
    }
    # Pydantic nests the sub-models' $defs inside CaseReport's schema; hoist them like MCP does.
    schema["$defs"].update(schema["$defs"]["CaseReport"].pop("$defs"))
    return ToolSpec("draft_report", "Save the case report.", schema)


def _turn(*calls, text="", stop="tool_use", provider="fake") -> AssistantTurn:
    return AssistantTurn(
        text=text, tool_calls=list(calls), stop=stop, usage=Usage(10, 5),
        provider=provider, model="m",
    )


def _end(text="done", provider="fake") -> AssistantTurn:
    return _turn(text=text, stop="end", provider=provider)


# --- FakeProvider -------------------------------------------------------------------------


def test_fake_provider_replays_script():
    t1 = _turn(ToolCall("c1", "get_transactions", {"account": "SUBJECT"}))
    fake = FakeProvider([t1, _end()])
    tools = [ToolSpec("get_transactions", "d", {"type": "object"})]
    assert fake.complete("sys", [{"role": "user", "content": "go"}], tools) is t1
    assert fake.complete("sys", [], tools).stop == "end"
    assert fake.calls[0]["system"] == "sys"
    assert fake.calls[0]["messages"] == [{"role": "user", "content": "go"}]
    assert [t.name for t in fake.calls[0]["tools"]] == ["get_transactions"]
    with pytest.raises(RuntimeError, match="script"):
        fake.complete("sys", [], tools)


def test_fake_provider_raises_scripted_errors():
    fake = FakeProvider([ProviderRateLimited(retry_after=3), _end()])
    with pytest.raises(ProviderRateLimited):
        fake.complete("s", [], [])
    assert fake.complete("s", [], []).stop == "end"


def test_fake_provider_records_a_snapshot_of_messages():
    fake = FakeProvider([_end()])
    messages = [{"role": "user", "content": "go"}]
    fake.complete("s", messages, [])
    messages.append({"role": "user", "content": "later"})
    assert len(fake.calls[0]["messages"]) == 1


# --- Schema converters ----------------------------------------------------------------------


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _report_schema(converted_params: dict) -> dict:
    return converted_params["properties"]["report"]


def _assert_report_schema_intact(report: dict) -> None:
    assert not any("$ref" in d for d in _walk(report)), "refs must be inlined"
    assert set(report["required"]) == set(CaseReport.model_json_schema()["required"])
    assert set(report["properties"]["typology"]["enum"]) == TYPOLOGIES
    assert set(report["properties"]["recommendation"]["enum"]) == {
        "escalate", "close", "needs_more_info",
    }
    citation = report["properties"]["citations"]["items"]
    assert set(citation["required"]) == {"clause_id", "quote", "supports"}
    assert set(report["properties"]["kyc_mismatch"]["required"]) == {
        "observed", "declared", "assessment",
    }


def test_inline_refs_resolves_nested_defs():
    inlined = inline_refs(_draft_report_spec().input_schema)
    assert "$defs" not in inlined
    _assert_report_schema_intact(_report_schema(inlined))


def test_converters_preserve_required_and_enums():
    from fraudlens.agent.providers.anthropic import to_anthropic_tools
    from fraudlens.agent.providers.gemini import to_gemini_tools
    from fraudlens.agent.providers.openai_compat import to_openai_tools

    spec = _draft_report_spec()

    gemini = to_gemini_tools([spec])
    decl = gemini[0]["function_declarations"][0]
    assert decl["name"] == "draft_report"
    _assert_report_schema_intact(_report_schema(decl["parameters_json_schema"]))

    openai = to_openai_tools([spec])
    assert openai[0]["type"] == "function"
    assert openai[0]["function"]["name"] == "draft_report"
    _assert_report_schema_intact(_report_schema(openai[0]["function"]["parameters"]))

    anthropic = to_anthropic_tools([spec])
    tool = anthropic[0]
    assert tool["name"] == "draft_report" and tool["strict"] is True
    report = _report_schema(tool["input_schema"])
    _assert_report_schema_intact(report)
    # strict tools need closed objects throughout
    objects = [d for d in _walk(tool["input_schema"]) if d.get("type") == "object"]
    assert objects and all(d.get("additionalProperties") is False for d in objects)


def test_anthropic_tools_cache_the_tool_list_and_only_draft_report_is_strict():
    from fraudlens.agent.providers.anthropic import to_anthropic_tools

    tools = to_anthropic_tools(
        [ToolSpec("get_network", "d", {"type": "object", "properties": {}}), _draft_report_spec()]
    )
    assert "strict" not in tools[0]
    assert tools[-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in tools[0]


# --- Response parsers -----------------------------------------------------------------------


def test_gemini_parser_extracts_tool_calls():
    from google.genai import types

    from fraudlens.agent.providers.gemini import parse_gemini_response

    raw = json.loads((FIXTURES / "gemini_tool_call.json").read_text())
    resp = types.GenerateContentResponse.model_validate(raw)
    turn = parse_gemini_response(resp, model="gemini-3.5-flash-lite")
    assert turn.stop == "tool_use"
    assert turn.provider == "gemini" and turn.model == "gemini-3.5-flash-lite"
    assert [c.name for c in turn.tool_calls] == ["get_transactions", "get_network"]
    assert turn.tool_calls[0].arguments == {
        "account": "SUBJECT", "window_hours": 72, "direction": "both",
    }
    ids = [c.id for c in turn.tool_calls]
    assert all(ids) and len(set(ids)) == 2
    assert turn.text == "Looking at the subject's recent transactions first."
    assert turn.usage == Usage(1834, 61 + 212)
    # The native content (with thought signatures) is kept for replay to Gemini.
    assert turn.raw.parts[1].thought_signature


def test_gemini_parser_maps_finish_reasons():
    from google.genai import types

    from fraudlens.agent.providers.gemini import parse_gemini_response

    def resp(reason):
        return types.GenerateContentResponse.model_validate(
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "x"}]},
                             "finishReason": reason}]}
        )

    assert parse_gemini_response(resp("STOP"), "m").stop == "end"
    assert parse_gemini_response(resp("MAX_TOKENS"), "m").stop == "max_tokens"
    assert parse_gemini_response(resp("SAFETY"), "m").stop == "refusal"
    blocked = types.GenerateContentResponse.model_validate(
        {"promptFeedback": {"blockReason": "SAFETY"}}
    )
    assert parse_gemini_response(blocked, "m").stop == "refusal"


def test_openai_parser_extracts_tool_calls_and_flags_bad_json():
    from fraudlens.agent.providers.openai_compat import parse_openai_response

    raw = json.loads((FIXTURES / "groq_tool_call.json").read_text())
    turn = parse_openai_response(raw, provider="groq", model="openai/gpt-oss-120b")
    assert turn.stop == "tool_use" and turn.usage == Usage(2100, 40)
    good, bad = turn.tool_calls
    assert (good.id, good.name, good.arguments, good.parse_error) == (
        "call_a1", "get_customer_profile", {"account": "SUBJECT"}, None,
    )
    assert bad.arguments == {} and "JSON" in bad.parse_error


def test_anthropic_parser_keeps_thinking_blocks_and_maps_refusal():
    from fraudlens.agent.providers.anthropic import parse_anthropic_response

    raw = json.loads((FIXTURES / "anthropic_tool_call.json").read_text())
    turn = parse_anthropic_response(raw)
    assert turn.stop == "tool_use" and turn.provider == "anthropic"
    expected = ToolCall("toolu_1", "get_network", {"account": "SUBJECT", "hops": 2})
    assert turn.tool_calls == [expected]
    assert turn.text == "Checking the network."
    assert turn.raw[0]["type"] == "thinking" and turn.raw[0]["signature"] == "sig-fixture"

    refusal = dict(raw, stop_reason="refusal", content=[{"type": "text", "text": "no"}])
    turn = parse_anthropic_response(refusal)
    assert turn.stop == "refusal" and turn.tool_calls == []


# --- History conversion ---------------------------------------------------------------------


def _history(first_provider: str, raw=None) -> list[dict]:
    call = ToolCall("c1", "get_transactions", {"account": "SUBJECT"})
    turn = AssistantTurn("", [call], "tool_use", Usage(1, 1), first_provider, "m", raw=raw)
    return [
        {"role": "user", "content": "Investigate."},
        assistant_message(turn),
        tool_message(call, '{"rows":1}', is_error=False),
    ]


def test_gemini_history_replays_native_content_and_function_responses():
    from google.genai import types

    from fraudlens.agent.providers.gemini import to_gemini_contents

    native = types.Content(
        role="model",
        parts=[types.Part(
            function_call=types.FunctionCall(name="get_transactions", args={"account": "SUBJECT"}),
            thought_signature=b"sig",
        )],
    )
    contents = to_gemini_contents(_history("gemini", raw=native))
    assert contents[1] is native
    response = contents[2].parts[0].function_response
    assert response.name == "get_transactions"
    assert response.response == {"result": '{"rows":1}'}


def test_gemini_history_flattens_another_providers_tool_calls_to_text():
    from fraudlens.agent.providers.gemini import to_gemini_contents

    contents = to_gemini_contents(_history("groq"))
    assert all(p.function_call is None and p.function_response is None
               for c in contents for p in c.parts)
    assert "get_transactions" in contents[1].parts[0].text
    assert '{"rows":1}' in contents[2].parts[0].text


def test_openai_history_uses_native_tool_messages():
    from fraudlens.agent.providers.openai_compat import to_openai_messages

    msgs = to_openai_messages("sys", _history("gemini"))
    assert msgs[0] == {"role": "system", "content": "sys"}
    assert msgs[2]["tool_calls"][0]["function"] == {
        "name": "get_transactions", "arguments": '{"account": "SUBJECT"}',
    }
    assert msgs[3] == {"role": "tool", "tool_call_id": "c1", "content": '{"rows":1}'}


def test_anthropic_history_replays_own_blocks_and_groups_tool_results():
    from fraudlens.agent.providers.anthropic import to_anthropic_messages

    own = [{"type": "tool_use", "id": "c1", "name": "get_transactions", "input": {}}]
    msgs = to_anthropic_messages(_history("anthropic", raw=own))
    assert msgs[1] == {"role": "assistant", "content": own}
    assert msgs[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "c1", "content": '{"rows":1}', "is_error": False}
    ]
    foreign = to_anthropic_messages(_history("gemini"))
    assert foreign[1]["content"][0]["type"] == "text"
    assert foreign[2]["content"][0]["type"] == "text"


# --- Error mapping --------------------------------------------------------------------------


def _httpx_response(status: int, headers=None) -> httpx.Response:
    return httpx.Response(status, headers=headers or {},
                          request=httpx.Request("POST", "https://x.test"))


def test_gemini_errors_map_to_provider_errors():
    from google.genai import errors

    from fraudlens.agent.providers.gemini import map_gemini_error

    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "quota",
                      "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                   "retryDelay": "17s"}]}}
    err = map_gemini_error(errors.ClientError(429, body))
    assert isinstance(err, ProviderRateLimited) and err.retry_after == 17.0
    assert isinstance(map_gemini_error(errors.ServerError(503, {"error": {}})), ProviderUnavailable)
    assert isinstance(map_gemini_error(errors.ClientError(404, {"error": {}})), ProviderUnavailable)
    assert isinstance(map_gemini_error(TimeoutError()), ProviderUnavailable)


def test_groq_errors_map_to_provider_errors():
    import groq

    from fraudlens.agent.providers.groq import map_groq_error

    limited = groq.RateLimitError("slow down", response=_httpx_response(429, {"retry-after": "4"}),
                                  body=None)
    err = map_groq_error(limited)
    assert isinstance(err, ProviderRateLimited) and err.retry_after == 4.0
    down = groq.InternalServerError("boom", response=_httpx_response(500), body=None)
    assert isinstance(map_groq_error(down), ProviderUnavailable)


def test_anthropic_errors_map_to_provider_errors():
    import anthropic

    from fraudlens.agent.providers.anthropic import map_anthropic_error

    def resp(status, headers=None):
        import httpx2

        return httpx2.Response(status, headers=headers or {},
                               request=httpx2.Request("POST", "https://x.test"))

    limited = anthropic.RateLimitError("slow", response=resp(429, {"retry-after": "9"}), body=None)
    err = map_anthropic_error(limited)
    assert isinstance(err, ProviderRateLimited) and err.retry_after == 9.0
    overloaded = anthropic.APIStatusError("overloaded", response=resp(529), body=None)
    assert isinstance(map_anthropic_error(overloaded), ProviderUnavailable)


# --- Rate limiter ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_rate_limiter_blocks_until_window():
    clock = FakeClock()
    limiter = RateLimiter(rpm=2, tpm=10_000, clock=clock, sleep=clock.sleep)
    limiter.acquire(100)
    clock.now += 10
    limiter.acquire(100)
    assert clock.slept == []
    limiter.acquire(100)  # third request in the same minute waits for the first to expire
    assert clock.slept == [pytest.approx(50.0)]
    assert clock.now == pytest.approx(1060.0)


def test_rate_limiter_counts_tokens_per_minute():
    clock = FakeClock()
    limiter = RateLimiter(rpm=100, tpm=1_000, clock=clock, sleep=clock.sleep)
    limiter.acquire(700)
    clock.now += 5
    limiter.acquire(700)
    assert clock.slept == [pytest.approx(55.0)]


def test_rate_limiter_lets_one_oversized_request_through_an_empty_window():
    clock = FakeClock()
    limiter = RateLimiter(rpm=10, tpm=1_000, clock=clock, sleep=clock.sleep)
    limiter.acquire(5_000)
    assert clock.slept == []


# --- Fallback -------------------------------------------------------------------------------


def test_fallback_provider_moves_on_rate_limit():
    primary = FakeProvider([ProviderRateLimited(retry_after=30)], name="gemini")
    secondary = FakeProvider([_end("from groq", provider="groq"),
                              _end("again", provider="groq")], name="groq")
    clock = FakeClock()
    fb = FallbackProvider([primary, secondary], clock=clock)
    turn = fb.complete("s", [], [])
    assert turn.text == "from groq" and turn.provider == "groq"
    assert fb.last_provider == "groq"
    assert fb.events[-1]["provider"] == "gemini" and fb.events[-1]["error"] == "rate_limited"
    # The rate-limited primary is skipped while it cools down.
    assert fb.complete("s", [], []).text == "again"
    assert len(primary.calls) == 1


def test_fallback_retries_primary_after_cooldown():
    primary = FakeProvider([ProviderRateLimited(retry_after=30), _end("primary back")],
                           name="gemini")
    secondary = FakeProvider([_end("g", provider="groq")], name="groq")
    clock = FakeClock()
    fb = FallbackProvider([primary, secondary], clock=clock)
    fb.complete("s", [], [])
    clock.now += 31
    assert fb.complete("s", [], []).text == "primary back"


def test_fallback_moves_on_unavailable():
    primary = FakeProvider([ProviderUnavailable("down")], name="gemini")
    secondary = FakeProvider([_end("ok", provider="groq")], name="groq")
    assert FallbackProvider([primary, secondary]).complete("s", [], []).text == "ok"


def test_fallback_raises_when_all_fail():
    a = FakeProvider([ProviderRateLimited(retry_after=20)], name="gemini")
    b = FakeProvider([ProviderRateLimited(retry_after=5)], name="groq")
    with pytest.raises(ProviderRateLimited) as info:
        FallbackProvider([a, b]).complete("s", [], [])
    assert info.value.retry_after == 5

    c = FakeProvider([ProviderRateLimited(retry_after=20)], name="gemini")
    d = FakeProvider([ProviderUnavailable("down")], name="groq")
    with pytest.raises(ProviderUnavailable):
        FallbackProvider([c, d]).complete("s", [], [])


def test_fallback_tries_cooling_providers_when_nothing_else_is_left():
    clock = FakeClock()
    a = FakeProvider([ProviderRateLimited(retry_after=60), _end("a again")], name="gemini")
    fb = FallbackProvider([a], clock=clock)
    with pytest.raises(ProviderRateLimited):
        fb.complete("s", [], [])
    assert fb.complete("s", [], []).text == "a again"


# --- build_provider -------------------------------------------------------------------------


def _settings(**kw):
    from fraudlens.config import Settings

    return Settings(_env_file=None, **kw)


def test_build_provider_wires_primary_and_fallbacks():
    p = build_provider(_settings(llm_provider="gemini", llm_fallbacks=["groq"],
                                 gemini_api_key="g", groq_api_key="q"))
    assert isinstance(p, FallbackProvider)
    assert [x.name for x in p.providers] == ["gemini", "groq"]


def test_build_provider_skips_providers_without_keys():
    p = build_provider(_settings(llm_provider="gemini", llm_fallbacks=["groq"],
                                 gemini_api_key="g", groq_api_key=None))
    assert [x.name for x in p.providers] == ["gemini"]
    with pytest.raises(ValueError, match="no usable LLM provider"):
        build_provider(_settings(llm_provider="gemini", llm_fallbacks=["groq"],
                                 gemini_api_key=None, groq_api_key=None))


def test_build_provider_fake_uses_the_default_script():
    p = build_provider(_settings(llm_provider="fake"))
    assert p.name == "fake"
    names = [c.name for t in p.script for c in t.tool_calls]
    assert names[:3] == ["get_transactions", "get_network", "get_customer_profile"]
    assert "draft_report" in names


# --- Live (opt-in) --------------------------------------------------------------------------

LIVE_TOOL = ToolSpec(
    "get_weather", "Weather for a city.",
    {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
)


@pytest.mark.live
def test_live_gemini_tool_call():
    from fraudlens.agent.providers.gemini import GeminiProvider
    from fraudlens.config import get_settings

    s = get_settings()
    if not s.gemini_api_key:
        pytest.skip("FRAUDLENS_GEMINI_API_KEY not set")
    turn = GeminiProvider(s.gemini_api_key, s.gemini_model).complete(
        "Use the tool.", [{"role": "user", "content": "Weather in Pune?"}], [LIVE_TOOL]
    )
    assert turn.stop == "tool_use" and turn.tool_calls[0].name == "get_weather"


@pytest.mark.live
def test_live_groq_tool_call():
    from fraudlens.agent.providers.groq import GroqProvider
    from fraudlens.config import get_settings

    s = get_settings()
    if not s.groq_api_key:
        pytest.skip("FRAUDLENS_GROQ_API_KEY not set")
    turn = GroqProvider(s.groq_api_key, s.groq_model).complete(
        "Use the tool.", [{"role": "user", "content": "Weather in Pune?"}], [LIVE_TOOL]
    )
    assert turn.stop == "tool_use" and turn.tool_calls[0].name == "get_weather"


# --- Review fixes ---------------------------------------------------------------------------


def test_gemini_malformed_function_call_is_its_own_stop():
    from google.genai import types

    from fraudlens.agent.providers.gemini import parse_gemini_response

    for reason in ("MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS"):
        resp = types.GenerateContentResponse.model_validate({"candidates": [{
            "content": {"role": "model", "parts": []}, "finishReason": reason,
            "finishMessage": "Malformed function call: get_network(hops=)"}]})
        turn = parse_gemini_response(resp, "m")
        assert turn.stop == "malformed_call" and turn.tool_calls == []
        assert "get_network" in turn.text


def test_groq_tool_use_failed_becomes_a_parse_error_call_not_an_outage():
    import groq

    from fraudlens.agent.providers.groq import bad_tool_call_turn, map_groq_error

    body = {"error": {"message": "Failed to call a function.", "code": "tool_use_failed",
                      "type": "invalid_request_error",
                      "failed_generation": '<function=get_network>{"hops": }'}}
    err = groq.BadRequestError("bad", response=_httpx_response(400), body=body)
    turn = bad_tool_call_turn(err, "openai/gpt-oss-120b")
    assert turn is not None and turn.stop == "tool_use" and turn.provider == "groq"
    (call,) = turn.tool_calls
    assert call.name == "get_network" and call.id.startswith("groq-bad-")
    assert "hops" in call.parse_error
    other = groq.BadRequestError("bad", response=_httpx_response(400),
                                 body={"error": {"code": "context_length_exceeded"}})
    assert bad_tool_call_turn(other, "m") is None
    assert isinstance(map_groq_error(other), ProviderUnavailable)


def test_fallback_tries_cooling_providers_after_the_ready_ones_fail():
    clock = FakeClock()
    gemini = FakeProvider([ProviderUnavailable("503"), _end("gemini back")], name="gemini")
    groq_p = FakeProvider([_end("g1", provider="groq"), ProviderRateLimited(retry_after=30)],
                          name="groq")
    fb = FallbackProvider([gemini, groq_p], clock=clock)
    assert fb.complete("s", [], []).text == "g1"  # gemini cooled for 60 s
    clock.now += 5
    # groq is rate limited; gemini is still cooling but must be tried rather than giving up
    assert fb.complete("s", [], []).text == "gemini back"


def test_build_provider_shares_rate_limiters_across_investigations():
    s = _settings(llm_provider="gemini", llm_fallbacks=["groq"], gemini_api_key="g",
                  groq_api_key="q")
    a, b = build_provider(s), build_provider(s)
    assert a.providers[0].limiter is b.providers[0].limiter
    assert a.providers[1].limiter is b.providers[1].limiter
    assert a.providers[0].limiter is not a.providers[1].limiter
