"""Celery investigation task and progress events (Task 4.3): eager Celery, FakeProvider,
fakeredis, in-process MCP server, real Postgres."""

from __future__ import annotations

import json
from datetime import datetime

import fakeredis
import pytest
from mcp import Client

from fraudlens.agent.providers.base import (
    AssistantTurn,
    ProviderUnavailable,
    ToolCall,
    Usage,
)
from fraudlens.agent.providers.fake import FakeProvider
from fraudlens.identity import canonical_account_key
from fraudlens.tools.server import build_server
from fraudlens.worker import tasks
from fraudlens.worker.app import app
from tests.p3_fakes import add_fake_p3_tools, valid_report

MULE = canonical_account_key("40", "MULE")
MULE_AS_OF = datetime(2022, 9, 10, 10, 30)


def _turn(*calls, text=""):
    return AssistantTurn(text, list(calls), "tool_use" if calls else "end", Usage(50, 10),
                         "fake", "fake-1")


def good_script():
    return [
        _turn(ToolCall("c1", "get_transactions", {"account": "SUBJECT", "window_hours": 168})),
        _turn(ToolCall("c2", "draft_report", {"report": valid_report()})),
    ]


class Env:
    def __init__(self, settings, server, redis_server, monkeypatch):
        self.settings = settings
        self.server = server
        self.redis_server = redis_server
        self.scripts: list[list] = []
        self.session_error: Exception | None = None
        monkeypatch.setattr(tasks, "get_settings", lambda: settings)
        monkeypatch.setattr(tasks, "build_provider", self._provider)
        monkeypatch.setattr(tasks, "open_tool_session", self._session)
        monkeypatch.setattr(tasks, "get_redis",
                            lambda s: fakeredis.FakeRedis(server=redis_server))

    def _provider(self, settings):
        return FakeProvider(self.scripts.pop(0) if self.scripts else good_script())

    def _session(self, settings):
        if self.session_error is not None:
            raise self.session_error
        return Client(self.server)


@pytest.fixture
def env(fixture_settings, database_url, monkeypatch):
    settings = fixture_settings.model_copy(
        update={"database_url": database_url, "pseudonym_secret": "test-secret"}
    )
    server = add_fake_p3_tools(build_server(settings), database_url)
    before = {k: app.conf[k] for k in ("task_always_eager", "task_eager_propagates")}
    app.conf.update(task_always_eager=True, task_eager_propagates=True)
    yield Env(settings, server, fakeredis.FakeServer(), monkeypatch)
    app.conf.update(before)


def make_alert(conn, sender_key=MULE, ts=MULE_AS_OF) -> int:
    n = conn.execute("SELECT count(*) FROM alerts").fetchone()[0]
    (alert_id,) = conn.execute(
        "INSERT INTO alerts (transaction_id, ts, score, sender_key) VALUES (%s, %s, 0.9, %s)"
        " RETURNING id",
        [f"t{n}", ts, sender_key],
    ).fetchone()
    return alert_id


def case_row(conn, case_id):
    return conn.execute(
        "SELECT status, version, as_of, subject_account_key, alert_id FROM cases WHERE id = %s",
        [case_id],
    ).fetchone()


def report_ids(conn, case_id):
    return [r[0] for r in conn.execute(
        "SELECT id FROM reports WHERE case_id = %s ORDER BY id", [case_id])]


def test_task_creates_case_and_report(env, conn):
    alert_id = make_alert(conn)
    out = tasks.investigate_alert.delay(alert_id).get()
    assert out["status"] == "report_ready" and out["result"] == "report_ready"
    status, version, as_of, subject, linked = case_row(conn, out["case_id"])
    assert (status, as_of, subject, linked) == ("report_ready", MULE_AS_OF, MULE, alert_id)
    assert version >= 2, "each system status change bumps version"
    assert report_ids(conn, out["case_id"]) == [out["report_id"]]
    actions = [a for (a,) in conn.execute(
        "SELECT action FROM audit_events WHERE actor_kind = 'system' AND entity_id = %s"
        " ORDER BY id", [str(out["case_id"])])]
    assert actions == ["case.created", "case.status_changed"]


def test_progress_published_per_step(env, conn):
    listener = fakeredis.FakeRedis(server=env.redis_server).pubsub()
    listener.psubscribe("case:*")
    listener.get_message(timeout=1)  # subscription confirmation
    alert_id = make_alert(conn)
    out = tasks.investigate_alert.delay(alert_id).get()
    events = []
    while (msg := listener.get_message(timeout=0.1)) is not None:
        assert msg["channel"] == f"case:{out['case_id']}".encode()
        events.append(json.loads(msg["data"]))
    steps = [e for e in events if e["type"] == "step"]
    n_calls = conn.execute("SELECT count(*) FROM tool_calls WHERE case_id = %s",
                           [out["case_id"]]).fetchone()[0]
    assert len(steps) == n_calls == 2
    assert [e["tool"] for e in steps] == ["get_transactions", "draft_report"]
    assert events[0] == {"type": "status", "case_id": out["case_id"], "status": "investigating"}
    assert events[-1] == {"type": "status", "case_id": out["case_id"], "status": "report_ready",
                          "report_id": out["report_id"]}


