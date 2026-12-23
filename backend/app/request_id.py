"""A request ID on every answer, so a caller can match its own records to the Ops Signals log
(docs/agent-contract.md).

A caller may send `X-Request-ID`; Ops Signals keeps it when it is 1-128 letters, digits, `.`, `_` or
`-`, and otherwise makes a new one. Either way the answer carries it back in `X-Request-ID`, and the
agent log lines and error log lines name it. The character rule keeps a caller from writing fake log
lines with it.
"""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar
from typing import Any

REQUEST_ID_HEADER = "X-Request-ID"
_HEADER_KEY = REQUEST_ID_HEADER.lower().encode("latin-1")
_VALID = re.compile(r"[A-Za-z0-9._-]{1,128}")

_current: ContextVar[str | None] = ContextVar("ops_signals_request_id", default=None)


def accepted_request_id(sent: str | None) -> str:
    """The caller's request ID when it is a valid one, otherwise a new one."""
    if sent is not None and _VALID.fullmatch(sent):
        return sent
    return str(uuid.uuid4())


def current_request_id() -> str | None:
    """The ID of the request being answered, or None outside a request."""
    return _current.get()


class RequestIdMiddleware:
    """Sets the request ID for the request and adds it to the answer. The 500 handler adds it too
    (backend/app/api/errors.py), because Starlette sends that answer from outside this middleware.
    The ID is not reset after the request: each request runs in its own task, and the 500 handler
    reads it after this middleware has returned."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        sent = next((value.decode("latin-1") for key, value in scope.get("headers", []) if key == _HEADER_KEY), None)
        request_id = accepted_request_id(sent)
        _current.set(request_id)

        async def send_with_id(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message.get("headers", []) if key.lower() != _HEADER_KEY]
                headers.append((_HEADER_KEY, request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_id)
