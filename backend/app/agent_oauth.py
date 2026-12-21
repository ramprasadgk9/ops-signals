"""Agents that register themselves and sign in with OAuth (docs/agent-sign-in.md).

An agent finds Ops Signals (the server card and OAuth metadata), registers as a client (RFC 7591),
and gets 1-hour access tokens with the client credentials grant, proving who it is with a JWT signed
by its own key (RFC 7523) or with a client secret. Every call to /mcp, /api/mcp/ and
/api/agents/worker then checks that token: Ops Signals' signature, the audience, the expiry, that the
client is still registered, and the scope each tool needs.

Nothing outside Ops Signals is needed: clients and used assertions are kept in Postgres, and tokens
are signed with OPS_SIGNALS_OAUTH_SIGNING_KEY. The one outbound call is fetching a client's public
keys from its jwks_uri; a client that sends its keys inline (jwks) needs none.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Request
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.agent_scopes import READ_SCOPES, SCOPES, AgentAccess, parse_scopes, scope_string
from backend.app.config import AgentOAuthConfig, get_agent_oauth_config, get_auth_config
from backend.app.models.entities import AgentAssertionUseEntity, AgentClientEntity

logger = logging.getLogger(__name__)

REGISTER_PATH = "/oauth/register"
TOKEN_PATH = "/oauth/token"
JWKS_PATH = "/.well-known/jwks.json"
AUTHORIZATION_SERVER_PATH = "/.well-known/oauth-authorization-server"
PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"

CLIENT_CREDENTIALS = "client_credentials"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
JWT_BEARER_ASSERTION = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
AUTH_METHODS = ("private_key_jwt", "client_secret_basic", "client_secret_post")
# Algorithms a client may sign its assertion with. "none" and the shared-secret HS* ones never.
CLIENT_ALGORITHMS = ("ES256", "RS256")
TOKEN_ALGORITHM = "ES256"
ACCESS_TOKEN_TYPE = "at+jwt"

CLOCK_SKEW_SECONDS = 60
MAX_ASSERTION_SECONDS = 300
CLIENT_CACHE_SECONDS = 10
JWKS_CACHE_SECONDS = 300
JWKS_MAX_BYTES = 64 * 1024
# Fetching an agent's keys from its jwks_uri happens before it has proved who it is, so a slow or
# hostile key server must not be able to hold up the backend: one deadline for the whole fetch, a few
# at a time, and a wait before asking again after a failure or for a key that isn't there.
JWKS_FETCH_SECONDS = 5.0
JWKS_RETRY_SECONDS = 60
JWKS_CONCURRENT_FETCHES = 4
# The largest body /oauth/register and /oauth/token read.
MAX_REQUEST_BYTES = 64 * 1024
# What is kept of a public key (RFC 7517, RFC 7518): anything else an agent sends is dropped.
_PUBLIC_KEY_FIELDS = ("kty", "crv", "x", "y", "n", "e", "kid", "use", "alg")
_MAX_KEY_FIELD = 1400  # an 8192-bit RSA modulus


class OAuthError(Exception):
    """An OAuth error answer: {"error": ..., "error_description": ...} with this status."""

    def __init__(self, status: int, error: str, description: str, retry_after: int | None = None) -> None:
        super().__init__(description)
        self.retry_after = retry_after
        self.status = status
        self.error = error
        self.description = description

    def body(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _same_hash(value: str, stored: str | None) -> bool:
    return bool(stored) and hmac.compare_digest(_hash(value), stored or "")


# --- Ops Signals' own signing key ---------------------------------------------------------------


@dataclass(frozen=True)
class SigningKey:
    private_key: ec.EllipticCurvePrivateKey
    kid: str
    public_jwk: dict[str, str]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@lru_cache(maxsize=4)
def _load_signing_key(pem: str) -> SigningKey:
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("OPS_SIGNALS_OAUTH_SIGNING_KEY must be an EC P-256 private key in PEM form.")
    numbers = key.public_key().public_numbers()
    x, y = _b64(numbers.x.to_bytes(32, "big")), _b64(numbers.y.to_bytes(32, "big"))
    # RFC 7638 thumbprint: the same key always gets the same kid, on every pod.
    thumbprint = _b64(hashlib.sha256(json.dumps({"crv": "P-256", "kty": "EC", "x": x, "y": y}, separators=(",", ":"), sort_keys=True).encode()).digest())
    return SigningKey(private_key=key, kid=thumbprint, public_jwk={"kty": "EC", "crv": "P-256", "x": x, "y": y, "kid": thumbprint, "use": "sig", "alg": TOKEN_ALGORITHM})


def signing_key(config: AgentOAuthConfig | None = None) -> SigningKey | None:
    """The key access tokens are signed with, or None while agent sign-in is off. A key that can't
    be read turns it off too, with a log line saying why."""
    config = config or get_agent_oauth_config()
    if not config.signing_key:
        return None
    try:
        return _load_signing_key(config.signing_key)
    except (ValueError, TypeError) as exc:
        logger.error("Agent sign-in is off: OPS_SIGNALS_OAUTH_SIGNING_KEY can't be used (%s)", exc)
        return None


def enabled(config: AgentOAuthConfig | None = None) -> bool:
    return signing_key(config) is not None


def jwks() -> dict[str, list[dict[str, str]]]:
    key = signing_key()
    return {"keys": [key.public_jwk] if key else []}


# --- Addresses -----------------------------------------------------------------------------------


def base_url(request: Request) -> str:
    """The address agents use: OPS_SIGNALS_PUBLIC_URL, or the one this request came to (as the proxy
    in front reports it)."""
    public = get_auth_config().public_url
    if public:
        return public
    proto = (request.headers.get("X-Forwarded-Proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip() or request.headers.get("Host") or request.url.netloc
    return f"{proto}://{host}"


def _site_bases(request: Request) -> list[str]:
    from backend.app.security import site_origins

    return sorted(site_origins(request, get_auth_config().public_url) | {base_url(request)})


def authorization_server_metadata(request: Request) -> dict[str, Any]:
    """RFC 8414. Only what is built: the client credentials grant, three ways to prove who you are."""
    base = base_url(request)
    return {
        "issuer": base,
        "registration_endpoint": base + REGISTER_PATH,
        "token_endpoint": base + TOKEN_PATH,
        "jwks_uri": base + JWKS_PATH,
        "grant_types_supported": [CLIENT_CREDENTIALS],
        "response_types_supported": [],
        "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
        "token_endpoint_auth_signing_alg_values_supported": list(CLIENT_ALGORITHMS),
        "scopes_supported": list(SCOPES),
        "service_documentation": "https://github.com/ramprasadgk9/ops-signals/blob/main/docs/agent-sign-in.md",
    }


def protected_resource_metadata(request: Request, resource_path: str) -> dict[str, Any]:
    """RFC 9728: what the MCP endpoint is and who issues tokens for it."""
    base = base_url(request)
    return {
        "resource": base + resource_path,
        "authorization_servers": [base],
        "scopes_supported": list(SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "Ops Signals",
    }


# --- Registration (RFC 7591, RFC 7592) -----------------------------------------------------------


def _one_line(value: str) -> bool:
    """No line breaks or control characters: these values are written to the log, where a line break
    would let an agent add lines of its own. Letters, marks and emoji of any language are fine."""
    return not any(unicodedata.category(character) in {"Cc", "Cs", "Zl", "Zp"} for character in value)


def _text(payload: dict[str, Any], name: str, limit: int, required: bool = True) -> str | None:
    value = payload.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise OAuthError(400, "invalid_client_metadata", f"{name} is required.")
        return None
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise OAuthError(400, "invalid_client_metadata", f"{name} must be text of at most {limit} characters.")
    if not _one_line(value.strip()):
        raise OAuthError(400, "invalid_client_metadata", f"{name} must be one line, without control characters.")
    return value.strip()


def _contacts(payload: dict[str, Any]) -> list[str]:
    value = payload.get("contacts")
    if not isinstance(value, list) or not value:
        raise OAuthError(400, "invalid_client_metadata", "contacts is required: a list of at least one email address to tell about access changes.")
    if len(value) > 10 or not all(isinstance(item, str) and "@" in item and 3 <= len(item) <= 200 and _one_line(item) for item in value):
        raise OAuthError(400, "invalid_client_metadata", "contacts must be up to 10 email addresses.")
    return [item.strip() for item in value]


def check_public_url(url: str, allow_private: bool) -> None:
    """A jwks_uri must be https on a public address, so registering can't make Ops Signals call
    something inside its own network (server-side request forgery)."""
    parts = urlsplit(url)
    if parts.scheme != "https" and not (allow_private and parts.scheme == "http"):
        raise OAuthError(400, "invalid_client_metadata", "jwks_uri must be an https address.")
    if not parts.hostname or parts.username or parts.password:
        raise OAuthError(400, "invalid_client_metadata", "jwks_uri must be a plain https address with a host name.")
    if allow_private:
        return
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)}
    except socket.gaierror as exc:
        raise OAuthError(400, "invalid_client_metadata", f"jwks_uri's host {parts.hostname} can't be found.") from exc
    if not addresses or not all(ipaddress.ip_address(address.split("%")[0]).is_global for address in addresses):
        raise OAuthError(400, "invalid_client_metadata", "jwks_uri must be on a public address, not a private, loopback or link-local one.")


def _public_jwks(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("keys"), list) or not 1 <= len(value["keys"]) <= 10:
        raise OAuthError(400, "invalid_client_metadata", "jwks must be a JSON Web Key Set with 1 to 10 keys.")
    kept = []
    for key in value["keys"]:
        if not isinstance(key, dict) or key.get("kty") not in {"EC", "RSA"}:
            raise OAuthError(400, "invalid_client_metadata", "Each key in jwks must be an EC (P-256) or RSA public key.")
        if any(part in key for part in ("d", "p", "q", "dp", "dq", "qi")):
            raise OAuthError(400, "invalid_client_metadata", "jwks holds a private key. Send only the public part.")
        key = {field: key[field] for field in _PUBLIC_KEY_FIELDS if key.get(field) is not None}
        if not all(isinstance(part, str) and len(part) <= _MAX_KEY_FIELD for part in key.values()):
            raise OAuthError(400, "invalid_client_metadata", f"Each part of a key in jwks must be text of at most {_MAX_KEY_FIELD} characters.")
        try:
            jwt.PyJWK(key, algorithm="ES256" if key["kty"] == "EC" else "RS256")
        except jwt.PyJWTError as exc:
            raise OAuthError(400, "invalid_client_metadata", f"A key in jwks can't be used: {exc}") from exc
        kept.append(key)
    return {"keys": kept}


def capped(scopes: Iterable[str], config: AgentOAuthConfig | None = None) -> frozenset[str]:
    """These scopes within OPS_SIGNALS_AGENT_MAX_SCOPES. Applied whenever scopes are used, not only
    when they are granted, so lowering the cap limits agents already registered; what they were
    granted stays stored, so raising it gives that back."""
    config = config or get_agent_oauth_config()
    return frozenset(scopes) if config.max_scopes is None else frozenset(scopes) & frozenset(config.max_scopes)


def held_scope(client: AgentClientEntity) -> str:
    """What the client can use now: what it was granted, within the cap."""
    return scope_string(capped(parse_scopes(client.scope)))


def _check_registration_rate(db: Session, config: AgentOAuthConfig) -> None:
    """Registering needs no credentials, so new clients are limited for the whole install (counted in
    the database, so across pods too). Agents already registered are not affected."""
    since = _now() - timedelta(hours=1)
    recent = db.scalar(select(func.count()).select_from(AgentClientEntity).where(AgentClientEntity.created_at > since)) or 0
    if recent >= config.registrations_per_hour:
        logger.warning("Refused a new agent registration: %d in the last hour, the limit (OPS_SIGNALS_AGENT_REGISTRATIONS_PER_HOUR)", recent)
        raise OAuthError(429, "temporarily_unavailable", "Too many new agents registered in the last hour. Try again later.", retry_after=600)


def _granted(requested: list[str], config: AgentOAuthConfig) -> tuple[list[str], list[str]]:
    """What a new client gets now and what waits for an Admin, under the registration policy."""
    unknown = [scope for scope in requested if scope not in SCOPES]
    if unknown:
        raise OAuthError(400, "invalid_client_metadata", f"Unknown scope {unknown[0]}. Ops Signals offers: {' '.join(SCOPES)}.")
    cap = set(config.max_scopes) if config.max_scopes is not None else set(SCOPES)
    allowed = [scope for scope in requested if scope in cap]
    if not allowed:
        raise OAuthError(400, "invalid_client_metadata", f"None of the scopes asked for are allowed here. Allowed: {scope_string(cap) or 'none'}.")
    if config.registration == "auto":
        return [scope for scope in allowed if scope in READ_SCOPES], [scope for scope in allowed if scope not in READ_SCOPES]
    return [], allowed


def client_view(client: AgentClientEntity, base: str) -> dict[str, Any]:
    """A client's registration as the agent sees it: never its secrets."""
    view: dict[str, Any] = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.replace(tzinfo=UTC).timestamp()) if client.created_at else None,
        "client_name": client.client_name,
        "owner": client.owner,
        "contacts": client.contacts,
        "status": client.status,
        "scope": held_scope(client),
        "pending_scope": client.pending_scope,
        "grant_types": [CLIENT_CREDENTIALS],
        "token_endpoint_auth_method": client.token_endpoint_auth_method,
        "registration_client_uri": f"{base}{REGISTER_PATH}/{client.client_id}",
    }
    for name in ("software_id", "software_version", "jwks_uri", "jwks"):
        if getattr(client, name):
            view[name] = getattr(client, name)
    return view


