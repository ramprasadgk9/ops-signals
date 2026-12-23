"""The parts of the tool contract every call shares (docs/agent-contract.md): the request ID on every
answer and in the log, the time limit on tool calls, and plain errors when the database is down or
too slow."""

from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import exc as sa_exc

from backend.app import mcp_server, tool_time_limit
from backend.app.api import mcp as mcp_api
from tests.api_backend.test_cases import _create_finding

WRITE_TOKEN = "write-token-456"


@pytest.fixture(autouse=True)
def _open_install(monkeypatch):
    for name in ("OPS_SIGNALS_API_TOKEN", "OPS_SIGNALS_MCP_TOKEN", "OPS_SIGNALS_MCP_WRITE_TOKEN", "OPS_SIGNALS_AUTH_MODE",
                 "OPS_SIGNALS_DEV_USER", "OPS_SIGNALS_OAUTH_SIGNING_KEY", tool_time_limit.TIME_LIMIT_ENV):
        monkeypatch.delenv(name, raising=False)


def _rpc(client: TestClient, name: str, arguments: dict | None = None, headers: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    return client.post("/mcp", json=body, headers={"Accept": "application/json, text/event-stream", **(headers or {})})


def _tool_text(response) -> tuple[bool, str]:
    result = response.json()["result"]
    return result["isError"], result["content"][0]["text"]


def _database_down() -> Exception:
    return sa_exc.OperationalError("SELECT 1", {}, Exception("connection refused"), connection_invalidated=True)


def _query_cancelled() -> Exception:
    return sa_exc.OperationalError("SELECT 1", {}, psycopg.errors.QueryCanceled("canceling statement due to statement timeout"))


# Contract version 1 of operational_status (docs/agent-contract.md). Adding a field is fine; removing,
# renaming or changing one is a new version.

CONTRACT_V1_FIELDS = {
    "generated_at": str,
    "window": str,
    "active_findings": int,
    "attention_findings": int,
    "context_findings": int,
    "open_cases": int,
    "behavior_changes": int,
    "impacted_services": int,
    "memory_items": int,
    "severity_trend": list,
    "category_breakdown": list,
}


def test_operational_status_keeps_contract_version_1(client: TestClient) -> None:
    _create_finding(health_status="critical")
    schema = next(tool for tool in mcp_api.list_tools() if tool["name"] == "operational_status")
    assert schema["method"] == "GET" and schema["path"] == "/api/overview/summary"
    window = schema["inputSchema"]["properties"]["window"]
    assert {"6h", "24h", "7d"} <= set(window["enum"]) and window["default"] == "24h"

    for asked in ("6h", "24h", "7d"):
        failed, text = _tool_text(_rpc(client, "operational_status", {"window": asked}))
        over_mcp = json.loads(text)
        over_rest = client.get("/api/mcp/overview/summary", params={"window": asked}).json()
        assert not failed
        for answer in (over_mcp, over_rest):
            for field, kind in CONTRACT_V1_FIELDS.items():
                assert isinstance(answer[field], kind), (field, answer[field])
            assert answer["window"] == asked
            assert answer["attention_findings"] + answer["context_findings"] == answer["active_findings"]
            assert "T" in answer["generated_at"] and answer["generated_at"].endswith("Z")
            assert answer["severity_trend"] and answer["category_breakdown"]
            for point in answer["severity_trend"]:
                assert {"timestamp", "critical", "high", "medium", "low"} <= set(point) and point["timestamp"].endswith("Z")
            for item in answer["category_breakdown"]:
                assert isinstance(item["category"], str) and isinstance(item["count"], int)
        assert {key: value for key, value in over_mcp.items() if key != "generated_at"} == {key: value for key, value in over_rest.items() if key != "generated_at"}
    assert json.loads(_tool_text(_rpc(client, "operational_status"))[1])["window"] == "24h"


# Request ID


def test_a_valid_request_id_comes_back_unchanged(client: TestClient) -> None:
    sent = "dispatch-42.attempt_1"
    assert client.get("/api/health", headers={"X-Request-ID": sent}).headers["X-Request-ID"] == sent
    assert _rpc(client, "health", headers={"X-Request-ID": sent}).headers["X-Request-ID"] == sent
    assert client.get("/api/mcp/services", headers={"X-Request-ID": sent}).headers["X-Request-ID"] == sent


@pytest.mark.parametrize("sent", [None, "has spaces", "x" * 129, "semi;colon", ""])
def test_a_missing_or_invalid_request_id_is_replaced_by_a_new_one(client: TestClient, sent: str | None) -> None:
    headers = {} if sent is None else {"X-Request-ID": sent}
    answered = client.get("/api/health", headers=headers).headers["X-Request-ID"]
    assert answered != sent
    uuid.UUID(answered)


def test_errors_and_refusals_carry_the_request_id(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_MCP_WRITE_TOKEN", WRITE_TOKEN)
    headers = {"X-Request-ID": "req-401"}
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={**headers, "Authorization": "Bearer wrong"}).headers["X-Request-ID"] == "req-401"
    assert client.get("/api/mcp/overview/summary", params={"window": "48h"}, headers=headers).headers["X-Request-ID"] == "req-401"


def test_an_unhandled_error_answer_carries_the_request_id(client: TestClient) -> None:
    def boom() -> None:
        raise RuntimeError("boom")

    client.app.add_api_route("/api/test-boom", boom)
    with TestClient(client.app, raise_server_exceptions=False) as quiet:
        answer = quiet.get("/api/test-boom", headers={"X-Request-ID": "req-500"})
    assert answer.status_code == 500
    assert answer.headers["X-Request-ID"] == "req-500"


def test_a_failed_tool_call_is_logged_with_the_request_id(client: TestClient, monkeypatch, caplog) -> None:
    def fails(name, arguments):
        raise RuntimeError("something broke")

    monkeypatch.setattr(mcp_server, "_call_tool", fails)
    with caplog.at_level(logging.ERROR):
        failed, text = _tool_text(_rpc(client, "services", headers={"X-Request-ID": "req-fail"}))
    assert failed and "The services tool failed on the server" in text and "something broke" not in text
    assert any("request req-fail" in record.getMessage() for record in caplog.records)


# Errors when the database is down or too slow


def test_database_down_is_a_plain_error_over_mcp_and_rest(client: TestClient, monkeypatch) -> None:
    def down(*args, **kwargs):
        raise _database_down()

    monkeypatch.setattr(mcp_server, "_call_tool", down)
    failed, text = _tool_text(_rpc(client, "operational_status"))
    assert failed and "The database is unavailable right now" in text and "connection refused" not in text

    monkeypatch.setattr(mcp_api, "get_overview_summary", down)
    with TestClient(client.app, raise_server_exceptions=False) as quiet:
        rest = quiet.get("/api/mcp/overview/summary")
    assert rest.status_code == 503 and "The database is unavailable right now" in rest.json()["detail"]


def test_a_query_the_database_stopped_is_a_timeout_over_mcp_and_rest(client: TestClient, monkeypatch) -> None:
    def cancelled(*args, **kwargs):
        raise _query_cancelled()

    monkeypatch.setattr(mcp_server, "_call_tool", cancelled)
    failed, text = _tool_text(_rpc(client, "operational_status"))
    assert failed and "The database took too long to answer" in text

    monkeypatch.setattr(mcp_api, "get_overview_summary", cancelled)
    with TestClient(client.app, raise_server_exceptions=False) as quiet:
        rest = quiet.get("/api/mcp/overview/summary")
    assert rest.status_code == 504 and "The database took too long to answer" in rest.json()["detail"]


# Time limit


def test_a_slow_read_tool_is_cut_off_over_mcp(client: TestClient, monkeypatch, caplog) -> None:
    monkeypatch.setenv(tool_time_limit.TIME_LIMIT_ENV, "0.3")
    monkeypatch.setattr(mcp_server, "_call_tool", lambda name, arguments: time.sleep(1.5) or {"late": True})
    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        failed, text = _tool_text(_rpc(client, "operational_status", headers={"X-Request-ID": "req-slow"}))
    assert time.monotonic() - started < 1.2
    assert failed and text == "The operational_status tool took longer than 0.3 seconds, so Ops Signals stopped it. Try again in a moment."
    assert any("request req-slow" in record.getMessage() for record in caplog.records)


def test_a_slow_read_tool_route_answers_504(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv(tool_time_limit.TIME_LIMIT_ENV, "0.3")
    monkeypatch.setattr(mcp_api, "get_overview_summary", lambda window, db: time.sleep(1.0))
    started = time.monotonic()
    answer = client.get("/api/mcp/overview/summary", headers={"X-Request-ID": "req-slow-rest"})
    assert time.monotonic() - started < 0.9
    assert answer.status_code == 504
    assert answer.json()["detail"] == "The operational_status tool took longer than 0.3 seconds, so Ops Signals stopped it. Try again in a moment."
    assert answer.headers["X-Request-ID"] == "req-slow-rest"
    time.sleep(0.8)


def test_write_tools_are_not_cut_off(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_MCP_WRITE_TOKEN", WRITE_TOKEN)
    monkeypatch.setenv(tool_time_limit.TIME_LIMIT_ENV, "0.2")
    monkeypatch.setattr(mcp_server, "_call_tool", lambda name, arguments: time.sleep(0.5) or {"written": True})
    failed, text = _tool_text(_rpc(client, "update_rca", {"case_id": 1, "rca": "x"}, headers={"Authorization": f"Bearer {WRITE_TOKEN}"}))
    assert not failed and json.loads(text) == {"written": True}


def test_zero_turns_the_limit_off(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv(tool_time_limit.TIME_LIMIT_ENV, "0")
    monkeypatch.setattr(mcp_server, "_call_tool", lambda name, arguments: time.sleep(0.3) or {"done": True})
    failed, text = _tool_text(_rpc(client, "services"))
    assert not failed and json.loads(text) == {"done": True}


@pytest.mark.parametrize(("value", "seconds"), [(None, 30.0), ("", 30.0), ("12", 12.0), ("0", 0.0), ("-5", 0.0), ("soon", 30.0)])
def test_time_limit_setting(monkeypatch, value: str | None, seconds: float) -> None:
    if value is None:
        monkeypatch.delenv(tool_time_limit.TIME_LIMIT_ENV, raising=False)
    else:
        monkeypatch.setenv(tool_time_limit.TIME_LIMIT_ENV, value)
    assert tool_time_limit.time_limit_seconds() == seconds


def test_the_database_limit_reaches_rest_routes_and_mcp_tools(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_MCP_WRITE_TOKEN", WRITE_TOKEN)
    seen: dict[str, int | None] = {}

    def records(name: str):
        seen[name] = tool_time_limit._statement_timeout_ms.get()
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "_call_tool", lambda name, arguments: records(name))
    auth = {"Authorization": f"Bearer {WRITE_TOKEN}"}
    _rpc(client, "operational_status", headers=auth)
    _rpc(client, "update_rca", {"case_id": 1, "rca": "x"}, headers=auth)
    real = mcp_api.get_overview_summary
    monkeypatch.setattr(mcp_api, "get_overview_summary", lambda window, db: (records("rest"), real(window=window, db=db))[1])
    assert client.get("/api/mcp/overview/summary", headers=auth).status_code == 200
    assert seen == {"operational_status": 30000, "update_rca": 30000, "rest": 30000}


class _Connection:
    def __init__(self, dialect: str) -> None:
        self.dialect = type("Dialect", (), {"name": dialect})()
        self.sent: list[str] = []

    def exec_driver_sql(self, sql: str) -> None:
        self.sent.append(sql)


def test_postgres_gets_a_statement_timeout_for_the_transaction_only() -> None:
    def in_tool_call(dialect: str) -> list[str]:
        tool_time_limit.limit_database_work(2.5)
        connection = _Connection(dialect)
        tool_time_limit._set_statement_timeout(None, None, connection)
        return connection.sent

    assert contextvars.copy_context().run(in_tool_call, "postgresql") == ["SET LOCAL statement_timeout = 2500"]
    assert contextvars.copy_context().run(in_tool_call, "sqlite") == []
    outside = _Connection("postgresql")
    tool_time_limit._set_statement_timeout(None, None, outside)
    assert outside.sent == []
