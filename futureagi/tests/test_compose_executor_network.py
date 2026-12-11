"""The backend developer compose stack keeps code-executor off the network the
data stores and Temporal are on. code-executor joins only the "executor"
network; the backend and the Temporal workers, which send it code evals, join
both default and executor; no other service joins executor. Read with yaml,
no compose run."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "futureagi" / "docker-compose.yml"
# Overlays that define further Temporal workers of their own.
WORKER_OVERLAYS = (
    ROOT / "futureagi" / "docker-compose.dev.yml",
    ROOT / "futureagi" / "docker-compose.harness.yml",
)

EXECUTOR = "code-executor"
EXECUTOR_NETWORK = "executor"

# Pinned so a rename cannot leave the caller check with nothing to check.
EXPECTED_CALLERS = {
    "backend",
    "temporal-worker",
    "temporal-worker-tasks-l",
    "temporal-worker-tasks-xl",
    "temporal-worker-tasks-s",
    "temporal-worker-trace-ingestion",
    "temporal-worker-agent-compass",
}

# Must never share a network with code-executor.
INFRASTRUCTURE = (
    "db",
    "pgbouncer",
    "clickhouse",
    "redis",
    "rabbitmq",
    "minio",
    "temporal",
    "temporal-ui",
    "temporal-admin-tools",
    "peerdb-catalog",
    "peerdb-temporal",
    "peerdb-minio",
    "peerdb-server",
    "agentcc-gateway",
    "fi-collector",
    "serving",
)


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def environment(service: dict) -> dict:
    """A service's environment as a dict, from either list or mapping form."""
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(key): value for key, value in env.items()}
    result = {}
    for item in env:
        key, _, value = str(item).partition("=")
        result[key] = value
    return result


def networks(service: dict) -> set[str]:
    """Networks a service joins; one that lists none is on default."""
    value = service.get("networks")
    if not value:
        return {"default"}
    return set(value)


def is_caller(name: str, service: dict) -> bool:
    """The API and every Temporal worker run code evals on code-executor."""
    return (
        name == "backend"
        or environment(service).get("SERVICE_TYPE") == "temporal-worker"
    )


def host_aliases(service: dict) -> dict[str, str]:
    """extra_hosts as {name: address}, from either list or mapping form."""
    hosts = service.get("extra_hosts") or []
    if isinstance(hosts, dict):
        return {str(key): str(value) for key, value in hosts.items()}
    aliases = {}
    for entry in hosts:
        entry = str(entry)
        separator = "=" if "=" in entry else ":"
        name, _, address = entry.partition(separator)
        aliases[name] = address
    return aliases


@pytest.fixture(scope="module")
def compose() -> dict:
    return load(BASE)


@pytest.fixture(scope="module")
def services(compose) -> dict:
    return compose["services"]


def test_code_executor_is_only_on_the_executor_network(services):
    assert networks(services[EXECUTOR]) == {EXECUTOR_NETWORK}


def test_every_caller_is_on_both_networks(services):
    callers = {name for name, spec in services.items() if is_caller(name, spec or {})}
    assert callers == EXPECTED_CALLERS
    for name in sorted(callers):
        # The callers keep the data stores and Temporal, and reach the executor.
        assert {"default", EXECUTOR_NETWORK} <= networks(services[name]), name


def test_no_other_service_joins_the_executor_network(services):
    for name, spec in services.items():
        if name == EXECUTOR or is_caller(name, spec or {}):
            continue
        assert EXECUTOR_NETWORK not in networks(spec or {}), name
    for name in INFRASTRUCTURE:
        assert name in services, f"{name} left {BASE.name}; update INFRASTRUCTURE"
        assert not networks(services[name]) & networks(services[EXECUTOR]), name


def test_the_executor_network_is_declared_and_not_internal(compose):
    declared = compose.get("networks") or {}
    assert EXECUTOR_NETWORK in declared
    # Code evals may fetch URLs, so the executor keeps outbound access.
    assert not (declared[EXECUTOR_NETWORK] or {}).get("internal", False)


def test_code_executor_port_stays_on_loopback(services):
    ports = services[EXECUTOR].get("ports") or []
    assert ports
    for port in ports:
        if isinstance(port, dict):
            assert port.get("host_ip") == "127.0.0.1", port
        else:
            assert str(port).startswith("127.0.0.1:"), port


def test_code_executor_maps_the_host_aliases_to_itself(services):
    aliases = host_aliases(services[EXECUTOR])
    for name in ("host.docker.internal", "gateway.docker.internal"):
        assert aliases.get(name) == "127.0.0.1", name


def test_local_harness_overlays_configure_runnable_services(services):
    defined = set(services)
    for overlay in WORKER_OVERLAYS:
        for name, spec in load(overlay)["services"].items():
            assert name in defined or spec.get("image") or spec.get("build"), name
            defined.add(name)

    runner = load(WORKER_OVERLAYS[1])["services"]["temporal-worker-simulation-runner"]
    assert environment(runner)["SIMULATOR_CONVERSATION_DIRECTION"] == (
        "${SIMULATOR_CONVERSATION_DIRECTION:-agent_first}"
    )


@pytest.mark.parametrize("overlay", WORKER_OVERLAYS, ids=lambda path: path.name)
def test_overlay_workers_are_on_both_networks(overlay):
    services = load(overlay).get("services") or {}
    # Only services the overlay itself defines as workers; the profile-only
    # stubs that switch base workers off carry no environment.
    workers = {
        name
        for name, spec in services.items()
        if environment(spec or {}).get("SERVICE_TYPE") == "temporal-worker"
    }
    assert workers, f"no Temporal worker defined in {overlay.name}"
    for name in sorted(workers):
        assert {"default", EXECUTOR_NETWORK} <= networks(services[name]), name
    for name, spec in services.items():
        if name in workers or name == "backend":
            continue
        assert EXECUTOR_NETWORK not in networks(spec or {}), name


def test_a_service_joining_the_executor_network_is_caught():
    compose = yaml.safe_load(
        "services:\n"
        "  code-executor:\n"
        "    networks: [executor]\n"
        "  backend:\n"
        "    environment: [SERVICE_TYPE=backend]\n"
        "    networks: [default, executor]\n"
        "  redis:\n"
        "    networks: [default, executor]\n"
        "  temporal-worker:\n"
        "    environment:\n"
        "      SERVICE_TYPE: temporal-worker\n"
    )["services"]
    joined = {
        name
        for name, spec in compose.items()
        if name != EXECUTOR
        and not is_caller(name, spec)
        and EXECUTOR_NETWORK in networks(spec)
    }
    assert joined == {"redis"}
    # A worker that lists no networks is only on default.
    assert networks(compose["temporal-worker"]) == {"default"}