def register(payload: Any, db: Session, base: str, config: AgentOAuthConfig | None = None) -> dict[str, Any]:
    config = config or get_agent_oauth_config()
    if not enabled(config):
        raise OAuthError(404, "not_found", "Agent sign-in is off on this Ops Signals. An Admin turns it on with OPS_SIGNALS_OAUTH_SIGNING_KEY.")
    if config.registration == "off":
        raise OAuthError(403, "access_denied", "Registering is turned off on this Ops Signals (OPS_SIGNALS_AGENT_REGISTRATION=off). Ask its Admin for access.")
    if not isinstance(payload, dict):
        raise OAuthError(400, "invalid_client_metadata", "The body must be a JSON object.")

    name = _text(payload, "client_name", 100)
    owner = _text(payload, "owner", 100)
    contacts = _contacts(payload)
    software_id = _text(payload, "software_id", 100, required=False)
    software_version = _text(payload, "software_version", 40, required=False)
    requested = parse_scopes(_text(payload, "scope", 500))
    grant_types = payload.get("grant_types") or [CLIENT_CREDENTIALS]
    if not isinstance(grant_types, list) or CLIENT_CREDENTIALS not in grant_types or not set(grant_types) <= {CLIENT_CREDENTIALS, TOKEN_EXCHANGE}:
        raise OAuthError(400, "invalid_client_metadata", "grant_types must include client_credentials, the grant Ops Signals offers.")

    jwks_value, jwks_uri = payload.get("jwks"), _text(payload, "jwks_uri", 2000, required=False)
    method = payload.get("token_endpoint_auth_method") or ("private_key_jwt" if (jwks_value or jwks_uri) else "client_secret_basic")
    if method not in AUTH_METHODS:
        raise OAuthError(400, "invalid_client_metadata", f"token_endpoint_auth_method must be one of: {', '.join(AUTH_METHODS)}.")
    if method == "private_key_jwt":
        if bool(jwks_value) == bool(jwks_uri):
            raise OAuthError(400, "invalid_client_metadata", "private_key_jwt needs your public keys: send either jwks_uri or jwks, not both.")
        if jwks_uri:
            check_public_url(jwks_uri, config.allow_private_jwks_uri)
        else:
            jwks_value = _public_jwks(jwks_value)
    elif jwks_value or jwks_uri:
        raise OAuthError(400, "invalid_client_metadata", f"{method} uses a client secret; leave out jwks and jwks_uri, or use private_key_jwt.")

    granted, pending = _granted(requested, config)
    _check_registration_rate(db, config)
    client_secret = "sec_" + secrets.token_urlsafe(32) if method != "private_key_jwt" else None
    registration_token = "reg_" + secrets.token_urlsafe(32)
    now = _now()
    client = AgentClientEntity(
        client_id="agt_" + secrets.token_hex(8),
        client_name=name,
        owner=owner,
        contacts=contacts,
        software_id=software_id,
        software_version=software_version,
        scope=scope_string(granted),
        pending_scope=scope_string(pending),
        token_endpoint_auth_method=method,
        jwks=jwks_value if method == "private_key_jwt" and not jwks_uri else None,
        jwks_uri=jwks_uri if method == "private_key_jwt" else None,
        client_secret_hash=_hash(client_secret) if client_secret else None,
        registration_token_hash=_hash(registration_token),
        status="active" if granted else "pending",
        created_at=now,
        updated_at=now,
    )
    db.add(client)
    db.commit()
    db.refresh(client)
    logger.warning("Agent %s (%r, owner %r) registered: scope %r, waiting for an Admin: %r", client.client_id, name, owner, client.scope, client.pending_scope)
    answer = client_view(client, base) | {"registration_access_token": registration_token}
    if client_secret:
        answer |= {"client_secret": client_secret, "client_secret_expires_at": 0}
    return answer


