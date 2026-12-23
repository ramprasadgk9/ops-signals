"""Agents find Ops Signals, register themselves and sign in with OAuth (backend/app/agent_oauth.py,
backend/app/api/oauth.py; design steps 1 to 4 in docs/agent-sign-in.md)."""

from __future__ import annotations

import base64
import json
import logging
import socket
import threading
import time
import uuid

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm

from backend.app import agent_oauth
from backend.app.agent_scopes import READ_SCOPES, TOOL_SCOPES
from backend.app.api.mcp import list_read_only_tools, list_tools

BASE = "http://testserver"
READ_TOKEN = "read-token-123"
API_TOKEN = "api-token-789"


def _pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


@pytest.fixture(autouse=True)
def _agent_sign_in(monkeypatch):
    for name in ("OPS_SIGNALS_API_TOKEN", "OPS_SIGNALS_MCP_TOKEN", "OPS_SIGNALS_MCP_WRITE_TOKEN", "OPS_SIGNALS_AUTH_MODE", "OPS_SIGNALS_DEV_USER",
                 "OPS_SIGNALS_PUBLIC_URL", "OPS_SIGNALS_AGENT_REGISTRATION", "OPS_SIGNALS_AGENT_MAX_SCOPES", "OPS_SIGNALS_AGENT_ALLOW_PRIVATE_JWKS_URI",
                 "OPS_SIGNALS_AGENT_REGISTRATIONS_PER_HOUR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPS_SIGNALS_OAUTH_SIGNING_KEY", _pem(ec.generate_private_key(ec.SECP256R1())))
    agent_oauth._client_cache.clear()
    agent_oauth._jwks_cache.clear()


@pytest.fixture()
def tokens(monkeypatch):
    """Env tokens set, so /mcp is no longer open without one."""
    monkeypatch.setenv("OPS_SIGNALS_MCP_TOKEN", READ_TOKEN)
    monkeypatch.setenv("OPS_SIGNALS_API_TOKEN", API_TOKEN)


class Agent:
    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.jwk = ECAlgorithm.to_jwk(self.key.public_key(), as_dict=True) | {"kid": "agent1-key-1", "use": "sig"}
        self.client_id = ""

    def assertion(self, **changes) -> str:
        now = int(time.time())
        claims = {"iss": self.client_id, "sub": self.client_id, "aud": f"{BASE}/oauth/token", "jti": str(uuid.uuid4()), "iat": now, "exp": now + 120}
        claims.update(changes)
        return jwt.encode({k: v for k, v in claims.items() if v is not None}, self.key, algorithm="ES256", headers={"kid": "agent1-key-1"})


def _registration(**changes) -> dict:
    body = {
        "client_name": "agent1",
        "owner": "sales-platform",
        "contacts": ["agent1-oncall@example.com"],
        "software_id": "agent1-orchestrator",
        "software_version": "3.2.0",
        "grant_types": ["client_credentials"],
        "scope": "findings:read cases:read cases:write",
        "token_endpoint_auth_method": "private_key_jwt",
    }
    body.update(changes)
    return {k: v for k, v in body.items() if v is not None}


def _register(client: TestClient, agent: Agent, **changes) -> dict:
    response = client.post("/oauth/register", json=_registration(jwks={"keys": [agent.jwk]}, **changes))
    assert response.status_code == 201, response.text
    agent.client_id = response.json()["client_id"]
    return response.json()


def _token(client: TestClient, agent: Agent, assertion: str | None = None, **form) -> httpx.Response:
    body = {"grant_type": "client_credentials", "client_id": agent.client_id,
            "client_assertion_type": agent_oauth.JWT_BEARER_ASSERTION, "client_assertion": assertion or agent.assertion(), **form}
    return client.post("/oauth/token", data=body)


def _access_token(client: TestClient, agent: Agent, **form) -> str:
    response = _token(client, agent, **form)
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _rpc(client: TestClient, method: str, params: dict, token: str | None) -> httpx.Response:
    headers = {"Accept": "application/json, text/event-stream"} | ({"Authorization": f"Bearer {token}"} if token else {})
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers=headers)


