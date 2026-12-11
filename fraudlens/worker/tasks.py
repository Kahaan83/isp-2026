"""Celery tasks: ping, investigate_alert, rerun_investigation. Later: score_batch, tick_holds,
run_eval.

    python -m fraudlens.worker.tasks investigate <alert_id>   # run one investigation inline
    python -m fraudlens.worker.tasks rerun <case_id>

Case status is changed here by the system, never by the agent:
    (none) -> investigating -> report_ready          (a valid or needs_more_info report)
                            -> investigation_failed  (retryable: rerun_investigation)
Each change bumps cases.version, writes a system audit event and is published, with every
agent step, to the Redis channel case:{id} as JSON (the API relays it over SSE).
"""

from __future__ import annotations

import argparse
import json
import logging
from typing import Any

import anyio
import psycopg

from fraudlens import db
from fraudlens.agent.loop import investigate
from fraudlens.agent.providers.fallback import build_provider
from fraudlens.audit import log as audit
from fraudlens.config import Settings, get_settings
from fraudlens.worker.app import app

log = logging.getLogger(__name__)

RERUNNABLE = ("new", "investigating", "report_ready", "investigation_failed")


def hard_limit_s(settings: Settings) -> int:
    """Celery hard time limit: the loop deadline plus one worst-case fallback turn (two
    providers, each a limiter wait and a full request timeout) plus slack."""
    return int(settings.agent_timeout_s + 2 * (settings.llm_timeout_s + 60) + 120)


def stale_after_s(settings: Settings) -> int:
    """An `investigating` case untouched for longer than this has no live run."""
    return hard_limit_s(settings) + 120


@app.task(name="fraudlens.ping")
def ping() -> str:
    return "pong"


# Seams the tests replace.
def get_redis(settings: Settings):
    import redis

    return redis.Redis.from_url(settings.redis_url)


def open_tool_session(settings: Settings):
    from mcp import Client

    return Client(settings.toolserver_url, read_timeout_seconds=120)


class Publisher:
    """Best-effort publish to case:{id}; a Redis outage never fails an investigation."""

    def __init__(self, settings: Settings, case_id: int):
        self.channel = f"case:{case_id}"
        self.case_id = case_id
        try:
            self.redis = get_redis(settings)
        except Exception as e:  # pragma: no cover - only when redis cannot be constructed
            log.warning("no redis for progress events: %s", e)
            self.redis = None

    def __call__(self, event: dict) -> None:
        if self.redis is None:
            return
        try:
            self.redis.publish(self.channel, json.dumps(event, default=str))
        except Exception as e:
            log.warning("publish to %s failed: %s", self.channel, e)


def _system_audit(conn: psycopg.Connection, action: str, case_id: int, payload: dict) -> None:
    audit.append(conn, actor="system", actor_kind="system", action=action, entity="case",
                 entity_id=str(case_id), payload=payload)


def _finish_status(conn: psycopg.Connection, case_id: int, claimed_version: int, status: str,
                   publish: Publisher, **details: Any) -> bool:
    """Move the case this run claimed from investigating to `status`.

    Only if it is still this run's claim (status investigating, version unchanged): a newer
    rerun or a human decision in the meantime wins, and this run's result is only audited.
    """
    with conn.transaction():
        done = conn.execute(
            "UPDATE cases SET status = %s, version = version + 1, updated_at = now()"
            " WHERE id = %s AND status = 'investigating' AND version = %s RETURNING id",
            [status, case_id, claimed_version]).fetchone()
        if done is None:
            row = conn.execute("SELECT status, version FROM cases WHERE id = %s",
                               [case_id]).fetchone()
            _system_audit(conn, "case.result_discarded", case_id, {
                "result": status, "claimed_version": claimed_version,
                "current_status": row[0] if row else None,
                "current_version": row[1] if row else None, **details})
            return False
        action = "case.investigation_failed" if status == "investigation_failed" \
            else "case.status_changed"
        _system_audit(conn, action, case_id, {"from": "investigating", "to": status, **details})
    publish({"type": "status", "case_id": case_id, "status": status,
             **{k: v for k, v in details.items() if k == "report_id"}})
    return True


