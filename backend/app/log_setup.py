"""Where the backend's own log lines go (docs/agent-contract.md#which-request-id-to-send).

Python shows only warnings and worse until logging is set up, and uvicorn sets up only its own
loggers. Without this, INFO lines such as "Agent ... called operational_status over MCP (request
...)" never reach the backend log. OPS_SIGNALS_LOG_LEVEL (default INFO) sets how much is written;
each line carries its time, level and logger.
"""

from __future__ import annotations

import logging
import os

LOG_LEVEL_ENV = "OPS_SIGNALS_LOG_LEVEL"
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING, "ERROR": logging.ERROR}


def log_level() -> int:
    """The level from the environment; anything it doesn't know keeps INFO."""
    return _LEVELS.get((os.getenv(LOG_LEVEL_ENV) or "").strip().upper(), logging.INFO)


def configure_logging() -> None:
    """Writes the backend's log lines to stderr at the configured level. Safe to call again: it
    adds its handler once."""
    backend = logging.getLogger("backend")
    backend.setLevel(log_level())
    if any(getattr(handler, "_ops_signals", False) for handler in backend.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_FORMAT))
    handler._ops_signals = True  # type: ignore[attr-defined]
    backend.addHandler(handler)