def _registered_client(db: Session, client_id: str, authorization: str | None) -> AgentClientEntity:
    """The client behind a registration access token (RFC 7592). Any mismatch is the same 401, so a
    caller can't learn which client IDs exist."""
    scheme, _, token = (authorization or "").strip().partition(" ")
    client = db.get(AgentClientEntity, client_id)
    if scheme.lower() != "bearer" or client is None or client.status == "removed" or not _same_hash(token.strip(), client.registration_token_hash):
        raise OAuthError(401, "invalid_token", "Send Authorization: Bearer <registration_access_token> from your registration.")
    return client


def read_registration(db: Session, client_id: str, authorization: str | None, base: str) -> dict[str, Any]:
    return client_view(_registered_client(db, client_id, authorization), base)


def remove_client(db: Session, client: AgentClientEntity, who: str) -> None:
    client.status = "removed"
    client.updated_at = _now()
    db.commit()
    forget_client(client.client_id)
    logger.warning("Agent %s (%r) removed by %s; its tokens stop working", client.client_id, client.client_name, who)


def delete_registration(db: Session, client_id: str, authorization: str | None) -> None:
    remove_client(db, _registered_client(db, client_id, authorization), "itself")


def approve_pending(db: Session, client: AgentClientEntity) -> AgentClientEntity:
    """An Admin grants what the client asked for and is still waiting for, within the scope cap; the
    rest keeps waiting."""
    pending = set(parse_scopes(client.pending_scope))
    grant = capped(pending)
    if pending and not grant:
        raise OAuthError(409, "access_denied", f"OPS_SIGNALS_AGENT_MAX_SCOPES doesn't allow {scope_string(pending)}. Raise it first, then approve again.")
    client.scope, client.pending_scope = scope_string(set(parse_scopes(client.scope)) | grant), scope_string(pending - grant)
    client.status = "active" if client.scope else client.status
    client.updated_at = _now()
    db.commit()
    forget_client(client.client_id)
    logger.warning("Agent %s (%r) approved by an Admin: scope %r", client.client_id, client.client_name, client.scope)
    return client