def _tool_names(client: TestClient, token: str) -> set[str]:
    response = _rpc(client, "tools/list", {}, token)
    assert response.status_code == 200, response.text
    return {tool["name"] for tool in response.json()["result"]["tools"]}


READ_TOOLS = {tool["name"] for tool in list_read_only_tools()}
ALL_TOOLS = {tool["name"] for tool in list_tools()}


def test_every_tool_has_a_scope_and_the_read_scopes_are_the_read_only_tools() -> None:
    assert set(TOOL_SCOPES) == ALL_TOOLS
    assert {tool for tool, scope in TOOL_SCOPES.items() if scope in READ_SCOPES} == READ_TOOLS


# --- Step 1: find ----------------------------------------------------------------------------------


def test_server_card_says_where_mcp_is_and_that_it_needs_a_token(client: TestClient, monkeypatch) -> None:
    response = client.get("/mcp/server-card")
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
    card = response.json()
    assert card["name"] == "io.github.ramprasadgk9/ops-signals"
    assert card["remotes"] == [{"type": "streamable-http", "url": f"{BASE}/mcp", "headers": [
        {"name": "Authorization", "description": card["remotes"][0]["headers"][0]["description"], "isRequired": True, "isSecret": True}]}]
    monkeypatch.setenv("OPS_SIGNALS_PUBLIC_URL", "https://ops.example.com")
    assert client.get("/mcp/server-card").json()["remotes"][0]["url"] == "https://ops.example.com/mcp"


def test_oauth_metadata_and_keys(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_PUBLIC_URL", "https://ops.example.com")
    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["issuer"] == "https://ops.example.com"
    assert metadata["registration_endpoint"] == "https://ops.example.com/oauth/register"
    assert metadata["token_endpoint"] == "https://ops.example.com/oauth/token"
    assert metadata["grant_types_supported"] == ["client_credentials"]
    assert metadata["scopes_supported"] == ["findings:read", "cases:read", "ask", "cases:write"]
    resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == "https://ops.example.com/mcp"
    assert resource["authorization_servers"] == ["https://ops.example.com"]
    assert client.get("/.well-known/oauth-protected-resource").json() == resource
    keys = client.get("/.well-known/jwks.json").json()["keys"]
    assert len(keys) == 1 and keys[0]["kty"] == "EC" and keys[0]["alg"] == "ES256" and "d" not in keys[0]


def test_mcp_401_points_to_the_resource_metadata(client: TestClient, tokens) -> None:
    response = _rpc(client, "tools/list", {}, None)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == f'Bearer realm="ops-signals", resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"'


def test_everything_is_off_without_a_signing_key(client: TestClient, monkeypatch, tokens) -> None:
    monkeypatch.delenv("OPS_SIGNALS_OAUTH_SIGNING_KEY")
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp", "/.well-known/jwks.json"):
        assert client.get(path).status_code == 404
    assert client.post("/oauth/register", json=_registration(client_secret=None, token_endpoint_auth_method="client_secret_basic")).status_code == 404
    assert client.post("/oauth/token", data={"grant_type": "client_credentials"}).status_code == 404
    assert client.get("/mcp/server-card").status_code == 200
    assert _rpc(client, "tools/list", {}, None).headers["www-authenticate"] == 'Bearer realm="ops-signals"'


def test_an_unreadable_signing_key_turns_sign_in_off(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_OAUTH_SIGNING_KEY", "not a key")
    assert client.get("/.well-known/jwks.json").status_code == 404


# --- Step 2: register ------------------------------------------------------------------------------


def test_register_grants_read_scopes_and_leaves_the_rest_for_an_admin(client: TestClient) -> None:
    agent = Agent()
    answer = _register(client, agent)
    assert answer["client_id"].startswith("agt_")
    assert answer["status"] == "active"
    assert answer["scope"] == "findings:read cases:read"
    assert answer["pending_scope"] == "cases:write"
    assert answer["registration_access_token"].startswith("reg_")
    assert answer["registration_client_uri"] == f"{BASE}/oauth/register/{answer['client_id']}"
    assert answer["grant_types"] == ["client_credentials"]
    assert "client_secret" not in answer

    read = client.get(f"/oauth/register/{agent.client_id}", headers={"Authorization": f"Bearer {answer['registration_access_token']}"})
    assert read.status_code == 200
    assert read.json()["owner"] == "sales-platform"
    assert "registration_access_token" not in read.json()
    assert client.get(f"/oauth/register/{agent.client_id}", headers={"Authorization": "Bearer reg_wrong"}).status_code == 401
    assert client.get("/oauth/register/agt_unknown", headers={"Authorization": f"Bearer {answer['registration_access_token']}"}).status_code == 401


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"contacts": None}, "contacts is required"),
        ({"owner": None}, "owner is required"),
        ({"client_name": " "}, "client_name is required"),
        ({"scope": None}, "scope is required"),
        ({"scope": "findings:read everything"}, "Unknown scope everything"),
        ({"grant_types": ["authorization_code"]}, "grant_types must include client_credentials"),
        ({"token_endpoint_auth_method": "none"}, "token_endpoint_auth_method must be one of"),
    ],
)
def test_register_refuses_incomplete_metadata(client: TestClient, changes: dict, says: str) -> None:
    response = client.post("/oauth/register", json=_registration(jwks={"keys": [Agent().jwk]}, **changes))
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_client_metadata"
    assert says in response.json()["error_description"]


