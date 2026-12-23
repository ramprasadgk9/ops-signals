"""API-wide access controls: the optional API token and the file-write switch (docs/security-model.md)."""

from __future__ import annotations

import hmac
import logging
import re
from functools import lru_cache
from urllib.parse import urlsplit

from fastapi import Depends, Header, HTTPException, Request

from backend.app import agent_oauth, oidc
from backend.app.agent_scopes import AgentAccess
from backend.app.alerts.auth import check_bearer_token
from backend.app.config import SecurityConfig, get_auth_config, get_security_config
from backend.app.request_id import current_request_id

logger = logging.getLogger(__name__)

# Reachable without the API token. Health stays open for load balancers and container checks; the
# receivers are called by Alertmanager and CI/CD systems and check their own tokens instead (falling
# back to the API token - see receiver_token_or_api_token).
PUBLIC_ROUTES = frozenset(
    {
        ("GET", "/api/health"),
        ("GET", "/api/health/live"),
        ("POST", "/api/integrations/alertmanager"),
        ("POST", "/api/alerts"),
        ("POST", "/api/events"),
    }
)


# With the backend's own sign-in (OPS_SIGNALS_AUTH_MODE=oidc) a browser has no token yet: it needs these
# to find out it isn't signed in and to sign in or out.
SIGN_IN_ROUTES = frozenset(
    {
        ("GET", "/api/me"),
        ("GET", oidc.LOGIN_PATH),
        ("GET", oidc.CALLBACK_PATH),
        ("POST", "/api/auth/logout"),
    }
)
# Discovery, registration and tokens for agents (backend/app/api/oauth.py).
AGENT_SIGN_IN_ROUTES = frozenset(
    {
        ("GET", "/mcp/server-card"),
        ("GET", agent_oauth.AUTHORIZATION_SERVER_PATH),
        ("GET", agent_oauth.PROTECTED_RESOURCE_PATH),
        ("GET", agent_oauth.PROTECTED_RESOURCE_PATH + "/mcp"),
        ("GET", agent_oauth.JWKS_PATH),
        ("POST", agent_oauth.REGISTER_PATH),
        ("POST", agent_oauth.TOKEN_PATH),
    }
)
REGISTER_PATH = agent_oauth.REGISTER_PATH
WORKER_PATH = "/api/agents/worker"
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
MCP_PATH = "/mcp"
MCP_REST_PREFIX = "/api/mcp/"
_READ_ONLY_METHODS = {"GET", "HEAD"}
MCP_READ_ONLY_REFUSAL = "This token opens only the read-only tools: the GET routes under /api/mcp/. Use an MCP write token."


def is_public_route(method: str, path: str) -> bool:
    normalized = path.rstrip("/")
    if (method, normalized) in PUBLIC_ROUTES:
        return True
    if method == "POST" and normalized.startswith("/api/integrations/ticketing/") and normalized.endswith("/webhook"):
        return True
    # Remote MCP checks its own tokens (backend/app/api/mcp_http.py), the API token among them.
    if normalized == MCP_PATH:
        return True
    # How agents find Ops Signals, register and get tokens (backend/app/api/oauth.py): public by design,
    # they return no secrets and check their own credentials.
    if (method, normalized) in AGENT_SIGN_IN_ROUTES or normalized.startswith(REGISTER_PATH + "/"):
        return True
    return False


def require_api_token(
    request: Request,
    authorization: str | None = Header(default=None),
    config: SecurityConfig = Depends(get_security_config),
) -> None:
    """App-wide dependency: a no-op until OPS_SIGNALS_API_TOKEN is set, then every route outside
    public routes needs `Authorization: Bearer <token>` - or, with the backend's own sign-in, a valid
    session cookie (backend/app/oidc.py)."""
    if is_public_route(request.method, request.url.path):
        return
    auth = get_auth_config()
    if auth.mode == "oidc" and authorization is None:
        if (request.method, request.url.path.rstrip("/")) in SIGN_IN_ROUTES:
            return
        secret = oidc.session_secret(auth, config.api_token)
        if secret and not oidc.setup_problem(auth, config.api_token) and oidc.read_session(request.cookies.get(oidc.SESSION_COOKIE), secret):
            require_same_site(request, auth.public_url, config.cors_origins)
            return
    # An agent's token also opens the tool routes under /api/mcp/, each tool to the scope it needs (the
    # MCP read token: the read-only tools, the GET routes), and its worker description. Nothing else.
    if request.url.path.startswith(MCP_REST_PREFIX) or request.url.path.rstrip("/") == WORKER_PATH:
        access = mcp_token_access(authorization, config, request)
        if access is not None:
            refusal = rest_refusal(access, request.method, request.url.path)
            if access.client_id:
                (logger.info if refusal is None else logger.warning)(
                    "Agent %s (%r) %s %s %r (request %s)", access.client_id, access.client_name, "called" if refusal is None else "was refused",
                    request.method, request.url.path, current_request_id(),
                )
            if refusal is None:
                return
            raise HTTPException(status_code=403, detail=refusal)
    check_bearer_token(authorization, config.api_token)