# --- Token endpoint ------------------------------------------------------------------------------



@dataclass
class _FetchedKeys:
    fetched_at: float
    keys: dict[str, Any] | None  # None after a failed fetch
    problem: str = ""
    # When the set was last read again for a key it didn't have.
    refreshed_at: float | None = None


_jwks_cache: dict[str, _FetchedKeys] = {}
_jwks_lock = threading.Lock()
_jwks_slots = threading.BoundedSemaphore(JWKS_CONCURRENT_FETCHES)


async def _download(url: str) -> bytes:
    """The body at url, within JWKS_FETCH_SECONDS for everything (an httpx timeout covers only each
    read, so a server sending a byte at a time never hits it) and JWKS_MAX_BYTES."""
    async with asyncio.timeout(JWKS_FETCH_SECONDS):
        async with httpx.AsyncClient(timeout=JWKS_FETCH_SECONDS, follow_redirects=False) as client:
            async with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
                response.raise_for_status()
                body = b""
                async for chunk in response.aiter_bytes(8192):
                    body += chunk
                    if len(body) > JWKS_MAX_BYTES:
                        raise ValueError("the key set is too large")
                return body


def _keys_unreadable(url: str, problem: str) -> OAuthError:
    return OAuthError(401, "invalid_client", f"Your public keys at {url} can't be read: {problem}")