def test_register_refuses_unsafe_keys(client: TestClient) -> None:
    agent = Agent()
    private = ECAlgorithm.to_jwk(agent.key, as_dict=True)
    assert "private key" in client.post("/oauth/register", json=_registration(jwks={"keys": [private]})).json()["error_description"]
    assert "either jwks_uri or jwks" in client.post("/oauth/register", json=_registration()).json()["error_description"]
    for uri in ("http://agent1.example.com/jwks.json", "https://127.0.0.1/jwks.json", "https://10.0.0.5/jwks.json", "https://169.254.169.254/latest"):
        response = client.post("/oauth/register", json=_registration(jwks_uri=uri))
        assert response.status_code == 400, uri


def test_registration_policy_and_scope_cap(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_AGENT_REGISTRATION", "off")
    response = client.post("/oauth/register", json=_registration(jwks={"keys": [Agent().jwk]}))
    assert response.status_code == 403 and response.json()["error"] == "access_denied"

    monkeypatch.setenv("OPS_SIGNALS_AGENT_REGISTRATION", "pending")
    agent = Agent()
    answer = _register(client, agent)
    assert (answer["status"], answer["scope"], answer["pending_scope"]) == ("pending", "", "findings:read cases:read cases:write")
    refused = _token(client, agent)
    assert refused.status_code == 400 and refused.json()["error"] == "unauthorized_client"

    monkeypatch.setenv("OPS_SIGNALS_AGENT_REGISTRATION", "auto")
    monkeypatch.setenv("OPS_SIGNALS_AGENT_MAX_SCOPES", "findings:read")
    answer = _register(client, Agent())
    assert (answer["scope"], answer["pending_scope"]) == ("findings:read", "")
    assert client.post("/oauth/register", json=_registration(jwks={"keys": [Agent().jwk]}, scope="cases:write")).status_code == 400


# --- Step 3: get a token, and use it ---------------------------------------------------------------


def test_private_key_jwt_gets_a_token_that_opens_only_its_scopes(client: TestClient, tokens) -> None:
    agent = Agent()
    _register(client, agent)
    response = _token(client, agent)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    answer = response.json()
    assert (answer["token_type"], answer["expires_in"], answer["scope"]) == ("Bearer", 3600, "findings:read cases:read")
    claims = jwt.decode(answer["access_token"], options={"verify_signature": False})
    assert claims["iss"] == BASE and claims["aud"] == f"{BASE}/mcp" and claims["sub"] == agent.client_id
    assert claims["client_name"] == "agent1" and claims["exp"] - claims["iat"] == 3600
    assert jwt.get_unverified_header(answer["access_token"])["typ"] == "at+jwt"

    token = answer["access_token"]
    assert _tool_names(client, token) == READ_TOOLS
    refused = _rpc(client, "tools/call", {"name": "update_rca", "arguments": {"case_id": 1, "payload": {}}}, token).json()
    assert "update_rca needs the cases:write scope" in refused["error"]["message"]

    assert client.get("/api/mcp/findings", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    rest = client.patch("/api/mcp/cases/1/rca", json={}, headers={"Authorization": f"Bearer {token}"})
    assert rest.status_code == 403 and "cases:write scope" in rest.json()["detail"]
    # Only the agent routes: the rest of the API still needs the API token.
    assert client.get("/api/findings", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    narrow = _access_token(client, agent, scope="findings:read")
    assert _tool_names(client, narrow) == {tool for tool, scope in TOOL_SCOPES.items() if scope == "findings:read"}
    wide = _token(client, agent, scope="findings:read cases:write")
    assert wide.status_code == 400 and wide.json()["error"] == "invalid_scope"


def test_operational_status_needs_findings_read_over_mcp_and_rest(client: TestClient, tokens) -> None:
    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent, scope="findings:read")
    headers = {"Authorization": f"Bearer {token}"}

    answer = _rpc(client, "tools/call", {"name": "operational_status", "arguments": {"window": "24h"}}, token).json()
    assert "error" not in answer, answer
    assert json.loads(answer["result"]["content"][0]["text"])["window"] == "24h"
    rest = client.get("/api/mcp/overview/summary", params={"window": "6h"}, headers=headers)
    assert rest.status_code == 200 and rest.json()["window"] == "6h"
    assert client.get("/api/mcp/overview/summary", params={"window": "48h"}, headers=headers).status_code == 422

    cases_only = _access_token(client, agent, scope="cases:read")
    refused = _rpc(client, "tools/call", {"name": "operational_status", "arguments": {}}, cases_only).json()
    assert "operational_status needs the findings:read scope" in refused["error"]["message"]
    rest_refused = client.get("/api/mcp/overview/summary", headers={"Authorization": f"Bearer {cases_only}"})
    assert rest_refused.status_code == 403 and "findings:read scope" in rest_refused.json()["detail"]


def test_agent_calls_and_refusals_are_logged_with_the_request_id(client: TestClient, tokens, caplog) -> None:
    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent, scope="findings:read")
    sent = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}

    def logged(request_id: str) -> list[str]:
        return [record.getMessage() for record in caplog.records if f"(request {request_id})" in record.getMessage()]

    with caplog.at_level(logging.INFO):
        called = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "operational_status", "arguments": {}}},
                             headers={**sent, "X-Request-ID": "mcp-call-1"})
        refused = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "update_rca", "arguments": {}}},
                              headers={**sent, "X-Request-ID": "mcp-refused-1"})
        rest = client.get("/api/mcp/overview/summary", headers={**sent, "X-Request-ID": "rest-call-1"})
        rest_refused = client.get("/api/mcp/cases", headers={**sent, "X-Request-ID": "rest-refused-1"})

    assert called.headers["X-Request-ID"] == "mcp-call-1" and "called operational_status over MCP" in logged("mcp-call-1")[0]
    assert refused.headers["X-Request-ID"] == "mcp-refused-1" and "was refused update_rca over MCP" in logged("mcp-refused-1")[0]
    assert rest.status_code == 200 and "called GET '/api/mcp/overview/summary'" in logged("rest-call-1")[0]
    assert rest_refused.status_code == 403 and "was refused GET '/api/mcp/cases'" in logged("rest-refused-1")[0]
    assert all(agent.client_id in line for line in logged("mcp-call-1") + logged("rest-refused-1"))


