"""One-shot setup for examples/real-app: turns on a scheduled analysis of the shop every 5 minutes.

Runs once after the backend is healthy (examples/real-app/compose.yaml: signals-setup) and exits.
Running it again changes nothing: the analysis is found by name and left as it is, so changes made
in the UI are kept. Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BACKEND_URL = os.environ.get("REAL_APP_BACKEND_URL", "http://signals-backend:8000").rstrip("/")
POLICY_NAME = "Sample shop, every 5 minutes"


def policy() -> dict[str, object]:
    return {
        "name": POLICY_NAME,
        "connection_id": "default",
        "scope": {
            # The shop's metrics come in over OTLP; Prometheus names the service label service_name.
            "service_label": "service_name",
            "all_services": True,
            "max_series_per_metric": 20,
        },
        "monitoring_selection": {"categories": ["performance", "capacity", "availability", "reliability"]},
        # The shop's metrics arrive once a minute.
        "execution": {"interval": "1m", "analysis_window": "6h", "max_metrics_per_run": 100},
        "schedule_minutes": 5,
    }


def call(method: str, path: str, body: object | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"{BACKEND_URL}{path}", data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b"null")


def wait_for_backend(timeout_seconds: int = 600) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            call("GET", "/api/health")
            return
        except (urllib.error.URLError, OSError):
            if time.monotonic() > deadline:
                raise
            time.sleep(5)


def main() -> int:
    wait_for_backend()
    existing = [item for item in call("GET", "/api/autonomous/policies") or [] if item.get("name") == POLICY_NAME]
    if existing:
        print(f"real-app setup: '{POLICY_NAME}' already exists, left as it is")
        return 0
    created = call("POST", "/api/autonomous/policies", policy())
    call("PATCH", f"/api/autonomous/policies/{created['id']}/status", {"enabled": True})
    print(f"real-app setup: turned on '{POLICY_NAME}'")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.HTTPError as exc:
        print(f"real-app setup failed: {exc.code} {exc.read().decode(errors='replace')[:500]}", file=sys.stderr)
        sys.exit(1)