def _fetch_jwks(url: str, config: AgentOAuthConfig, refresh: bool = False) -> dict[str, Any]:
    """The keys at an agent's jwks_uri, cached. Called from a worker thread, never the event loop."""
    now = time.monotonic()
    with _jwks_lock:
        cached = _jwks_cache.get(url)
        if cached and cached.keys is None and now - cached.fetched_at < JWKS_RETRY_SECONDS:
            raise _keys_unreadable(url, f"{cached.problem}. Ops Signals tries again after {JWKS_RETRY_SECONDS} seconds")
        if cached and cached.keys is not None:
            if refresh and cached.refreshed_at is not None and now - cached.refreshed_at < JWKS_RETRY_SECONDS:
                return cached.keys
            if not refresh and now - cached.fetched_at < JWKS_CACHE_SECONDS:
                return cached.keys
    if not _jwks_slots.acquire(blocking=False):
        raise OAuthError(503, "temporarily_unavailable", "Ops Signals is reading other agents' keys. Try again in a few seconds.", retry_after=5)
    try:
        check_public_url(url, config.allow_private_jwks_uri)
        found = _FetchedKeys(time.monotonic(), _public_jwks(json.loads(asyncio.run(_download(url)))))
    except TimeoutError:
        found = _FetchedKeys(time.monotonic(), None, f"no answer within {JWKS_FETCH_SECONDS:g} seconds")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError, OAuthError) as exc:
        found = _FetchedKeys(time.monotonic(), None, str(exc) or type(exc).__name__)
    finally:
        _jwks_slots.release()
    if refresh:
        found.refreshed_at = found.fetched_at
    with _jwks_lock:
        # Reading the set again failed: the keys already known stay good until they are due.
        if refresh and found.keys is None and cached is not None and cached.keys is not None:
            found = _FetchedKeys(cached.fetched_at, cached.keys, refreshed_at=found.refreshed_at)
        elif not refresh and cached is not None:
            found.refreshed_at = cached.refreshed_at
        _jwks_cache[url] = found
    if found.keys is None:
        raise _keys_unreadable(url, found.problem)
    return found.keys


