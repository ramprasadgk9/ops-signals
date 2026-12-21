"""How agents find Ops Signals, register and get tokens (docs/agent-sign-in.md).

- GET /mcp/server-card: the MCP server card, where the MCP endpoint is and that it needs a token.
- GET /.well-known/oauth-protected-resource[/mcp] (RFC 9728) and
  GET /.well-known/oauth-authorization-server (RFC 8414): where to register and get tokens.
- GET /.well-known/jwks.json: the public key access tokens are signed with.
- POST /oauth/register, GET and DELETE /oauth/register/{client_id} (RFC 7591, RFC 7592).
- POST /oauth/token: the client credentials grant.

All are public (backend/app/security.py): they return no secrets and check their own credentials.
The OAuth ones answer 404 until OPS_SIGNALS_OAUTH_SIGNING_KEY is set.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from backend.app import agent_oauth
from backend.app.agent_oauth import OAuthError
from backend.app.api.mcp_http import INSTRUCTIONS
from backend.app.config import get_settings
from backend.app.models.db import get_db
from backend.app.security import MCP_PATH

router = APIRouter(tags=["agent sign-in"])

SERVER_NAME = "io.github.ramprasadgk9/ops-signals"
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_PUBLIC_CARD = {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600"}


def _error(exc: OAuthError) -> JSONResponse:
    headers = dict(_NO_STORE)
    if exc.status == 401:
        headers["WWW-Authenticate"] = f'Bearer error="{exc.error}"' if exc.error == "invalid_token" else 'Basic realm="ops-signals"'
    if exc.retry_after is not None:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(exc.body(), status_code=exc.status, headers=headers)


async def _body(request: Request) -> bytes:
    """The request body, refused as soon as it passes the limit: these routes are open to anyone."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > agent_oauth.MAX_REQUEST_BYTES:
            raise OAuthError(413, "invalid_request", f"The request is larger than {agent_oauth.MAX_REQUEST_BYTES // 1024} KB.")
    return body


def _off() -> JSONResponse:
    return _error(OAuthError(404, "not_found", "Agent sign-in is off on this Ops Signals. An Admin turns it on with OPS_SIGNALS_OAUTH_SIGNING_KEY."))


@router.get("/mcp/server-card")
def server_card(request: Request) -> JSONResponse:
    """The MCP server card (MCP server-card extension, experimental): served next to the endpoint."""
    base = agent_oauth.base_url(request)
    card: dict[str, Any] = {
        "name": SERVER_NAME,
        "title": "Ops Signals",
        "version": get_settings().app_version,
        "description": INSTRUCTIONS,
        "websiteUrl": "https://github.com/ramprasadgk9/ops-signals",
        "remotes": [
            {
                "type": "streamable-http",
                "url": base + MCP_PATH,
                "headers": [{"name": "Authorization", "description": "Bearer token: an Ops Signals MCP token, or an access token from the token endpoint.", "isRequired": True, "isSecret": True}],
            }
        ],
    }
    return JSONResponse(card, headers=_PUBLIC_CARD)


@router.get(agent_oauth.PROTECTED_RESOURCE_PATH)
@router.get(agent_oauth.PROTECTED_RESOURCE_PATH + MCP_PATH)
def protected_resource(request: Request) -> JSONResponse:
    if not agent_oauth.enabled():
        return _off()
    return JSONResponse(agent_oauth.protected_resource_metadata(request, MCP_PATH), headers=_PUBLIC_CARD)


@router.get(agent_oauth.AUTHORIZATION_SERVER_PATH)
def authorization_server(request: Request) -> JSONResponse:
    if not agent_oauth.enabled():
        return _off()
    return JSONResponse(agent_oauth.authorization_server_metadata(request), headers=_PUBLIC_CARD)


@router.get(agent_oauth.JWKS_PATH)
def public_keys() -> JSONResponse:
    if not agent_oauth.enabled():
        return _off()
    return JSONResponse(agent_oauth.jwks(), headers={"Cache-Control": "public, max-age=300"})


@router.post(agent_oauth.REGISTER_PATH)
async def register_client(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    try:
        try:
            payload = json.loads(await _body(request))
        except (ValueError, RecursionError) as exc:
            raise OAuthError(400, "invalid_client_metadata", "The body must be JSON.") from exc
        # Off the event loop: it looks up host names and writes to the database.
        answer = await run_in_threadpool(agent_oauth.register, payload, db, agent_oauth.base_url(request))
    except OAuthError as exc:
        return _error(exc)
    return JSONResponse(answer, status_code=201, headers=_NO_STORE)


@router.get(agent_oauth.REGISTER_PATH + "/{client_id}")
def read_client(client_id: str, request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    try:
        answer = agent_oauth.read_registration(db, client_id, request.headers.get("Authorization"), agent_oauth.base_url(request))
    except OAuthError as exc:
        return _error(exc)
    return JSONResponse(answer, headers=_NO_STORE)


@router.delete(agent_oauth.REGISTER_PATH + "/{client_id}")
def delete_client(client_id: str, request: Request, db: Session = Depends(get_db)) -> Response:
    try:
        agent_oauth.delete_registration(db, client_id, request.headers.get("Authorization"))
    except OAuthError as exc:
        return _error(exc)
    return Response(status_code=204)


@router.post(agent_oauth.TOKEN_PATH)
async def token(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    try:
        if not request.headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
            raise OAuthError(400, "invalid_request", "Send the token request as application/x-www-form-urlencoded.")
        form = dict(parse_qsl((await _body(request)).decode("utf-8", errors="replace"), keep_blank_values=False))
        # Off the event loop: it can wait for the agent's own key server.
        answer = await run_in_threadpool(agent_oauth.issue_token, form, request.headers.get("Authorization"), db, agent_oauth.base_url(request))
    except OAuthError as exc:
        return _error(exc)
    return JSONResponse(answer, headers=_NO_STORE)
