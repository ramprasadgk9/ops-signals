"""Remote MCP over Streamable HTTP: POST /mcp (docs/mcp-server.md).

The same tools as the stdio server (backend/app/mcp_server.py), for agents on other machines. Each
request is answered with one JSON body; there are no sessions and no server-sent events, so GET and
DELETE are refused with 405, as the transport allows.

Who may use which tools, from the bearer token:

- OPS_SIGNALS_MCP_WRITE_TOKEN or OPS_SIGNALS_API_TOKEN: every tool.
- OPS_SIGNALS_MCP_TOKEN: the read-only tools.
- An access token Ops Signals issued to a registered agent (backend/app/agent_oauth.py): the tools of
  the scopes it holds.
- No token set at all: the read-only tools, without a token (a trusted network, like the rest of the
  API without OPS_SIGNALS_API_TOKEN). Write tools always need a token.

A Grafana or signed-in Viewer gets the read-only tools whatever the token says (backend/app/roles.py).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from backend.app import mcp_server
from backend.app.api.mcp import list_tools
from backend.app import agent_oauth
from backend.app.api.errors import internal_error
from backend.app.agent_scopes import AgentAccess, Level
from backend.app.config import SecurityConfig, get_auth_config, get_security_config, get_settings
from backend.app.identity import current_actor
from backend.app.request_id import current_request_id
from backend.app.roles import RANKS
from backend.app.security import MCP_PATH, mcp_token_access, site_origins
from backend.app.tool_time_limit import ToolTimedOut, run_tool

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp"])

Access = AgentAccess

# Newest first. A client asking for one of these gets it back; any other gets the newest.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602

INSTRUCTIONS = (
    "Ops Signals explains changes in Prometheus and OTLP metrics in plain words, links them to the deploy "
    "behind them and remembers how past incidents were fixed. Start with `services` or `findings` (problems "
    "found in the metrics), open one with `finding`, and use `cases` and `similar_cases` for how a problem "
    "was handled before."
)


def open_without_token(config: SecurityConfig) -> bool:
    return not (config.api_token or config.mcp_token or config.mcp_write_token or agent_oauth.enabled())


def token_access(authorization: str | None, config: SecurityConfig, request: Request | None = None) -> Access | None:
    """What the bearer token allows on /mcp, or None when it allows nothing (401). With no token set and
    agent sign-in off, the read-only tools are open. With sign-in on they are not: an agent whose token
    expired or was removed has to get the 401 that tells it to sign in again."""
    access = mcp_token_access(authorization, config, request)
    if access is None and open_without_token(config):
        return AgentAccess.of_level("read")
    return access


def unauthorized(request: Request) -> HTTPException:
    """401, pointing an MCP client at where to get a token (RFC 9728), when agents can get one."""
    challenge = 'Bearer realm="ops-signals"'
    if agent_oauth.enabled():
        metadata = agent_oauth.base_url(request) + agent_oauth.PROTECTED_RESOURCE_PATH + MCP_PATH
        challenge += f', resource_metadata="{metadata}"'
    return HTTPException(
        status_code=401,
        detail="Missing or wrong bearer token. Send Authorization: Bearer <token> with an Ops Signals MCP token.",
        headers={"WWW-Authenticate": challenge},
    )


def _check_origin(request: Request, config: SecurityConfig) -> None:
    """A browser page on another site must not reach the tools (DNS rebinding); agents send no Origin."""
    origin = request.headers.get("Origin")
    if not origin:
        return
    if origin in site_origins(request, get_auth_config().public_url) | set(config.cors_origins):
        return
    raise HTTPException(status_code=403, detail="Requests from this web page's address are not allowed.")


def request_access(request: Request) -> Access:
    config = get_security_config()
    _check_origin(request, config)
    access = token_access(request.headers.get("Authorization"), config, request)
    if access is None:
        raise unauthorized(request)
    actor = current_actor(request)
    if access.level == "write" and actor is not None and RANKS.get(actor.role or "", 0) < RANKS["Editor"]:
        return access.read_only()
    return access


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _ok(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _tools(access: Access) -> list[dict[str, Any]]:
    tools = [tool for tool in list_tools() if access.allows(tool["name"])]
    return [{"name": tool["name"], "description": tool["description"], "inputSchema": tool["inputSchema"]} for tool in tools]


def _negotiate(params: dict[str, Any]) -> str:
    asked = params.get("protocolVersion")
    return asked if asked in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]


def _tool_failure(exc: Exception, name: str) -> str:
    """The message an agent sees for a tool that failed: what it did wrong, never internals."""
    if isinstance(exc, KeyError):
        return f"Missing argument: {exc.args[0]}"
    if isinstance(exc, ValidationError):
        return "Invalid arguments: " + "; ".join(f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors())
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if isinstance(exc, ToolTimedOut):
        return str(exc)
    if isinstance(exc, (ValueError, TypeError)):
        return str(exc)
    # Logged with an error id and the request ID; the database being down or too slow says so.
    return str(internal_error(f"The {name} tool failed on the server", exc).detail)


def _call(params: dict[str, Any], access: Access, request_id: Any) -> dict[str, Any]:
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return _error(request_id, _INVALID_PARAMS, "tools/call needs a tool name and an arguments object.")
    if name not in {tool["name"] for tool in list_tools()}:
        return _error(request_id, _INVALID_PARAMS, f"Unknown tool: {name}")
    if not access.allows(name):
        if access.client_id:
            logger.warning("Agent %s (%r) was refused %s over MCP (request %s)", access.client_id, access.client_name, name, current_request_id())
        return _error(request_id, _INVALID_PARAMS, access.refusal(name))
    if access.client_id:
        logger.info("Agent %s (%r) called %s over MCP (request %s)", access.client_id, access.client_name, name, current_request_id())
    try:
        mcp_server.bind_backend_runtime()
        result = run_tool(name, lambda: mcp_server._call_tool(name, arguments))
    except Exception as exc:
        return _ok(request_id, {"content": [{"type": "text", "text": _tool_failure(exc, name)}], "isError": True})
    text = json.dumps(result, default=mcp_server._json_default)
    return _ok(request_id, {"content": [{"type": "text", "text": text}], "isError": False})


def handle_message(message: Any, access: Access | Level) -> dict[str, Any] | None:
    """One JSON-RPC message in, its response out (None for a notification or a client's response)."""
    if isinstance(access, str):
        access = AgentAccess.of_level(access)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, _INVALID_REQUEST, "Not a JSON-RPC 2.0 message.")
    method = message.get("method")
    if method is None and ("result" in message or "error" in message):
        return None
    if method is None:
        return _error(message.get("id"), _INVALID_REQUEST, "A request needs a method.")
    if "id" not in message:
        return None
    request_id = message["id"]
    params = message.get("params") or {}
    if not isinstance(method, str) or not isinstance(params, dict):
        return _error(request_id, _INVALID_REQUEST, "method must be a string and params an object.")
    if method == "initialize":
        return _ok(request_id, {
            "protocolVersion": _negotiate(params),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "ops-signals", "title": "Ops Signals", "version": get_settings().app_version},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _ok(request_id, {})
    if method == "tools/list":
        return _ok(request_id, {"tools": _tools(access)})
    if method == "tools/call":
        return _call(params, access, request_id)
    return _error(request_id, _METHOD_NOT_FOUND, f"Unknown method: {method}")


def _json(payload: Any) -> Response:
    return Response(content=json.dumps(payload, default=mcp_server._json_default), media_type="application/json")


@router.post(MCP_PATH)
async def mcp_post(request: Request) -> Response:
    # Off the event loop: checking a registered agent's token can read the database.
    access = await run_in_threadpool(request_access, request)
    version = request.headers.get("MCP-Protocol-Version")
    if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
        return Response(
            content=json.dumps(_error(None, _INVALID_REQUEST, f"Unsupported MCP-Protocol-Version {version}. Supported: {', '.join(SUPPORTED_PROTOCOL_VERSIONS)}.")),
            status_code=400,
            media_type="application/json",
        )
    try:
        message = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        return Response(content=json.dumps(_error(None, _PARSE_ERROR, "The body is not valid JSON.")), status_code=400, media_type="application/json")
    if isinstance(message, list):
        if not message:
            return _json(_error(None, _INVALID_REQUEST, "An empty batch."))
        responses = [response for item in message if (response := await run_in_threadpool(handle_message, item, access)) is not None]
        return _json(responses) if responses else Response(status_code=202)
    response = await run_in_threadpool(handle_message, message, access)
    return _json(response) if response is not None else Response(status_code=202)


@router.get(MCP_PATH)
@router.delete(MCP_PATH)
def mcp_no_stream_or_session() -> Response:
    """No server-sent event stream and no sessions to end: every answer comes back on its POST."""
    return Response(status_code=405, headers={"Allow": "POST"})