def _assertion_key(client: AgentClientEntity, kid: str | None, alg: str, config: AgentOAuthConfig) -> jwt.PyJWK:
    def pick(keys: dict[str, Any]) -> dict[str, Any] | None:
        usable = [key for key in keys["keys"] if key.get("kty") == ("EC" if alg == "ES256" else "RSA")]
        if kid is not None:
            return next((key for key in usable if key.get("kid") == kid), None)
        return usable[0] if len(usable) == 1 else None

    if client.jwks_uri:
        found = pick(_fetch_jwks(client.jwks_uri, config))
        if found is None:
            # A key Agent1 just rolled in: read the set again once.
            found = pick(_fetch_jwks(client.jwks_uri, config, refresh=True))
    else:
        found = pick(client.jwks or {"keys": []})
    if found is None:
        raise OAuthError(401, "invalid_client", "No registered public key matches the assertion's kid." if kid else "Name the signing key with kid: more than one key is registered.")
    return jwt.PyJWK(found, algorithm=alg)


def _check_assertion(db: Session, client: AgentClientEntity, assertion: str, token_url: str, issuer: str, config: AgentOAuthConfig) -> None:
    try:
        header = jwt.get_unverified_header(assertion)
    except jwt.PyJWTError as exc:
        raise OAuthError(401, "invalid_client", "client_assertion is not a JWT.") from exc
    alg = header.get("alg")
    if alg not in CLIENT_ALGORITHMS:
        raise OAuthError(401, "invalid_client", f"client_assertion must be signed with {' or '.join(CLIENT_ALGORITHMS)}.")
    key = _assertion_key(client, header.get("kid"), alg, config)
    try:
        claims = jwt.decode(
            assertion, key, algorithms=[alg], audience=[token_url, issuer], issuer=client.client_id, leeway=CLOCK_SKEW_SECONDS,
            options={"require": ["iss", "sub", "aud", "exp", "jti"]},
        )
    except jwt.PyJWTError as exc:
        raise OAuthError(401, "invalid_client", f"client_assertion was refused: {exc}.") from exc
    if claims.get("sub") != client.client_id:
        raise OAuthError(401, "invalid_client", "client_assertion's sub must be your client_id.")
    expires = int(claims["exp"])
    if expires - time.time() > MAX_ASSERTION_SECONDS + CLOCK_SKEW_SECONDS:
        raise OAuthError(401, "invalid_client", f"client_assertion must expire within {MAX_ASSERTION_SECONDS // 60} minutes.")
    jti = str(claims["jti"])
    if not 1 <= len(jti) <= 200:
        raise OAuthError(401, "invalid_client", "client_assertion's jti must be 1 to 200 characters.")
    now = _now()
    db.execute(delete(AgentAssertionUseEntity).where(AgentAssertionUseEntity.expires_at < now))
    db.add(AgentAssertionUseEntity(client_id=client.client_id, jti=jti, expires_at=datetime.fromtimestamp(expires, UTC).replace(tzinfo=None) + timedelta(seconds=CLOCK_SKEW_SECONDS)))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise OAuthError(401, "invalid_client", "This client_assertion was already used. Sign a new one with a new jti for each token request.") from exc


