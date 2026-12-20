"""Agents find Ops Signals, register themselves and sign in with OAuth (backend/app/agent_oauth.py,
backend/app/api/oauth.py; design steps 1 to 4 in docs/agent-sign-in.md)."""

from __future__ import annotations

import base64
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
                 "OPS_SIGNALS_PUBLIC_URL", "OPS_SIGNALS_AGENT_REGISTRATION", "OPS_SIGNALS_AGENT_MAX_SCOPES", "OPS_SIGNALS_AGENT_ALLOW_PRIVATE_JWKS_URI"):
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

    def fake_get(url, **kwargs):
        fetched.append(url)
        return httpx.Response(200, json={"keys": [agent.jwk]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(agent_oauth.httpx, "get", fake_get)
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