@pytest.mark.parametrize(
    ("assertion_changes", "says"),
    [
        ({"aud": "https://elsewhere.example.com/oauth/token"}, "Audience"),
        ({"exp": int(time.time()) - 600}, "expired"),
        ({"exp": int(time.time()) + 3600}, "within 5 minutes"),
        ({"jti": None}, "jti"),
        ({"sub": "agt_someone_else"}, "sub must be your client_id"),
    ],
)
def test_token_refuses_a_bad_assertion(client: TestClient, assertion_changes: dict, says: str) -> None:
    agent = Agent()
    _register(client, agent)
    response = _token(client, agent, assertion=agent.assertion(**assertion_changes))
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"
    assert says in response.json()["error_description"]


def test_token_refuses_replays_other_keys_and_weak_algorithms(client: TestClient) -> None:
    agent = Agent()
    _register(client, agent)
    assertion = agent.assertion()
    assert _token(client, agent, assertion=assertion).status_code == 200
    replay = _token(client, agent, assertion=assertion)
    assert replay.status_code == 401 and "already used" in replay.json()["error_description"]

    impostor = Agent()
    impostor.client_id = agent.client_id
    assert _token(client, agent, assertion=impostor.assertion()).status_code == 401
    now = int(time.time())
    shared = jwt.encode({"iss": agent.client_id, "sub": agent.client_id, "aud": f"{BASE}/oauth/token", "jti": "x", "exp": now + 60}, "secret", algorithm="HS256")
    assert "ES256 or RS256" in _token(client, agent, assertion=shared).json()["error_description"]
    unsigned = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode() + "." + base64.urlsafe_b64encode(b'{"iss":"x"}').rstrip(b"=").decode() + "."
    assert _token(client, agent, assertion=unsigned).status_code == 401
    assert client.post("/oauth/token", data={"grant_type": "password", "client_id": agent.client_id}).json()["error"] == "unsupported_grant_type"
    assert client.post("/oauth/token", json={"grant_type": "client_credentials"}).status_code == 400