McpAccess = AgentAccess


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.strip().partition(" ")
    return (value.strip() or None) if scheme.lower() == "bearer" else None


def _matches(sent: str, expected: str | None) -> bool:
    return bool(expected) and hmac.compare_digest(sent.encode(), expected.encode())


def mcp_token_access(authorization: str | None, config: SecurityConfig, request: Request | None = None) -> AgentAccess | None:
    """What an agent's bearer token allows: every scope for the MCP write token or the API token, the
    read scopes for the MCP read token, the granted scopes for an access token Ops Signals issued to
    a registered agent (backend/app/agent_oauth.py); None for no token or another one."""
    sent = _bearer(authorization)
    if not sent:
        return None
    if _matches(sent, config.mcp_write_token) or _matches(sent, config.api_token):
        return AgentAccess.of_level("write")
    if _matches(sent, config.mcp_token):
        return AgentAccess.of_level("read")
    return agent_oauth.access_from_token(sent, request)


@lru_cache(maxsize=1)
def _rest_tools() -> tuple[tuple[str, re.Pattern[str], str], ...]:
    """(method, route pattern, tool) for each tool's route under /api/mcp/."""
    from backend.app.api.mcp import list_tools

    routes = []
    for tool in list_tools():
        path = tool["path"].replace("/api/", MCP_REST_PREFIX, 1)
        pattern = re.compile("^" + re.sub(r"\\\{\w+\\\}", "[^/]+", re.escape(path)) + "/?$")
        routes.append((tool["method"], pattern, tool["name"]))
    return tuple(routes)


def rest_tool(method: str, path: str) -> str | None:
    return next((name for verb, pattern, name in _rest_tools() if verb == method and pattern.match(path)), None)


def rest_refusal(access: AgentAccess, method: str, path: str) -> str | None:
    """Why this token can't make this call under /api/mcp/ (or the worker description), or None
    when it can."""
    if path.rstrip("/") == WORKER_PATH or (method in _READ_ONLY_METHODS and path.rstrip("/") == MCP_REST_PREFIX + "tools"):
        return None
    tool = rest_tool(method, path)
    if tool is not None and access.allows(tool):
        return None
    if access.client_id is None:
        return None if access.level == "write" else MCP_READ_ONLY_REFUSAL
    return access.refusal(tool) if tool else "This token opens only the Ops Signals tools under /api/mcp/."


def site_origins(request: Request, public_url: str | None) -> set[str]:
    """The addresses this site answers on: OPS_SIGNALS_PUBLIC_URL, and the one the request came to
    (as the proxy in front reports it)."""
    proto = (request.headers.get("X-Forwarded-Proto") or request.url.scheme).split(",")[0].strip()
    hosts = {request.headers.get("Host"), (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()}
    origins = {f"{proto}://{host}" for host in hosts if host}
    if public_url:
        parts = urlsplit(public_url)
        origins.add(f"{parts.scheme}://{parts.netloc}")
    return origins


def require_same_site(request: Request, public_url: str | None, cors_origins: list[str]) -> None:
    """A change carried by the session cookie must come from this site's own pages (no cross-site
    request forgery): its Origin, or else its Referer, is one of the site's addresses."""
    if request.method not in _UNSAFE_METHODS:
        return
    sent = request.headers.get("Origin") or request.headers.get("Referer")
    if sent:
        parts = urlsplit(sent)
        if f"{parts.scheme}://{parts.netloc}" in site_origins(request, public_url) | set(cors_origins):
            return
    raise HTTPException(status_code=403, detail="This change didn't come from an Ops Signals page. Reload the page and try again.")



def receiver_token_or_api_token(receiver_token: str | None) -> str | None:
    """A receiver with no token of its own is protected by the API token, so setting only
    OPS_SIGNALS_API_TOKEN never leaves the receivers open."""
    return receiver_token or get_security_config().api_token


def require_file_writes(config: SecurityConfig = Depends(get_security_config)) -> None:
    """Guards endpoints that write or delete files on the server (analyzer registrations, generated
    adapter code, behavior-definition packs)."""
    if not config.allow_file_writes:
        raise HTTPException(
            status_code=403,
            detail="Writing files on the server is disabled. Set OPS_SIGNALS_ALLOW_FILE_WRITES=true to enable it.",
        )