def test_investigation_failure_marks_case_retryable(env, conn):
    alert_id = make_alert(conn)
    env.scripts.append([_turn(ToolCall("c1", "get_transactions", {"account": "SUBJECT"})),
                        ProviderUnavailable("every provider failed: 429, 503")])
    out = tasks.investigate_alert.delay(alert_id).get()
    assert out["status"] == "investigation_failed"
    assert case_row(conn, out["case_id"])[0] == "investigation_failed"
    (payload,) = conn.execute(
        "SELECT payload FROM audit_events WHERE action = 'case.investigation_failed'"
        " AND entity_id = %s", [str(out["case_id"])]).fetchone()
    assert "provider" in payload["reason"]
    # Retryable: a rerun on a working provider completes the case.
    again = tasks.rerun_investigation.delay(out["case_id"]).get()
    assert again["status"] == "report_ready"
    assert case_row(conn, out["case_id"])[0] == "report_ready"


def test_exception_outside_the_loop_marks_case_retryable(env, conn):
    alert_id = make_alert(conn)
    env.session_error = ConnectionError("toolserver unreachable")
    out = tasks.investigate_alert.delay(alert_id).get()
    assert out["status"] == "investigation_failed"
    assert "toolserver unreachable" in out["error"]
    assert case_row(conn, out["case_id"])[0] == "investigation_failed"
    env.session_error = None
    assert tasks.investigate_alert.delay(alert_id).get()["status"] == "report_ready"


def test_rerun_creates_new_report_keeps_old(env, conn):
    first = tasks.investigate_alert.delay(make_alert(conn)).get()
    second = tasks.rerun_investigation.delay(first["case_id"]).get()
    assert second["status"] == "report_ready"
    assert second["report_id"] != first["report_id"]
    assert report_ids(conn, first["case_id"]) == [first["report_id"], second["report_id"]]


def test_redelivered_task_does_not_rerun_a_finished_case(env, conn):
    alert_id = make_alert(conn)
    first = tasks.investigate_alert.delay(alert_id).get()
    again = tasks.investigate_alert.delay(alert_id).get()
    assert again == {"status": "skipped", "case_id": first["case_id"],
                     "reason": "case is report_ready"}
    assert len(report_ids(conn, first["case_id"])) == 1


def test_rerun_refuses_cases_humans_have_moved_on(env, conn):
    first = tasks.investigate_alert.delay(make_alert(conn)).get()
    conn.execute("UPDATE cases SET status = 'str_draft' WHERE id = %s", [first["case_id"]])
    out = tasks.rerun_investigation.delay(first["case_id"]).get()
    assert out["status"] == "skipped" and case_row(conn, first["case_id"])[0] == "str_draft"


def test_alert_without_sender_key_fails_cleanly(env, conn):
    out = tasks.investigate_alert.delay(make_alert(conn, sender_key=None)).get()
    assert out["status"] == "investigation_failed" and "sender_key" in out["error"]


def test_unknown_alert(env, conn):
    assert tasks.investigate_alert.delay(999).get() == {"status": "error",
                                                         "reason": "unknown alert 999"}


def test_stale_investigations_are_swept_to_failed(env, conn):
    alert_id = make_alert(conn)
    (case_id,) = conn.execute(
        "INSERT INTO cases (alert_id, status, as_of, subject_account_key, updated_at)"
        " VALUES (%s, 'investigating', %s, %s, now() - interval '2 hours') RETURNING id",
        [alert_id, MULE_AS_OF, MULE]).fetchone()
    fresh = make_alert(conn)
    conn.execute("INSERT INTO cases (alert_id, status, as_of, subject_account_key)"
                 " VALUES (%s, 'investigating', %s, %s)", [fresh, MULE_AS_OF, MULE])
    assert tasks.sweep_stale_investigations.delay().get() == [case_id]
    assert case_row(conn, case_id)[0] == "investigation_failed"
    assert conn.execute("SELECT count(*) FROM audit_events WHERE entity_id = %s AND"
                        " action = 'case.investigation_failed'", [str(case_id)]).fetchone()[0]
    assert "fraudlens.sweep_stale_investigations" in {
        e["task"] for e in app.conf.beat_schedule.values()}


def test_finishing_run_never_overwrites_a_newer_claim_or_human_decision(env, conn):
    alert_id = make_alert(conn)

    class HumanActsMidRun(FakeProvider):
        def complete(self, system, messages, tools):
            if len(self.calls) == 1:
                with __import__("psycopg").connect(env.settings.database_url,
                                                   autocommit=True) as c:
                    c.execute("UPDATE cases SET status = 'str_draft', version = version + 1")
            return super().complete(system, messages, tools)

    env_provider = HumanActsMidRun(good_script())
    tasks.build_provider = lambda s: env_provider  # monkeypatched back by the env fixture
    out = tasks.investigate_alert.delay(alert_id).get()
    assert out["status"] == "discarded"
    status, *_ = case_row(conn, out["case_id"])
    assert status == "str_draft"
    assert conn.execute("SELECT count(*) FROM audit_events WHERE action = 'case.result_discarded'"
                        ).fetchone()[0] == 1