def test_client_secret_by_basic_or_in_the_body(client: TestClient) -> None:
    answer = client.post("/oauth/register", json=_registration(token_endpoint_auth_method="client_secret_basic", scope="findings:read")).json()
    client_id, secret = answer["client_id"], answer["client_secret"]
    assert secret.startswith("sec_") and answer["client_secret_expires_at"] == 0
    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    assert client.post("/oauth/token", data={"grant_type": "client_credentials"}, headers={"Authorization": f"Basic {basic}"}).status_code == 200
    assert client.post("/oauth/token", data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}).status_code == 200
    wrong = client.post("/oauth/token", data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": "sec_wrong"})
    assert wrong.status_code == 401 and wrong.json()["error"] == "invalid_client"
    assert "jwks" in client.post("/oauth/register", json=_registration(token_endpoint_auth_method="client_secret_post", jwks={"keys": [Agent().jwk]})).json()["error_description"]


def test_keys_fetched_from_jwks_uri(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_AGENT_ALLOW_PRIVATE_JWKS_URI", "true")
    agent = Agent()
    fetched: list[str] = []

    async def fake_download(url):
        fetched.append(url)
        return json.dumps({"keys": [agent.jwk]}).encode()

    monkeypatch.setattr(agent_oauth, "_download", fake_download)
    response = client.post("/oauth/register", json=_registration(jwks_uri="http://localhost:9999/jwks.json"))
    assert response.status_code == 201, response.text
    agent.client_id = response.json()["client_id"]
    assert _token(client, agent).status_code == 200
    assert _token(client, agent).status_code == 200
    assert fetched == ["http://localhost:9999/jwks.json"]


def test_a_token_works_only_at_the_address_it_was_issued_for(client: TestClient, monkeypatch, tokens) -> None:
    monkeypatch.setenv("OPS_SIGNALS_PUBLIC_URL", "https://ops.example.com")
    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent, client_assertion=agent.assertion(aud="https://ops.example.com/oauth/token"))
    assert _rpc(client, "tools/list", {}, token).status_code == 200
    monkeypatch.setenv("OPS_SIGNALS_PUBLIC_URL", "https://other.example.com")
    assert _rpc(client, "tools/list", {}, token).status_code == 401


def test_a_token_from_another_signing_key_is_refused(client: TestClient, monkeypatch, tokens) -> None:
    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent)
    monkeypatch.setenv("OPS_SIGNALS_OAUTH_SIGNING_KEY", _pem(ec.generate_private_key(ec.SECP256R1())))
    assert _rpc(client, "tools/list", {}, token).status_code == 401


# --- Admins approve and remove; agents leave ------------------------------------------------------


