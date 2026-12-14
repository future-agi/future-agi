"""The backend's own compose files publish only the API and the gateway
beyond 127.0.0.1; datastores, workers, the code executor and the operations
UIs listen on loopback. (The root setups are covered in
deploy/tests/test_update_compose_host_ports.py.)"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

# Exactly these (service, port mapping) pairs may listen beyond loopback.
BEYOND_LOOPBACK = {
    "futureagi/docker-compose.yml": {
        ("backend", "${BACKEND_PORT:-8000}:80"),
        ("agentcc-gateway", "${AGENTCC_GATEWAY_PORT:-8090}:8080"),
    },
    "futureagi/docker-compose.peerdb.yml": set(),
    "futureagi/docker-compose.observability.yml": set(),
    "futureagi/docker-compose.observability.dev.yml": set(),
    "futureagi/agentic_eval/docker-compose.yml": set(),
}


def published_ports(path: Path) -> list[tuple[str, str, bool]]:
    """(service, mapping, on_loopback) for every published port of every service."""
    services = yaml.safe_load(path.read_text()).get("services") or {}
    found = []
    for service, spec in services.items():
        for port in (spec or {}).get("ports") or []:
            if isinstance(port, dict):
                # Long syntax: only an explicit 127.0.0.1 host_ip stays local.
                mapping = f"{port.get('published')}:{port.get('target')}"
                found.append((service, mapping, port.get("host_ip") == "127.0.0.1"))
            else:
                mapping = str(port)
                found.append((service, mapping, mapping.startswith("127.0.0.1:")))
    return found


@pytest.mark.parametrize("relative", sorted(BEYOND_LOOPBACK))
def test_only_the_public_ports_listen_beyond_loopback(relative):
    ports = published_ports(ROOT / relative)
    assert ports, f"no published ports parsed from {relative}"
    beyond = {(service, mapping) for service, mapping, local in ports if not local}
    assert beyond == BEYOND_LOOPBACK[relative]


def test_a_backend_worker_port_beyond_loopback_is_caught(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n"
        "  backend:\n"
        "    ports:\n"
        '      - "${BACKEND_PORT:-8000}:80"\n'
        '      - "5555:5555"\n'
        "      - target: 8888\n"
        "        published: 8888\n"
    )
    beyond = {(s, m) for s, m, local in published_ports(compose) if not local}
    assert beyond == {
        ("backend", "${BACKEND_PORT:-8000}:80"),
        ("backend", "5555:5555"),
        ("backend", "8888:8888"),
    }