def _claim_alert(conn: psycopg.Connection, alert_id: int, settings: Settings
                 ) -> tuple[int | None, int | None, str | None]:
    """(case_id, claimed version, skip reason)."""
    with conn.transaction():
        alert = conn.execute("SELECT ts, sender_key FROM alerts WHERE id = %s",
                             [alert_id]).fetchone()
        if alert is None:
            return None, None, f"unknown alert {alert_id}"
        created = conn.execute(
            "INSERT INTO cases (alert_id, status, version, as_of, subject_account_key)"
            " VALUES (%s, 'investigating', 1, %s, %s)"
            " ON CONFLICT (alert_id) DO NOTHING RETURNING id, version",
            [alert_id, alert[0], alert[1]],
        ).fetchone()
        if created is not None:
            _system_audit(conn, "case.created", created[0],
                          {"alert_id": alert_id, "status": "investigating"})
            return created[0], created[1], None
        stale_s = stale_after_s(settings)
        claimed = conn.execute(
            "WITH prev AS (SELECT id, status FROM cases WHERE alert_id = %s FOR UPDATE)"
            " UPDATE cases c SET status = 'investigating', version = c.version + 1,"
            " updated_at = now() FROM prev WHERE c.id = prev.id AND (prev.status IN"
            " ('new', 'investigation_failed') OR (prev.status = 'investigating' AND"
            " c.updated_at < now() - make_interval(secs => %s)))"
            " RETURNING c.id, prev.status, c.version",
            [alert_id, stale_s],
        ).fetchone()
        if claimed is not None:
            _system_audit(conn, "case.status_changed", claimed[0],
                          {"from": claimed[1], "to": "investigating"})
            return claimed[0], claimed[2], None
        case_id, status = conn.execute(
            "SELECT id, status FROM cases WHERE alert_id = %s", [alert_id]).fetchone()
        return case_id, None, f"case is {status}"


def _claim_case(conn: psycopg.Connection, case_id: int) -> tuple[int | None, str | None]:
    """(claimed version, skip reason)."""
    with conn.transaction():
        row = conn.execute("SELECT status FROM cases WHERE id = %s FOR UPDATE",
                           [case_id]).fetchone()
        if row is None:
            return None, f"unknown case {case_id}"
        if row[0] not in RERUNNABLE:
            return None, f"case is {row[0]}"
        (version,) = conn.execute(
            "UPDATE cases SET status = 'investigating', version = version + 1,"
            " updated_at = now() WHERE id = %s RETURNING version", [case_id]).fetchone()
        _system_audit(conn, "case.status_changed", case_id,
                      {"from": row[0], "to": "investigating", "rerun": True})
        return version, None