def test_admin_approval_opens_the_write_tools(client: TestClient, tokens) -> None:
    agent = Agent()
    _register(client, agent)
    admin = {"Authorization": f"Bearer {API_TOKEN}"}
    listed = client.get("/api/agents/clients", headers=admin).json()
    assert listed["enabled"] is True and listed["registration"] == "auto"
    assert [(item["client_id"], item["pending_scope"]) for item in listed["clients"]] == [(agent.client_id, "cases:write")]

    approved = client.post(f"/api/agents/clients/{agent.client_id}/approve", headers=admin).json()
    assert (approved["scope"], approved["pending_scope"]) == ("findings:read cases:read cases:write", "")
    token = _access_token(client, agent)
    assert _tool_names(client, token) == {tool for tool, scope in TOOL_SCOPES.items() if scope != "ask"}

    # An agent's own token can't reach the Admin routes.
    assert client.get("/api/agents/clients", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    assert client.delete(f"/api/agents/clients/{agent.client_id}", headers=admin).status_code == 204
    assert _rpc(client, "tools/list", {}, token).status_code == 401
    assert _token(client, agent).status_code == 401
    assert client.get("/api/agents/clients", headers=admin).json()["clients"] == []


def test_an_agent_leaves_and_its_tokens_stop_working(client: TestClient, tokens) -> None:
    agent = Agent()
    registration = _register(client, agent)
    token = _access_token(client, agent)
    assert client.delete(f"/oauth/register/{agent.client_id}", headers={"Authorization": "Bearer reg_wrong"}).status_code == 401
    assert client.delete(f"/oauth/register/{agent.client_id}", headers={"Authorization": f"Bearer {registration['registration_access_token']}"}).status_code == 204
    assert _rpc(client, "tools/list", {}, token).status_code == 401


def test_scope_taken_away_is_gone_from_issued_tokens(client: TestClient, tokens) -> None:
    from backend.app.models.db import get_session_local
    from backend.app.models.entities import AgentClientEntity

    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent)
    with get_session_local()() as db:
        db.get(AgentClientEntity, agent.client_id).scope = "findings:read"
        db.commit()
    agent_oauth.forget_client(agent.client_id)
    assert _tool_names(client, token) == {tool for tool, scope in TOOL_SCOPES.items() if scope == "findings:read"}


# --- Step 4: the worker description ---------------------------------------------------------------


def test_worker_description_lists_what_the_token_holds(client: TestClient, tokens) -> None:
    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent)
    worker = client.get("/api/agents/worker", headers={"Authorization": f"Bearer {token}"})
    assert worker.status_code == 200, worker.text
    body = worker.json()
    assert body["name"] == "Ops Signals" and body["worker_type"] == "AI_AGENT"
    assert body["capabilities"] == ["findings:read", "cases:read"]
    assert body["client_id"] == agent.client_id
    assert body["endpoints"]["mcp"] == f"{BASE}/mcp" and body["endpoints"]["token"] == f"{BASE}/oauth/token"
    assert body["card"] == f"{BASE}/mcp/server-card"
    details = {item["scope"]: item["tools"] for item in body["capability_details"]}
    assert "findings" in details["findings:read"] and "similar_cases" in details["cases:read"]

    env_read = client.get("/api/agents/worker", headers={"Authorization": f"Bearer {READ_TOKEN}"}).json()
    assert env_read["capabilities"] == ["findings:read", "cases:read"] and env_read["client_id"] is None
    assert client.get("/api/agents/worker", headers={"Authorization": f"Bearer {API_TOKEN}"}).json()["capabilities"] == ["findings:read", "cases:read", "ask", "cases:write"]
    assert client.get("/api/agents/worker").status_code == 401


# --- Limits on what an agent can do to the backend -------------------------------------------------


def test_with_sign_in_on_mcp_always_needs_a_valid_token(client: TestClient, monkeypatch) -> None:
    """No environment token set: an expired, removed or missing token must get the 401 that tells the
    agent to sign in again, not quiet read access."""
    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent)
    assert _rpc(client, "tools/list", {}, token).status_code == 200
    for refused in (None, "not-a-token", token[:-4] + "AAAA"):
        response = _rpc(client, "tools/list", {}, refused)
        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["www-authenticate"]
    assert client.get("/api/agents/worker").status_code == 401
    assert client.get("/api/agents/status").json()["open_without_token"] is False
    assert client.get("/api/agents/status").json()["agent_sign_in"] is True

    client.delete(f"/api/agents/clients/{agent.client_id}")
    assert _rpc(client, "tools/list", {}, token).status_code == 401

    # Without a signing key an install with no token stays open for reading, as before.
    monkeypatch.delenv("OPS_SIGNALS_OAUTH_SIGNING_KEY")
    assert _tool_names(client, "not-a-token") == READ_TOOLS
    assert client.get("/api/agents/worker").status_code == 200


