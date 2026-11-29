"""The backend's own compose files publish only the API and the gateway
beyond 127.0.0.1; datastores, workers, the code executor and the operations
UIs listen on loopback. (The root setups are covered in
deploy/tests/test_update_compose_host_ports.py.)"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

FILES = {
    "futureagi/docker-compose.yml": {"backend", "agentcc-gateway"},
    "futureagi/docker-compose.peerdb.yml": set(),
    "futureagi/docker-compose.observability.yml": set(),
    "futureagi/docker-compose.observability.dev.yml": set(),
    "futureagi/agentic_eval/docker-compose.yml": set(),
}


def published_ports(path: Path) -> list[tuple[str, str]]:
    """(service, mapping) for every entry under a service's `ports:` list."""
    found, service, in_ports = [], None, False
    for line in path.read_text().splitlines():
        if match := re.match(r"^  ([a-z0-9_-]+):\s*$", line):
            service, in_ports = match.group(1), False
        elif re.match(r"^    ports:\s*$", line):
            in_ports = True
        elif in_ports and (match := re.match(r'^      - "([^"]+)"', line)):
            found.append((service, match.group(1)))
        elif in_ports and not line.startswith("      "):
            in_ports = False
    return found


@pytest.mark.parametrize("relative", sorted(FILES))
def test_only_the_public_services_listen_beyond_loopback(relative):
    ports = published_ports(ROOT / relative)
    assert ports, f"no published ports parsed from {relative}"
    beyond = {
        service for service, mapping in ports if not mapping.startswith("127.0.0.1:")
    }
    assert beyond == FILES[relative]
