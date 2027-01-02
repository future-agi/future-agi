"""TrajectDB and its Postgres mirror in every Compose stack.

Compose is only rendered and files are only parsed: no daemon and no database.
The production overlay's schema check runs against a local HTTP double.
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

if __package__:
    from .test_observed_catalog_compose import PRODUCTION_PINS, compose
else:
    from test_observed_catalog_compose import PRODUCTION_PINS, compose

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "ghcr.io/future-agi/trajectdb"
DEV = "docker-compose.distributed.dev.yml"
PRODUCTION = "deploy/docker-compose.production.yml"
COLD_STORAGE = "deploy/docker-compose.cold-storage.yml"
TLS_DIR = "/compose-contract/trajectdb-tls"
CA = "/run/trajectdb/ca.crt"
COLLECTOR_COMPOSE_FILES = (
    "fi-collector/docker-compose.standalone.yml",
    "fi-collector/benchmark/ci-compose.yml",
    "fi-collector/test/observed-catalog/compose.yml",
)
COMPOSE_FILES = (
    *COLLECTOR_COMPOSE_FILES,
    COLD_STORAGE,
    "docker-compose.yml",
    "docker-compose.dev.yml",
    "docker-compose.distributed.yml",
    DEV,
    "futureagi/docker-compose.yml",
    "futureagi/docker-compose.test.yml",
    "futureagi/docker-compose.test.own-stack.yml",
    "futureagi/docker-compose.sdk-test.yml",
    "futureagi/docker-compose.harness.yml",
    "futureagi/agentic_eval/docker-compose.yml",
    PRODUCTION,
    "deploy/docker-compose.memory-limits.standalone.yml",
    "slots/compose/trajectdb.yaml",
    "slots/compose/isolated-infra.yaml",
)
PRODUCTION_ENV = {
    **PRODUCTION_PINS,
    "SECRET_KEY": "trajectdb-contract-secret",
    "AGENTCC_INTERNAL_API_KEY": "trajectdb-contract-internal-key",
    "AGENTCC_ADMIN_TOKEN": "trajectdb-contract-admin-token",
    "PG_PASSWORD": "trajectdb-contract-pg-password",
    "MINIO_ROOT_PASSWORD": "trajectdb-contract-minio-password",
    "TRAJECTDB_API_KEY": "trajectdb-contract-key",
    "TRAJECTDB_OIDC_HS256_SECRET": "trajectdb-contract-oidc-secret",
    "TRAJECTDB_TLS_DIR": TLS_DIR,
    "BASE_URL": "https://api.example.com",
    "FRONTEND_URL": "https://app.example.com",
    "VITE_HOST_API": "https://api.example.com",
}
STANDALONE = {"base_file": "docker-compose.yml"}
# Names the removed databases, their replication tool and the trajectory store read.
# The collector refuses to start with some of the last ones.
REMOVED_ENV = re.compile(
    r"\b(?:(?:CH|CH25|FI_CH|DST_CH|CLICKHOUSE|PEERDB|SQL_WORKBENCH_CH)_[A-Z0-9_]+"
    r"|PROPERTY_CATALOG_(?:CH_[A-Z0-9_]+|DATABASE|API_PASSWORD|CONSUMER_PASSWORD)"
    r"|FI_OBSERVED_CATALOG_CH_[A-Z0-9_]+|FI_SKIP_CH25_MIGRATION|FI_CDC_MODE"
    r"|FI_TRAJECTORY_[A-Z0-9_]+|FI_COMPACT_SPAN_ATTRS|FI_BILL_DEDUPED_BYTES)\b"
)
# What else sets, documents or generates variables of these stacks.
SETTINGS_FILES = (
    ".env.example",
    "deploy/.env.production.example",
    "deploy/env-reference.toml",
    "deploy/secrets-manifest.toml",
    "deploy/setup.sh",
    "deploy/standalone/Dockerfile",
    "deploy/standalone/supervisord.conf",
    "deploy/standalone/bin/bootstrap.py",
    "deploy/standalone/bin/start",
    "bin/dev",
    "bin/e2e",
    "bin/install",
    "bin/install.ps1",
    "bin/lib/secrets.sh",
    "bin/lib/secrets.ps1",
)


class Loader(yaml.SafeLoader):
    """Reads an overlay's `!reset` and `!override` values as plain values."""