def test_lowering_the_scope_cap_limits_agents_already_registered(client: TestClient, monkeypatch, tokens) -> None:
    admin = {"Authorization": f"Bearer {API_TOKEN}"}
    approved, waiting = Agent(), Agent()
    _register(client, approved)
    _register(client, waiting)
    client.post(f"/api/agents/clients/{approved.client_id}/approve", headers=admin)
    token = _access_token(client, approved)
    assert "update_rca" in _tool_names(client, token)

    monkeypatch.setenv("OPS_SIGNALS_AGENT_MAX_SCOPES", "findings:read,cases:read")
    assert _tool_names(client, token) == READ_TOOLS
    assert _token(client, approved).json()["scope"] == "findings:read cases:read"
    assert _token(client, approved, scope="cases:write").json()["error"] == "invalid_scope"
    listed = {item["client_id"]: item for item in client.get("/api/agents/clients", headers=admin).json()["clients"]}
    assert listed[approved.client_id]["scope"] == "findings:read cases:read"

    refused = client.post(f"/api/agents/clients/{waiting.client_id}/approve", headers=admin)
    assert refused.status_code == 409 and "OPS_SIGNALS_AGENT_MAX_SCOPES" in refused.json()["detail"]

    # Raising the cap again gives both back what they had: nothing was rewritten.
    monkeypatch.delenv("OPS_SIGNALS_AGENT_MAX_SCOPES")
    assert "update_rca" in _tool_names(client, _access_token(client, approved))
    assert client.post(f"/api/agents/clients/{waiting.client_id}/approve", headers=admin).json()["scope"] == "findings:read cases:read cases:write"


