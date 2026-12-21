"""Try agent access (backend/app/api/agents.py): an Admin calls a tool over MCP or REST as a read-only or
a write agent, and gets what an agent with that token would get."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from backend.app.api.agents import rest_request
from backend.app.api.mcp import list_read_only_tools, list_tools
from tests.api_backend.test_cases import _create_finding


@pytest.fixture(autouse=True)
def _no_tokens(monkeypatch):
    for name in ("OPS_SIGNALS_API_TOKEN", "OPS_SIGNALS_MCP_TOKEN", "OPS_SIGNALS_MCP_WRITE_TOKEN", "OPS_SIGNALS_AUTH_MODE", "OPS_SIGNALS_DEV_USER"):
        monkeypatch.delenv(name, raising=False)


def _try(client: TestClient, protocol: str, act_as: str, tool: str, arguments: dict | None = None, headers: dict | None = None):
    response = client.post("/api/agents/try", json={"protocol": protocol, "act_as": act_as, "tool": tool, "arguments": arguments or {}}, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


def _tool(name: str) -> dict:
    return next(tool for tool in list_tools() if tool["name"] == name)


def test_status_lists_every_tool_and_which_tokens_are_set(client: TestClient, monkeypatch) -> None:
    status = client.get("/api/agents/status").json()
    assert status["mcp_path"] == "/mcp"
    assert status["public_url"] is None
    assert status["open_without_token"] is True
    assert status["tokens"] == {"mcp_read": False, "mcp_write": False, "api": False}
    assert {tool["name"] for tool in status["tools"]} == {tool["name"] for tool in list_tools()}
    assert {tool["name"] for tool in status["tools"] if tool["read_only"]} == {tool["name"] for tool in list_read_only_tools()}
    finding = next(tool for tool in status["tools"] if tool["name"] == "finding")
    assert finding["path"] == "/api/mcp/findings/{finding_id}"
    assert "finding_id" in finding["input_schema"]["properties"]

    monkeypatch.setenv("OPS_SIGNALS_PUBLIC_URL", "https://ops.example.com/")
    assert client.get("/api/agents/status").json()["public_url"] == "https://ops.example.com"
    monkeypatch.setenv("OPS_SIGNALS_MCP_TOKEN", "secret-read-value")
    monkeypatch.setenv("OPS_SIGNALS_API_TOKEN", "secret-api-value")
    status = client.get("/api/agents/status", headers={"Authorization": "Bearer secret-api-value"})
    assert status.json()["tokens"] == {"mcp_read": True, "mcp_write": False, "api": True}
    assert status.json()["open_without_token"] is False
    assert "secret" not in status.text


def test_mcp_call_answers_like_post_mcp(client: TestClient) -> None:
    finding_id = _create_finding()
    result = _try(client, "mcp", "read", "findings", {"service": "checkout-service"})
    assert result["request"] == {"method": "POST", "path": "/mcp", "body": {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "findings", "arguments": {"service": "checkout-service"}}}}
    assert result["status"] == 200
    assert result["duration_ms"] >= 0
    content = result["response"]["result"]
    assert content["isError"] is False
    assert [finding["id"] for finding in json.loads(content["content"][0]["text"])] == [finding_id]


def test_mcp_read_agent_is_refused_a_write_tool_and_a_write_agent_is_not(client: TestClient) -> None:
    finding_id = _create_finding()
    refused = _try(client, "mcp", "read", "create_case_from_finding", {"finding_id": finding_id})
    assert refused["response"]["error"]["code"] == -32602
    allowed = _try(client, "mcp", "write", "create_case_from_finding", {"finding_id": finding_id})
    assert allowed["response"]["result"]["isError"] is False


def test_rest_call_goes_through_the_real_route(client: TestClient) -> None:
    finding_id = _create_finding()
    result = _try(client, "rest", "read", "finding", {"finding_id": finding_id})
    assert result["request"] == {"method": "GET", "path": f"/api/mcp/findings/{finding_id}", "body": None}
    assert result["status"] == 200
    assert result["response"]["id"] == finding_id
    missing = _try(client, "rest", "read", "finding", {"finding_id": 999_999})
    assert missing["status"] == 404


def test_rest_call_works_with_an_api_token_set(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_API_TOKEN", "api-token")
    _create_finding()
    result = _try(client, "rest", "read", "findings", {"service": "checkout-service"}, headers={"Authorization": "Bearer api-token"})
    assert result["status"] == 200
    assert result["request"]["path"] == "/api/mcp/findings?service=checkout-service"
    assert len(result["response"]) == 1


def test_rest_read_agent_gets_the_same_refusal_as_a_read_token(client: TestClient) -> None:
    result = _try(client, "rest", "read", "create_case_from_finding", {"finding_id": 1})
    assert result["status"] == 403
    assert "read-only tools" in result["response"]["detail"]
    assert result["request"]["method"] == "POST"


def test_rest_write_agent_changes_data(client: TestClient) -> None:
    finding_id = _create_finding()
    result = _try(client, "rest", "write", "create_case_from_finding", {"finding_id": finding_id})
    assert result["status"] == 200, result
    assert result["response"]["case_id"]


def test_rest_missing_path_argument_and_unknown_tool(client: TestClient) -> None:
    assert _try(client, "rest", "read", "finding")["response"] == {"detail": "Missing argument: finding_id"}
    assert _try(client, "rest", "read", "no_such_tool")["status"] == 404


def test_rest_request_puts_arguments_where_the_route_takes_them() -> None:
    sent, _ = rest_request(_tool("cases"), {"service": "checkout", "limit": 5, "metric_name": ""})
    assert sent.path == "/api/mcp/cases?service=checkout&limit=5"
    sent, _ = rest_request(_tool("update_rca"), {"case_id": 4, "payload": {"root_cause_summary": "pool"}})
    assert (sent.method, sent.path, sent.body) == ("PATCH", "/api/mcp/cases/4/rca", {"root_cause_summary": "pool"})
    sent, _ = rest_request(_tool("assistant_chat"), {"message": "hi"})
    assert (sent.method, sent.body) == ("POST", {"message": "hi"})


def test_a2a_and_bad_requests_are_refused(client: TestClient) -> None:
    assert client.post("/api/agents/try", json={"protocol": "a2a", "act_as": "read", "tool": "health"}).status_code == 422
    assert client.post("/api/agents/try", json={"protocol": "mcp", "act_as": "admin", "tool": "health"}).status_code == 422


def test_only_admins_may_try(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_API_TOKEN", "api-token")
    def as_role(role: str) -> dict:
        return {"Authorization": "Bearer api-token", "X-Grafana-Context": json.dumps({"UserID": 3, "Login": "sam", "OrgRole": role, "IsAnonymous": False})}
    body = {"protocol": "mcp", "act_as": "read", "tool": "health"}
    assert client.post("/api/agents/try", json=body, headers=as_role("Editor")).status_code == 403
    assert client.get("/api/agents/status", headers=as_role("Viewer")).status_code == 403
    assert client.post("/api/agents/try", json=body, headers=as_role("Admin")).status_code == 200


def test_a_route_that_fails_shows_the_500_an_agent_gets(client: TestClient, monkeypatch) -> None:
    """The route's own error used to escape and fail Try it itself, with no request or answer to show."""
    def fails(*_args, **_kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr("backend.app.api.mcp.QuestionRouter", fails)
    result = _try(client, "rest", "write", "question_answer", {"question_id": "what_changed", "service": "checkout-service", "metric_name": "latency", "analysis_run_id": "1"})
    assert result["status"] == 500
    assert result["request"]["path"] == "/api/mcp/questions/answer"
    assert result["response"]
