"""The investigation loop (spec §5.7): our own code, any provider, MCP tools.

    async with Client(settings.toolserver_url) as session:
        result = await investigate(case_id, build_provider(settings), session, conn)

Guarantees:
- The model sees only the five agent tools (AGENT_TOOLS), with TOOL_HIDDEN_PARAMS removed from
  their schemas. case_id is injected into every call, overriding anything the model sends.
- No tool changes case status, and neither does this loop: the caller (the Celery task) does.
- Unknown tools, malformed or schema-invalid arguments and tool errors become is_error tool
  results; the loop goes on.
- Every tool step writes a tool_calls row and an audit event in one transaction; model turns
  and the start/end of the investigation are audited too.
- It ends when draft_report succeeds (report_ready), or saves a needs_more_info report itself
  after 2 invalid drafts, the tool-call cap, the time limit, a refusal, or a model that stops
  without drafting. It returns failed (no report) when every provider fails.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import anyio
import jsonschema
import psycopg

from fraudlens.agent.prompts import PROMPT_SHA256, PROMPT_VERSION, SYSTEM_PROMPT, wrap_tool_result
from fraudlens.agent.providers.base import (
    AssistantTurn,
    LLMProvider,
    ProviderError,
    ToolCall,
    ToolSpec,
    assistant_message,
    tool_message,
)
from fraudlens.audit import log as audit
from fraudlens.tools.server import TOOL_HIDDEN_PARAMS

AGENT_TOOLS = (
    "get_transactions", "get_network", "get_customer_profile", "search_regulations",
    "draft_report",
)
DRAFT_TOOL = "draft_report"
MAX_INVALID_DRAFTS = 2
MAX_NUDGES = 1
MAX_CORRECTIONS = 3
STORED_RESULT_CHARS = 20_000

CORRECTION = ("Your last function call was malformed and was not run ({detail}). Resend it as "
              "a valid call whose arguments are a JSON object matching the tool's schema.")
FINAL_TURN = ("The tool call limit of {cap} has been reached; further evidence calls will not "
              "run. Call draft_report now with your best report from the evidence you have.")
NUDGE = ("You have not saved a report. Call draft_report now with your best report; use "
         "recommendation needs_more_info if the evidence is insufficient.")


@dataclass(frozen=True)
class InvestigationResult:
    status: Literal["report_ready", "needs_more_info", "failed"]
    report_id: int | None
    steps: int


def strip_hidden(schema: dict) -> dict:
    """Copy of a tool input schema without the hidden parameters."""
    out = dict(schema)
    out["properties"] = {k: v for k, v in (schema.get("properties") or {}).items()
                         if k not in TOOL_HIDDEN_PARAMS}
    if "required" in schema:
        out["required"] = [r for r in schema["required"] if r not in TOOL_HIDDEN_PARAMS]
    return out


def _sha256(value: Any) -> str:
    return hashlib.sha256(audit.canonical_json(value).encode("utf-8")).hexdigest()


def _result_text(result) -> str:
    return "\n".join(getattr(c, "text", "") for c in result.content if getattr(c, "text", None))


def _parse(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {"text": text}


class _Run:
    def __init__(self, case_id: int, provider: LLMProvider, session, conn: psycopg.Connection,
                 max_tool_calls: int, timeout_s: float, on_step, clock):
        self.case_id = case_id
        self.provider = provider
        self.session = session
        self.conn = conn
        self.max_tool_calls = max_tool_calls
        self.timeout_s = timeout_s
        self.on_step = on_step
        self.clock = clock
        self.started = clock()
        self.steps = 0
        self.invalid_drafts = 0
        self.errors: list[dict] = []
        self.evidence_refs: list[str] = []
        self.specs: list[ToolSpec] = []
        self.schemas: dict[str, dict] = {}
        self.provider_name = getattr(provider, "name", "unknown")
        self.model = getattr(provider, "model", "unknown")

    # --- bookkeeping ---------------------------------------------------------------------

    def audit(self, action: str, payload: dict) -> None:
        audit.append(self.conn, actor="agent", actor_kind="agent", action=action,
                     entity="case", entity_id=str(self.case_id), payload=payload)

    def emit(self, event: dict) -> None:
        if self.on_step is not None:
            self.on_step({"case_id": self.case_id, **event})

    def timed_out(self) -> bool:
        return self.clock() - self.started > self.timeout_s

    # --- tools ---------------------------------------------------------------------------

    async def load_tools(self) -> None:
        listed = (await self.session.list_tools()).tools
        by_name = {t.name: t for t in listed}
        for name in AGENT_TOOLS:
            tool = by_name.get(name)
            if tool is None:
                continue
            schema = strip_hidden(tool.input_schema or {"type": "object", "properties": {}})
            self.schemas[name] = schema
            self.specs.append(ToolSpec(name, tool.description or "", schema))

    def check_call(self, call: ToolCall) -> tuple[dict | None, str | None]:
        """(arguments with case_id injected, None) or (None, error message for the model)."""
        if call.parse_error:
            return None, f"{call.name}: {call.parse_error}. Send arguments as a JSON object."
        if call.name not in self.schemas:
            return None, (f"unknown tool {call.name!r}. Available tools: "
                          f"{', '.join(self.schemas)}.")
        args = {k: v for k, v in call.arguments.items() if k not in TOOL_HIDDEN_PARAMS}
        validator = jsonschema.Draft202012Validator(self.schemas[call.name])
        problems = sorted(validator.iter_errors(args), key=lambda e: list(e.absolute_path))
        if problems:
            lines = [f"{'/'.join(map(str, e.absolute_path)) or '(arguments)'}: {e.message}"
                     for e in problems[:5]]
            return None, f"invalid arguments for {call.name}: " + "; ".join(lines)
        return {**args, "case_id": self.case_id}, None

    async def run_call(self, call: ToolCall) -> tuple[str, bool, dict]:
        """(text, is_error, args as sent) for one call; never raises for tool-level errors."""
        args, error = self.check_call(call)
        if error is not None:
            return error, True, {k: v for k, v in call.arguments.items()
                                 if k not in TOOL_HIDDEN_PARAMS}
        from mcp.shared.exceptions import MCPError

        try:
            result = await self.session.call_tool(call.name, args)
        except MCPError as e:
            return f"{call.name} failed: {e}", True, args
        return _result_text(result), bool(result.is_error), args

    def record_step(self, call: ToolCall, turn: AssistantTurn, args: dict, text: str,
                    is_error: bool, latency_ms: int) -> int:
        summary = {"is_error": is_error, "bytes": len(text.encode("utf-8")),
                   "content": text[:STORED_RESULT_CHARS]}
        with self.conn.transaction():
            (row_id,) = self.conn.execute(
                "INSERT INTO tool_calls (case_id, step, tool, args, result_summary, latency_ms,"
                " provider, model) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                [self.case_id, self.steps, call.name, json.dumps(args, default=str),
                 json.dumps(summary), latency_ms, turn.provider, turn.model],
            ).fetchone()
            self.audit("agent.tool_call", {
                "tool_call_id": row_id, "step": self.steps, "tool": call.name,
                "args_sha256": _sha256(args), "result_bytes": summary["bytes"],
                "is_error": is_error, "latency_ms": latency_ms, "provider": turn.provider,
                "model": turn.model, "prompt_version": PROMPT_VERSION,
                "prompt_sha256": PROMPT_SHA256,
            })
        return row_id

    # --- reports -------------------------------------------------------------------------

    def stamp_report(self, report_id: int, turn: AssistantTurn) -> None:
        self.conn.execute(
            "UPDATE reports SET provider = %s, model = %s, prompt_version = %s"
            " WHERE id = %s AND case_id = %s",
            [turn.provider, turn.model, PROMPT_VERSION, report_id, self.case_id],
        )

    def save_needs_more_info(self, reason: str) -> int:
        self.errors.append({"source": "loop", "message": reason})
        body = {
            "summary": f"The agent could not complete a valid report: {reason}. "
                       "Review the evidence in the tool trace.",
            "timeline": [],
            "network": {"nodes": [], "edges": [], "highlighted_patterns": []},
            "typology": "UNCLEAR",
            "typology_rationale": "Not assessed: the investigation did not finish.",
            "kyc_mismatch": {"observed": "not assessed", "declared": "not assessed",
                             "assessment": "not assessed"},
            "citations": [],
            "recommendation": "needs_more_info",
            "mule_hold_suggested": False,
            "confidence": "low",
            "confidence_score": 0.0,
            "evidence_refs": self.evidence_refs,
        }
        (report_id,) = self.conn.execute(
            "INSERT INTO reports (case_id, body, prompt_version, provider, model, valid, errors)"
            " VALUES (%s, %s, %s, %s, %s, false, %s) RETURNING id",
            [self.case_id, json.dumps(body), PROMPT_VERSION, self.provider_name, self.model,
             json.dumps(self.errors)],
        ).fetchone()
        return report_id

    def finish(self, status: str, report_id: int | None, reason: str | None = None
               ) -> InvestigationResult:
        self.audit("agent.investigation_finished", {
            "status": status, "report_id": report_id, "steps": self.steps, "reason": reason,
            "elapsed_ms": int((self.clock() - self.started) * 1000),
        })
        self.emit({"type": "finished", "status": status, "report_id": report_id,
                   "steps": self.steps})
        return InvestigationResult(status, report_id, self.steps)

    def give_up(self, reason: str) -> InvestigationResult:
        return self.finish("needs_more_info", self.save_needs_more_info(reason), reason)

    # --- main loop -----------------------------------------------------------------------

    async def opening_message(self) -> str:
        row = self.conn.execute(
            "SELECT a.ts, a.score, a.rule_ids FROM cases c JOIN alerts a ON a.id = c.alert_id"
            " WHERE c.id = %s", [self.case_id],
        ).fetchone()
        alert = ""
        if row is not None:
            ts, score, rules = row
            alert = (f" The alert was raised at {ts.isoformat() if ts else 'unknown time'}"
                     f" with model score {score if score is not None else 'n/a'}"
                     f" and rule hits {', '.join(rules or []) or 'none'}.")
        return (f"Investigate the alerted account SUBJECT.{alert} Gather the evidence you need, "
                "then call draft_report.")

    async def run(self) -> InvestigationResult:
        await self.load_tools()
        self.audit("agent.investigation_started", {
            "provider": self.provider_name, "model": self.model,
            "prompt_version": PROMPT_VERSION, "prompt_sha256": PROMPT_SHA256,
            "tools": [s.name for s in self.specs], "max_tool_calls": self.max_tool_calls,
            "timeout_s": self.timeout_s,
        })
        self.emit({"type": "started", "tools": [s.name for s in self.specs]})
        messages: list[dict] = [{"role": "user", "content": await self.opening_message()}]
        nudges = corrections = 0
        final_turn = False
        while True:
            if self.timed_out():
                return self.give_up(f"time limit of {self.timeout_s:g} s reached")
            t0 = time.monotonic()
            try:
                turn = await anyio.to_thread.run_sync(
                    self.provider.complete, SYSTEM_PROMPT, messages, self.specs)
            except ProviderError as e:
                self.audit("agent.investigation_failed", {
                    "error": f"{type(e).__name__}: {e}"[:500], "steps": self.steps})
                self.emit({"type": "failed", "error": type(e).__name__, "steps": self.steps})
                return InvestigationResult("failed", None, self.steps)
            self.provider_name, self.model = turn.provider, turn.model
            self.audit("agent.llm_turn", {
                "provider": turn.provider, "model": turn.model, "stop": turn.stop,
                "input_tokens": turn.usage.input_tokens,
                "output_tokens": turn.usage.output_tokens,
                "tool_calls": len(turn.tool_calls),
                "latency_ms": int((time.monotonic() - t0) * 1000),
            })
            messages.append(assistant_message(turn))

            if turn.stop == "refusal":
                return self.give_up("the model refused to continue")
            if turn.stop == "malformed_call":
                corrections += 1
                if corrections > MAX_CORRECTIONS:
                    return self.give_up("the model kept sending malformed tool calls")
                messages.append({"role": "user", "content": CORRECTION.format(
                    detail=(turn.text or "no detail")[:300])})
                continue
            if not turn.tool_calls:
                if nudges < MAX_NUDGES:
                    nudges += 1
                    messages.append({"role": "user", "content": NUDGE})
                    continue
                return self.give_up("the model stopped without saving a valid report")

            nudges = 0  # a turn that used tools earns a fresh nudge later
            capped = False
            for call in turn.tool_calls:
                if capped or (self.steps >= self.max_tool_calls
                              and not (final_turn and call.name == DRAFT_TOOL)):
                    if final_turn:
                        return self.give_up(f"tool call limit of {self.max_tool_calls} reached")
                    # Answer every remaining call (providers reject unanswered tool calls),
                    # then give the model one turn that can only draft the report.
                    capped = True
                    messages.append(tool_message(call, wrap_tool_result(
                        {"error": "not run: tool call limit reached"}, tool=call.name),
                        is_error=True))
                    continue
                if self.timed_out():
                    return self.give_up(f"time limit of {self.timeout_s:g} s reached")
                self.steps += 1
                t1 = time.monotonic()
                text, is_error, args = await self.run_call(call)
                latency_ms = int((time.monotonic() - t1) * 1000)
                row_id = self.record_step(call, turn, args, text, is_error, latency_ms)
                self.emit({"type": "step", "step": self.steps, "tool": call.name,
                           "tool_call_id": row_id, "is_error": is_error,
                           "latency_ms": latency_ms, "provider": turn.provider,
                           "model": turn.model})
                if is_error:
                    content = wrap_tool_result({"error": text}, tool=call.name, ref=row_id)
                else:
                    self.evidence_refs.append(str(row_id))
                    content = wrap_tool_result(_parse(text), tool=call.name, ref=row_id)
                messages.append(tool_message(call, content, is_error=is_error))

                if call.name == DRAFT_TOOL:
                    outcome = None if is_error else _parse(text)
                    if isinstance(outcome, dict) and outcome.get("report_id") is not None \
                            and not outcome.get("errors"):
                        report_id = int(outcome["report_id"])
                        self.stamp_report(report_id, turn)
                        return self.finish("report_ready", report_id)
                    self.invalid_drafts += 1
                    detail = outcome.get("errors") if isinstance(outcome, dict) else text
                    self.errors.append({"source": DRAFT_TOOL, "attempt": self.invalid_drafts,
                                        "message": "draft_report rejected the report",
                                        "detail": detail})
                    if self.invalid_drafts >= MAX_INVALID_DRAFTS:
                        return self.give_up(f"{MAX_INVALID_DRAFTS} invalid draft_report attempts")
            if self.steps >= self.max_tool_calls and not final_turn:
                if DRAFT_TOOL not in self.schemas:
                    return self.give_up(f"tool call limit of {self.max_tool_calls} reached")
                final_turn = True
                self.specs = [s for s in self.specs if s.name == DRAFT_TOOL]
                messages.append({"role": "user",
                                 "content": FINAL_TURN.format(cap=self.max_tool_calls)})
            elif final_turn:
                return self.give_up(f"tool call limit of {self.max_tool_calls} reached")


async def investigate(
    case_id: int,
    provider: LLMProvider,
    session,
    conn: psycopg.Connection,
    *,
    max_tool_calls: int = 12,
    timeout_s: float = 300,
    on_step: Callable[[dict], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> InvestigationResult:
    """Investigate one case with `provider` over the MCP `session` (an mcp.Client).

    `conn` should be in autocommit mode; each step commits its own rows.
    """
    run = _Run(case_id, provider, session, conn, max_tool_calls, timeout_s, on_step, clock)
    return await run.run()