def test_registrations_per_hour_are_limited(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_AGENT_REGISTRATIONS_PER_HOUR", "2")
    first = Agent()
    _register(client, first)
    _register(client, Agent())
    response = client.post("/oauth/register", json=_registration(jwks={"keys": [Agent().jwk]}))
    assert response.status_code == 429
    assert response.json()["error"] == "temporarily_unavailable"
    assert int(response.headers["retry-after"]) > 0
    # Agents already registered still sign in.
    assert _token(client, first).status_code == 200


def test_oversized_requests_are_refused_and_only_known_key_fields_are_kept(client: TestClient) -> None:
    agent = Agent()
    huge = _registration(jwks={"keys": [agent.jwk | {"note": "x" * 100_000}]})
    assert client.post("/oauth/register", json=huge).status_code == 413
    assert client.post("/oauth/register", content=iter([json.dumps(huge).encode()]), headers={"Content-Type": "application/json"}).status_code == 413
    assert client.post("/oauth/token", data={"grant_type": "client_credentials", "client_secret": "x" * 100_000}).status_code == 413
    assert client.post("/oauth/register", content=b"[" * 60_000).status_code == 400

    agent.jwk |= {"note": "x" * 1000}
    kept = _register(client, agent)["jwks"]["keys"][0]
    assert set(kept) == {"kty", "crv", "x", "y", "kid", "use"}
    assert _token(client, agent).status_code == 200


@pytest.mark.parametrize("field", ["client_name", "owner", "software_id"])
@pytest.mark.parametrize("character", ["\n", "\r", "\x1b", "\x00", "\u2028"])
def test_names_cannot_write_their_own_log_lines(client: TestClient, field: str, character: str) -> None:
    changes = {field: f"bot{character}WARNING Agent agt_1 approved by an Admin"}
    response = client.post("/oauth/register", json=_registration(jwks={"keys": [Agent().jwk]}, **changes))
    assert response.status_code == 400
    assert field in response.json()["error_description"]


def test_ordinary_names_in_any_language_work(client: TestClient) -> None:
    for name in ("Agent d'été", "監視エージェント", "علی\u200cرضا bot", "on-call 🤖"):
        assert _register(client, Agent(), client_name=name)["client_name"] == name


def test_a_request_path_cannot_write_its_own_log_line(client: TestClient, tokens, caplog) -> None:
    agent = Agent()
    _register(client, agent)
    token = _access_token(client, agent)
    with caplog.at_level(logging.INFO):
        client.get("/api/mcp/cases/1%0AWARNING%20forged", headers={"Authorization": f"Bearer {token}"})
    lines = [record.getMessage() for record in caplog.records if agent.client_id in record.getMessage()]
    assert lines and all("\n" not in line for line in lines)


@pytest.fixture()
def dripping_server():
    """A key server that sends one header byte at a time, each well inside a per-read timeout."""
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()
    hits: list[float] = []

    def drip(connection) -> None:
        with connection:
            try:
                connection.recv(4096)
                for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 1000:
                    if stop.wait(0.2):
                        return
                    connection.send(bytes([byte]))
            except OSError:
                return

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            hits.append(time.monotonic())
            threading.Thread(target=drip, args=(connection,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}/jwks.json", hits
    stop.set()
    listener.close()


def test_a_dripping_key_server_is_cut_off_and_not_asked_again_at_once(client: TestClient, monkeypatch, dripping_server) -> None:
    url, hits = dripping_server
    monkeypatch.setenv("OPS_SIGNALS_AGENT_ALLOW_PRIVATE_JWKS_URI", "true")
    monkeypatch.setattr(agent_oauth, "JWKS_FETCH_SECONDS", 1.0)
    agent = Agent()
    agent.client_id = client.post("/oauth/register", json=_registration(jwks_uri=url)).json()["client_id"]
    started = time.monotonic()
    response = _token(client, agent)
    assert response.status_code == 401 and "can't be read" in response.json()["error_description"]
    assert time.monotonic() - started < 3
    started = time.monotonic()
    assert _token(client, agent).status_code == 401
    assert time.monotonic() - started < 0.5
    assert len(hits) == 1


def test_unknown_keys_do_not_make_the_backend_fetch_every_time(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPS_SIGNALS_AGENT_ALLOW_PRIVATE_JWKS_URI", "true")
    agent, rolled = Agent(), Agent()
    rolled.jwk["kid"] = "agent1-key-2"
    served, fetched = [agent.jwk], []

    async def fake_download(url):
        fetched.append(url)
        return json.dumps({"keys": served}).encode()

    monkeypatch.setattr(agent_oauth, "_download", fake_download)
    agent.client_id = rolled.client_id = client.post("/oauth/register", json=_registration(jwks_uri="http://localhost:9999/jwks.json")).json()["client_id"]
    assert _token(client, agent).status_code == 200

    def rolled_assertion() -> str:
        now = int(time.time())
        claims = {"iss": agent.client_id, "sub": agent.client_id, "aud": f"{BASE}/oauth/token", "jti": str(uuid.uuid4()), "exp": now + 120}
        return jwt.encode(claims, rolled.key, algorithm="ES256", headers={"kid": "agent1-key-2"})

    # A new key is picked up straight away: one extra fetch.
    served.append(rolled.jwk)
    assert _token(client, agent, rolled_assertion()).status_code == 200
    assert len(fetched) == 2
    # Made-up keys then cause no more fetches for a while.
    for _ in range(5):
        made_up = jwt.encode({"iss": agent.client_id}, agent.key, algorithm="ES256", headers={"kid": "made-up"})
        assert _token(client, agent, made_up).status_code == 401
    assert len(fetched) == 2


def test_a_key_set_that_is_too_large_is_refused(client: TestClient, monkeypatch) -> None:
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                self.wfile.write(b" " * (agent_oauth.JWKS_MAX_BYTES * 4))
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("OPS_SIGNALS_AGENT_ALLOW_PRIVATE_JWKS_URI", "true")
        agent = Agent()
        agent.client_id = client.post("/oauth/register", json=_registration(jwks_uri=f"http://127.0.0.1:{server.server_port}/k")).json()["client_id"]
        response = _token(client, agent)
        assert response.status_code == 401 and "too large" in response.json()["error_description"]
    finally:
        server.shutdown()
        server.server_close()
