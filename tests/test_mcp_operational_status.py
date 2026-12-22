from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import mcp_server
from backend.app.api.mcp import list_read_only_tools, list_tools
from backend.app.api.overview import router as overview_router
from backend.app.models.db import get_db
from backend.app.models.entities import Base, FindingEntity


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def call_tool(db: Session, monkeypatch: pytest.MonkeyPatch):
    def fake_get_db():
        yield db

    monkeypatch.setattr(mcp_server, "_ensure_runtime", lambda: None)
    monkeypatch.setattr(mcp_server, "get_db", fake_get_db)
    return mcp_server._call_tool


def _finding(service: str, severity: str, hours_ago: int) -> FindingEntity:
    return FindingEntity(
        analysis_run_id="run-1",
        service=service,
        metric_name="error_rate",
        title=f"{service} error rate",
        summary="Error rate went up.",
        category="behavior_change",
        health_status=severity,
        importance_score=0.8,
        investigation_priority=1,
        signal_ids=[],
        comparison_json={},
        created_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
    )


def test_operational_status_is_listed_as_a_read_only_tool() -> None:
    tool = next(item for item in list_tools() if item["name"] == "operational_status")
    assert tool["kind"] == "read"
    assert tool["path"] == "/api/overview/summary"
    assert tool["inputSchema"]["properties"]["window"]["enum"] == ["6h", "24h", "7d"]
    assert "operational_status" in {item["name"] for item in list_read_only_tools()}


def test_operational_status_matches_the_overview_summary(db: Session, call_tool) -> None:
    db.add_all([_finding("checkout-api", "critical", 2), _finding("payments-api", "high", 5), _finding("search-api", "low", 30)])
    db.commit()

    from_mcp = call_tool("operational_status", {"window": "24h"})
    app = FastAPI()
    app.include_router(overview_router)
    app.dependency_overrides[get_db] = lambda: db
    from_http = TestClient(app).get("/api/overview/summary", params={"window": "24h"}).json()

    assert from_mcp["window"] == "24h"
    assert from_mcp["active_findings"] == 2
    assert from_mcp["impacted_services"] == 2
    for key in ("active_findings", "attention_findings", "open_cases", "impacted_services", "behavior_changes"):
        assert from_mcp[key] == from_http[key]
    assert sum(point["critical"] + point["high"] for point in from_mcp["severity_trend"]) == 2


def test_operational_status_defaults_to_24_hours(call_tool) -> None:
    assert call_tool("operational_status", {})["window"] == "24h"


@pytest.mark.parametrize("window", ["48h", "1d", 24])
def test_operational_status_refuses_an_unknown_window(call_tool, window) -> None:
    with pytest.raises(ValueError, match="window must be one of 6h, 24h, 7d"):
        call_tool("operational_status", {"window": window})
