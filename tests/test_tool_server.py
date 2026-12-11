"""MCP evidence tools with hidden case context (Task 2.3), over an in-process MCP client."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import anyio
import duckdb
import pytest
from mcp import Client

from fraudlens.identity import canonical_account_key
from fraudlens.tools.server import TOOL_HIDDEN_PARAMS, build_server

HEAVY = canonical_account_key("10", "HEAVY")
C1 = canonical_account_key("21", "C1")
MULE = canonical_account_key("40", "MULE")
HEAVY_AS_OF = datetime(2022, 9, 10, 23, 26)
CYCLE_CLOSED = datetime(2022, 9, 9, 16, 0)
MULE_AS_OF = datetime(2022, 9, 10, 10, 30)
EVIDENCE_TOOLS = {"get_transactions", "get_network", "get_customer_profile"}


def _fixture_accounts(settings) -> list[tuple[str, str]]:
    path = (settings.data_dir / "processed" / "accounts.parquet").as_posix()
    with duckdb.connect() as con:
        return con.execute(f"SELECT bank_id, account_number FROM '{path}'").fetchall()


@pytest.fixture
def settings(fixture_settings, database_url):
    return fixture_settings.model_copy(
        update={"database_url": database_url, "pseudonym_secret": "test-secret"}
    )


@pytest.fixture
def server(settings):
    return build_server(settings)


def _case(conn, as_of, subject, suppress_memos=False) -> int:
    n = conn.execute("SELECT count(*) FROM alerts").fetchone()[0]
    (alert_id,) = conn.execute(
        "INSERT INTO alerts (transaction_id, ts) VALUES (%s, %s) RETURNING id",
        [f"t{n}", as_of or HEAVY_AS_OF],
    ).fetchone()
    (case_id,) = conn.execute(
        "INSERT INTO cases (alert_id, as_of, subject_account_key, suppress_memos)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        [alert_id, as_of, subject, suppress_memos],
    ).fetchone()
    return case_id


def call(server, name: str, args: dict):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return anyio.run(go)


def payload(result) -> dict:
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def list_tools(server):
    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return anyio.run(go)


def test_lists_evidence_tools(server):
    assert {t.name for t in list_tools(server)} == EVIDENCE_TOOLS


def test_no_tool_accepts_as_of(server):
    assert TOOL_HIDDEN_PARAMS == {"case_id"}
    for tool in list_tools(server):
        props = tool.input_schema["properties"]
        assert "as_of" not in props, tool.name
        assert list(props)[0] == "case_id" and "case_id" in tool.input_schema["required"]


def test_subject_alias_resolves(server, conn):
    case_id = _case(conn, HEAVY_AS_OF, HEAVY)
    body = payload(call(server, "get_transactions", {"case_id": case_id, "account": "SUBJECT"}))
    (alias,) = conn.execute(
        "SELECT alias FROM pseudonyms WHERE case_id = %s AND account_key = %s", [case_id, HEAVY]
    ).fetchone()
    assert body["account"] == alias and body["total_count"] > 0


def test_alias_from_a_result_works_in_the_next_call(server, conn):
    case_id = _case(conn, CYCLE_CLOSED, C1)
    graph = payload(call(server, "get_network", {"case_id": case_id, "account": "SUBJECT"}))
    neighbour = next(alias for alias, hop in graph["nodes"] if hop == 1)
    body = payload(call(server, "get_customer_profile", {"case_id": case_id, "account": neighbour}))
    assert body["profile"]["account_key"] == neighbour


def test_unknown_alias_returns_tool_error(server, conn):
    case_id = _case(conn, HEAVY_AS_OF, HEAVY)
    for args in (
        {"case_id": case_id, "account": "ACC-ZZZZ"},
        {"case_id": case_id, "account": HEAVY},  # a raw key is not an alias
        {"case_id": 999_999, "account": "SUBJECT"},
    ):
        result = call(server, "get_transactions", args)
        assert result.is_error, args
    # An alias from another case is unknown in this one.
    other = _case(conn, HEAVY_AS_OF, MULE)
    alias = payload(call(server, "get_transactions", {"case_id": other, "account": "SUBJECT"}))
    assert call(
        server, "get_transactions", {"case_id": case_id, "account": alias["account"]}
    ).is_error


def test_case_without_as_of_returns_tool_error(server, conn):
    case_id = _case(conn, None, HEAVY)
    assert call(server, "get_network", {"case_id": case_id, "account": "SUBJECT"}).is_error


def test_as_of_comes_from_the_case(server, conn):
    early = _case(conn, CYCLE_CLOSED - timedelta(minutes=1), C1)
    args = {"case_id": early, "account": "SUBJECT", "hops": 3, "as_of": "2099-01-01T00:00:00"}
    result = call(server, "get_network", args)
    if not result.is_error:  # extra arguments are either rejected or ignored, never used
        body = payload(result)
        assert body["as_of"] == "2022-09-09T15:59:00" and body["cycles"] == []
    closed = _case(conn, CYCLE_CLOSED, C1)
    body = payload(call(server, "get_network", {"case_id": closed, "account": "SUBJECT"}))
    assert len(body["cycles"]) == 1 and body["cycles"][0][0] == body["account"]


def test_suppress_memos_comes_from_the_case(server, conn):
    normal = _case(conn, MULE_AS_OF, MULE)
    clean = _case(conn, MULE_AS_OF, MULE, suppress_memos=True)
    args = {"account": "SUBJECT", "window_hours": 24}
    assert payload(call(server, "get_transactions", {"case_id": normal, **args}))["memos"]
    assert payload(call(server, "get_transactions", {"case_id": clean, **args}))["memos"] == []


def test_results_are_masked(server, conn, settings):
    accounts = _fixture_accounts(settings)
    raw_keys = [canonical_account_key(bank, acct) for bank, acct in accounts]
    raw_names = [acct for _, acct in accounts if len(acct) >= 4]
    for as_of, subject in ((HEAVY_AS_OF, HEAVY), (MULE_AS_OF, MULE), (CYCLE_CLOSED, C1)):
        case_id = _case(conn, as_of, subject)
        for tool in sorted(EVIDENCE_TOOLS):
            args = {"case_id": case_id, "account": "SUBJECT"}
            if tool == "get_network":
                args["hops"] = 3
            text = call(server, tool, args).model_dump_json()
            for secret in raw_keys + raw_names:
                assert secret not in text, (tool, secret)


def test_result_size_under_12kb_for_heavy(server, conn):
    case_id = _case(conn, HEAVY_AS_OF, HEAVY)
    for tool, extra in (
        ("get_transactions", {"window_hours": 168}),
        ("get_network", {"hops": 3, "window_hours": 168}),
        ("get_customer_profile", {}),
    ):
        result = call(server, tool, {"case_id": case_id, "account": "SUBJECT", **extra})
        assert not result.is_error
        # One representation only: the compact JSON text the model reads, no structured copy.
        assert result.structured_content is None and len(result.content) == 1
        assert len(result.content[0].text.encode()) < 12 * 1024, tool


def test_server_refuses_dev_secret(fixture_settings):
    with pytest.raises(RuntimeError, match="PSEUDONYM_SECRET"):
        build_server(fixture_settings)