def _basic_credentials(authorization: str | None) -> tuple[str, str] | None:
    scheme, _, value = (authorization or "").strip().partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        client_id, _, secret = base64.b64decode(value.strip(), validate=True).decode().partition(":")
    except (ValueError, UnicodeDecodeError) as exc:
        raise OAuthError(401, "invalid_client", "The Basic credentials can't be read.") from exc
    return unquote(client_id), unquote(secret)


def issue_token(form: dict[str, str], authorization: str | None, db: Session, base: str, config: AgentOAuthConfig | None = None) -> dict[str, Any]:
    config = config or get_agent_oauth_config()
    key = signing_key(config)
    if key is None:
        raise OAuthError(404, "not_found", "Agent sign-in is off on this Ops Signals. An Admin turns it on with OPS_SIGNALS_OAUTH_SIGNING_KEY.")
    grant = form.get("grant_type")
    if grant != CLIENT_CREDENTIALS:
        raise OAuthError(400, "unsupported_grant_type" if grant else "invalid_request", "grant_type must be client_credentials.")

    basic = _basic_credentials(authorization)
    assertion = form.get("client_assertion")
    secret = form.get("client_secret")
    if sum(bool(item) for item in (basic, assertion, secret)) != 1:
        raise OAuthError(400, "invalid_request", "Prove who you are one way: client_assertion (private_key_jwt), HTTP Basic, or client_secret.")
    if assertion and form.get("client_assertion_type") != JWT_BEARER_ASSERTION:
        raise OAuthError(400, "invalid_request", f"client_assertion_type must be {JWT_BEARER_ASSERTION}.")
    client_id = basic[0] if basic else form.get("client_id")
    if not client_id and assertion:
        try:
            client_id = jwt.decode(assertion, options={"verify_signature": False}).get("iss")
        except jwt.PyJWTError:
            client_id = None
    client = db.get(AgentClientEntity, client_id) if isinstance(client_id, str) and client_id else None
    if client is None or client.status == "removed":
        raise OAuthError(401, "invalid_client", "Unknown client, or its registration was removed.")
    if assertion:
        if client.token_endpoint_auth_method != "private_key_jwt":
            raise OAuthError(401, "invalid_client", "This client registered with a client secret; send that instead of client_assertion.")
        _check_assertion(db, client, assertion, base + TOKEN_PATH, base, config)
    else:
        sent = basic[1] if basic else secret or ""
        if client.token_endpoint_auth_method == "private_key_jwt" or not _same_hash(sent, client.client_secret_hash):
            raise OAuthError(401, "invalid_client", "Wrong client secret.")

    held = capped(parse_scopes(client.scope), config)
    if client.status == "active" and client.scope and not held:
        raise OAuthError(400, "unauthorized_client", f"This Ops Signals no longer allows agents {client.scope}. Ask its Admin.")
    if client.status != "active" or not held:
        raise OAuthError(400, "unauthorized_client", f"This client holds no scopes yet: {client.pending_scope or 'what it asked for'} waits for an Ops Signals Admin.")
    asked = parse_scopes(form.get("scope"))
    if asked and not set(asked) <= held:
        raise OAuthError(400, "invalid_scope", f"This client may ask only for: {scope_string(held)}.")
    scope = scope_string(set(asked) if asked else held)

    issued = int(time.time())
    lifetime = config.token_minutes * 60
    claims = {
        "iss": base,
        "sub": client.client_id,
        "aud": base + "/mcp",
        "client_id": client.client_id,
        "client_name": client.client_name,
        "scope": scope,
        "iat": issued,
        "nbf": issued,
        "exp": issued + lifetime,
        "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(claims, key.private_key, algorithm=TOKEN_ALGORITHM, headers={"kid": key.kid, "typ": ACCESS_TOKEN_TYPE})
    client.last_token_at = _now()
    db.commit()
    return {"access_token": token, "token_type": "Bearer", "expires_in": lifetime, "scope": scope}


# --- Checking an access token on every call ------------------------------------------------------


@dataclass(frozen=True)
class _ClientState:
    active: bool
    scopes: frozenset[str]
    name: str


_client_cache: dict[str, tuple[float, _ClientState]] = {}
_client_lock = threading.Lock()


def forget_client(client_id: str) -> None:
    """Drop the cached state, so a removed client's tokens stop working at once on this pod (other
    pods within CLIENT_CACHE_SECONDS)."""
    with _client_lock:
        _client_cache.pop(client_id, None)


def _client_state(client_id: str) -> _ClientState | None:
    with _client_lock:
        cached = _client_cache.get(client_id)
        if cached and time.monotonic() - cached[0] < CLIENT_CACHE_SECONDS:
            return cached[1]
    from backend.app.models.db import get_session_local

    with get_session_local()() as db:
        client = db.get(AgentClientEntity, client_id)
        state = None if client is None else _ClientState(active=client.status == "active", scopes=frozenset(parse_scopes(client.scope)), name=client.client_name)
    if state is not None:
        with _client_lock:
            _client_cache[client_id] = (time.monotonic(), state)
    return state


def looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2 and token.startswith("ey")


def access_from_token(token: str, request: Request | None) -> AgentAccess | None:
    """What an access token Ops Signals issued allows, or None when it isn't one, is invalid,
    expired, meant for another address, or its client was removed."""
    key = signing_key()
    if key is None or not looks_like_jwt(token):
        return None
    try:
        header = jwt.get_unverified_header(token)
        if header.get("kid") != key.kid or header.get("typ") != ACCESS_TOKEN_TYPE:
            return None
        bases = _site_bases(request) if request is not None else [get_auth_config().public_url or ""]
        claims = jwt.decode(
            token, key.private_key.public_key(), algorithms=[TOKEN_ALGORITHM], audience=[base + "/mcp" for base in bases],
            issuer=bases, leeway=CLOCK_SKEW_SECONDS, options={"require": ["iss", "sub", "aud", "exp", "iat"]},
        )
    except jwt.PyJWTError:
        return None
    client_id = claims.get("sub")
    state = _client_state(client_id) if isinstance(client_id, str) else None
    if state is None or not state.active:
        return None
    # A scope an Admin has taken away since the token was issued is gone at once, too.
    scopes = capped(parse_scopes(claims.get("scope"))) & state.scopes
    return AgentAccess(scopes=scopes, client_id=client_id, client_name=state.name)