def _run_case(conn: psycopg.Connection, case_id: int, version: int, settings: Settings) -> dict:
    """Investigate a case already in `investigating`; always leaves it in report_ready or
    investigation_failed."""
    publish = Publisher(settings, case_id)
    publish({"type": "status", "case_id": case_id, "status": "investigating"})
    try:
        subject = conn.execute("SELECT subject_account_key FROM cases WHERE id = %s",
                               [case_id]).fetchone()[0]
        if not subject:
            raise ValueError("the alert has no sender_key, so the case has no subject")
        provider = build_provider(settings)

        async def go():
            async with open_tool_session(settings) as session:
                return await investigate(
                    case_id, provider, session, conn,
                    max_tool_calls=settings.agent_max_tool_calls,
                    timeout_s=settings.agent_timeout_s, on_step=publish,
                )

        result = anyio.run(go)
    except Exception as e:
        log.exception("investigation of case %s failed", case_id)
        reason = f"{type(e).__name__}: {e}"[:500]
        if not _finish_status(conn, case_id, version, "investigation_failed", publish,
                              reason=reason):
            return {"status": "discarded", "case_id": case_id, "error": reason}
        return {"status": "investigation_failed", "case_id": case_id, "error": reason}
    if result.status == "failed":
        reason = "every LLM provider failed (rate limit or outage)"
        if not _finish_status(conn, case_id, version, "investigation_failed", publish,
                              reason=reason, steps=result.steps):
            return {"status": "discarded", "case_id": case_id, "error": reason}
        return {"status": "investigation_failed", "case_id": case_id, "error": reason,
                "steps": result.steps}
    if not _finish_status(conn, case_id, version, "report_ready", publish,
                          report_id=result.report_id, result=result.status):
        return {"status": "discarded", "case_id": case_id, "report_id": result.report_id}
    return {"status": "report_ready", "case_id": case_id, "report_id": result.report_id,
            "result": result.status, "steps": result.steps}


def run_alert(alert_id: int) -> dict:
    settings = get_settings()
    with db.connect(settings.database_url, autocommit=True) as conn:
        case_id, version, skip = _claim_alert(conn, alert_id, settings)
        if case_id is None:
            return {"status": "error", "reason": skip}
        if skip is not None:
            return {"status": "skipped", "case_id": case_id, "reason": skip}
        return _run_case(conn, case_id, version, settings)


def run_rerun(case_id: int) -> dict:
    settings = get_settings()
    with db.connect(settings.database_url, autocommit=True) as conn:
        version, skip = _claim_case(conn, case_id)
        if version is None:
            return {"status": "skipped", "case_id": case_id, "reason": skip}
        return _run_case(conn, case_id, version, settings)


def sweep_stale(settings: Settings) -> list[int]:
    """investigating cases with no live run (older than stale_after_s) -> investigation_failed."""
    with db.connect(settings.database_url, autocommit=True) as conn:
        with conn.transaction():
            rows = conn.execute(
                "UPDATE cases SET status = 'investigation_failed', version = version + 1,"
                " updated_at = now() WHERE status = 'investigating'"
                " AND updated_at < now() - make_interval(secs => %s) RETURNING id",
                [stale_after_s(settings)]).fetchall()
            for (case_id,) in rows:
                _system_audit(conn, "case.investigation_failed", case_id, {
                    "from": "investigating", "to": "investigation_failed",
                    "reason": "no live investigation (worker stopped or timed out)"})
    for (case_id,) in rows:
        Publisher(settings, case_id)({"type": "status", "case_id": case_id,
                                      "status": "investigation_failed"})
    return sorted(r[0] for r in rows)


_LIMITS = {
    "soft_time_limit": hard_limit_s(get_settings()) - 60,
    "time_limit": hard_limit_s(get_settings()),
}


@app.task(name="fraudlens.investigate_alert", **_LIMITS)
def investigate_alert(alert_id: int) -> dict:
    """Create the alert's case if needed and investigate it (spec §5.7)."""
    return run_alert(alert_id)


@app.task(name="fraudlens.rerun_investigation", **_LIMITS)
def rerun_investigation(case_id: int) -> dict:
    """Investigate an existing case again; earlier reports are kept."""
    return run_rerun(case_id)


@app.task(name="fraudlens.sweep_stale_investigations")
def sweep_stale_investigations() -> list[int]:
    """Beat task (every 5 min): fail cases left in investigating by a killed run."""
    return sweep_stale(get_settings())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m fraudlens.worker.tasks")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("investigate", help="investigate one alert inline").add_argument(
        "alert_id", type=int)
    sub.add_parser("rerun", help="re-investigate one case inline").add_argument(
        "case_id", type=int)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    out = run_alert(args.alert_id) if args.command == "investigate" else run_rerun(args.case_id)
    print(json.dumps(out, default=str))


if __name__ == "__main__":
    main()
