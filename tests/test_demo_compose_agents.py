"""docker-compose.demo.yml passes the agent settings to its backend, so agent sign-in can be tried on
the demo (OPS_SIGNALS_OAUTH_SIGNING_KEY="$(cat key.pem)" in front of the command), and stays off
when they are not set."""

from pathlib import Path

import yaml

from tests.test_packaged_compose import AGENT_SETTINGS

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.demo.yml"


def test_agent_settings_reach_the_demo_backend_blank_when_unset():
    environment = yaml.safe_load(COMPOSE.read_text())["services"]["backend"]["environment"]
    for name in AGENT_SETTINGS:
        assert environment.get(name) == f"${{{name}:-}}", f"{name} should be passed, blank when unset"
