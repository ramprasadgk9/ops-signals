"""Try agent access (Integrations page, Admin only): call a tool the way a remote agent would, over MCP
at /mcp or over the REST routes under /api/mcp/, as a read-only or a write agent (docs/mcp-server.md).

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
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from backend.app.api import mcp_http
from backend.app.api.mcp import list_read_only_tools, list_tools
from backend.app.api.mcp import router as mcp_rest_router
from backend.app.config import get_auth_config, get_security_config
from backend.app.security import MCP_PATH, MCP_READ_ONLY_REFUSAL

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
    # No token set at all: /mcp serves the read-only tools to anyone who can reach it.
    open_without_token: bool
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
        open_without_token=not (config.mcp_token or config.mcp_write_token or config.api_token),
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
    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ops-signals.internal", timeout=60) as client:
        response = await client.request(sent.method, sent.path, json=sent.body if sent.body is not None else None, headers=headers)
    try:
        answer = response.json()
    except (ValueError, json.JSONDecodeError):
        answer = response.text
    return sent, response.status_code, answer