def _tagged(loader, _suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


Loader.add_multi_constructor("!", _tagged)


def services_of(name: str) -> dict[str, dict]:
    document = yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=Loader)
    return document.get("services") or {}


def environment(service: dict) -> dict[str, str | None]:
    values = service.get("environment") or {}
    if isinstance(values, list):
        return dict((item.split("=", 1) + [None])[:2] for item in values)
    return values


def option(command: list[str], name: str) -> str:
    return str(command[command.index(name) + 1])


def trajectdb_services(subcommand: str) -> list[tuple[str, str, dict]]:
    return [
        (name, key, service)
        for name in COMPOSE_FILES
        for key, service in services_of(name).items()
        if IMAGE in str(service.get("image")) and service["command"][0] == subcommand
    ]


# The production and cold overlays inherit the image. Cold storage wraps serve in sh.
SERVERS = trajectdb_services("serve")
WRITERS = SERVERS + [
    (name, "trajectdb", services_of(name)["trajectdb"]) for name in (PRODUCTION, COLD_STORAGE)
]
APP_SERVERS = [entry for entry in SERVERS if entry[0] not in COLLECTOR_COMPOSE_FILES]
MIRRORS = trajectdb_services("pg-mirror")
SERVER_IDS = [f"{name}:{key}" for name, key, _ in APP_SERVERS]
MIRROR_IDS = [f"{name}:{key}" for name, key, _ in MIRRORS]


# --------------------------------------------------------------------------
# Every file
# --------------------------------------------------------------------------


def test_every_file_runs_the_version_images_toml_names():
    data = tomllib.loads((ROOT / "deploy/images.toml").read_text(encoding="utf-8"))
    [entry] = [image for image in data["image"] if image["name"] == IMAGE]
    pinned = {service["image"] for _, _, service in [*SERVERS, *MIRRORS]}
    assert pinned == {f"{IMAGE}:{entry['tag']}"}
    assert len(APP_SERVERS) == 8
    assert len(WRITERS) == 13
    assert len(MIRRORS) == 4


@pytest.mark.parametrize(
    ("name", "key", "service"), WRITERS, ids=[f"{name}:{key}" for name, key, _ in WRITERS]
)
def test_trajectdb_writer_pricing_and_readiness(name, key, service):
    command = " ".join(service["command"])
    assert "serve --data" in command
    assert environment(service)["TRAJECTDB_AUTO_COST_ESTIMATION"] == "false"
    assert "--no-auto-cost-estimation" not in command
    assert "--no-auto-cost-estimation" not in str(service.get("entrypoint"))
    probe = " ".join(service["healthcheck"]["test"])
    assert "/readyz" in probe
    assert "lww_unreconciled" not in probe


def test_ci_worker_trajectdb_pricing():
    script = (ROOT / "futureagi/.ci/prepare-trajectdb.sh").read_text()
    commands = script.replace("\\\n", " ").splitlines()
    [run] = [shlex.split(line) for line in commands if line.lstrip().startswith("docker run ")]
    image = run.index("$image")
    assert run[image + 1 : image + 3] == ["serve", "--data"]
    assert option(run[:image], "--env") == "TRAJECTDB_AUTO_COST_ESTIMATION=false"
    assert "--no-auto-cost-estimation" not in run


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_the_removed_databases_are_gone(name):
    for key, service in services_of(name).items():
        legacy = re.compile("click" + "house|peer" + "db", re.IGNORECASE)
        assert not legacy.search(f"{key} {service.get('image', '')}"), key
        for variable in environment(service):
            assert not REMOVED_ENV.fullmatch(variable), f"{key}: {variable}"
        argv = f"{service.get('entrypoint')} {service.get('command')}"
        assert not re.search(r"oss_cdc_|oss_peer", argv), key


