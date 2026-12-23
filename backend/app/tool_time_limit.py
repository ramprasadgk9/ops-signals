"""A time limit on tool calls, over MCP (POST /mcp) and REST (/api/mcp/) (docs/agent-contract.md).

OPS_SIGNALS_TOOL_TIME_LIMIT_SECONDS (default 30; 0 turns it off) works in two ways:

- **The database stops a query that runs longer** (`statement_timeout`), for every tool. A write
  that hits it is rolled back, so it never half-happens.
- **The caller gets an answer when the limit is up**, for the read tools (scopes findings:read and
  cases:read): MCP answers with a tool error, REST with 504. Ops Signals stops waiting for the work;
  the database has already stopped its query. Write tools and ask tools (which wait for the AI, with
  its own time limit) are not cut off: a caller must never be told a write failed when it then
  succeeds.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, TypeVar

from fastapi.responses import JSONResponse
from sqlalchemy import event
from sqlalchemy.orm import Session

from backend.app.agent_scopes import READ_SCOPES, TOOL_SCOPES
from backend.app.request_id import current_request_id

logger = logging.getLogger(__name__)

TIME_LIMIT_ENV = "OPS_SIGNALS_TOOL_TIME_LIMIT_SECONDS"
DEFAULT_SECONDS = 30.0

T = TypeVar("T")

# Read tool calls over MCP run here, so a call past its limit can be answered while its thread
# finishes. Few threads: calls stuck on a slow database wait in line instead of piling up.
_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ops-signals-tool")

# The statement_timeout, in milliseconds, for the database work of the tool call running here.
_statement_timeout_ms: contextvars.ContextVar[int | None] = contextvars.ContextVar("ops_signals_statement_timeout_ms", default=None)


class ToolTimedOut(Exception):
    """A read tool call that ran past the time limit."""


def time_limit_seconds() -> float:
    """The limit from the environment; 0 means none. A value that isn't a number keeps the default."""
    raw = (os.getenv(TIME_LIMIT_ENV) or "").strip()
    if not raw:
        return DEFAULT_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_SECONDS


def cuts_off(tool: str) -> bool:
    """Whether the caller is answered when the limit is up: only the read tools."""
    return TOOL_SCOPES.get(tool) in READ_SCOPES


def timed_out_message(tool: str, seconds: float) -> str:
    return f"The {tool} tool took longer than {seconds:g} seconds, so Ops Signals stopped it. Try again in a moment."


def limit_database_work(seconds: float) -> None:
    """Database transactions started from here on, in this context, stop a query after `seconds`."""
    _statement_timeout_ms.set(int(seconds * 1000) if seconds > 0 else None)


@event.listens_for(Session, "after_begin")
def _set_statement_timeout(session: Session, transaction: Any, connection: Any) -> None:
    timeout_ms = _statement_timeout_ms.get()
    if timeout_ms and connection.dialect.name == "postgresql":
        # SET LOCAL ends with the transaction, so the pooled connection goes back without it.
        connection.exec_driver_sql(f"SET LOCAL statement_timeout = {int(timeout_ms)}")


def run_tool(tool: str, call: Callable[[], T]) -> T:
    """Runs one MCP tool call under the limit. Raises ToolTimedOut when a read tool runs past it."""
    seconds = time_limit_seconds()
    if seconds <= 0:
        return call()
    # The limit is set in a copy of the caller's context, so it never outlives this call.
    context = contextvars.copy_context()
    context.run(limit_database_work, seconds)
    if not cuts_off(tool):
        return context.run(call)
    future = _EXECUTOR.submit(context.run, call)
    try:
        return future.result(timeout=seconds)
    except FutureTimeout:
        future.cancel()
        logger.warning("Tool %s ran past its %gs limit over MCP (request %s)", tool, seconds, current_request_id())
        raise ToolTimedOut(timed_out_message(tool, seconds)) from None


class ToolTimeLimitMiddleware:
    """The same limit for the tool routes under /api/mcp/: the database limit for every tool route,
    and a 504 when a read tool's route runs past it (unless its answer has already started)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        tool = self._tool(scope)
        seconds = time_limit_seconds() if tool else 0.0
        if tool is None or seconds <= 0:
            await self.app(scope, receive, send)
            return
        token = _statement_timeout_ms.set(int(seconds * 1000))
        try:
            await self._limited(tool, seconds, scope, receive, send)
        finally:
            _statement_timeout_ms.reset(token)

    async def _limited(self, tool: str, seconds: float, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if not cuts_off(tool):
            await self.app(scope, receive, send)
            return

        started = False
        given_up = False

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal started
            if given_up:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        task = asyncio.ensure_future(self.app(scope, receive, guarded_send))
        try:
            done, _ = await asyncio.wait({task}, timeout=seconds)
        except asyncio.CancelledError:
            task.add_done_callback(_finished_late)
            raise
        if task not in done and started:
            await task
            return
        if task in done:
            task.result()
            return
        given_up = True
        task.add_done_callback(_finished_late)
        logger.warning("Tool %s ran past its %gs limit over REST (request %s)", tool, seconds, current_request_id())
        await JSONResponse(status_code=504, content={"detail": timed_out_message(tool, seconds)})(scope, receive, send)

    @staticmethod
    def _tool(scope: dict[str, Any]) -> str | None:
        from backend.app.security import MCP_REST_PREFIX, rest_tool

        if scope["type"] != "http" or not scope["path"].startswith(MCP_REST_PREFIX):
            return None
        return rest_tool(scope["method"], scope["path"])


def _finished_late(task: asyncio.Future[Any]) -> None:
    """Collects the result of a route answered with 504, so a failure there is logged, not lost."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("A tool route answered with 504 failed afterwards: %s", exc)
