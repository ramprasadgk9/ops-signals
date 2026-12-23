"""Remote MCP over Streamable HTTP (POST /mcp, backend/app/api/mcp_http.py): the protocol, the bearer
tokens that decide read-only or write tools, and that the tools use the backend's own database."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from backend.app import mcp_server
from backend.app.api.mcp import list_read_only_tools, list_tools
from tests.api_backend.test_cases import _create_finding

READ_TOKEN = "read-token-123"
WRITE_TOKEN = "write-token-456"
API_TOKEN = "api-token-789"


@pytest.fixture(autouse=True)
def _no_tokens(monkeypatch):
    for name in ("OPS_SIGNALS_API_TOKEN", "OPS_SIGNALS_MCP_TOKEN", "OPS_SIGNALS_MCP_WRITE_TOKEN", "OPS_SIGNALS_AUTH_MODE", "OPS_SIGNALS_DEV_USER"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def tokens(monkeypatch):
    monkeypatch.setenv("OPS_SIGNALS_MCP_TOKEN", READ_TOKEN)
    monkeypatch.setenv("OPS_SIGNALS_MCP_WRITE_TOKEN", WRITE_TOKEN)
    monkeypatch.setenv("OPS_SIGNALS_API_TOKEN", API_TOKEN)


def _rpc(client: TestClient, method: str, params: dict | None = None, token: str | None = None, request_id: int = 1, headers: dict | None = None):
    sent = {"Accept": "application/json, text/event-stream", **(headers or {})}
    if token:
        sent["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, **({"params": params} if params is not None else {})}
    return client.post("/mcp", json=body, headers=sent)


def _tool_names(client: TestClient, token: str | None = None) -> set[str]:
    response = _rpc(client, "tools/list", {}, token=token)
    assert response.status_code == 200, response.text
    return {tool["name"] for tool in response.json()["result"]["tools"]}


def _call(client: TestClient, name: str, arguments: dict, token: str | None = None) -> dict:
    response = _rpc(client, "tools/call", {"name": name, "arguments": arguments}, token=token)
    assert response.status_code == 200, response.text
    return response.json()


READ_TOOLS = {tool["name"] for tool in list_read_only_tools()}
ALL_TOOLS = {tool["name"] for tool in list_tools()}


def test_initialize_agrees_a_protocol_version_and_names_the_server(client: TestClient) -> None:
    response = _rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "agent", "version": "1"}})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    result = response.json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "ops-signals"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert "findings" in result["instructions"]


def test_initialize_with_an_unknown_version_answers_with_the_newest(client: TestClient) -> None:
    result = _rpc(client, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]
    assert result["protocolVersion"] == "2025-11-25"


def test_notifications_and_client_responses_get_202_and_no_body(client: TestClient) -> None:
    notification = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notification.status_code == 202
    assert notification.content == b""
    reply = client.post("/mcp", json={"jsonrpc": "2.0", "id": 7, "result": {}})
    assert reply.status_code == 202


def test_ping_and_unknown_methods(client: TestClient) -> None:
    assert _rpc(client, "ping").json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    error = _rpc(client, "resources/list").json()["error"]
    assert error["code"] == -32601


def test_bad_json_and_bad_messages_are_json_rpc_errors(client: TestClient) -> None:
    broken = client.post("/mcp", content=b"{not json", headers={"Content-Type": "application/json"})
    assert broken.status_code == 400
    assert broken.json()["error"]["code"] == -32700
    assert client.post("/mcp", json={"id": 1, "method": "ping"}).json()["error"]["code"] == -32600
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1}).json()["error"]["code"] == -32600
    assert client.post("/mcp", json=[]).json()["error"]["code"] == -32600


def test_a_batch_gets_one_answer_per_request(client: TestClient) -> None:
    response = client.post("/mcp", json=[
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ])
    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == [1, 2]


def test_an_unsupported_protocol_version_header_is_refused(client: TestClient) -> None:
    response = _rpc(client, "ping", headers={"MCP-Protocol-Version": "1999-01-01"})
    assert response.status_code == 400
    assert "2025-06-18" in response.json()["error"]["message"]
    assert _rpc(client, "ping", headers={"MCP-Protocol-Version": "2025-06-18"}).status_code == 200


def test_get_and_delete_say_only_post(client: TestClient) -> None:
    for response in (client.get("/mcp"), client.delete("/mcp")):
        assert response.status_code == 405
        assert response.headers["allow"] == "POST"


def test_without_any_token_set_only_the_read_only_tools_are_open(client: TestClient) -> None:
    assert _tool_names(client) == READ_TOOLS
    refused = _call(client, "update_rca", {"case_id": 1, "payload": {}})
    assert refused["error"]["code"] == -32602
    assert "read-only" in refused["error"]["message"]


def test_with_tokens_set_a_request_without_one_is_401(client: TestClient, tokens) -> None:
    response = _rpc(client, "tools/list")
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert _rpc(client, "tools/list", token="wrong").status_code == 401
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": f"Basic {READ_TOKEN}"}).status_code == 401


def test_the_token_decides_read_only_or_every_tool(client: TestClient, tokens) -> None:
    assert _tool_names(client, READ_TOKEN) == READ_TOOLS
    assert _tool_names(client, WRITE_TOKEN) == ALL_TOOLS
    assert _tool_names(client, API_TOKEN) == ALL_TOOLS
    assert READ_TOOLS < ALL_TOOLS
    refused = _call(client, "create_case_from_finding", {"finding_id": 1}, token=READ_TOKEN)
    assert refused["error"]["code"] == -32602


def test_an_mcp_token_opens_mcp_and_its_tool_routes_only(client: TestClient, tokens) -> None:
    def status(method: str, path: str, token: str) -> int:
        return client.request(method, path, headers={"Authorization": f"Bearer {token}"}).status_code

    # The read token: /mcp and the GET tool routes under /api/mcp/, nothing else.
    assert status("GET", "/api/mcp/findings", READ_TOKEN) == 200
    refused = client.post("/api/mcp/cases/findings/1/create", headers={"Authorization": f"Bearer {READ_TOKEN}"})
    assert refused.status_code == 403
    assert "read-only tools" in refused.json()["detail"]
    assert status("GET", "/api/findings", READ_TOKEN) == 401
    # The write token: every tool route under /api/mcp/, still nothing else.
    finding_id = _create_finding()
    assert status("POST", f"/api/mcp/cases/findings/{finding_id}/create", WRITE_TOKEN) == 200
    assert status("GET", "/api/findings", WRITE_TOKEN) == 401
    assert status("GET", "/api/mcp/findings", "wrong") == 401
    assert status("GET", "/api/findings", API_TOKEN) == 200


def test_a_grafana_viewer_gets_only_the_read_only_tools(client: TestClient, tokens) -> None:
    viewer = {"X-Grafana-Context": json.dumps({"UserID": 3, "Login": "sam", "OrgRole": "Viewer", "IsAnonymous": False})}
    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Authorization": f"Bearer {API_TOKEN}", **viewer})
    assert {tool["name"] for tool in response.json()["result"]["tools"]} == READ_TOOLS


def test_a_page_on_another_site_is_refused(client: TestClient) -> None:
    assert _rpc(client, "ping", headers={"Origin": "https://evil.example"}).status_code == 403
    assert _rpc(client, "ping", headers={"Origin": "http://testserver"}).status_code == 200


def test_tools_read_the_backends_own_database(client: TestClient, monkeypatch) -> None:
    # The stdio server would connect to the database in config.yaml; inside the backend it must not.
    monkeypatch.setattr(mcp_server, "init_engine", lambda *a, **k: pytest.fail("the tool started its own database engine"))
    finding_id = _create_finding()
    result = _call(client, "findings", {"service": "checkout-service"})["result"]
    assert result["isError"] is False
    findings = json.loads(result["content"][0]["text"])
    assert [finding["id"] for finding in findings] == [finding_id]
    one = json.loads(_call(client, "finding", {"finding_id": finding_id})["result"]["content"][0]["text"])
    assert one["service"] == "checkout-service"


def test_a_write_token_can_create_a_case(client: TestClient, tokens) -> None:
    finding_id = _create_finding()
    result = _call(client, "create_case_from_finding", {"finding_id": finding_id}, token=WRITE_TOKEN)["result"]
    assert result["isError"] is False, result
    assert json.loads(result["content"][0]["text"])["case_id"]


def test_a_failing_tool_says_what_was_wrong_without_internals(client: TestClient, monkeypatch) -> None:
    missing = _call(client, "service_metrics", {})["result"]
    assert missing == {"content": [{"type": "text", "text": "Missing argument: service"}], "isError": True}
    not_found = _call(client, "finding", {"finding_id": 999_999})["result"]
    assert not_found["isError"] is True
    assert not_found["content"][0]["text"] == "finding not found"

    def broken(*_args, **_kwargs):
        raise RuntimeError("connection to server at 10.0.0.12 port 5432 failed")

    monkeypatch.setattr(mcp_server, "_call_tool", broken)
    failed = _call(client, "health", {})["result"]
    assert failed["isError"] is True
    assert "10.0.0.12" not in failed["content"][0]["text"]
    assert "Details are in the server log (error " in failed["content"][0]["text"]


def test_unknown_tools_and_bad_params_are_protocol_errors(client: TestClient) -> None:
    assert _call(client, "no_such_tool", {})["error"]["code"] == -32602
    response = _rpc(client, "tools/call", {"name": "health", "arguments": "nope"})
    assert response.json()["error"]["code"] == -32602


def test_the_rest_case_routes_under_api_mcp_work(client: TestClient) -> None:
    # They called the case endpoints without the memory arguments FastAPI injects, and failed with 500.
    finding_id = _create_finding()
    created = client.post(f"/api/mcp/cases/findings/{finding_id}/create")
    assert created.status_code == 200, created.text
    case_id = created.json()["case_id"]
    rca = client.patch(f"/api/mcp/cases/{case_id}/rca", json={"root_cause_status": "confirmed", "root_cause_summary": "Pool too small"})
    assert rca.status_code == 200, rca.text
    resolved = client.patch(f"/api/mcp/cases/{case_id}/resolution", json={"outcome_status": "resolved", "outcome_summary": "Raised the pool size", "learning_outcome_status": "confirmed"})
    assert resolved.status_code == 200, resolved.text


def test_every_listed_tool_is_implemented(client: TestClient) -> None:
    """A tool in the list with no code behind it answered 'Unknown tool' to every agent that tried it.
    Called without arguments, a tool may refuse them or lack a service, but it must be known."""
    for name in sorted(ALL_TOOLS):
        answer = json.dumps(_call_as_writer(name, {}))
        assert "Unknown tool" not in answer, name


def _call_as_writer(name: str, arguments: dict) -> dict:
    from backend.app.api import mcp_http

    return mcp_http.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, "write")


def test_assistant_knowledge_status_answers_as_over_rest(client: TestClient, monkeypatch) -> None:
    from backend.app.api import assistant as assistant_module
    from backend.app.assistant.knowledge_bootstrap import ApplicationKnowledgeStatus

    status = ApplicationKnowledgeStatus(collection_name="docs", collection_exists=True, vector_count=12, required_documents_present=True, document_count=3)
    monkeypatch.setitem(assistant_module._services, "knowledge_bootstrap", type("Bootstrap", (), {"get_status": lambda self: status})())
    result = _call(client, "assistant_knowledge_status", {})["result"]
    assert result["isError"] is False
    over_mcp = json.loads(result["content"][0]["text"])
    assert (over_mcp["vector_count"], over_mcp["document_count"]) == (12, 3)
    assert over_mcp == client.get("/api/mcp/assistant/knowledge/status").json()


def _memory_with_one_case(monkeypatch, case_id: int, score: float) -> None:
    from types import SimpleNamespace

    from backend.app.api import memory as memory_module
    from backend.app.config import MemoryConfig

    hit = {"score": score, "payload": {"case_id": case_id, "service": "checkout-service", "metric_name": "latency", "category": "anomaly"}}
    store = SimpleNamespace(search=lambda **_kwargs: [hit])
    service = SimpleNamespace(vector_store=store, _build_filters=lambda *_args: None)
    monkeypatch.setitem(memory_module._services, "config", MemoryConfig(enabled=True))
    monkeypatch.setitem(memory_module._services, "similarity_service", service)
    monkeypatch.setitem(memory_module._services, "embedder", SimpleNamespace(encode=lambda _text: [0.0]))


def test_memory_chat_gives_the_answer_the_rest_route_gives(client: TestClient, monkeypatch) -> None:
    """It used to answer 'MCP server implemented; use the HTTP routes', marked as a success."""
    case_id = client.post(f"/api/cases/findings/{_create_finding()}/create").json()["case_id"]
    _memory_with_one_case(monkeypatch, case_id, 0.81)
    question = {"message": "Have we seen this latency spike before?"}
    result = _call_as_writer("memory_chat", question)["result"]
    assert result["isError"] is False, result
    over_mcp = json.loads(result["content"][0]["text"])
    over_rest = client.post("/api/mcp/memory/chat", json=question).json()
    assert f"case #{case_id}" in over_mcp["answer"]
    for field in ("answer", "limitations", "suggested_questions", "sources"):
        assert over_mcp[field] == over_rest[field], field
    refused = _call_as_writer("memory_chat", {"message": "   "})["result"]
    assert refused["isError"] is True and "empty" in refused["content"][0]["text"]