@pytest.mark.parametrize("name", SETTINGS_FILES)
def test_no_removed_setting_is_offered_or_written(name):
    assert REMOVED_ENV.findall((ROOT / name).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(("name", "key", "service"), APP_SERVERS, ids=SERVER_IDS)
def test_servers_are_bounded_probed_and_off_the_collector_port(name, key, service):
    command = service["command"]
    production = name == PRODUCTION
    assert option(command, "--data") == "/data"
    assert option(command, "--bind") == "0.0.0.0:4318"
    assert option(command, "--max-query-memory-mb") == "${TRAJECTDB_MAX_QUERY_MEMORY_MB:-512}"
    # Plain HTTP on a container network needs the flag; production has TLS instead.
    assert ("--allow-insecure-bind" in command) is not production
    assert ("--tls-cert" in command) is production
    if production:
        return
    assert service["healthcheck"]["test"] == [
        "CMD-SHELL",
        "trajectdb healthcheck --url http://127.0.0.1:4318/readyz",
    ]
    # The test stacks start empty every time.
    if key != "test-trajectdb":
        assert any(str(volume).split(":")[1] == "/data" for volume in service["volumes"])
    # 4318 on the host is fi-collector's OTLP/HTTP port.
    [port] = service["ports"]
    assert port.startswith("127.0.0.1:") and port.endswith(":4318")
    published = port.removeprefix("127.0.0.1:").removesuffix(":4318")
    default = re.fullmatch(r"\$\{\w+:-(\d+)\}|(\d+)", published)
    required = re.fullmatch(r"\$\{\w+:\?.*\}", published)
    assert required or (default[1] or default[2]) == "14318", port


@pytest.mark.parametrize(("name", "key", "service"), APP_SERVERS, ids=SERVER_IDS)
def test_a_server_without_keys_admits_its_clients_by_name(name, key, service):
    """Without keys it answers 403 to every Host header but the listed ones."""
    if name == PRODUCTION:
        pytest.skip("the overlay changes the distributed file's server, which has keys")
    values = environment(service)
    if "TRAJECTDB_API_KEYS" in values:
        assert "TRAJECTDB_ALLOWED_HOSTS" not in values
        return
    hosts = values["TRAJECTDB_ALLOWED_HOSTS"].rsplit(",", 2)
    assert hosts[0] in (key, service.get("container_name"))
    assert hosts[1:] == ["localhost", "127.0.0.1"]


@pytest.mark.parametrize(("name", "key", "service"), MIRRORS, ids=MIRROR_IDS)
def test_mirrors_copy_what_the_backend_reads(name, key, service):
    source = (ROOT / "futureagi/tracer/services/trajectdb/consistency.py").read_text()
    constants = {
        target.id: node.value
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    usage = ast.literal_eval(constants["USAGE_TABLE"])
    expected = [
        usage if isinstance(item, ast.Name) else ast.literal_eval(item)
        for item in constants["MIRRORED_TABLES"].elts
    ]
    command = service["command"]
    assert sorted(option(command, "--tables").split(",")) == sorted(expected)
    assert option(command, "--target-prefix") == "pg_"
    assert option(command, "--compat-columns") == "peer" + "db"
    assert option(command, "--metrics-bind") == "0.0.0.0:8082"
    assert "--auto-create-publication" in command
    # The replication position outlives the container.
    assert option(command, "--checkpoint").startswith("/data/")
    assert any(str(volume).endswith(":/data") for volume in service["volumes"])
    assert service["healthcheck"]["test"][-1] == "http://127.0.0.1:8082/readyz"


@pytest.mark.parametrize(
    "name", ("docker-compose.yml", "docker-compose.distributed.yml", "futureagi/docker-compose.yml")
)
def test_the_mirror_and_the_bootstrap_use_one_slot_and_publication(name):
    services = services_of(name)
    mirror = environment(services["trajectdb-pg-mirror"])
    backend = compose(base_file=name)["services"] if not name.startswith("futureagi") else None
    if backend is not None:
        reader = environment(backend["app" if name == "docker-compose.yml" else "trajectdb-bootstrap"])
    else:
        reader = environment(services["trajectdb-bootstrap"])
    for key in ("TRAJECTDB_PG_SLOT", "TRAJECTDB_PG_PUBLICATION"):
        assert mirror[key] == reader[key]
    assert reader["TRAJECTDB_PG_MIRROR_STATUS_URL"] == "http://trajectdb-pg-mirror:8082/status"


@pytest.mark.parametrize(
    ("name", "key"),
    (
        ("docker-compose.yml", "postgres"),
        ("docker-compose.distributed.yml", "postgres"),
        ("futureagi/docker-compose.yml", "db"),
        ("futureagi/docker-compose.test.yml", "test-db"),
    ),
)
def test_bundled_postgres_has_logical_wal(name, key):
    command = str(services_of(name)[key]["command"])
    assert "wal_level=logical" in command


def test_bundled_helm_postgres_has_logical_wal():
    values = yaml.safe_load(
        (ROOT / "deploy/helm/futureagi/values.yaml").read_text(encoding="utf-8")
    )
    assert values["postgres"]["bundled"]["parameters"]["wal_level"] == "logical"


def test_cold_storage_is_opt_in_and_wires_the_durable_writer_flags():
    base = compose()["services"]["trajectdb"]
    assert "--object-store" not in str(base["command"])
    assert "TRAJECTDB_OBJECT_STORE_URI" not in environment(base)

    services = compose(
        COLD_STORAGE,
        TRAJECTDB_OBJECT_STORE_URI="gs://contract-bucket/trajectdb",
        TRAJECTDB_OBJECT_STORE_PRIMARY="true",
        TRAJECTDB_OBJECT_STORE_PUBLISH_INTERVAL_MS="200",
        TRAJECTDB_NVME_CACHE_GB="3",
        TRAJECTDB_BLOCK_CACHE_MB="128",
        TRAJECTDB_GCS_CA_CERT="/run/trajectdb/gcs-ca.crt",
        TRAJECTDB_S3_ENDPOINT="https://s3.example.internal:9000",
        TRAJECTDB_S3_REGION="us-east-1",
        TRAJECTDB_S3_CA_CERT="/run/trajectdb/s3-ca.crt",
        GCS_HMAC_ACCESS_KEY_ID="contract-access",
        GCS_HMAC_SECRET_ACCESS_KEY="contract-secret",
    )["services"]
    server = services["trajectdb"]
    command = server["command"][0]
    assert "--no-auto-cost-estimation" not in command
    assert environment(server)["TRAJECTDB_AUTO_COST_ESTIMATION"] == "false"
    for flag in (
        "--object-store",
        "--object-store-publish-interval-ms",
        "--nvme-cache-dir",
        "--nvme-cache-gb",
        "--block-cache-mb",
        "--auto-tenant-compaction",
        "--object-store-primary",
        "--gcs-ca-cert",
        "--s3-endpoint",
        "--s3-region",
        "--s3-ca-cert",
    ):
        assert flag in command
    values = environment(server)
    assert values["TRAJECTDB_OBJECT_STORE_URI"] == "gs://contract-bucket/trajectdb"
    assert values["GCS_HMAC_ACCESS_KEY_ID"] == "contract-access"
    assert values["GCS_HMAC_SECRET_ACCESS_KEY"] == "contract-secret"
    assert values["TRAJECTDB_GCS_CA_CERT"] == "/run/trajectdb/gcs-ca.crt"
    assert values["TRAJECTDB_S3_ENDPOINT"] == "https://s3.example.internal:9000"
    assert values["TRAJECTDB_S3_REGION"] == "us-east-1"
    assert values["TRAJECTDB_S3_CA_CERT"] == "/run/trajectdb/s3-ca.crt"
    assert any(volume.get("target") == "/var/cache/trajectdb" for volume in server["volumes"])

    # /data/lww_unreconciled is normal operational state created by writes
    # carrying _version/is_deleted or duplicate (trace_id, span_id) rewrites;
    # readiness gates on /readyz alone in all modes. In --object-store-primary
    # mode, the sidecar loop is also skipped without exposing --api-key in argv.
    assert server["healthcheck"]["test"] == [
        "CMD-SHELL",
        "trajectdb healthcheck --url http://127.0.0.1:8081/readyz",
    ]
    assert "lww_unreconciled" not in " ".join(server["healthcheck"]["test"])
    reconcile = services["trajectdb-reconcile"]
    assert environment(reconcile)["TRAJECTDB_OBJECT_STORE_PRIMARY"] == "true"
    assert "TRAJECTDB_API_KEY" not in environment(reconcile)
    [reconcile_cmd] = reconcile["command"]
    assert "skipped when TRAJECTDB_OBJECT_STORE_PRIMARY=true" in reconcile_cmd
    assert not re.search(r"--api-key(?:\s|=)", reconcile_cmd)
    assert 'TRAJECTDB_API_KEY="$$TRAJECTDB_RECONCILE_API_KEY" trajectdb query' in reconcile_cmd
    assert "while [ -e /data/lww_unreconciled ]" not in reconcile_cmd


# --------------------------------------------------------------------------
# API keys
# --------------------------------------------------------------------------


@pytest.mark.parametrize("stack", (STANDALONE, {}), ids=("standalone", "distributed"))
@pytest.mark.parametrize(
    ("settings", "server", "writer"),
    (
        # One key is the default, and it is the admin's: the backend deletes
        # traces with it, which the app role may not do.
        ({"TRAJECTDB_API_KEY": "app"}, "admin:app", "app"),
        (
            {"TRAJECTDB_API_KEY": "app", "TRAJECTDB_ADMIN_API_KEY": "boss"},
            "admin:boss,app:app",
            "boss",
        ),
        (
            {
                "TRAJECTDB_API_KEY": "app",
                "TRAJECTDB_ADMIN_API_KEY": "boss",
                "TRAJECTDB_READER_API_KEY": "read",
            },
            "admin:boss,app:app,reader:read",
            "boss",
        ),
    ),
    ids=("one", "admin", "admin-and-reader"),
)
def test_the_server_knows_each_client_key(stack, settings, server, writer):
    services = compose(**stack, **settings)["services"]
    assert services["trajectdb"]["environment"]["TRAJECTDB_API_KEYS"] == server
    # Tables belong to the role that made them, so the mirror writes with the
    # key the bootstrap used.
    mirror = services["trajectdb-pg-mirror"]["environment"]
    assert mirror["TRAJECTDB_API_KEY"] == writer
    backend = services["app" if stack else "backend"]["environment"]
    assert backend["TRAJECTDB_API_KEY"] == "app"
    collector = services["app" if stack else "fi-collector"]["environment"]
    assert collector["FI_TRAJECTDB_API_KEY"] == "app"


@pytest.mark.parametrize("stack", (STANDALONE, {}), ids=("standalone", "distributed"))
def test_an_empty_key_falls_back_to_the_local_default(stack):
    """An empty key list would make the server refuse every request."""
    services = compose(**stack, TRAJECTDB_API_KEY="", TRAJECTDB_OIDC_HS256_SECRET="")["services"]
    server = services["trajectdb"]["environment"]
    client = services["app" if stack else "backend"]["environment"]
    assert server["TRAJECTDB_API_KEYS"] == "admin:" + client["TRAJECTDB_API_KEY"]
    assert client["TRAJECTDB_API_KEY"]
    # The server refuses to start with an issuer and no secret.
    assert server["TRAJECTDB_OIDC_HS256_SECRET"] == client["TRAJECTDB_OIDC_HS256_SECRET"] != ""


# --------------------------------------------------------------------------
# Production overlay
# --------------------------------------------------------------------------


@pytest.mark.parametrize("empty", (False, True), ids=("missing", "empty"))
@pytest.mark.parametrize(
    "key", ("TRAJECTDB_API_KEY", "TRAJECTDB_OIDC_HS256_SECRET", "TRAJECTDB_TLS_DIR")
)
def test_production_refuses_to_render_without(key, empty):
    env = {name: value for name, value in PRODUCTION_ENV.items() if name != key}
    if empty:
        env[key] = ""
    with pytest.raises(AssertionError, match=key):
        compose(PRODUCTION, **env)


def test_production_speaks_tls_to_every_client():
    services = compose(PRODUCTION, COMPOSE_PROFILES="*", **PRODUCTION_ENV)["services"]
    server = services["trajectdb"]
    mounts = {mount["target"]: mount for mount in server["volumes"]}
    for flag, name in (("--tls-cert", "tls.crt"), ("--tls-key", "tls.key")):
        mount = mounts[option(server["command"], flag)]
        assert mount["source"] == f"{TLS_DIR}/{name}"
        assert mount["read_only"] is True
    assert "--no-auto-cost-estimation" not in server["command"]
    assert environment(server)["TRAJECTDB_AUTO_COST_ESTIMATION"] == "false"
    # The image's health listener, plain HTTP inside the container and not published.
    assert server["healthcheck"]["test"] == [
        "CMD-SHELL",
        "trajectdb healthcheck --url http://127.0.0.1:8081/readyz",
    ]
    assert option(server["command"], "--health-bind") == "0.0.0.0:8081"
    assert [port["target"] for port in server["ports"]] == [4318]
    assert len(server["ports"]) == 1

    seen = set()
    for name, service in services.items():
        values = environment(service)
        for key, value in values.items():
            if re.fullmatch(r"(?:FI_)?TRAJECTDB_(?:PG_TARGET_)?URL", key):
                seen.add(name)
                assert value == "https://trajectdb:4318", f"{name}: {key}"
        if name not in seen:
            continue
        readable = {mount["target"] for mount in service.get("volumes", [])}
        assert CA in readable, f"{name} cannot read the CA"
        named = {
            value
            for key, value in values.items()
            if re.fullmatch(r"(?:FI_)?TRAJECTDB_(?:PG_TARGET_)?CA_CERT(?:_FILE)?", key)
        }
        assert CA in named, f"{name} is not told which CA to trust"
        # The server's private key stays with the server.
        assert not any(target.endswith("tls.key") for target in readable), name
        assert values.get("FI_TRAJECTDB_ALLOW_INSECURE_HTTP", "false") == "false", name
    assert {
        "backend", "worker", "trajectdb-bootstrap", "metrics-schema-bootstrap",
        "trajectdb-pg-mirror", "fi-collector", "fi-property-catalog-consumer",
    } <= seen

    # TrajectDB server and reconcile sidecar stay auto-restarted in production,
    # never leak TRAJECTDB_API_KEY into exec shells, and pass --ca-cert on the
    # CLI (trajectdb query ignores TRAJECTDB_CA_CERT).
    assert server["restart"] == "always"
    assert "TRAJECTDB_API_KEY" not in environment(server)
    reconcile = services["trajectdb-reconcile"]
    assert reconcile["restart"] == "always"
    assert "TRAJECTDB_API_KEY" not in environment(reconcile)
    reconcile_mounts = {mount["target"]: mount for mount in reconcile["volumes"]}
    assert reconcile_mounts[CA]["source"] == f"{TLS_DIR}/ca.crt"
    assert reconcile_mounts[CA]["read_only"] is True
    [reconcile_cmd] = reconcile["command"]
    assert f"--ca-cert {CA}" in reconcile_cmd
    assert "TRAJECTDB_CA_CERT=" not in reconcile_cmd
    assert not re.search(r"--api-key(?:\s|=)", reconcile_cmd)
    # `docker compose config` re-escapes runtime `$` as `$$`, proving the
    # secret is never interpolated into the command text or passed in argv.
    assert 'TRAJECTDB_API_KEY="$$TRAJECTDB_RECONCILE_API_KEY" trajectdb query' in reconcile_cmd
    assert 'OPTIMIZE TABLE spans FINAL" || true' in reconcile_cmd
    assert "if [ -e /data/lww_unreconciled ]" in reconcile_cmd
    assert "while [ -e /data/lww_unreconciled ]" not in reconcile_cmd
    assert "sleep 10" in reconcile_cmd

    # Base distributed compose reconcile sidecar must also use the non-wedging
    # synchronous loop without exposing the admin key in process argv.
    dist_reconcile = compose(DEV)["services"]["trajectdb-reconcile"]
    assert "TRAJECTDB_API_KEY" not in environment(dist_reconcile)
    [dist_reconcile_cmd] = dist_reconcile["command"]
    assert not re.search(r"--api-key(?:\s|=)", dist_reconcile_cmd)
    assert 'TRAJECTDB_API_KEY="$$TRAJECTDB_RECONCILE_API_KEY" trajectdb query' in dist_reconcile_cmd
    assert 'OPTIMIZE TABLE spans FINAL" || true' in dist_reconcile_cmd
    assert "if [ -e /data/lww_unreconciled ]" in dist_reconcile_cmd
    assert "while [ -e /data/lww_unreconciled ]" not in dist_reconcile_cmd
    assert "sleep 10" in dist_reconcile_cmd


# --------------------------------------------------------------------------
# The schema check of the development and production overlays
# --------------------------------------------------------------------------


@pytest.fixture
def schema_store():
    """Answers every query with ``rows`` and records what it was asked."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers.get("Content-Length", 0))
            server.asked.append(self.rfile.read(size).decode())
            server.keys.add(self.headers.get("X-API-Key"))
            body = "".join("\t".join(row) + "\n" for row in server.rows).encode()
            self.send_response(server.status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.asked, server.keys, server.rows, server.status = [], set(), [], 200
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(5)


def run_python(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        env={
            "PATH": os.defpath,
            "PYTHONPATH": str(ROOT / "futureagi"),
            "PYTHONDONTWRITEBYTECODE": "1",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def recorded_schema() -> list[tuple[str, str, str]]:
    result = run_python(
        "from tracer.services.trajectdb.apply_schema import SchemaApplier\n"
        "for f in SchemaApplier(None).files():\n"
        "    print(f.path.name, f.digest, f.algorithm)\n"
    )
    assert result.returncode == 0, result.stderr
    return [tuple(line.split()) for line in result.stdout.splitlines()]


@pytest.mark.parametrize("name", (DEV, PRODUCTION))
def test_the_schema_check_compares_every_file_and_changes_nothing(name, schema_store):
    job = services_of(name)["trajectdb-bootstrap"]
    assert job["entrypoint"] == ["python", "-c"]
    [code] = job["command"]

    def check(**env):
        return run_python(
            code,
            TRAJECTDB_URL=f"http://127.0.0.1:{schema_store.server_port}",
            TRAJECTDB_API_KEY="app",
            **env,
        )

    current = recorded_schema()
    assert len(current) > 1

    schema_store.rows = current
    result = check(TRAJECTDB_ADMIN_API_KEY="")
    assert result.returncode == 0, result.stderr
    assert schema_store.keys == {"app"}

    schema_store.keys.clear()
    schema_store.rows = current[:-1]
    result = check(TRAJECTDB_ADMIN_API_KEY="boss")
    assert result.returncode == 1
    assert current[-1][0] in result.stderr
    assert schema_store.keys == {"boss"}

    filename, _, algorithm = current[0]
    schema_store.rows = [(filename, "0" * 64, algorithm), *current[1:]]
    result = check()
    assert result.returncode == 1
    assert filename in result.stderr

    schema_store.status = 401
    result = check()
    assert result.returncode == 1
    assert "schema check failed" in result.stderr

    assert schema_store.asked
    assert all(query.startswith("SELECT ") for query in schema_store.asked)
