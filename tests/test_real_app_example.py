"""examples/real-app + scripts/real_app.sh: the OpenTelemetry Demo shop wired to Ops Signals.

Checks what can go wrong without starting anything (no Docker, no network): the scheduled analysis
the setup turns on is one the API accepts, only this machine can reach the published ports, every
file the compose files mount is pinned by checksum, the collector really exports to Prometheus,
and the script's commands refuse bad input before touching Docker. The stack itself is checked by
hand (docs/try-with-a-real-app.md), not in CI: it's large and its findings vary from run to run.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from backend.app.autonomous.schemas import AutonomousAnalysisPolicy

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "examples" / "real-app"
SCRIPT = ROOT / "scripts" / "real_app.sh"


class _ComposeLoader(yaml.SafeLoader):
    """Compose's !reset and !override tags, read as plain values."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else None)
_ComposeLoader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node))


def compose() -> dict:
    return yaml.load((APP_DIR / "compose.yaml").read_text(), Loader=_ComposeLoader)


def script_text() -> str:
    return SCRIPT.read_text()


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=30)


def test_the_setup_turns_on_an_analysis_the_api_accepts():
    spec = importlib.util.spec_from_file_location("real_app_setup", APP_DIR / "setup.py")
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)

    policy = AutonomousAnalysisPolicy.model_validate(setup.policy())

    # OTLP metrics reach Prometheus with the service in service_name, not service.
    assert policy.scope.service_label == "service_name"
    assert policy.schedule_minutes == 5


def test_only_this_machine_can_reach_the_published_ports():
    services = compose()["services"]
    published = {name: service["ports"] for name, service in services.items() if service.get("ports")}

    assert set(published) == {"frontend-proxy", "prometheus", "signals-web"}
    for name, ports in published.items():
        for port in ports:
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} beyond this machine"


def test_every_upstream_file_the_stack_mounts_is_pinned_by_checksum():
    pinned = dict(
        (path, checksum) for checksum, path in re.findall(r"^([0-9a-f]{64}) (\S+)$", script_text(), flags=re.MULTILINE)
    )
    # The shop's compose file mounts these (as ./<path>), plus its .env and the compose file itself.
    needed = {"compose.yaml", ".env", "otel-config.yml", "src/flagd/demo.flagd.json", "src/postgresql/init.sql",
              "src/otel-collector/otelcol-config.yml"}

    assert set(pinned) == needed
    assert re.search(r'^UPSTREAM_REF="[0-9a-f]{40}"$', script_text(), flags=re.MULTILINE), "pin a commit, not a tag"


