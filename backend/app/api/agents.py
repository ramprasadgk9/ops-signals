"""Agents (docs/mcp-server.md, docs/agent-sign-in.md).

- GET /api/agents/worker: what Ops Signals offers the calling agent, for its own registry. Open to an
  agent's token (backend/app/security.py), listing only the scopes that token holds.
- GET /api/agents/clients, POST .../{client_id}/approve, DELETE .../{client_id}: Admins see the agents
  that registered themselves, grant the scopes they wait for, and remove them.
- Try agent access (Integrations page, Admin only): call a tool the way a remote agent would, over MCP
  at /mcp or over the REST routes under /api/mcp/, as a read-only or a write agent.

The browser never holds an agent's token, so the backend makes the call itself with the chosen access:
MCP through the same handler as POST /mcp, REST through the app's own routes. A refusal here is the one
an agent with that token gets.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Literal
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app import agent_oauth
from backend.app.agent_scopes import SCOPE_DESCRIPTIONS, SCOPES, TOOL_SCOPES

from backend.app.api import mcp_http
from backend.app.api.mcp import list_read_only_tools, list_tools
from backend.app.api.mcp import router as mcp_rest_router
from backend.app.config import get_agent_oauth_config, get_auth_config, get_security_config, get_settings
from backend.app.models.db import get_db
from backend.app.models.entities import AgentClientEntity
from backend.app.security import MCP_PATH, MCP_READ_ONLY_REFUSAL, WORKER_PATH

router = APIRouter(prefix="/api/agents", tags=["agents"])

_PATH_PARAM = re.compile(r"\{(\w+)\}")


def rest_path(tool: dict[str, Any]) -> str:
    """The tool's route under /api/mcp/, which an agent's MCP token opens; the tool list names the main
    API route it mirrors. A tool with no /api/mcp/ route (health) keeps its own."""
    mirrored = tool["path"].replace("/api/", "/api/mcp/", 1)
    routes = {(method, route.path) for route in mcp_rest_router.routes for method in getattr(route, "methods", ())}
    return mirrored if (tool["method"], mirrored) in routes else tool["path"]


class AgentTokensOut(BaseModel):
    mcp_read: bool
    mcp_write: bool
    api: bool


class AgentToolOut(BaseModel):
    name: str
    description: str
    method: str
    path: str
    read_only: bool
    input_schema: dict[str, Any]


class AgentStatusOut(BaseModel):
    mcp_path: str
    # OPS_SIGNALS_PUBLIC_URL: the address people and agents use, when set; the panel falls back to its
    # own page's address (the web UI passes /mcp and /api/ on to the backend).
    public_url: str | None
    tokens: AgentTokensOut
    # No token set and agent sign-in off: /mcp serves the read-only tools to anyone who can reach it.
    open_without_token: bool
    # Agents sign in with their own tokens (docs/agent-sign-in.md).
    agent_sign_in: bool
    tools: list[AgentToolOut]


class AgentTryRequest(BaseModel):
    protocol: Literal["mcp", "rest"]
    act_as: Literal["read", "write"]
    tool: str = Field(min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)


class AgentRequestOut(BaseModel):
    method: str
    path: str
    body: Any = None


class AgentTryOut(BaseModel):
    protocol: str
    act_as: str
    tool: str
    request: AgentRequestOut
    status: int
    duration_ms: int
    response: Any = None


@router.get("/status", response_model=AgentStatusOut)
def agent_status() -> AgentStatusOut:
    config = get_security_config()
    read_only = {tool["name"] for tool in list_read_only_tools()}
    return AgentStatusOut(
        mcp_path=MCP_PATH,
        public_url=get_auth_config().public_url,
        tokens=AgentTokensOut(mcp_read=bool(config.mcp_token), mcp_write=bool(config.mcp_write_token), api=bool(config.api_token)),
        open_without_token=mcp_http.open_without_token(config),
        agent_sign_in=agent_oauth.enabled(),
        tools=[
            AgentToolOut(name=tool["name"], description=tool["description"], method=tool["method"], path=rest_path(tool),
                         read_only=tool["name"] in read_only, input_schema=tool["inputSchema"])
            for tool in list_tools()
        ],
    )


@router.post("/try", response_model=AgentTryOut)
async def try_agent_call(payload: AgentTryRequest, request: Request) -> AgentTryOut:
    started = time.perf_counter()
    if payload.protocol == "mcp":
        sent, status, answer = await _try_mcp(payload)
    else:
        sent, status, answer = await _try_rest(payload, request)
    return AgentTryOut(
        protocol=payload.protocol,
        act_as=payload.act_as,
        tool=payload.tool,
        request=sent,
        status=status,
        duration_ms=round((time.perf_counter() - started) * 1000),
        response=answer,
    )


async def _try_mcp(payload: AgentTryRequest) -> tuple[AgentRequestOut, int, Any]:
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": payload.tool, "arguments": payload.arguments}}
    answer = await run_in_threadpool(mcp_http.handle_message, message, payload.act_as)
    return AgentRequestOut(method="POST", path=MCP_PATH, body=message), 200, answer


def rest_request(tool: dict[str, Any], arguments: dict[str, Any]) -> tuple[AgentRequestOut | None, str | None]:
    """The REST call for a tool: path parameters filled in, the rest as the query (GET) or the body.
    `payload` is the body of the case-update routes. Returns a message instead when one is missing."""
    rest = dict(arguments)
    template = rest_path(tool)
    missing = [name for name in _PATH_PARAM.findall(template) if rest.get(name) in (None, "")]
    if missing:
        return None, f"Missing argument: {missing[0]}"
    path = _PATH_PARAM.sub(lambda match: quote(str(rest.pop(match.group(1))), safe=""), template)
    if tool["method"] == "GET":
        query = {key: value for key, value in rest.items() if value not in (None, "")}
        return AgentRequestOut(method="GET", path=f"{path}?{urlencode(query)}" if query else path), None
    body = rest.pop("payload") if "payload" in rest else (rest or None)
    return AgentRequestOut(method=tool["method"], path=path, body=body), None


async def _try_rest(payload: AgentTryRequest, request: Request) -> tuple[AgentRequestOut, int, Any]:
    tool = next((item for item in list_tools() if item["name"] == payload.tool), None)
    if tool is None:
        return AgentRequestOut(method="", path=""), 404, {"detail": f"Unknown tool: {payload.tool}"}
    sent, problem = rest_request(tool, payload.arguments)
    if sent is None:
        return AgentRequestOut(method=tool["method"], path=rest_path(tool)), 422, {"detail": problem}
    read_only = {item["name"] for item in list_read_only_tools()}
    if payload.act_as == "read" and payload.tool not in read_only:
        return sent, 403, {"detail": MCP_READ_ONLY_REFUSAL}
    # The app's own route, in this process: what an agent with that token reaches. The backend's API
    # token stands in for the agent's (a read agent only gets this far with a GET route).
    api_token = get_security_config().api_token
    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    # A route that fails answers 500, as an agent sees it; without this its error is raised here instead.
    transport = httpx.ASGITransport(app=request.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://ops-signals.internal", timeout=60) as client:
        response = await client.request(sent.method, sent.path, json=sent.body if sent.body is not None else None, headers=headers)
    try:
        answer = response.json()
    except (ValueError, json.JSONDecodeError):
        answer = response.text
    return sent, response.status_code, answer


# --- The worker description an agent reads for its own registry (design step 4) -----------------


class WorkerCapabilityOut(BaseModel):
    scope: str
    description: str
    tools: list[str]


class WorkerOut(BaseModel):
    name: str
    worker_type: str
    version: str
    description: str
    # The scopes the calling token holds, and what each opens.
    capabilities: list[str]
    capability_details: list[WorkerCapabilityOut]
    endpoints: dict[str, str]
    card: str
    client_id: str | None = None


@router.get("/worker", response_model=WorkerOut)
def worker_description(request: Request) -> WorkerOut:
    config = get_security_config()
    # The same answer as /mcp: open for reading only with no token set and agent sign-in off.
    access = mcp_http.token_access(request.headers.get("Authorization"), config, request)
    if access is None:
        raise mcp_http.unauthorized(request)
    base = agent_oauth.base_url(request)
    endpoints = {"mcp": base + MCP_PATH, "rest": base + "/api/mcp", "worker": base + WORKER_PATH}
    if agent_oauth.enabled():
        endpoints |= {"token": base + agent_oauth.TOKEN_PATH, "register": base + agent_oauth.REGISTER_PATH}
    held = [scope for scope in SCOPES if scope in access.scopes]
    return WorkerOut(
        name="Ops Signals",
        worker_type="AI_AGENT",
        version=get_settings().app_version,
        description=mcp_http.INSTRUCTIONS,
        capabilities=held,
        capability_details=[
            WorkerCapabilityOut(scope=scope, description=SCOPE_DESCRIPTIONS[scope], tools=[tool for tool, needed in TOOL_SCOPES.items() if needed == scope])
            for scope in held
        ],
        endpoints=endpoints,
        card=base + MCP_PATH + "/server-card",
        client_id=access.client_id,
    )


# --- Registered agents, for Admins ---------------------------------------------------------------


class AgentClientOut(BaseModel):
    client_id: str
    client_name: str
    owner: str
    contacts: list[str]
    software_id: str | None
    software_version: str | None
    status: str
    scope: str
    pending_scope: str
    token_endpoint_auth_method: str
    jwks_uri: str | None
    created_at: str | None
    last_token_at: str | None


class AgentClientsOut(BaseModel):
    enabled: bool
    registration: str
    clients: list[AgentClientOut]


def _client_out(client: AgentClientEntity) -> AgentClientOut:
    return AgentClientOut(
        client_id=client.client_id, client_name=client.client_name, owner=client.owner, contacts=list(client.contacts or []),
        software_id=client.software_id, software_version=client.software_version, status=client.status, scope=agent_oauth.held_scope(client),
        pending_scope=client.pending_scope, token_endpoint_auth_method=client.token_endpoint_auth_method, jwks_uri=client.jwks_uri,
        created_at=client.created_at.isoformat() if client.created_at else None,
        last_token_at=client.last_token_at.isoformat() if client.last_token_at else None,
    )


def _client(db: Session, client_id: str) -> AgentClientEntity:
    client = db.get(AgentClientEntity, client_id)
    if client is None or client.status == "removed":
        raise HTTPException(status_code=404, detail=f"No registered agent {client_id}.")
    return client


@router.get("/clients", response_model=AgentClientsOut)
def list_clients(db: Session = Depends(get_db)) -> AgentClientsOut:
    clients = db.scalars(select(AgentClientEntity).where(AgentClientEntity.status != "removed").order_by(AgentClientEntity.created_at.desc())).all()
    return AgentClientsOut(enabled=agent_oauth.enabled(), registration=get_agent_oauth_config().registration, clients=[_client_out(client) for client in clients])


@router.post("/clients/{client_id}/approve", response_model=AgentClientOut)
def approve_client(client_id: str, db: Session = Depends(get_db)) -> AgentClientOut:
    try:
        return _client_out(agent_oauth.approve_pending(db, _client(db, client_id)))
    except agent_oauth.OAuthError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.description) from exc


@router.delete("/clients/{client_id}", status_code=204)
def remove_client(client_id: str, db: Session = Depends(get_db)) -> None:
    agent_oauth.remove_client(db, _client(db, client_id), "an Admin")
