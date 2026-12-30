from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
IMAGE = "ghcr.io/future-agi/trajectdb:v1.14.2"
MIRROR = "trajectdb-pg-mirror"
SERVERS = (
    ("trajectdb.yaml", "trajectdb"),
    ("isolated-infra.yaml", "isolated-trajectdb"),
)


def load(name):
    return yaml.safe_load((ROOT / "slots" / "compose" / name).read_text())


@pytest.mark.parametrize(("filename", "name"), SERVERS)
def test_trajectdb_stack_is_pinned_and_ready(filename, name):
    stack = load(filename)
    service = stack["services"][name]
    assert service["image"] == IMAGE
    # The image's entrypoint is the binary, so the first word is the subcommand.
    assert service["command"][0] == "serve"
    assert service["command"][-1] == "2048"
    assert "--allow-insecure-bind" in service["command"]
    # The image has no shell tools; the binary carries its own probe.
    assert service["healthcheck"]["test"][:3] == ["CMD", "trajectdb", "healthcheck"]
    assert service["healthcheck"]["test"][-1] == "http://127.0.0.1:4318/readyz"
    assert service["volumes"] == ["slot-trajectdb-data:/data"]
    assert "slot-trajectdb-data" in stack["volumes"]


@pytest.mark.parametrize(("filename", "name"), SERVERS)
def test_keyless_trajectdb_admits_its_container_name(filename, name):
    """Without API keys the server answers 403 to any Host it does not list."""
    service = load(filename)["services"][name]
    allowed = service["environment"]["TRAJECTDB_ALLOWED_HOSTS"]
    assert allowed == service["container_name"] + ",localhost,127.0.0.1"


@pytest.mark.parametrize(("filename", "name"), SERVERS)
def test_trajectdb_is_never_published_on_the_collector_port(filename, name):
    [port] = load(filename)["services"][name]["ports"]
    assert port.startswith("127.0.0.1:${SLOT_TRAJECTDB_PORT:?")
    assert port.endswith(":4318")


def test_clients_use_the_container_name_not_the_shared_alias():
    """All slots share one network, so `trajectdb` could be another slot's server."""
    services = load("trajectdb.yaml")["services"]
    url = "http://" + services["trajectdb"]["container_name"] + ":4318"
    assert services["trajectdb-schema-init"]["environment"]["TRAJECTDB_URL"] == url
    assert services[MIRROR]["environment"]["TRAJECTDB_PG_TARGET_URL"] == url


def test_optional_pg_mirror_is_health_checked():
    stack = load("trajectdb.yaml")
    service = stack["services"][MIRROR]
    command = service["command"]
    options = dict(zip(command, command[1:]))
    assert command[0] == "pg-mirror"
    assert options["--compat-columns"] == "peer" + "db"
    assert options["--target-prefix"] == "pg_"
    assert options["--metrics-bind"] == "0.0.0.0:8082"
    assert options["--checkpoint"].startswith("/data/")
    assert service["volumes"] == ["slot-trajectdb-pg-mirror-data:/data"]
    assert "slot-trajectdb-pg-mirror-data" in stack["volumes"]
    # A replication slot name must be unique in the PostgreSQL server slots share.
    assert "${SLOT_ID" in service["environment"]["TRAJECTDB_PG_SLOT"]
    assert service["healthcheck"]["test"][-1] == "http://127.0.0.1:8082/readyz"


@pytest.mark.parametrize(
    ("filename", "name"),
    (("control-plane.yaml", "postgres"), ("isolated-infra.yaml", "isolated-postgres")),
)
def test_postgres_has_logical_wal_for_the_mirror(filename, name):
    assert "wal_level=logical" in load(filename)["services"][name]["command"]


def test_no_deleted_peer_stack():
    assert not (ROOT / "slots" / "compose" / ("peer" + "db" + ".yaml")).exists()
