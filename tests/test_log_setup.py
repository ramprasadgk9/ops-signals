"""The backend writes its own INFO lines, such as the agent call lines with their request ID
(backend/app/log_setup.py)."""

from __future__ import annotations

import io
import logging

import pytest

from backend.app import log_setup


@pytest.fixture()
def backend_logger():
    logger = logging.getLogger("backend")
    saved = (logger.level, list(logger.handlers))
    logger.handlers = [handler for handler in logger.handlers if not getattr(handler, "_ops_signals", False)]
    yield logger
    logger.level, logger.handlers = saved[0], saved[1]


@pytest.mark.parametrize(("value", "level"), [(None, logging.INFO), ("", logging.INFO), ("debug", logging.DEBUG), ("WARNING", logging.WARNING), ("loud", logging.INFO)])
def test_log_level_setting(monkeypatch, value, level) -> None:
    if value is None:
        monkeypatch.delenv(log_setup.LOG_LEVEL_ENV, raising=False)
    else:
        monkeypatch.setenv(log_setup.LOG_LEVEL_ENV, value)
    assert log_setup.log_level() == level


def test_info_lines_reach_the_log_once_with_time_and_level(monkeypatch, backend_logger) -> None:
    monkeypatch.delenv(log_setup.LOG_LEVEL_ENV, raising=False)
    log_setup.configure_logging()
    log_setup.configure_logging()
    ours = [handler for handler in backend_logger.handlers if getattr(handler, "_ops_signals", False)]
    assert len(ours) == 1
    written = io.StringIO()
    ours[0].setStream(written)
    logging.getLogger("backend.app.api.mcp_http").info("Agent agt_1 ('agent1') called operational_status over MCP (request dispatch-42)")
    logging.getLogger("backend.app.api.mcp_http").debug("not at INFO")
    line = written.getvalue()
    assert " INFO backend.app.api.mcp_http: Agent agt_1 ('agent1') called operational_status over MCP (request dispatch-42)" in line
    assert "not at INFO" not in line