def test_the_shop_version_is_pinned_not_latest():
    settings = dict(
        line.split("=", 1) for line in (APP_DIR / "real-app.env").read_text().splitlines() if line and not line.startswith("#")
    )
    assert settings["DEMO_VERSION"] == settings["IMAGE_VERSION"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", settings["DEMO_VERSION"])
    assert settings["OTEL_COLLECTOR_CONFIG_EXTRAS"] == "../otelcol-config-extras.yml"


def test_the_collector_sends_metrics_to_the_prometheus_ops_signals_reads():
    extras = yaml.safe_load((APP_DIR / "otelcol-config-extras.yml").read_text())
    metrics = extras["service"]["pipelines"]["metrics"]
    endpoint = extras["exporters"]["otlp_http/prometheus"]["endpoint"]
    backend_env = compose()["services"]["signals-backend"]["environment"]

    assert metrics["exporters"] == ["otlp_http/prometheus"]
    # Upstream's processors, repeated: lists in a later collector config replace earlier ones.
    assert metrics["processors"][:2] == ["resource_detection", "memory_limiter"]
    assert endpoint == "http://prometheus:9090/api/v1/otlp"
    assert backend_env["OPS_SIGNALS_PROMETHEUS_URL"] == "http://prometheus:9090"
    assert "--web.enable-otlp-receiver" in compose()["services"]["prometheus"]["command"]


def _kept_containers() -> set[str]:
    extras = yaml.safe_load((APP_DIR / "otelcol-config-extras.yml").read_text())
    (condition,) = extras["processors"]["filter/shop_containers"]["metrics"]["metric"]
    return set(re.search(r'"\^\(([^)]*)\)\$"', condition).group(1).split("|"))


def test_only_the_shops_own_containers_become_services():
    # Upstream reads every container on the machine; the user's other containers must not show up.
    processors = yaml.safe_load((APP_DIR / "otelcol-config-extras.yml").read_text())["service"]["pipelines"]["metrics"]["processors"]

    assert processors.index("filter/shop_containers") < processors.index("transform/service_name")
    assert {"checkout", "payment", "ad"} <= _kept_containers()
    assert not any(name.startswith("ops-signals") for name in _kept_containers())


def test_the_kept_containers_match_the_shops_compose_file():
    upstream = APP_DIR / "upstream" / "compose.yaml"
    if not upstream.exists():
        pytest.skip("the shop's files are not downloaded (./scripts/real_app.sh check)")
    names = {service["container_name"] for service in yaml.safe_load(upstream.read_text())["services"].values() if "container_name" in service}

    assert _kept_containers() == names


def test_services_that_starve_under_upstreams_memory_limits_get_more():
    # Found running it on Docker Desktop: with upstream's limits checkout and product-catalog
    # restarted every 20-30 s, and flagd garbage-collected nonstop on 8 cores, so a fault switched
    # on never reached the services. 256 MB is what the Kubernetes chart gives them.
    services = compose()["services"]
    for name in ("checkout", "product-catalog", "flagd"):
        assert services[name]["deploy"]["resources"]["limits"]["memory"] == "256M", name
    assert "GOMEMLIMIT=200MiB" in services["flagd"]["environment"]


def test_payments_health_check_does_not_wait_on_cloud_lookups():
    # Found running it: on some networks OpenTelemetry's cloud lookups hang ~20 s in every health
    # check node process, so payment is "unhealthy" while it works and `up` fails.
    detectors = next(
        item.split("=", 1)[1] for item in compose()["services"]["payment"]["environment"] if item.startswith("OTEL_NODE_RESOURCE_DETECTORS=")
    ).split(",")
    assert detectors and not {"all", "gcp", "aws", "azure", "alibaba"} & set(detectors)


def test_from_source_builds_the_backend_from_this_checkout_and_keeps_the_published_web_ui():
    # `up --from-source` sets OPS_SIGNALS_VERSION=source, a tag no registry has, and builds it.
    services = compose()["services"]
    for name in ("signals-backend", "signals-setup"):
        assert services[name]["image"].endswith(":${OPS_SIGNALS_VERSION:-latest}"), name
        assert services[name]["build"] == {"context": "../../..", "dockerfile": "docker/backend.Dockerfile"}, name
    assert services["signals-web"]["image"].endswith(":${OPS_SIGNALS_WEB_VERSION:-${OPS_SIGNALS_VERSION:-latest}}")
    script = SCRIPT.read_text()
    assert "export OPS_SIGNALS_VERSION=source" in script
    assert 'export OPS_SIGNALS_WEB_VERSION="${OPS_SIGNALS_WEB_VERSION:-latest}"' in script
    assert "compose build signals-backend" in script


def test_prometheus_turns_the_service_name_into_a_label():
    config = yaml.safe_load((APP_DIR / "prometheus.yml").read_text())
    assert "service.name" in config["otlp"]["promote_resource_attributes"]


def test_ops_signals_keeps_its_own_data_apart_from_the_development_stack():
    services = compose()["services"]
    backend_env = services["signals-backend"]["environment"]

    assert "@signals-postgres:" in backend_env["OPS_SIGNALS_DATABASE_URL"]
    assert backend_env["OPS_SIGNALS_QDRANT_URL"] == "http://signals-qdrant:6333"
    assert 'PROJECT="ops-signals-real-app"' in script_text()


def test_the_script_is_valid_bash():
    result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_faults_lists_every_fault_in_plain_words():
    result = run_script("faults")

    assert result.returncode == 0, result.stderr
    for name in ("payments", "cpu", "memory", "cart", "products", "db-locks", "slow-shipping"):
        assert re.search(rf"^  {re.escape(name)} ", result.stdout, flags=re.MULTILINE), f"{name} missing from faults"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("break", "no-such-fault"), "No fault called 'no-such-fault'."),
        (("load", "0"), "from 1 to 500"),
        (("load", "lots"), "from 1 to 500"),
        (("load", "501"), "from 1 to 500"),
        (("up", "--from-sauce"), "no option but --from-source"),
    ],
)
def test_bad_input_is_refused_before_touching_docker(args, message):
    result = run_script(*args)

    assert result.returncode == 1
    assert message in result.stdout + result.stderr


def test_without_a_command_it_prints_the_usage():
    result = run_script()

    assert result.returncode == 1
    for command in ("check", "up", "up --from-source", "status", "faults", "break <fault>", "fix", "load <shoppers>", "down --wipe"):
        assert f"real_app.sh {command}" in result.stdout
