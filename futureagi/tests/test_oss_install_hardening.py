from __future__ import annotations

import base64
import json
import os
import pty
import re
import shutil
import subprocess
import sys
import termios
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
# The property catalog, Kafka and the split collector live in the distributed stack.
COMPOSE_FILE = ROOT / "docker-compose.distributed.yml"
STANDALONE_COMPOSE_FILE = ROOT / "docker-compose.yml"
INSTALL_SH = ROOT / "bin" / "install"
INSTALL_PS1 = ROOT / "bin" / "install.ps1"
# Sourced by bin/install, bin/uninstall and bin/dev.
INSTALL_LIB = ROOT / "bin" / "lib"
# The code-executor base the sandbox checkout's Dockerfile pins.
SANDBOX_EXECUTOR_BASE = "futureagi/code-executor-base:v0.0.0-sandbox"
EXECUTOR_BUILD = "build -t futureagi/code-executor:local futureagi/code-executor"
BACKFILL_SH = ROOT / "bin" / "property-catalog-backfill"
BACKFILL_PS1 = ROOT / "bin" / "property-catalog-backfill.ps1"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _installer_files(installer: Path) -> list[Path]:
    """An installer and the bin/lib files it sources (or dot-sources)."""
    suffix = ".ps1" if installer.suffix == ".ps1" else ".sh"
    return [installer, *sorted(INSTALL_LIB.glob(f"*{suffix}"))]


def _installer_text(installer: Path) -> str:
    return "\n".join(_read(path) for path in _installer_files(installer))


def _compose_config() -> dict[str, object]:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is unavailable")
    environment = {
        key: value for key, value in os.environ.items() if key in ("PATH", "HOME")
    }
    environment.update(
        {
            "FI_COLLECTOR_VERSION": "local",
            "PROPERTY_CATALOG_KAFKA_PORT": "29092",
            "PROPERTY_CATALOG_KAFKA_CPUS": "1.0",
            "PROPERTY_CATALOG_KAFKA_MEMORY": "1G",
            "PROPERTY_CATALOG_KAFKA_HEAP_OPTS": "-Xms256m -Xmx512m",
            "FI_COLLECTOR_CPUS": "1.0",
            "FI_COLLECTOR_MEMORY": "1G",
            "PROPERTY_CATALOG_CONSUMER_CPUS": "0.5",
            "PROPERTY_CATALOG_CONSUMER_MEMORY": "512M",
        }
    )
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            str(COMPOSE_FILE),
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(f"docker compose config failed: {result.stderr}")
    return json.loads(result.stdout)


def test_compose_builds_the_shared_collector_image_with_bounded_resources() -> None:
    config = _compose_config()
    services = config["services"]
    assert isinstance(services, dict)

    collector = services["fi-collector"]
    consumer = services["fi-property-catalog-consumer"]
    for service in (collector, consumer):
        assert service["image"] == "futureagi/fi-collector:local"
        assert Path(service["build"]["context"]).name == "fi-collector"
    assert consumer["entrypoint"] == ["/usr/local/bin/fi-property-catalog-consumer"]
    assert consumer["command"] == []

    collector_env = collector["environment"]
    consumer_env = consumer["environment"]
    topic = collector_env["FI_OBSERVED_CATALOG_KAFKA_TOPIC"]
    assert collector_env["FI_OBSERVED_CATALOG_MODE"] == "kafka"
    assert topic == "futureagi.observed-attributes.v1"
    assert consumer_env["FI_OBSERVED_CATALOG_KAFKA_TOPIC"] == topic
    assert consumer_env["FI_OBSERVED_CATALOG_KAFKA_GROUP"] == (
        "futureagi.observed-attributes.consumer.v1"
    )
    assert (
        consumer_env["FI_OBSERVED_CATALOG_CH_DATABASE"]
        == (services["backend"]["environment"]["PROPERTY_CATALOG_DATABASE"])
    )
    collector_volumes = {
        (volume["source"], volume["target"], volume.get("read_only", False))
        for volume in collector["volumes"]
    }
    assert ("fi-collector-data", "/var/lib/fi-collector", False) in collector_volumes
    assert collector_env["FI_OBSERVED_CATALOG_SPOOL_DIR"] == (
        "/var/lib/fi-collector/observed-catalog"
    )
    topic_init_env = services["property-catalog-topic-init"]["environment"]
    assert topic_init_env["OBSERVED_CATALOG_KAFKA_TOPIC"] == topic

    kafka = services["property-catalog-kafka"]
    assert kafka["environment"]["KAFKA_HEAP_OPTS"] == "-Xms256m -Xmx512m"
    assert kafka["environment"]["KAFKA_LISTENERS"] == (
        "INTERNAL://:9092,EXTERNAL://:29092,CONTROLLER://:9093"
    )
    assert kafka["environment"]["KAFKA_ADVERTISED_LISTENERS"] == (
        "INTERNAL://property-catalog-kafka:9092,EXTERNAL://127.0.0.1:29092"
    )
    assert kafka["environment"]["KAFKA_INTER_BROKER_LISTENER_NAME"] == "INTERNAL"
    assert kafka["ports"] == [
        {
            "mode": "ingress",
            "host_ip": "127.0.0.1",
            "target": 29092,
            "published": "29092",
            "protocol": "tcp",
        }
    ]
    for service_name in (
        "property-catalog-kafka",
        "property-catalog-topic-init",
        "fi-collector",
        "fi-property-catalog-consumer",
    ):
        service = services[service_name]
        assert service.get("profiles") in (None, [])
        assert "default" in service["networks"]
    for service_name in (
        "property-catalog-kafka",
        "fi-collector",
        "fi-property-catalog-consumer",
    ):
        assert services[service_name]["cpus"] > 0
        assert int(services[service_name]["mem_limit"]) > 0
        limits = services[service_name]["deploy"]["resources"]["limits"]
        assert limits["cpus"] > 0
        assert int(limits["memory"]) > 0

    internal_broker = "property-catalog-kafka:9092"
    assert collector_env["FI_OBSERVED_CATALOG_KAFKA_BROKERS"] == internal_broker
    assert consumer_env["FI_OBSERVED_CATALOG_KAFKA_BROKERS"] == internal_broker


def test_installers_gate_success_on_the_full_catalog_path() -> None:
    shell = _installer_text(INSTALL_SH)
    powershell = _installer_text(INSTALL_PS1)
    required_services = (
        "property-catalog-kafka",
        "property-catalog-kafka-volume-init",
        "property-catalog-runtime-volume-init",
        "property-catalog-topic-init",
        "property-catalog-clickhouse-bootstrap",
        "fi-collector",
        "fi-property-catalog-consumer",
        "backend",
    )
    for service in required_services:
        assert service in shell
        assert service in powershell

    for retired in (
        "property-catalog-postgres-bootstrap",
        "fi-property-catalog-sequencer",
        "property-catalog-supervisor",
    ):
        assert retired not in shell
        assert retired not in powershell

    assert "INSTALL_READY_TIMEOUT_SECONDS" in shell
    assert "INSTALL_STABILITY_SECONDS" in shell
    assert "Stack did not become fully ready" in shell
    assert "Stack did not become fully ready" in powershell
    assert "Backend did not pass /health/" not in shell
    assert "Backend did not pass /health/" not in powershell


def test_installers_cover_kafka_port_and_all_catalog_persistent_state() -> None:
    shell = _installer_text(INSTALL_SH)
    powershell = _installer_text(INSTALL_PS1)
    for installer in (shell, powershell):
        assert "PROPERTY_CATALOG_KAFKA_PORT" in installer
        assert "property-catalog-kafka-data" in installer
        assert "property-catalog-sequencer-data" not in installer
        assert "fi-collector-data" in installer
        assert "app-data" in installer
        assert "--ignore-buildable" in installer
        assert "fi-property-catalog-consumer" in installer
        # The locally built collector image is never pulled.
        assert "futureagi/fi-collector:local" in installer

    assert "--wipe-volumes" in shell
    assert "WipeVolumes" in powershell
    assert "docker volume prune" not in shell
    assert "docker system prune" not in shell
    assert "docker volume prune" not in powershell
    assert "docker system prune" not in powershell


@pytest.mark.parametrize(
    "script", _installer_files(INSTALL_SH), ids=lambda path: path.name
)
def test_shell_installer_parses(script: Path) -> None:
    result = subprocess.run(
        ["bash", "-n", str(script)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_dev_api_proxy_re_resolves_recreated_compose_services() -> None:
    proxy = _read(ROOT / "deploy/dev-api-proxy/default.conf.template")
    assert "resolver 127.0.0.11" in proxy
    assert "server backend:80 resolve;" in proxy
    assert "server fi-collector:4318 resolve;" in proxy
    assert "proxy_pass http://dev_backend;" in proxy
    assert "proxy_pass http://dev_fi_collector;" in proxy


def test_retired_lifecycle_management_commands_are_not_discoverable() -> None:
    # Command discovery is filesystem-only; do not duplicate Django's expensive
    # cold-start import proof, which belongs to the reader compatibility suite.
    from django.core.management import find_commands

    commands = find_commands(str(ROOT / "futureagi/tracer/management"))
    assert not {
        "ch25_activate_attribute_catalog",
        "ch25_backfill_attribute_catalog",
        "ch25_property_catalog_activate_latest",
        "ch25_property_catalog_dev_rollout",
        "ch25_property_catalog_lifecycle_controller",
        "ch25_property_catalog_oss_supervisor",
    } & set(commands)


def test_shared_image_ships_the_backfill_binary_not_lifecycle_wrappers() -> None:
    dockerfile = _read(ROOT / "fi-collector" / "Dockerfile")
    for binary in (
        "fi-collector",
        "fi-property-catalog-consumer",
        "fi-observed-catalog-backfill",
    ):
        assert f"-o /out/{binary} ./cmd/{binary}" in dockerfile
        assert f"COPY --from=build /out/{binary} /usr/local/bin/{binary}" in dockerfile
    assert "fi-property-catalog-sequencer" not in dockerfile
    assert "fi-catalog-consumer" not in dockerfile
    assert not BACKFILL_SH.exists()
    assert not BACKFILL_PS1.exists()


@pytest.mark.parametrize(
    "script", _installer_files(INSTALL_PS1), ids=lambda path: path.name
)
def test_power_shell_installer_parses_when_pwsh_is_available(script: Path) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    command = (
        "$tokens=$null; $errors=$null; "
        "[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{script}', [ref]$tokens, [ref]$errors) > $null; "
        "if ($errors.Count) { $errors | ForEach-Object { Write-Error $_ }; exit 1 }"
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", command],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


BACKEND_ROOT = ROOT / "futureagi"

SANDBOX_ENV_EXAMPLE = """BACKEND_PORT=8000
FRONTEND_PORT=3000
INSTALL_READY_TIMEOUT_SECONDS=60
INSTALL_STABILITY_SECONDS=5
INSTALL_READY_MAX_SECONDS=300
"""

# Stub CLIs the installer shells out to. State lives in $FAGI_STUB_STATE and the
# behaviour of each one is selected with FAGI_STUB_* environment variables.
STUB_DOCKER = r"""#!/bin/bash
state="$FAGI_STUB_STATE"
started="2026-01-01T00:00:00Z"

bump() {
  local file="$state/$1" value
  value=$(cat "$file" 2>/dev/null || echo 0)
  value=$((value + 1))
  printf '%s\n' "$value" > "$file"
  printf '%s' "$value"
}

env_value() {
  grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2-
}

# VAR's .env value as Compose reads it (checked against docker-compose v2.40.3
# `config`): the last `[export ]VAR=value` line, blanks around `=` and the
# value dropped, quotes removed, and an unquoted value's ` #` comment cut.
dotenv_value() {
  local line value
  line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" .env 2>/dev/null | tail -1)
  [ -n "$line" ] || return 0
  value=${line#*=}
  value=${value#"${value%%[![:space:]]*}"}
  case "$value" in
    \"*) value=${value#\"}; value=${value%%\"*} ;;
    \'*) value=${value#\'}; value=${value%%\'*} ;;
    *) value=${value%%[[:space:]]#*}; value=${value%"${value##*[![:space:]]}"} ;;
  esac
  printf '%s' "$value"
}

last_arg=""
for arg in "$@"; do last_arg="$arg"; done

# As in Compose: COMPOSE_FILE from the environment, even empty, wins over .env.
compose_file=${COMPOSE_FILE-$(env_value COMPOSE_FILE)}

if [ "$1" = "compose" ]; then
  shift
  # As in Compose: global options come before the command. The installers
  # start the Distributed stack with `--ansi never up ...`.
  while [ "$1" = "--ansi" ]; do shift 2; done
  case "$1" in
    version) printf '2.31.0\n'; exit 0 ;;
    config)
      # The resolved config for the stack COMPOSE_FILE selects, as `docker
      # compose config` prints it: services at two spaces, their keys at four.
      version=$(env_value FUTURE_AGI_VERSION)
      # As in Compose: FI_COLLECTOR_VERSION from the shell, even empty, wins
      # over .env.
      collector=${FI_COLLECTOR_VERSION-$(dotenv_value FI_COLLECTOR_VERSION)}
      printf 'name: futureagi\nservices:\n'
      if printf '%s' "$compose_file" | grep -q 'docker-compose.distributed.yml'; then
        frontend=$(env_value FRONTEND_VERSION)
        gateway=$(env_value AGENTCC_GATEWAY_VERSION)
        set -- "agentcc-gateway futureagi/agentcc-gateway:${gateway:-latest}" \
          "backend futureagi/future-agi:${version:-latest}" \
          "fi-collector futureagi/fi-collector:${collector:-local}" \
          "frontend futureagi/frontend:${frontend:-latest}" \
          "postgres postgres:16"
      else
        set -- "app futureagi/standalone:${version:-latest}" \
          "clickhouse clickhouse/clickhouse-server:25.3-alpine" \
          "postgres postgres:16"
      fi
      for pair in "$@"; do
        printf '  %s:\n' "${pair%% *}"
        # The distributed stack builds fi-collector from this checkout.
        if [ "${pair%% *}" = fi-collector ]; then
          printf '    build:\n      context: %s/fi-collector\n' "$PWD"
        fi
        printf '    environment:\n      build: nested\n      image: nested\n    image: %s\n' \
          "${pair#* }"
      done
      # A docker-compose.override.yml in COMPOSE_FILE adds the services it
      # lists, written as `config` prints them, with the collector tag
      # interpolated.
      case ":$compose_file:" in
        *:docker-compose.override.yml:*)
          placeholder='${FI_COLLECTOR_VERSION:-local}'
          in_services=0
          while IFS= read -r line; do
            case "$line" in
              services:*) in_services=1; continue ;;
              [!\ ]*) in_services=0 ;;
            esac
            [ "$in_services" = 1 ] && printf '%s\n' "${line//"$placeholder"/${collector:-local}}"
          done < docker-compose.override.yml ;;
      esac
      printf 'volumes:\n  postgres-data:\n    name: futureagi_postgres-data\n'
      exit 0 ;;
    build)
      # Services built by name, and when, next to `up`.
      printf '%s\n' "$@" > "$state/compose_build.argv"
      printf 'build\n' >> "$state/compose_calls.log"
      [ "$FAGI_STUB_COMPOSE_BUILD" = "fail" ] && exit 1
      exit 0 ;;
    pull)
      case " $* " in
        *" --help "*) printf '      --ignore-buildable   Ignore buildable images\n' ;;
        *)
          printf '%s\n' "$@" > "$state/pull.argv"
          [ "$FAGI_STUB_PULL" = "fail" ] && exit 1 ;;
      esac
      exit 0 ;;
    down)
      printf '%s\n' "$*" >> "$state/compose_down.log"
      exit 0 ;;
    up)
      # What the stack starts with, and from which compose files.
      printf '%s\n' "$@" > "$state/up.argv"
      printf 'up\n' >> "$state/compose_calls.log"
      cp .env "$state/env_at_up"
      printf '%s\n' "$compose_file" > "$state/compose_file_at_up"
      exit 0 ;;
    ps)
      [ "$3" = "-q" ] || exit 0
      printf 'cid-%s\n' "$last_arg"
      exit 0 ;;
    logs)
      [ "$3" = "2000" ] || exit 0
      polls=$(bump migration_polls)
      if [ "$FAGI_STUB_MIGRATIONS" = "climbing" ]; then
        line=1
        while [ "$line" -le "$polls" ]; do
          printf 'backend  | Applying accounts.%04d_auto... OK\n' "$line"
          line=$((line + 1))
        done
      elif [ "$FAGI_STUB_MIGRATIONS" = "retrying" ]; then
        line=1
        while [ "$line" -le "$polls" ]; do
          printf 'backend  | Applying accounts.0001_initial...\n'
          line=$((line + 1))
        done
      else
        printf 'backend  | poll %s: waiting for the database to accept connections\n' "$polls"
      fi
      exit 0 ;;
    exec)
      case " $* " in
        *" harness_versions_backfill "*)
          # The harness versions backfill one-shot: what it ran with, and the
          # outcome FAGI_STUB_BACKFILL selects. Only the last result line may
          # reach the installer's output: never the earlier heartbeat, the
          # detail on stdout or the warning on stderr.
          printf '%s\n' "$@" > "$state/backfill.argv"
          printf 'backfill\n' >> "$state/exec_calls.log"
          printf 'backfill detail: STUB-BACKFILL-DETAIL\n'
          printf 'backfill warning: STUB-BACKFILL-STDERR\n' >&2
          case "$FAGI_STUB_BACKFILL" in
            complete)
              printf 'Harness versions backfill: state=running total=7 processed=2 succeeded=2 failed=0 skipped=0 busy_organizations=0\n'
              printf 'Harness versions backfill: state=complete total=7 processed=7 succeeded=7 failed=0 skipped=0 busy_organizations=0\n' ;;
            off)
              printf 'Harness versions backfill: state=off total=0 processed=0 succeeded=0 failed=0 skipped=0 busy_organizations=0\n' ;;
            already_running)
              printf 'Harness versions backfill: state=already_running total=7 processed=0 succeeded=0 failed=0 skipped=0 busy_organizations=1\n' ;;
            no_line) ;;
            fail)
              printf 'Harness versions backfill: state=failed total=7 processed=7 succeeded=5 failed=2 skipped=0 busy_organizations=0\n'
              exit 1 ;;
          esac
          exit 0 ;;
        *" seed_demo_workspace "*)
          # The demo workspace seed after create_user: what it ran with, and
          # the outcome FAGI_STUB_SEED selects. None of its output, which
          # names the account, may reach the installer's output.
          printf '%s\n' "$@" > "$state/seed_demo_workspace.argv"
          printf 'seed_demo_workspace\n' >> "$state/exec_calls.log"
          [ -t 0 ] || cat > "$state/seed_demo_workspace.stdin"
          printf 'seed detail: STUB-SEED-DETAIL %s\n' "$*"
          printf 'seed warning: STUB-SEED-STDERR\n' >&2
          case "${FAGI_STUB_SEED:-ok}" in
            fail) exit 1 ;;
            *) exit 0 ;;
          esac ;;
      esac
      printf 'create_user\n' >> "$state/exec_calls.log"
      printf '%s\n' "$@" > "$state/create_user.argv"
      [ -t 0 ] || cat > "$state/create_user.stdin"
      case "$FAGI_STUB_CREATE_USER" in
        exists) printf 'IntegrityError: a user with that email already exists\n'; exit 1 ;;
        fail) printf 'OperationalError: FATAL: password authentication failed\n'; exit 1 ;;
        *) printf 'Created user\n'; exit 0 ;;
      esac ;;
    *) exit 0 ;;
  esac
fi

case "$1" in
  inspect)
    # The environment of the project's clickhouse container, a line an entry.
    case " $* " in *".Config.Env"*)
      for entry in $FAGI_STUB_CLICKHOUSE_ENV; do printf '%s\n' "$entry"; done
      exit 0 ;;
    esac
    case "${last_arg#cid-}" in
      property-catalog-kafka)
        printf 'running|0|0|%s|%s\n' "$FAGI_STUB_KAFKA_HEALTH" "$started" ;;
      fi-collector|fi-property-catalog-consumer)
        printf 'running|0|0|none|%s\n' "$started" ;;
      app)
        restarts=0
        [ "$FAGI_STUB_APP_RESTARTS" = "climbing" ] && restarts=$(bump app_restarts)
        printf 'running|0|%s|none|%s\n' "$restarts" "$started" ;;
      *) printf 'exited|0|0|none|%s\n' "$started" ;;
    esac
    exit 0 ;;
  image)
    case " $* " in
      *" --format "*) printf '%s\n' "$FAGI_STUB_IMAGE_ARCH" ;;
      *" $last_arg "*)
        case " $FAGI_STUB_MISSING_IMAGES " in *" $last_arg "*) exit 1 ;; esac ;;
    esac
    exit 0 ;;
  build)
    printf '%s\n' "$*" >> "$state/build.log"
    exit 0 ;;
  run)
    # Preflight probes: the Docker VM's size, then the bind-mount check.
    case " $* " in
      *"/probe:ro"*) [ "$FAGI_STUB_MOUNT" = "hidden" ] && exit 1 ;;
      *" free -m"*)
        set -- $FAGI_STUB_VM
        printf '              total        used        free\n'
        printf 'Mem:           %s         500        1000\n' "$1"
        printf 'nproc %s\narch %s\n' "$2" "$3" ;;
    esac
    exit 0 ;;
  context) printf '%s\n' "$FAGI_STUB_CONTEXT"; exit 0 ;;
  ps)
    # Services of the project's containers.
    case " $* " in
      *'.Label "com.docker.compose.service"'*)
        for service in $FAGI_STUB_SERVICES; do printf '%s\n' "$service"; done
        [ -n "$FAGI_STUB_APP_CONTAINER" ] && printf 'app\n' ;;
      *"service=clickhouse"*)
        [ -n "$FAGI_STUB_CLICKHOUSE_ENV" ] && printf 'cid-clickhouse\n' ;;
    esac
    exit 0 ;;
  manifest)
    [ "$FAGI_STUB_MANIFEST" = "missing" ] && exit 1
    exit 0 ;;
  volume)
    if [ "$2" = "inspect" ]; then
      case " $FAGI_STUB_VOLUMES " in *" $3 "*) exit 0 ;; esac
      # As Docker answers for a volume that does not exist, unless a test
      # words the failure as another engine, or a daemon that is down, would.
      if [ -n "${FAGI_STUB_INSPECT_ERROR:-}" ]; then
        printf '%s\n' "$FAGI_STUB_INSPECT_ERROR" >&2
      else
        printf 'Error response from daemon: get %s: no such volume\n' "$3" >&2
      fi
      exit 1
    fi
    # A daemon that cannot answer fails the volume list as well.
    if [ "$2" = "ls" ] && [ "${FAGI_STUB_VOLUME_LS:-}" = "fail" ]; then exit 1; fi
    if [ "$2" = "rm" ]; then
      shift 2
      printf '%s\n' "$*" >> "$state/volume_rm.log"
    fi
    exit 0 ;;
  *) exit 0 ;;
esac
"""

STUB_CURL = r"""#!/bin/bash
url=""
for arg in "$@"; do
  case "$arg" in http*) url="$arg" ;; esac
done
printf '%s\n' "$url" >> "$FAGI_STUB_STATE/curl.log"
case "$url" in
  *'/health/'*) ;;
  http://localhost:*/) [ "$FAGI_STUB_UI" = "ok" ] && exit 0; exit 1 ;;
  *) exit 1 ;;
esac
case "$FAGI_STUB_HEALTH" in
  ok) exit 0 ;;
  after:*)
    file="$FAGI_STUB_STATE/health_polls"
    polls=$(cat "$file" 2>/dev/null || echo 0)
    polls=$((polls + 1))
    printf '%s\n' "$polls" > "$file"
    [ "$polls" -gt "${FAGI_STUB_HEALTH#after:}" ] && exit 0
    exit 1 ;;
esac
exit 1
"""

# Advances a deterministic clock five seconds per call, so the readiness loop
# runs its real arithmetic without the wall-clock wait.
STUB_DATE = r"""#!/bin/bash
if [ "$#" = "1" ] && [ "$1" = "+%s" ]; then
  file="$FAGI_STUB_STATE/clock"
  ticks=$(cat "$file" 2>/dev/null || echo 0)
  ticks=$((ticks + 1))
  printf '%s\n' "$ticks" > "$file"
  printf '%s\n' "$((1767225600 + ticks * 5))"
  exit 0
fi
exec /bin/date "$@"
"""

STUB_SLEEP = "#!/bin/bash\nexit 0\n"

# Ports in $FAGI_STUB_BUSY_PORTS are held by a process outside the project.
STUB_LSOF = r"""#!/bin/bash
port=""
for arg in "$@"; do
  case "$arg" in -iTCP:*) port="${arg#-iTCP:}" ;; esac
done
case " $FAGI_STUB_BUSY_PORTS " in
  *" $port "*) printf 'COMMAND PID USER\nnode 4242 dev\n'; exit 0 ;;
esac
exit 1
"""

# Records each call's arguments on one line, drops -n (recorded with the rest)
# and runs the command from the stub directory only, never this host's.
STUB_SUDO = r"""#!/bin/bash
printf '%s\n' "$*" >> "$FAGI_STUB_STATE/sudo.argv"
[ "$1" = "-n" ] && shift
stub="$(dirname -- "$0")/$1"
shift
if [ ! -x "$stub" ]; then
  printf 'sudo stub: %s is not a stub\n' "$stub" >&2
  exit 127
fi
exec "$stub" "$@"
"""

# Records each call's arguments on one line and loads per
# FAGI_STUB_APPARMOR_PARSER (ok or fail). A load lists the profile under
# $SANDBOX_APPARMOR_POLICY in enforce mode, as the kernel does, so the
# installer's preflight sees it loaded.
STUB_APPARMOR_PARSER = r"""#!/bin/bash
printf '%s\n' "$*" >> "$FAGI_STUB_STATE/apparmor_parser.argv"
if [ "${FAGI_STUB_APPARMOR_PARSER:-ok}" = "fail" ]; then
  printf 'apparmor_parser: Access denied. You need policy admin privileges to manage profiles.\n' >&2
  exit 4
fi
profile="${!#}"
[ -r "$profile" ] || { printf 'File %s not found, skipping...\n' "$profile" >&2; exit 1; }
name="$(basename -- "$profile")"
mkdir -p "$SANDBOX_APPARMOR_POLICY/$name.1"
printf '%s\n' "$name" > "$SANDBOX_APPARMOR_POLICY/$name.1/name"
printf 'enforce\n' > "$SANDBOX_APPARMOR_POLICY/$name.1/mode"
exit 0
"""

# Records each call's arguments on one line and copies SRC to DST honouring -m
# and ignoring -o/-g (the test user is not root), as install(1) would for the
# options the installer passes. FAGI_STUB_INSTALL=fail exits 1 and copies nothing.
STUB_INSTALL = r"""#!/bin/bash
printf '%s\n' "$*" >> "$FAGI_STUB_STATE/install.argv"
if [ "${FAGI_STUB_INSTALL:-ok}" = "fail" ]; then
  printf 'install: cannot create regular file: Permission denied\n' >&2
  exit 1
fi
mode=""
paths=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    -m) mode="$2"; shift 2 ;;
    -m*) mode="${1#-m}"; shift ;;
    -o | -g) shift 2 ;;
    -o* | -g*) shift ;;
    *) paths+=("$1"); shift ;;
  esac
done
cp -- "${paths[0]}" "${paths[1]}" || exit 1
[ -n "$mode" ] && chmod "$mode" "${paths[1]}"
exit 0
"""

# Records each call that moves or removes the staged profile on one line (the
# installer's own .env handling goes through the same names and is not
# recorded), then runs the host's command.
STUB_MV = r"""#!/bin/bash
case "$*" in *fa-code-executor*) printf '%s\n' "$*" >> "$FAGI_STUB_STATE/mv.argv" ;; esac
exec /bin/mv "$@"
"""

STUB_RM = r"""#!/bin/bash
case "$*" in *fa-code-executor*) printf '%s\n' "$*" >> "$FAGI_STUB_STATE/rm.argv" ;; esac
exec /bin/rm "$@"
"""

# This host's id and uname, unless FAGI_STUB_UID answers `id -u` or
# FAGI_STUB_UNAME answers `uname -s`.
STUB_ID = r"""#!/bin/bash
if [ "$#" = "1" ] && [ "$1" = "-u" ] && [ -n "${FAGI_STUB_UID:-}" ]; then
  printf '%s\n' "$FAGI_STUB_UID"
  exit 0
fi
for real in /usr/bin/id /bin/id; do
  [ -x "$real" ] && exec "$real" "$@"
done
exit 127
"""

STUB_UNAME = r"""#!/bin/bash
if [ "$#" = "1" ] && [ "$1" = "-s" ] && [ -n "${FAGI_STUB_UNAME:-}" ]; then
  printf '%s\n' "$FAGI_STUB_UNAME"
  exit 0
fi
for real in /usr/bin/uname /bin/uname; do
  [ -x "$real" ] && exec "$real" "$@"
done
exit 127
"""

STUB_SCRIPTS = {
    "docker": STUB_DOCKER,
    "curl": STUB_CURL,
    "date": STUB_DATE,
    "sleep": STUB_SLEEP,
    "lsof": STUB_LSOF,
    "sudo": STUB_SUDO,
    "apparmor_parser": STUB_APPARMOR_PARSER,
    "install": STUB_INSTALL,
    "mv": STUB_MV,
    "rm": STUB_RM,
    "id": STUB_ID,
    "uname": STUB_UNAME,
}


def _installer_sandbox(
    tmp_path: Path, **stub_env: str
) -> tuple[Path, dict[str, str], Path]:
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    script = repo / "bin" / "install"
    script.write_bytes(INSTALL_SH.read_bytes())
    script.chmod(0o755)
    shutil.copytree(INSTALL_LIB, repo / "bin" / "lib")
    (repo / ".env.example").write_text(SANDBOX_ENV_EXAMPLE, encoding="utf-8")
    # Only their presence is checked; the stub docker answers `compose config`.
    for compose in ("docker-compose.yml", "docker-compose.distributed.yml"):
        (repo / compose).write_text("services: {}\n", encoding="utf-8")
    # --from-source reads the executor's base pin from its Dockerfile.
    executor = repo / "futureagi" / "code-executor"
    executor.mkdir(parents=True)
    (executor / "Dockerfile").write_text(
        f"ARG CODE_EXECUTOR_BASE={SANDBOX_EXECUTOR_BASE}\nFROM ${{CODE_EXECUTOR_BASE}}\n",
        encoding="utf-8",
    )
    # The code sandbox security profiles the installer may load.
    (repo / "deploy" / "apparmor").mkdir(parents=True)
    # The repo is not a git checkout, so the release's SHA256SUMS vouches for
    # the profile.
    for profile in ("fa-code-executor", "fa-code-executor-relaxed", "SHA256SUMS"):
        shutil.copyfile(
            ROOT / "deploy" / "apparmor" / profile,
            repo / "deploy" / "apparmor" / profile,
        )

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in STUB_SCRIPTS.items():
        stub = stubs / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)

    state = tmp_path / "state"
    state.mkdir()
    sbin = tmp_path / "sbin"
    sbin.mkdir()
    environment = {
        "PATH": f"{stubs}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(state),
        "FAGI_STUB_STATE": str(state),
        # Not this host's AppArmor policy list: the executor's default profile
        # (fa-code-executor, OME-594) is not loaded on a test host.
        "SANDBOX_APPARMOR_POLICY": str(tmp_path / "apparmor-policy"),
        # Not this host's AppArmor either: a file that does not exist reads as
        # AppArmor not enabled, so the installer loads no profile, and finds no
        # apparmor_parser outside PATH.
        "SANDBOX_APPARMOR_ENABLED": str(tmp_path / "apparmor-enabled"),
        "SANDBOX_APPARMOR_SBIN": str(sbin),
        # Where the profile is installed, and the kernel's userns switch the
        # step reads: never this host's /etc/apparmor.d or /proc/sys.
        "SANDBOX_APPARMOR_D": str(tmp_path / "apparmor.d"),
        "SANDBOX_USERNS_RESTRICT": str(tmp_path / "userns-restrict"),
        "FAGI_STUB_HEALTH": "ok",
        "FAGI_STUB_MIGRATIONS": "none",
        "FAGI_STUB_CREATE_USER": "ok",
        # complete, off, already_running, no_line or fail.
        "FAGI_STUB_BACKFILL": "complete",
        "FAGI_STUB_KAFKA_HEALTH": "healthy",
        "FAGI_STUB_UI": "ok",
        # MB of memory, CPUs and `uname -m` of the Docker VM.
        "FAGI_STUB_VM": "16000 8 aarch64",
        "FAGI_STUB_IMAGE_ARCH": "arm64",
        "FAGI_STUB_CONTEXT": "default",
        "FAGI_STUB_MOUNT": "visible",
        "FAGI_STUB_VOLUMES": "",
        "FAGI_STUB_MISSING_IMAGES": "",
        "FAGI_STUB_APP_CONTAINER": "",
        "FAGI_STUB_SERVICES": "",
        "FAGI_STUB_APP_RESTARTS": "none",
        "FAGI_STUB_PULL": "ok",
        "FAGI_STUB_MANIFEST": "found",
        "FAGI_STUB_BUSY_PORTS": "",
        # Its clickhouse container's environment, space-separated. Empty: this
        # project has no clickhouse container.
        "FAGI_STUB_CLICKHOUSE_ENV": "",
    }
    environment.update(stub_env)
    return script, environment, state


def _run_installer(
    script: Path,
    environment: dict[str, str],
    *args: str,
    typed: bytes | None = None,
    timeout: float = 180.0,
) -> tuple[int, str, str]:
    command = ["bash", str(script), *args]
    repo = script.parents[1]
    if typed is None:
        finished = subprocess.run(
            command,
            cwd=repo,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        return finished.returncode, finished.stdout, finished.stderr

    # A terminal on stdin only: the installer takes its interactive path while
    # stdout stays a pipe, so prompts are captured uncoloured and un-echoed.
    controller, terminal = pty.openpty()
    attributes = termios.tcgetattr(terminal)
    attributes[3] &= ~termios.ECHO
    termios.tcsetattr(terminal, termios.TCSANOW, attributes)
    process = subprocess.Popen(
        command,
        cwd=repo,
        env=environment,
        stdin=terminal,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(terminal)
    try:
        os.write(controller, typed)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
    finally:
        os.close(controller)
    return process.returncode, stdout, stderr


def _readiness_ticks(state: Path) -> int:
    return int((state / "clock").read_text(encoding="utf-8").strip())


def _guarded_management_command():
    if str(BACKEND_ROOT) not in sys.path:
        sys.path.insert(0, str(BACKEND_ROOT))
    from model_hub.apps import guarded_management_command

    return guarded_management_command


def test_installer_gates_the_sign_in_banner_and_exit_code_on_the_account_outcome(
    tmp_path: Path,
) -> None:
    admin = {
        "CI": "1",
        "FAGI_ADMIN_EMAIL": "abhijai@futureagi.com",
        "FAGI_ADMIN_NAME": "Abhijai",
        "FAGI_ADMIN_PASSWORD": "correct-horse-battery",
    }
    runs = {}
    for outcome in ("ok", "exists", "fail"):
        script, environment, _ = _installer_sandbox(
            tmp_path / outcome, FAGI_STUB_CREATE_USER=outcome, **admin
        )
        runs[outcome] = _run_installer(script, environment)

    sign_in = (
        "  1. Sign in\n"
        "     http://localhost:3000/auth/jwt/login   as abhijai@futureagi.com\n"
    )
    for outcome in ("ok", "exists"):
        code, stdout, stderr = runs[outcome]
        assert code == 0, stderr
        assert sign_in in stdout
        assert "ACTION REQUIRED" not in stdout

    code, stdout, stderr = runs["fail"]
    assert code == 1
    assert "ACTION REQUIRED" in stdout
    assert "no account was created" in stdout
    assert "1. Sign in" not in stdout
    assert "as abhijai@futureagi.com" not in stdout
    assert "docker compose exec app python manage.py create_user" in stdout


def test_installer_rejects_a_control_character_in_the_typed_email_before_create_user(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(tmp_path)
    typed = (
        b"\x1b[Zabhijai@futureagi.com\n"
        b"not-an-email\n"
        b"abhijai+test123@futureagi.com\n"
        b"Abhijai\n"
        b"correct-horse-battery\n"
        b"correct-horse-battery\n"
        b"n\n"  # the one-time automatic-update opt-in that follows readiness
    )

    code, stdout, stderr = _run_installer(script, environment, typed=typed, timeout=120)

    assert "'[Zabhijai@futureagi.com' doesn't look like an email address" in stderr
    assert "'not-an-email' doesn't look like an email address" in stderr
    assert "\x1b" not in stdout + stderr
    assert code == 0, stderr
    assert (
        "  1. Sign in\n"
        "     http://localhost:3000/auth/jwt/login   as abhijai+test123@futureagi.com\n"
    ) in stdout
    argv = (state / "create_user.argv").read_text(encoding="utf-8").splitlines()
    assert argv[argv.index("--email") + 1] == "abhijai+test123@futureagi.com"


ADMIN_PASSWORD = "correct-horse-battery"


def test_the_automatic_update_opt_in_follows_the_account_and_defaults_to_off(
    tmp_path: Path,
) -> None:
    """Pressing Enter at the one-time opt-in must leave automatic updates off."""
    script, environment, _ = _installer_sandbox(tmp_path)
    answers = ["abhijai@futureagi.com", "Abhijai", ADMIN_PASSWORD, ADMIN_PASSWORD, ""]

    code, stdout, stderr = _run_installer(
        script, environment, typed="\n".join(answers + [""]).encode(), timeout=120
    )

    assert code == 0, stderr
    assert "Opt in once to supported automatic updates? [y/N]" in stderr
    assert stdout.index("Email    : ") < stdout.index("Optional automatic updates:")
    # Setup never ran: it would have created the private automation state.
    assert not (script.parents[1] / ".futureagi-updates").exists()


@pytest.mark.parametrize("typed", [False, True], ids=["FAGI_ADMIN_PASSWORD", "typed"])
def test_the_admin_password_reaches_create_user_on_stdin_only(
    tmp_path: Path, typed: bool
) -> None:
    """In Standalone create_user runs in the app container, where eval code
    can read every process's command line."""
    if typed:
        script, environment, state = _installer_sandbox(tmp_path)
        # The last answer declines the one-time automatic-update opt-in.
        answers = [
            "abhijai@futureagi.com",
            "Abhijai",
            ADMIN_PASSWORD,
            ADMIN_PASSWORD,
            "n",
        ]
        code, _, stderr = _run_installer(
            script, environment, typed="\n".join(answers + [""]).encode(), timeout=120
        )
    else:
        script, environment, state = _installer_sandbox(
            tmp_path,
            CI="1",
            FAGI_ADMIN_EMAIL="abhijai@futureagi.com",
            FAGI_ADMIN_NAME="Abhijai",
            FAGI_ADMIN_PASSWORD=ADMIN_PASSWORD,
        )
        code, _, stderr = _run_installer(script, environment)

    assert code == 0, stderr
    argv = _lines(state / "create_user.argv")
    assert "create_user" in argv
    assert "--password" not in argv
    assert not [arg for arg in argv if ADMIN_PASSWORD in arg]
    assert _read(state / "create_user.stdin") == ADMIN_PASSWORD + "\n"


def _power_shell_section(text: str, header: str) -> str:
    """install.ps1 from a `# ---- <header> ----` line to the next one."""
    start = text.index(f"# ---- {header} ----")
    return text[start : text.index("\n# ---- ", start + 1)]


def test_power_shell_installer_pipes_the_admin_password_to_create_user(
    tmp_path: Path,
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    stub = tmp_path / "docker"
    stub.write_text(
        '#!/bin/bash\nprintf \'%s\\n\' "$@" > "$FAGI_STUB_STATE/argv"\n'
        'cat > "$FAGI_STUB_STATE/stdin"\n'
        "echo 'Warning: Password input may be echoed.' >&2\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "$DcCmd = 'docker'; $DcArgs = @('compose'); $AppService = 'app'",
            "function Invoke-Compose { & $DcCmd @DcArgs @args }",
            "$UserEmail = 'abhijai@futureagi.com'; $UserName = 'Abhijai'",
            f"$UserPass = '{ADMIN_PASSWORD}'",
            "$AccountCreated = 'created'; $AccountExists = 'exists'",
            "$AccountFailed = 'failed'; $AccountState = 'skipped'",
            "function Get-ComposeEnvValue { param($n, $default) $default }",
            "function Step { param($m) }",
            "function Ok { param($m) Write-Output $m }",
            "function Warn { param($m) Write-Output $m }",
            "function Say { param($m) }",
            "function Invoke-DemoWorkspaceSeed { param($Email) }",
            _power_shell_section(_read(INSTALL_PS1), "create user"),
        ]
    )

    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "FAGI_STUB_STATE": str(tmp_path),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "Account created for abhijai@futureagi.com" in result.stdout
    argv = _lines(tmp_path / "argv")
    assert "--password" not in argv
    assert not [arg for arg in argv if ADMIN_PASSWORD in arg]
    assert _read(tmp_path / "stdin").rstrip("\r\n") == ADMIN_PASSWORD


# The harness versions backfill runs once, as the operator one-shot (the two
# variables the startup guard in model_hub/apps.py authorizes, nothing else).
BACKFILL_ARGV = [
    "exec",
    "-T",
    "-e",
    "SERVICE_TYPE=bootstrap",
    "-e",
    "STARTUP_DB_MUTATION_MODE=operator",
    "app",
    "python",
    "manage.py",
    "harness_versions_backfill",
    "--auto",
]
BACKFILL_RERUN = (
    "docker compose exec -T -e SERVICE_TYPE=bootstrap"
    " -e STARTUP_DB_MUTATION_MODE=operator app"
    " python manage.py harness_versions_backfill --auto"
)
# Per stub outcome: the helper that reports it (ok and say print to stdout,
# warn to stderr) and the words it must print. Only the complete state may
# say "backfilled"; a failure warns but never fails the install.
BACKFILL_REPORTS = {
    "complete": ("ok", ["Harness versions backfilled (7 environments)"]),
    "off": (
        "say",
        ["Harness versioning is off (HARNESS_VERSIONING_ENABLED=false); no backfill"],
    ),
    "already_running": (
        "say",
        ["A backfill is already running; check versioning status for progress."],
    ),
    "no_line": ("warn", ["printed no result", BACKFILL_RERUN]),
    "fail": (
        "warn",
        [
            "failed (exit 1",
            "state=failed total=7 processed=7 succeeded=5 failed=2 skipped=0 busy_organizations=0",
            "one-shot",
            "docker compose logs app",
            BACKFILL_RERUN,
        ],
    ),
}
# The command's other output: an earlier heartbeat, stdout detail, stderr.
BACKFILL_UNPRINTED = (
    "STUB-BACKFILL-DETAIL",
    "STUB-BACKFILL-STDERR",
    "state=running",
    "processed=2",
)


@pytest.mark.parametrize("outcome", list(BACKFILL_REPORTS))
def test_installer_runs_the_harness_versions_backfill_after_readiness_and_before_create_user(
    tmp_path: Path, outcome: str
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path,
        FAGI_STUB_BACKFILL=outcome,
        CI="1",
        FAGI_ADMIN_EMAIL="abhijai@futureagi.com",
        FAGI_ADMIN_NAME="Abhijai",
        FAGI_ADMIN_PASSWORD=ADMIN_PASSWORD,
    )

    code, stdout, stderr = _run_installer(script, environment)

    assert code == 0, stderr
    assert _lines(state / "backfill.argv") == BACKFILL_ARGV
    assert _lines(state / "exec_calls.log") == [
        "backfill",
        "create_user",
        "seed_demo_workspace",
    ]
    assert (
        stdout.index("Backend healthy at http://localhost:8000")
        < stdout.index("Backfilling harness versions")
        < stdout.index("Account created for abhijai@futureagi.com")
    )
    helper, words = BACKFILL_REPORTS[outcome]
    stream = stderr if helper == "warn" else stdout
    for word in words:
        assert word in stream
    output = stdout + stderr
    if outcome != "complete":
        assert "Harness versions backfilled" not in output
    for unprinted in BACKFILL_UNPRINTED:
        assert unprinted not in output


SEED_RERUN = (
    "docker compose exec -T -e NO_STARTUP_DB_MUTATIONS=false app python manage.py "
    "seed_demo_workspace --first-admin --wait 120"
)


@pytest.mark.parametrize(
    ("seed", "mode", "passed", "line"),
    [
        ("ok", None, "false", "Demo workspace ready"),
        ("fail", None, "false", f"Check or seed it again with: {SEED_RERUN}"),
        (
            "fail",
            "1",
            "1",
            "Demo workspace seed skipped: NO_STARTUP_DB_MUTATIONS is set. "
            f"Seed it later with: {SEED_RERUN}",
        ),
    ],
)
def test_installer_seeds_the_demo_workspace_after_create_user_and_goes_on(
    tmp_path: Path, seed: str, mode: str | None, passed: str, line: str
) -> None:
    # A synthetic address no account has: the stub fails the seed for it.
    email = "nobody@example.invalid"
    extra = {} if mode is None else {"NO_STARTUP_DB_MUTATIONS": mode}
    script, environment, state = _installer_sandbox(
        tmp_path,
        FAGI_STUB_SEED=seed,
        CI="1",
        FAGI_ADMIN_EMAIL=email,
        FAGI_ADMIN_NAME="Nobody",
        FAGI_ADMIN_PASSWORD=ADMIN_PASSWORD,
        **extra,
    )

    code, stdout, stderr = _run_installer(script, environment)

    assert code == 0, stderr
    assert _lines(state / "exec_calls.log") == [
        "backfill",
        "create_user",
        "seed_demo_workspace",
    ]
    argv = _lines(state / "seed_demo_workspace.argv")
    assert argv == [
        "exec",
        "-T",
        "-e",
        f"NO_STARTUP_DB_MUTATIONS={passed}",
        "app",
        "python",
        "manage.py",
        "seed_demo_workspace",
        "--admin-email",
        email,
        "--wait",
        "120",
    ]
    assert _lines(state / "seed_demo_workspace.stdin") == []
    output = stdout + stderr
    assert output.index(f"Account created for {email}") < output.index(line)
    assert output.count(line) == 1
    seed_lines = [
        entry
        for entry in output.splitlines()
        if "demo workspace" in entry.lower() or "seed_demo_workspace" in entry
    ]
    assert len(seed_lines) == 2  # its step and one outcome line
    for entry in seed_lines:
        assert email not in entry
    assert "STUB-SEED" not in output
    if seed == "fail" and mode is None:
        assert any("seed it again" in entry for entry in stderr.splitlines())
    else:
        assert "seed_demo_workspace" not in stderr


@pytest.mark.parametrize("outcome", list(BACKFILL_REPORTS))
def test_power_shell_installer_runs_the_harness_versions_backfill_after_readiness_and_before_create_user(
    tmp_path: Path, outcome: str
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    installer = _read(INSTALL_PS1)
    assert (
        installer.index("# ---- readiness wait ----")
        < installer.index("# ---- harness versions backfill ----")
        < installer.index("# ---- create user ----")
    )
    stub = tmp_path / "docker"
    stub.write_text(STUB_DOCKER, encoding="utf-8")
    stub.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version 3.0",
            "$DcCmd = 'docker'; $DcArgs = @('compose'); $DcText = 'docker compose'",
            "$AppService = 'app'",
            'function Step { param($m) Write-Output "step: $m" }',
            'function Ok { param($m) Write-Output "ok: $m" }',
            'function Warn { param($m) Write-Output "warn: $m" }',
            'function Say { param($m) Write-Output "say: $m" }',
            'function Die { param($m) Write-Output "die: $m"; exit 1 }',
            _power_shell_section(installer, "harness versions backfill"),
            "Write-Output 'after the backfill section'",
        ]
    )

    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        # The stub reads ./.env for COMPOSE_FILE: none here.
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "FAGI_STUB_STATE": str(state),
            "FAGI_STUB_BACKFILL": outcome,
        },
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "after the backfill section" in result.stdout
    assert "die: " not in result.stdout
    assert _lines(state / "backfill.argv") == BACKFILL_ARGV
    lines = result.stdout.splitlines()
    helper, words = BACKFILL_REPORTS[outcome]
    for word in words:
        assert [
            line for line in lines if line.startswith(f"{helper}: ") and word in line
        ]
    output = result.stdout + result.stderr
    if outcome != "complete":
        assert "Harness versions backfilled" not in output
    for unprinted in BACKFILL_UNPRINTED:
        assert unprinted not in output


def test_installer_extends_the_readiness_window_while_migrations_are_applying(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_HEALTH="after:20", FAGI_STUB_MIGRATIONS="climbing"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    applied = [
        int(match)
        for match in re.findall(
            r"migrations in progress \((\d+) migration attempts seen\)", stdout
        )
    ]
    assert applied == sorted(applied)
    assert len(applied) >= 5
    assert applied[-1] > applied[0]
    assert "Backend healthy at http://localhost:8000" in stdout
    assert "did not become fully ready" not in stdout + stderr
    assert _readiness_ticks(state) >= 20


def test_installer_reports_repeated_migration_attempts(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_HEALTH="after:20", FAGI_STUB_MIGRATIONS="retrying"
    )
    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        "migrations in progress (2 migration attempts seen), extending the readiness window"
        in stdout
    )
    assert "applied)" not in stdout + stderr


def test_installers_label_migration_progress_as_attempts() -> None:
    suffix = " migration attempts seen), extending the readiness window"
    assert "(${migrations_applied}" + suffix in _read(INSTALL_SH)
    powershell = _read(INSTALL_PS1)
    assert "($migrationsApplied" + suffix in powershell
    assert "applied), extending" not in powershell


def test_installer_gives_up_at_the_base_timeout_when_the_backend_stalls(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_HEALTH="down", FAGI_STUB_MIGRATIONS="none"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 1
    assert "still waiting on backend /health/ on port 8000" in stderr
    assert "extending the readiness window" not in stdout
    assert _readiness_ticks(state) <= 15


def test_installer_refuses_to_extend_the_window_for_an_unready_peer_service(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_HEALTH="ok",
        FAGI_STUB_MIGRATIONS="climbing",
        FAGI_STUB_KAFKA_HEALTH="starting",
    )

    code, stdout, stderr = _run_installer(
        script, environment, "--distributed", "--skip-user-creation"
    )

    assert code == 1
    assert "still waiting on property-catalog-kafka to report healthy" in stderr
    assert "backend /health/" not in stderr
    assert "extending the readiness window" not in stdout
    assert _readiness_ticks(state) <= 15


def test_installer_stops_extending_at_the_absolute_readiness_ceiling(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_HEALTH="down", FAGI_STUB_MIGRATIONS="climbing"
    )

    code, stdout, stderr = _run_installer(
        script, environment, "--skip-user-creation", timeout=300
    )

    assert code == 1
    assert "still waiting on backend /health/ on port 8000" in stderr
    assert "migrations in progress (50 migration attempts seen)" in stdout
    assert 40 <= _readiness_ticks(state) <= 70


def _env_values(repo: Path) -> dict[str, str]:
    values = {}
    for line in (repo / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    return values


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_a_standalone_install_runs_the_single_app_stack_without_recording_a_mode(
    tmp_path: Path,
) -> None:
    admin = {
        "CI": "1",
        "FAGI_ADMIN_EMAIL": "abhijai@futureagi.com",
        "FAGI_ADMIN_NAME": "Abhijai",
        "FAGI_ADMIN_PASSWORD": "correct-horse-battery",
    }
    script, environment, state = _installer_sandbox(tmp_path, **admin)

    code, stdout, stderr = _run_installer(script, environment)

    assert code == 0, stderr
    assert "Mode: Standalone (docker-compose.yml)" in stdout
    # Unset COMPOSE_FILE keeps docker-compose.override.yml auto-loading.
    assert "COMPOSE_FILE" not in _env_values(script.parents[1])
    # Every published image is pulled, so a failed pull never becomes a build.
    assert _lines(state / "pull.argv") == ["pull", "app", "clickhouse", "postgres"]
    assert not (state / "build.log").exists()
    # A short telemetry timeout: create_user waits for the registration.
    assert _lines(state / "create_user.argv")[:5] == [
        "exec",
        "-T",
        "-e",
        "FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS=2",
        "app",
    ]
    assert "App container stable" in stdout
    assert "Existing-data catalog backfill" not in stdout


def test_distributed_is_recorded_in_env_and_later_runs_stay_on_it(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(tmp_path, CI="1")
    repo = script.parents[1]
    (repo / "docker-compose.override.yml").write_text("services: {}\n")

    code, stdout, stderr = _run_installer(
        script, environment, "--distributed", "--skip-user-creation"
    )
    assert code == 0, stderr
    assert _env_values(repo)["COMPOSE_FILE"] == (
        "docker-compose.distributed.yml:docker-compose.override.yml"
    )
    # Only the standalone install's in-container Redis takes a password.
    assert "REDIS_PASSWORD" not in _env_values(repo)
    # fi-collector:local is built by `up --build`, never pulled.
    assert "fi-collector" not in _lines(state / "pull.argv")
    assert "backend" in _lines(state / "pull.argv")
    assert "Existing-data catalog backfill" in stdout

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")
    assert code == 0, stderr
    assert "Mode: Distributed" in stdout
    assert "Kafka healthy" in stdout


@pytest.mark.parametrize(
    "signal",
    [
        {"FAGI_STUB_VOLUMES": "futureagi_postgres-data futureagi_minio-data"},
        {"FAGI_STUB_VOLUMES": "futureagi_postgres-data futureagi_rabbitmq-data"},
        {"FAGI_STUB_SERVICES": "postgres worker"},
    ],
)
def test_an_existing_distributed_install_is_never_moved_to_standalone_silently(
    tmp_path: Path, signal: dict[str, str]
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path, CI="1", **signal)

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    # No ClickHouse container runs here: that is not a failure.
    assert "install failed" not in stdout + stderr
    assert "staying on the distributed stack" in stderr
    assert "Recorded COMPOSE_FILE=docker-compose.distributed.yml in .env" in stderr
    assert (
        _env_values(script.parents[1])["COMPOSE_FILE"]
        == "docker-compose.distributed.yml"
    )


def test_a_legacy_compose_file_setting_is_pointed_at_the_distributed_stack(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_VOLUMES="futureagi_postgres-data futureagi_peerdb-catalog-data",
    )
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE
        + "COMPOSE_FILE=docker-compose.yml:docker-compose.override.yml\n",
        encoding="utf-8",
    )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert "staying on the distributed stack" in stderr
    assert _env_values(repo)["COMPOSE_FILE"] == (
        "docker-compose.distributed.yml:docker-compose.override.yml"
    )


def test_wipe_volumes_resets_an_older_distributed_install_as_distributed(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_VOLUMES="futureagi_postgres-data futureagi_rabbitmq-data",
    )

    code, _, stderr = _run_installer(script, environment, "--wipe-volumes", "--no-up")

    assert code == 0, stderr
    values = _env_values(script.parents[1])
    assert values["COMPOSE_FILE"] == "docker-compose.distributed.yml"
    assert "--wipe-volumes resets it as a distributed stack" in stderr
    assert _lines(state / "compose_down.log") == ["down --remove-orphans"]
    assert _lines(state / "volume_rm.log") == [
        "futureagi_postgres-data futureagi_rabbitmq-data"
    ]
    # The wiped install starts over with secrets of its own.
    assert re.fullmatch(r"[0-9a-f]{64}", values["PG_PASSWORD"])


@pytest.mark.parametrize(
    "standalone_install",
    [
        {"FAGI_STUB_APP_CONTAINER": "1"},
        {"FAGI_STUB_VOLUMES": "futureagi_app-data futureagi_postgres-data"},
    ],
)
def test_distributed_refuses_to_move_an_existing_standalone_install(
    tmp_path: Path, standalone_install: dict[str, str]
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path, CI="1", **standalone_install)
    repo = script.parents[1]

    # --force does not reach past it: the data would be stranded.
    code, _, stderr = _run_installer(
        script, environment, "--distributed", "--force", "--no-up"
    )

    assert code == 1
    assert "already holds a standalone install" in stderr
    assert "./bin/uninstall --wipe-data and ./bin/install --distributed" in stderr
    assert "keeps your data" not in stderr
    # A refused switch leaves .env as it was.
    assert "COMPOSE_FILE" not in _env_values(repo)

    code, _, stderr = _run_installer(script, environment, "--no-up")
    assert code == 0, stderr
    assert "COMPOSE_FILE" not in _env_values(repo)


def test_a_mode_recorded_by_mistake_names_the_line_to_delete(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_VOLUMES="futureagi_app-data futureagi_postgres-data"
    )
    (script.parents[1] / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "COMPOSE_FILE=docker-compose.distributed.yml\n",
        encoding="utf-8",
    )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 1
    assert "already holds a standalone install" in stderr
    assert "delete the COMPOSE_FILE line from .env" in stderr


def test_distributed_with_wipe_volumes_replaces_a_standalone_install(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_APP_CONTAINER="1",
        FAGI_STUB_VOLUMES="futureagi_app-data futureagi_postgres-data",
    )

    code, _, stderr = _run_installer(
        script, environment, "--distributed", "--wipe-volumes", "--no-up"
    )

    assert code == 0, stderr
    assert (
        _env_values(script.parents[1])["COMPOSE_FILE"]
        == "docker-compose.distributed.yml"
    )
    assert _lines(state / "volume_rm.log") == [
        "futureagi_app-data futureagi_postgres-data"
    ]


def test_a_stray_standalone_app_next_to_an_older_distributed_install_is_named(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_APP_CONTAINER="1",
        FAGI_STUB_VOLUMES="futureagi_postgres-data futureagi_minio-data",
    )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 1
    assert "docker compose -f docker-compose.yml -p futureagi rm -sf app" in stderr
    # The data belongs to the distributed stack, so .env points plain compose at it.
    assert (
        _env_values(script.parents[1])["COMPOSE_FILE"]
        == "docker-compose.distributed.yml"
    )


DISTRIBUTED_VOLUMES = {
    "FAGI_STUB_VOLUMES": "futureagi_postgres-data futureagi_minio-data"
}
STANDALONE_VOLUMES = {"FAGI_STUB_VOLUMES": "futureagi_app-data futureagi_postgres-data"}


@pytest.mark.parametrize(
    ("shell_compose_file", "args", "project", "env_line", "hint"),
    [
        pytest.param(
            "docker-compose.yml",
            (),
            DISTRIBUTED_VOLUMES,
            "",
            "set COMPOSE_FILE=docker-compose.distributed.yml instead",
            id="existing-distributed-install",
        ),
        pytest.param(
            "docker-compose.yml:docker-compose.override.yml",
            ("--distributed",),
            {},
            "",
            "set COMPOSE_FILE=docker-compose.distributed.yml:docker-compose.override.yml instead",
            id="distributed-requested",
        ),
        pytest.param(
            "docker-compose.yml",
            (),
            {},
            "COMPOSE_FILE=docker-compose.distributed.yml\n",
            "set COMPOSE_FILE=docker-compose.distributed.yml instead",
            id="distributed-recorded",
        ),
        pytest.param(
            "docker-compose.distributed.yml",
            (),
            STANDALONE_VOLUMES,
            "",
            None,
            id="existing-standalone-install",
        ),
        pytest.param(
            "docker-compose.distributed.yml",
            (),
            {},
            "",
            "For the distributed stack, run ./bin/install --distributed.",
            id="fresh-project",
        ),
        pytest.param(
            "docker-compose.yml",
            ("--wipe-volumes",),
            DISTRIBUTED_VOLUMES,
            "",
            "set COMPOSE_FILE=docker-compose.distributed.yml instead",
            id="wipe-volumes",
        ),
        # Both stacks merged: Standalone's app next to the Distributed services.
        pytest.param(
            "docker-compose.yml:docker-compose.distributed.yml",
            (),
            DISTRIBUTED_VOLUMES,
            "",
            None,
            id="both-stack-files",
        ),
        pytest.param(
            "docker-compose.override.yml", (), {}, "", None, id="no-stack-file"
        ),
        # Set but empty, Compose reads no file at all.
        pytest.param("", (), {}, "", None, id="empty"),
    ],
)
def test_a_compose_file_in_the_shell_for_another_stack_stops_before_anything_changes(
    tmp_path: Path,
    shell_compose_file: str,
    args: tuple[str, ...],
    project: dict[str, str],
    env_line: str,
    hint: str | None,
) -> None:
    """Compose reads COMPOSE_FILE from the shell over .env, so the installer
    would report and record one stack while its compose commands ran another."""
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", COMPOSE_FILE=shell_compose_file, **project
    )
    repo = script.parents[1]
    env_before = SANDBOX_ENV_EXAMPLE + env_line
    (repo / ".env").write_text(env_before, encoding="utf-8")

    code, stdout, stderr = _run_installer(
        script, environment, "--skip-user-creation", *args
    )

    assert code == 1
    assert f"COMPOSE_FILE={shell_compose_file} is set in your shell" in stderr
    assert "unset COMPOSE_FILE" in stderr
    # .env does not record --distributed yet, so the re-run has to repeat it.
    rerun = (
        "./bin/install --distributed" if "--distributed" in args else "./bin/install"
    )
    assert f"then re-run {rerun}." in stderr
    if hint:
        assert hint in stderr
    else:
        assert "instead." not in stderr
        assert "--distributed." not in stderr
    assert "Mode:" not in stdout
    # Nothing recorded, generated, wiped, pulled or started.
    assert _read(repo / ".env") == env_before
    assert not (state / "compose_down.log").exists()
    assert not (state / "volume_rm.log").exists()
    assert not (state / "pull.argv").exists()
    assert not (state / "compose_file_at_up").exists()


@pytest.mark.parametrize(
    ("args", "env_line"),
    [
        pytest.param(("--distributed",), "", id="distributed-requested"),
        pytest.param(
            (),
            "COMPOSE_FILE=docker-compose.distributed.yml\n",
            id="distributed-recorded",
        ),
    ],
)
def test_a_standalone_install_is_refused_distributed_before_the_shell_is_checked(
    tmp_path: Path, args: tuple[str, ...], env_line: str
) -> None:
    """Unsetting the shell's COMPOSE_FILE would not get past this refusal, and
    the shell's docker-compose.yml is the file that matches the data."""
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", COMPOSE_FILE="docker-compose.yml", **STANDALONE_VOLUMES
    )
    repo = script.parents[1]
    env_before = SANDBOX_ENV_EXAMPLE + env_line
    (repo / ".env").write_text(env_before, encoding="utf-8")

    code, _, stderr = _run_installer(script, environment, "--no-up", *args)

    assert code == 1
    assert "already holds a standalone install" in stderr
    assert ("delete the COMPOSE_FILE line from .env" in stderr) == bool(env_line)
    assert "is set in your shell" not in stderr
    assert _read(repo / ".env") == env_before


@pytest.mark.parametrize(
    ("shell_compose_file", "project", "mode", "recorded"),
    [
        pytest.param(
            "docker-compose.distributed.yml:docker-compose.override.yml",
            DISTRIBUTED_VOLUMES,
            "Mode: Distributed",
            "docker-compose.distributed.yml",
            id="distributed",
        ),
        pytest.param(
            "docker-compose.yml:docker-compose.override.yml",
            {},
            "Mode: Standalone",
            None,
            id="standalone",
        ),
    ],
)
def test_a_compose_file_in_the_shell_for_the_same_stack_keeps_its_other_files(
    tmp_path: Path,
    shell_compose_file: str,
    project: dict[str, str],
    mode: str,
    recorded: str | None,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", COMPOSE_FILE=shell_compose_file, **project
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert mode in stdout
    assert f"Compose uses COMPOSE_FILE={shell_compose_file} from your shell" in stdout
    # The stack starts from the shell's files, and .env still records the
    # stack for a shell without them.
    assert _lines(state / "compose_file_at_up") == [shell_compose_file]
    assert _env_values(script.parents[1]).get("COMPOSE_FILE") == recorded


def _power_shell_mode(
    tmp_path: Path, shell_compose_file: str, project: dict[str, str], distributed: bool
) -> subprocess.CompletedProcess[str]:
    """install.ps1's project-state and mode sections under pwsh, against a
    docker that knows only the project's volumes."""
    stub = tmp_path / "docker"
    stub.write_text(
        '#!/bin/bash\n[ "$1 $2" = "volume inspect" ] || exit 0\n'
        'case " $FAGI_STUB_VOLUMES " in *" $3 "*) exit 0 ;; esac\nexit 1\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    for compose in ("docker-compose.yml", "docker-compose.distributed.yml"):
        (tmp_path / compose).write_text("services: {}\n", encoding="utf-8")
    (tmp_path / ".env").write_text(SANDBOX_ENV_EXAMPLE, encoding="utf-8")
    installer = _read(INSTALL_PS1)
    script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version 3.0",
            f". '{INSTALL_LIB / 'env.ps1'}'; . '{INSTALL_LIB / 'secrets.ps1'}'",
            "function Invoke-Probe { param($Command) & $Command }",
            "function Die { param($m) Write-Output $m; exit 1 }",
            "function Warn { param($m) Write-Output $m }",
            "function Ok { param($m) Write-Output $m }",
            f"$Distributed = ${str(distributed).lower()}; $WipeVolumes = $false",
            _power_shell_section(installer, "this project's existing state"),
            _power_shell_section(installer, "mode"),
        ]
    )
    return subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "COMPOSE_FILE": shell_compose_file,
            **project,
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    ("shell_compose_file", "project", "distributed", "code", "output"),
    [
        pytest.param(
            "docker-compose.yml",
            DISTRIBUTED_VOLUMES,
            False,
            1,
            r"then re-run .\bin\install.ps1. To keep your other compose files, "
            "set COMPOSE_FILE=docker-compose.distributed.yml instead.",
            id="existing-distributed-install",
        ),
        pytest.param(
            "docker-compose.yml;docker-compose.override.yml",
            {},
            True,
            1,
            r"then re-run .\bin\install.ps1 -Distributed. To keep your other compose "
            "files, set COMPOSE_FILE=docker-compose.distributed.yml;"
            "docker-compose.override.yml instead.",
            id="distributed-requested",
        ),
        pytest.param(
            "docker-compose.distributed.yml",
            STANDALONE_VOLUMES,
            False,
            1,
            "chose the standalone stack",
            id="existing-standalone-install",
        ),
        pytest.param(
            "docker-compose.yml;docker-compose.distributed.yml",
            DISTRIBUTED_VOLUMES,
            False,
            1,
            "chose the distributed stack",
            id="both-stack-files",
        ),
        pytest.param("", {}, False, 1, "chose the standalone stack", id="empty"),
        pytest.param(
            "docker-compose.distributed.yml;docker-compose.override.yml",
            DISTRIBUTED_VOLUMES,
            False,
            0,
            "Mode: Distributed (COMPOSE_FILE=docker-compose.distributed.yml)",
            id="same-stack",
        ),
    ],
)
def test_power_shell_installer_checks_a_compose_file_in_the_shell(
    tmp_path: Path,
    shell_compose_file: str,
    project: dict[str, str],
    distributed: bool,
    code: int,
    output: str,
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")

    result = _power_shell_mode(tmp_path, shell_compose_file, project, distributed)

    assert result.returncode == code, result.stdout + result.stderr
    assert output in result.stdout
    if code:
        assert (
            f"COMPOSE_FILE={shell_compose_file} is set in your shell" in result.stdout
        )
        assert _read(tmp_path / ".env") == SANDBOX_ENV_EXAMPLE
    else:
        assert "from your shell, which selects the same stack" in result.stdout
        assert _env_values(tmp_path)["COMPOSE_FILE"] == "docker-compose.distributed.yml"


def test_power_shell_installer_refuses_a_standalone_install_distributed_before_the_shell_check(
    tmp_path: Path,
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")

    result = _power_shell_mode(
        tmp_path, "docker-compose.yml", STANDALONE_VOLUMES, distributed=True
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "already holds a standalone install" in result.stdout
    assert "is set in your shell" not in result.stdout
    assert _read(tmp_path / ".env") == SANDBOX_ENV_EXAMPLE


SECRET_KEYS = (
    "SECRET_KEY",
    "PG_PASSWORD",
    "MINIO_ROOT_PASSWORD",
    "AGENTCC_INTERNAL_API_KEY",
    "AGENTCC_ADMIN_TOKEN",
    "CH_PASSWORD",
    "REDIS_PASSWORD",
)


def test_a_fresh_install_generates_every_secret_and_a_rerun_keeps_them(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    repo = script.parents[1]
    # The shipped example carries a placeholder and an empty gateway key.
    (repo / ".env.example").write_text(
        SANDBOX_ENV_EXAMPLE
        + "MINIO_ROOT_PASSWORD=CHANGEME-set-by-bin-install\n"
        + "AGENTCC_INTERNAL_API_KEY=\n",
        encoding="utf-8",
    )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    first = _env_values(repo)
    for key in SECRET_KEYS:
        # Hex: safe inside the Redis and Postgres URLs built from them.
        assert re.fullmatch(r"[0-9a-f]{64}", first[key]), key
    assert len({first[key] for key in SECRET_KEYS}) == len(SECRET_KEYS)
    fernet_key = first["INTEGRATION_ENCRYPTION_KEY"]
    assert len(base64.urlsafe_b64decode(fernet_key)) == 32
    assert re.fullmatch(r"[0-9a-f]{64}", first["AGENTCC_WEBHOOK_SECRET"])
    assert "Generated SECRET_KEY" in stdout

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert _env_values(repo) == first
    assert "Generated" not in stdout


def test_a_fresh_install_gets_its_key_when_docker_words_a_missing_volume_otherwise(
    tmp_path: Path,
) -> None:
    # Another engine's answer for a volume that does not exist: the volume
    # list, which answers without it, settles that there is none.
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_INSPECT_ERROR="Error: volume futureagi_app-data not found",
    )
    repo = script.parents[1]

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    values = _env_values(repo)
    assert len(base64.urlsafe_b64decode(values["INTEGRATION_ENCRYPTION_KEY"])) == 32
    assert "Could not tell whether the volume" not in stdout + stderr


def test_a_fresh_install_withholds_its_key_when_docker_cannot_list_volumes(
    tmp_path: Path,
) -> None:
    # A daemon that answers neither the inspect nor the list may hide a key
    # the app keeps: no key is written, and the installer says why.
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_INSPECT_ERROR="Cannot connect to the Docker daemon. Is it running?",
        FAGI_STUB_VOLUME_LS="fail",
    )
    repo = script.parents[1]

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert "INTEGRATION_ENCRYPTION_KEY" not in _env_values(repo)
    assert (
        "Could not tell whether the volume futureagi_app-data exists" in stdout + stderr
    )


def test_an_existing_install_keeps_its_secrets_and_fills_only_stateless_keys(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_VOLUMES="futureagi_app-data futureagi_postgres-data",
    )
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "SECRET_KEY=kept-secret\nAGENTCC_ADMIN_TOKEN=\n",
        encoding="utf-8",
    )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    values = _env_values(repo)
    assert values["SECRET_KEY"] == "kept-secret"
    # Postgres keeps its first password in the volume, and the ClickHouse
    # this install runs has none: never generated here.
    for key in (
        "PG_PASSWORD",
        "MINIO_ROOT_PASSWORD",
        "AGENTCC_INTERNAL_API_KEY",
        "CH_PASSWORD",
    ):
        assert key not in values
    assert (
        "PG_PASSWORD MINIO_ROOT_PASSWORD AGENTCC_INTERNAL_API_KEY "
        "CH_PASSWORD still use the defaults published in this repository"
    ) in stderr
    # No state depends on these, so an existing install gets them too.
    assert re.fullmatch(r"[0-9a-f]{64}", values["REDIS_PASSWORD"])
    assert len(base64.urlsafe_b64decode(values["INTEGRATION_ENCRYPTION_KEY"])) == 32
    # Without it the app refuses the gateway's request logs.
    assert re.fullmatch(r"[0-9a-f]{64}", values["AGENTCC_WEBHOOK_SECRET"])
    # Without it the gateway refuses to start on the compose default, and
    # the API's admin endpoints refuse that default.
    assert re.fullmatch(r"[0-9a-f]{64}", values["AGENTCC_ADMIN_TOKEN"])
    # Without it the code executor refuses every request (OME-934).
    assert re.fullmatch(r"[0-9a-f]{64}", values["CODE_EXECUTOR_API_TOKEN"])
    # The app and the collector read it on every start, so it is filled on any
    # install (commit 187b12c80b) and is not one of the secrets this install
    # keeps: the warning about published defaults does not name it.
    assert re.fullmatch(r"[0-9a-f]{64}", values["FI_COLLECTOR_MEDIA_SECRET"])
    assert "FI_COLLECTOR_MEDIA_SECRET" not in stderr


@pytest.mark.parametrize(
    "configured, replaced",
    [
        pytest.param(
            "local-dev-only-admin-token-replace-me", True, id="compose-default"
        ),
        pytest.param("CHANGEME-set-by-bin-install", True, id="placeholder"),
        pytest.param("e" * 64, False, id="operator-chosen"),
    ],
)
def test_an_existing_install_replaces_only_an_empty_or_published_admin_token(
    tmp_path: Path, configured: str, replaced: bool
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_VOLUMES="futureagi_app-data futureagi_postgres-data",
    )
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + f"AGENTCC_ADMIN_TOKEN={configured}\n",
        encoding="utf-8",
    )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    token = _env_values(repo)["AGENTCC_ADMIN_TOKEN"]
    if replaced:
        assert re.fullmatch(r"[0-9a-f]{64}", token)
        assert "Generated AGENTCC_ADMIN_TOKEN" in stdout
    else:
        assert token == configured
        assert "Generated AGENTCC_ADMIN_TOKEN" not in stdout


CLICKHOUSE_BEFORE_CH_PASSWORD = (
    "PATH=/usr/bin CLICKHOUSE_SKIP_USER_SETUP=1 CLICKHOUSE_DB=default"
)
RUNNING_PASSWORD = "ch-running-4f2a"
DOT_ENV_PASSWORD = "ch-dot-env-9b1c"
SHELL_PASSWORD = "ch-shell-7d3e"


def _clickhouse_running(password: str) -> str:
    return f"{CLICKHOUSE_BEFORE_CH_PASSWORD} CLICKHOUSE_PASSWORD={password}"


# The clickhouse container's environment ("": no container), CH_PASSWORD in
# .env, the one exported in the shell, and whether the installer refuses.
CLICKHOUSE_PASSWORD_CASES = [
    pytest.param(
        CLICKHOUSE_BEFORE_CH_PASSWORD,
        DOT_ENV_PASSWORD,
        None,
        True,
        id="release-ignored-it",
    ),
    pytest.param(
        _clickhouse_running(""), DOT_ENV_PASSWORD, None, True, id="recreated-empty"
    ),
    pytest.param(
        _clickhouse_running(RUNNING_PASSWORD),
        DOT_ENV_PASSWORD,
        None,
        True,
        id="rotated",
    ),
    pytest.param(_clickhouse_running(RUNNING_PASSWORD), "", None, True, id="lost"),
    pytest.param(
        _clickhouse_running(RUNNING_PASSWORD),
        RUNNING_PASSWORD.upper(),
        None,
        True,
        id="differs-in-case",
    ),
    pytest.param(
        _clickhouse_running(DOT_ENV_PASSWORD), DOT_ENV_PASSWORD, None, False, id="same"
    ),
    pytest.param(CLICKHOUSE_BEFORE_CH_PASSWORD, "", None, False, id="both-empty"),
    # Compose takes the exported one over .env's.
    pytest.param(
        _clickhouse_running(SHELL_PASSWORD),
        DOT_ENV_PASSWORD,
        SHELL_PASSWORD,
        False,
        id="shell-same",
    ),
    pytest.param(
        _clickhouse_running(DOT_ENV_PASSWORD),
        DOT_ENV_PASSWORD,
        SHELL_PASSWORD,
        True,
        id="shell-differs",
    ),
    # No container to tell by (after `docker compose down`).
    pytest.param("", DOT_ENV_PASSWORD, None, False, id="no-container"),
]
CLICKHOUSE_PASSWORD_REFUSAL = (
    "Set CH_PASSWORD back to the password ClickHouse runs with"
)


def _no_password_in(output: str) -> None:
    for password in (RUNNING_PASSWORD, DOT_ENV_PASSWORD, SHELL_PASSWORD):
        assert password not in output
        assert password.upper() not in output


@pytest.mark.parametrize(
    ("container_env", "dot_env_password", "shell_password", "refused"),
    CLICKHOUSE_PASSWORD_CASES,
)
def test_a_clickhouse_password_never_changes_an_existing_install_silently(
    tmp_path: Path,
    container_env: str,
    dot_env_password: str,
    shell_password: str | None,
    refused: bool,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_VOLUMES="futureagi_app-data futureagi_postgres-data",
        FAGI_STUB_CLICKHOUSE_ENV=container_env,
    )
    if shell_password is not None:
        environment["CH_PASSWORD"] = shell_password
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + f"CH_PASSWORD={dot_env_password}\n", encoding="utf-8"
    )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == (1 if refused else 0), stderr
    assert (CLICKHOUSE_PASSWORD_REFUSAL in stderr) == refused
    _no_password_in(stdout + stderr)
    assert _env_values(repo)["CH_PASSWORD"] == dot_env_password
    if refused:
        code, _, stderr = _run_installer(script, environment, "--force", "--no-up")
        assert code == 0, stderr
        assert "(continuing: --force)" in stderr


def _power_shell_write_secrets(
    directory: Path, fresh: bool, container_env: str, shell_password: str | None = None
) -> subprocess.CompletedProcess[str]:
    script = "\n".join(
        [
            f". '{INSTALL_LIB / 'env.ps1'}'; . '{INSTALL_LIB / 'secrets.ps1'}'",
            "function Ok { param($m) Write-Output $m }",
            "function Warn { param($m) Write-Output $m }",
            'function Fail-Preflight { param($m) Write-Output "PREFLIGHT $m" }',
            "function Invoke-Probe { param($Command) & $Command }",
            f"$containerEnv = '{container_env}'",
            "function docker {",
            "  if ($args[0] -eq 'ps' -and $containerEnv) { 'cid-clickhouse' }",
            "  elseif ($args[0] -eq 'inspect') { $containerEnv -split ' ' }",
            "}",
            f"Write-Secrets ${str(fresh).lower()} $false 'futureagi'",
        ]
    )
    environment = {k: v for k, v in os.environ.items() if k != "CH_PASSWORD"}
    if shell_password is not None:
        environment["CH_PASSWORD"] = shell_password
    return subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        cwd=directory,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    ("fresh", "dot_env", "expected"),
    [
        (True, "", "Generated CH_PASSWORD"),
        (False, "", "CH_PASSWORD still use the defaults published"),
    ],
)
def test_power_shell_installer_writes_the_same_secrets(
    tmp_path: Path, fresh: bool, dot_env: str, expected: str
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text(dot_env, encoding="utf-8")

    result = _power_shell_write_secrets(tmp_path, fresh, "")

    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    values = _env_values(tmp_path)
    if fresh:
        # The keys bin/lib/secrets.sh generates, in the same format.
        for key in SECRET_KEYS:
            assert re.fullmatch(r"[0-9a-f]{64}", values[key]), key
    else:
        assert values.get("CH_PASSWORD", "") == ""


@pytest.mark.parametrize(
    ("list_exit", "generated"),
    [(0, True), (1, False)],
    ids=["volume-list-answers", "volume-list-fails"],
)
def test_power_shell_installer_reads_a_missing_volume_the_same_way(
    tmp_path: Path, list_exit: int, generated: bool
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text("", encoding="utf-8")
    # A docker that words a missing volume as another engine would, and
    # whose volume list answers (without the volume) or fails.
    script = "\n".join(
        [
            f". '{INSTALL_LIB / 'env.ps1'}'; . '{INSTALL_LIB / 'secrets.ps1'}'",
            # Write-Host, as bin/install.ps1 defines them: Write-Output inside
            # Sync-KeptIntegrationKey would become part of its return value.
            "function Ok { param($m) Write-Host $m }",
            "function Warn { param($m) Write-Host $m }",
            'function Fail-Preflight { param($m) Write-Output "PREFLIGHT $m" }',
            "function Invoke-Probe { param($Command) & $Command }",
            "function docker {",
            "  $global:LASTEXITCODE = 0",
            "  if ($args[0] -eq 'volume' -and $args[1] -eq 'inspect') {",
            "    $global:LASTEXITCODE = 1; 'Error: volume futureagi_app-data not found'",
            "  } elseif ($args[0] -eq 'volume' -and $args[1] -eq 'ls') {",
            f"    $global:LASTEXITCODE = {list_exit}",
            "  }",
            "}",
            "Write-Secrets $true $false 'futureagi'",
        ]
    )

    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert ("INTEGRATION_ENCRYPTION_KEY" in _env_values(tmp_path)) == generated
    assert ("Could not tell whether the volume" in result.stdout) == (not generated)


@pytest.mark.parametrize(
    ("container_env", "dot_env_password", "shell_password", "refused"),
    CLICKHOUSE_PASSWORD_CASES,
)
def test_power_shell_installer_compares_the_clickhouse_password_the_same_way(
    tmp_path: Path,
    container_env: str,
    dot_env_password: str,
    shell_password: str | None,
    refused: bool,
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text(
        f"CH_PASSWORD={dot_env_password}\n", encoding="utf-8"
    )

    result = _power_shell_write_secrets(tmp_path, False, container_env, shell_password)

    assert result.returncode == 0, result.stderr
    assert ("PREFLIGHT CH_PASSWORD differs" in result.stdout) == refused
    assert (CLICKHOUSE_PASSWORD_REFUSAL in result.stdout) == refused
    _no_password_in(result.stdout + result.stderr)
    assert _env_values(tmp_path)["CH_PASSWORD"] == dot_env_password


@pytest.mark.parametrize(
    ("args", "expected", "absent"),
    [
        (
            (),
            {
                "FRONTEND_PORT",
                "BACKEND_PORT",
                "FI_COLLECTOR_OTLP_PORT",
                "FI_COLLECTOR_OTLP_HTTP_PORT",
                "AGENTCC_GATEWAY_PORT",
                "MINIO_API_PORT",
            },
            {"PG_PORT", "REDIS_PORT", "TEMPORAL_PORT", "FI_COLLECTOR_ADMIN_PORT"},
        ),
        (
            ("--distributed",),
            {
                "PG_PORT",
                "PROPERTY_CATALOG_KAFKA_PORT",
                "FI_COLLECTOR_OTLP_PORT",
                "FI_COLLECTOR_OTLP_HTTP_PORT",
                "FI_COLLECTOR_ADMIN_PORT",
                "PEERDB_PORT",
            },
            {"PEERDB_UI_PORT"},
        ),
    ],
)
def test_installer_checks_the_host_ports_of_the_chosen_stack(
    tmp_path: Path, args: tuple[str, ...], expected: set[str], absent: set[str]
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")

    code, stdout, stderr = _run_installer(script, environment, *args, "--no-up")

    assert code == 0, stderr
    checked = set(re.findall(r"✓ +([A-Z_]+)=\d+ +free", stdout))
    assert expected <= checked
    assert not absent & checked
    if not args:
        assert checked == expected


def _published_ports(compose: Path, profile: str) -> set[str]:
    """VAR:DEFAULT of each host port the compose file publishes with only
    `profile` in COMPOSE_PROFILES ("": none).

    A host address may come first: 127.0.0.1, or a *_BIND variable whose
    default is 127.0.0.1. The installers check the port on every address,
    so the address does not change what they check."""
    published = set()
    for service in yaml.safe_load(_read(compose))["services"].values():
        if service.get("profiles") and profile not in service["profiles"]:
            continue
        for mapping in service.get("ports", []):
            # The API, PeerDB and Temporal ports bind ${..._BIND:-127.0.0.1}.
            found = re.fullmatch(
                r"(?:127\.0\.0\.1:|\$\{[A-Z_]+_BIND:-127\.0\.0\.1\}:)?"
                r"\$\{([A-Z_]+):-(\d+)\}:\d+",
                mapping,
            )
            assert found, (
                f"{compose.name}: a port the installers cannot check: {mapping}"
            )
            published.add(f"{found[1]}:{found[2]}")
    return published


def _setups_and_profiles() -> list[tuple[Path, bool, str]]:
    return [
        (compose, compose == COMPOSE_FILE, profile)
        for compose in (STANDALONE_COMPOSE_FILE, COMPOSE_FILE)
        for profile in [
            "",
            *sorted(
                {
                    name
                    for service in yaml.safe_load(_read(compose))["services"].values()
                    for name in service.get("profiles", [])
                }
            ),
        ]
    ]


@pytest.mark.parametrize(
    ("compose", "distributed", "profile"),
    _setups_and_profiles(),
    ids=lambda value: value.name if isinstance(value, Path) else str(value),
)
def test_the_installers_check_every_port_the_compose_file_publishes(
    compose: Path, distributed: bool, profile: str
) -> None:
    expected = _published_ports(compose, profile)
    assert expected

    shell = subprocess.run(
        ["bash", "-c", '. bin/lib/ports.sh; stack_ports "$1" "$2"', "-"]
        + [str(int(distributed)), profile],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert set(shell.stdout.split()) == expected

    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    powershell = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-Command",
            f". '{INSTALL_LIB / 'ports.ps1'}'; "
            f"$ports = Get-StackPorts ${str(distributed).lower()} @('{profile}'); "
            '$ports.Keys | ForEach-Object { "${_}:$($ports[$_])" }',
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert powershell.returncode == 0, powershell.stderr
    assert set(powershell.stdout.split()) == expected


def test_from_source_builds_every_image_in_order_and_never_pulls_them(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(tmp_path, CI="1")

    code, stdout, stderr = _run_installer(
        script, environment, "--from-source", "--skip-user-creation"
    )

    assert code == 0, stderr
    builds = _lines(state / "build.log")
    assert builds[:4] == [
        "build -t futureagi/future-agi:local -f futureagi/Dockerfile.oss "
        "--build-arg IMAGE_VARIANT=slim futureagi",
        # The Skills trace UI and the Insights hub stay off unless a local
        # builder opts in.
        "build -t futureagi/frontend:local --build-arg VITE_SKILL_TRACES=off "
        "--build-arg VITE_INSIGHTS_HUB=off frontend",
        "build -t futureagi/fi-collector:local fi-collector",
        "build -t futureagi/agentcc-gateway:local agentcc-gateway",
    ]
    assert builds[4].startswith(
        "build -t futureagi/standalone:local -f deploy/standalone/Dockerfile"
    )
    for arg in (
        "BACKEND_IMAGE=futureagi/future-agi:local",
        "FRONTEND_IMAGE=futureagi/frontend:local",
        "FI_COLLECTOR_IMAGE=futureagi/fi-collector:local",
        "AGENTCC_GATEWAY_IMAGE=futureagi/agentcc-gateway:local",
    ):
        assert f"--build-arg {arg}" in builds[4]
    # The code-evaluation sandbox: a published executor of another release
    # cannot start under this checkout's non-root, read-only settings.
    assert builds[5:] == [EXECUTOR_BUILD]
    values = _env_values(script.parents[1])
    assert values["FUTURE_AGI_VERSION"] == "local"
    assert values["CODE_EXECUTOR_VERSION"] == "local"
    assert _lines(state / "pull.argv") == ["pull", "clickhouse", "postgres"]


def test_from_source_builds_an_unpublished_executor_base_first(tmp_path: Path) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_MISSING_IMAGES=SANDBOX_EXECUTOR_BASE,
        FAGI_STUB_MANIFEST="missing",
    )

    code, _, stderr = _run_installer(
        script, environment, "--from-source", "--skip-user-creation"
    )

    assert code == 0, stderr
    builds = _lines(state / "build.log")
    assert builds[-2:] == [
        f"build -t {SANDBOX_EXECUTOR_BASE} -f futureagi/code-executor/Dockerfile.base futureagi/code-executor",
        EXECUTOR_BUILD,
    ]


def test_from_source_reuses_an_executor_base_already_on_the_host(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_MANIFEST="missing"
    )

    code, _, stderr = _run_installer(
        script, environment, "--from-source", "--skip-user-creation"
    )

    assert code == 0, stderr
    builds = _lines(state / "build.log")
    assert not any("code-executor-base" in build for build in builds)
    assert builds[-1] == EXECUTOR_BUILD


def test_distributed_from_source_tags_its_own_images_local(tmp_path: Path) -> None:
    script, environment, state = _installer_sandbox(tmp_path, CI="1")

    code, _, stderr = _run_installer(
        script, environment, "--distributed", "--from-source", "--skip-user-creation"
    )

    assert code == 0, stderr
    builds = _lines(state / "build.log")
    assert len(builds) == 5
    assert builds[4] == EXECUTOR_BUILD
    assert not any("standalone" in build for build in builds)
    # The standard backend variant, as the published futureagi/future-agi.
    assert builds[0] == (
        "build -t futureagi/future-agi:local -f futureagi/Dockerfile.oss futureagi"
    )
    values = _env_values(script.parents[1])
    for key in (
        "FUTURE_AGI_VERSION",
        "FRONTEND_VERSION",
        "AGENTCC_GATEWAY_VERSION",
        "FI_COLLECTOR_VERSION",
        "CODE_EXECUTOR_VERSION",
    ):
        assert values[key] == "local"
    assert _lines(state / "pull.argv") == ["pull", "--ignore-buildable", "postgres"]


def test_a_local_tag_without_its_image_points_at_from_source(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_MISSING_IMAGES="futureagi/standalone:local"
    )
    (script.parents[1] / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "FUTURE_AGI_VERSION=local\n", encoding="utf-8"
    )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 1
    assert "futureagi/standalone:local is not built yet" in stderr
    assert "--from-source" in stderr


def test_both_installers_build_the_code_executor_from_source() -> None:
    """Static pin, as pwsh is not on every host; the test below runs it."""
    powershell = _read(INSTALL_PS1)
    from_source = _power_shell_section(powershell, "build from source (-FromSource)")
    assert "Build-LocalCodeExecutor" in from_source
    assert "Set-EnvValue 'CODE_EXECUTOR_VERSION' 'local'" in from_source
    assert "function Build-LocalCodeExecutor {" in _read(
        INSTALL_LIB / "build-local.ps1"
    )
    # A local tag without its image names the executor's setting too.
    for installer in (_read(INSTALL_SH), powershell):
        assert "CODE_EXECUTOR_VERSION for the code executor" in installer


@pytest.mark.parametrize(
    ("stub_env", "builds"),
    [
        pytest.param({}, [EXECUTOR_BUILD], id="base-on-the-host"),
        pytest.param(
            {
                "FAGI_STUB_MISSING_IMAGES": SANDBOX_EXECUTOR_BASE,
                "FAGI_STUB_MANIFEST": "missing",
            },
            [
                f"build -t {SANDBOX_EXECUTOR_BASE} -f futureagi/code-executor/Dockerfile.base futureagi/code-executor",
                EXECUTOR_BUILD,
            ],
            id="unpublished-base",
        ),
        pytest.param(
            {"FAGI_STUB_MANIFEST": "missing"},
            [EXECUTOR_BUILD],
            id="unpublished-base-on-the-host",
        ),
        pytest.param(
            {"FAGI_STUB_MISSING_IMAGES": SANDBOX_EXECUTOR_BASE},
            [EXECUTOR_BUILD],
            id="published-base",
        ),
    ],
)
def test_power_shell_from_source_builds_the_code_executor(
    tmp_path: Path, stub_env: dict[str, str], builds: list[str]
) -> None:
    """As ./bin/install --from-source: a published executor of another release
    cannot start under this checkout's non-root, read-only settings, and every
    code evaluation would fail."""
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")

    result, repo, state = TestInstallersKeepAPinnedCollector._power_shell_pull_and_up(
        tmp_path, "", True, **stub_env
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Containers started" in result.stdout
    assert _lines(state / "build.log") == builds
    values = _env_values(repo)
    assert values["FUTURE_AGI_VERSION"] == "local"
    assert values["CODE_EXECUTOR_VERSION"] == "local"
    assert (
        "FUTURE_AGI_VERSION=local and CODE_EXECUTOR_VERSION=local written to .env"
        in result.stdout
    )


def test_placeholders_next_to_existing_volumes_are_never_replaced(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_VOLUMES="futureagi_app-data futureagi_postgres-data"
    )
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "MINIO_ROOT_PASSWORD=CHANGEME-set-by-bin-install\n",
        encoding="utf-8",
    )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert "Non-interactive mode: leaving .env as it is." in stderr
    values = _env_values(repo)
    assert values["MINIO_ROOT_PASSWORD"] == "CHANGEME-set-by-bin-install"
    assert "PG_PASSWORD" not in values


def test_a_project_name_exported_in_the_shell_wins_over_env(tmp_path: Path) -> None:
    """As in Compose, which the installer's compose commands run under: the
    installer inspects that project's volumes, not .env's."""
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        COMPOSE_PROJECT_NAME="custom",
        FAGI_STUB_VOLUMES="custom_app-data custom_postgres-data",
    )
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "COMPOSE_PROJECT_NAME=futureagi\n", encoding="utf-8"
    )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    # An existing install: its secrets are never generated.
    assert "PG_PASSWORD" not in _env_values(repo)
    assert "still use the defaults published in this repository" in stderr


def test_power_shell_installer_takes_the_project_name_exported_in_the_shell(
    tmp_path: Path,
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    stub = tmp_path / "docker"
    stub.write_text(
        '#!/bin/bash\n[ "$1 $2" = "volume inspect" ] || exit 1\n'
        'case " $FAGI_STUB_VOLUMES " in *" $3 "*) exit 0 ;; esac\nexit 1\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    (tmp_path / ".env").write_text("COMPOSE_PROJECT_NAME=futureagi\n", encoding="utf-8")
    script = "\n".join(
        [
            f". '{INSTALL_LIB / 'env.ps1'}'; . '{INSTALL_LIB / 'secrets.ps1'}'",
            "function Invoke-Probe { param($Command) & $Command }",
            "function Die { param($m) throw $m }",
            "$WipeVolumes = $false",
            _power_shell_section(_read(INSTALL_PS1), "this project's existing state"),
            "Write-Output $projectName; $existingVolumes",
        ]
    )

    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "COMPOSE_PROJECT_NAME": "custom",
            "FAGI_STUB_VOLUMES": "custom_app-data custom_postgres-data",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [
        "custom",
        "custom_app-data",
        "custom_postgres-data",
    ]


def test_a_new_instance_next_to_existing_volumes_gets_fresh_secrets(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_VOLUMES="futureagi_app-data futureagi_postgres-data"
    )
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "MINIO_ROOT_PASSWORD=CHANGEME-set-by-bin-install\n",
        encoding="utf-8",
    )

    code, stdout, stderr = _run_installer(
        script, environment, "--new-instance", "--no-up"
    )

    assert code == 0, stderr
    values = _env_values(repo)
    assert values["COMPOSE_PROJECT_NAME"] == "futureagi-2"
    assert "COMPOSE_FILE" not in values
    for key in SECRET_KEYS:
        assert re.fullmatch(r"[0-9a-f]{64}", values[key]), key


@pytest.mark.parametrize(
    ("args", "vm", "message"),
    [
        ((), "1960 2 aarch64", "The standalone install needs at least 3 GB"),
        (
            ("--distributed",),
            "3900 4 x86_64",
            "The distributed stack needs at least 6 GB",
        ),
    ],
)
def test_an_undersized_docker_vm_fails_preflight_with_the_fix(
    tmp_path: Path, args: tuple[str, ...], vm: str, message: str
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_VM=vm, FAGI_STUB_CONTEXT="colima"
    )
    repo = script.parents[1]

    code, _, stderr = _run_installer(script, environment, *args, "--skip-user-creation")

    assert code == 1
    assert message in stderr
    assert "colima stop && colima start --cpu" in stderr
    if args:
        assert "./bin/install without --distributed" in stderr
        # A refused fresh --distributed is not recorded.
        assert "COMPOSE_FILE" not in _env_values(repo)

    code, _, stderr = _run_installer(
        script, environment, *args, "--force", "--skip-user-creation"
    )
    assert code == 0, stderr
    assert "(continuing: --force)" in stderr
    if args:
        assert _env_values(repo)["COMPOSE_FILE"] == "docker-compose.distributed.yml"


def test_distributed_on_an_8_gb_docker_vm_only_warns(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_VM="7960 4 x86_64", FAGI_STUB_IMAGE_ARCH="amd64"
    )

    code, _, stderr = _run_installer(
        script, environment, "--distributed", "--skip-user-creation"
    )

    assert code == 0, stderr
    assert "Docker has 7960 MB of memory; 12 GB is recommended" in stderr


def test_an_existing_distributed_install_is_never_blocked_by_the_memory_check(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_VM="3900 4 aarch64",
        FAGI_STUB_VOLUMES="futureagi_postgres-data futureagi_minio-data",
    )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "The distributed stack needs at least 6 GB" in stderr
    assert "this project already holds a distributed install" in stderr
    assert "without --distributed" not in stderr
    assert "(continuing: --force)" not in stderr


def test_an_upgrade_names_the_retired_rabbitmq_container(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_STUB_VOLUMES="futureagi_postgres-data futureagi_rabbitmq-data",
        FAGI_STUB_SERVICES="backend postgres rabbitmq worker",
    )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "RabbitMQ is no longer part of the distributed stack" in stderr
    assert "docker compose up -d --remove-orphans" in stderr
    assert "docker volume rm futureagi_rabbitmq-data" in stderr


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ("missing", "Docker Hub has no futureagi/standalone:latest"),
        ("found", "Docker Hub's pull rate limit"),
    ],
)
def test_a_failed_pull_names_the_likely_cause(
    tmp_path: Path, manifest: str, expected: str
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_PULL="fail", FAGI_STUB_MANIFEST=manifest
    )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 1
    assert expected in stderr
    assert ("./bin/install --from-source" in stderr) == (manifest == "missing")


def test_a_sandbox_profile_in_the_shell_asks_for_nothing(tmp_path: Path) -> None:
    """The code executor starts with the stack whatever COMPOSE_PROFILES says, so
    a `sandbox` entry in the shell and not in .env changes nothing to warn about."""
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", COMPOSE_PROFILES="ml,sandbox"
    )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert "COMPOSE_PROFILES=sandbox" not in stderr


def test_neither_installer_tells_people_to_set_the_sandbox_profile() -> None:
    for installer in (INSTALL_SH, INSTALL_PS1):
        text = installer.read_text(encoding="utf-8")
        assert "COMPOSE_PROFILES=sandbox is set in your shell" not in text, installer
        assert "sandbox profile" not in text, installer


SANDBOX_PROFILE_SOURCE = "deploy/apparmor/fa-code-executor"
SANDBOX_PROFILE_COMMAND = "sudo bash bin/lib/sandbox-profile.sh"
SANDBOX_PROFILE_EXPLANATION = (
    "  Install the code sandbox security profile fa-code-executor as"
)


def _profile_target(environment: dict[str, str]) -> str:
    return f"{environment['SANDBOX_APPARMOR_D']}/fa-code-executor"


def _profile_install_args(environment: dict[str, str]) -> str:
    """The arguments of the install step, as sudo or the stub install gets them:
    install reads the source the installer's shell opened (/dev/stdin), never
    the source path."""
    return f"-m0644 -o root -g root /dev/stdin {_profile_target(environment)}.new"


def _profile_install_shown(environment: dict[str, str]) -> str:
    """The install step as the installer prints it: its stdin is the source."""
    return f"{_profile_install_args(environment)} < {SANDBOX_PROFILE_SOURCE}"


def _profile_mv_args(environment: dict[str, str]) -> str:
    """The arguments of the rename that puts the checked copy in place."""
    target = _profile_target(environment)
    return f"-f -- {target}.new {target}"


def _profile_load_args(environment: dict[str, str]) -> str:
    return f"-r -W {_profile_target(environment)}"


def _profile_loaded(environment: dict[str, str]) -> str:
    return (
        f"Code sandbox security profile fa-code-executor loaded from"
        f" {_profile_target(environment)}; the kernel lists it in enforce mode"
    )


def _sandbox_profile_sandbox(
    tmp_path: Path, **stub_env: str
) -> tuple[Path, dict[str, str], Path]:
    """An installer sandbox on a Linux host with AppArmor enabled, run by a user
    that is not root, with the stub sudo, install and apparmor_parser on PATH."""
    stub_env = {"FAGI_STUB_UNAME": "Linux", "FAGI_STUB_UID": "1000", **stub_env}
    script, environment, state = _installer_sandbox(tmp_path, **stub_env)
    Path(environment["SANDBOX_APPARMOR_ENABLED"]).write_text("Y\n", encoding="utf-8")
    Path(environment["SANDBOX_APPARMOR_D"]).mkdir()
    return script, environment, state


def _assert_nothing_privileged_ran(state: Path, environment: dict[str, str]) -> None:
    for record in ("sudo.argv", "install.argv", "mv.argv", "apparmor_parser.argv"):
        assert not (state / record).exists(), record
    assert not Path(_profile_target(environment)).exists()
    assert not Path(f"{_profile_target(environment)}.new").exists()


def _sandbox_profile_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if "sandbox security profile" in line]


def _host_path_without(tmp_path: Path, *tools: str) -> str:
    """This host's /usr/bin and /bin as one directory without TOOLS in it: a host
    that merges sbin into bin keeps its real apparmor_parser there."""
    host = tmp_path / "host-bin"
    host.mkdir()
    for directory in (Path("/usr/bin"), Path("/bin")):
        for tool in directory.iterdir():
            link = host / tool.name
            if tool.name not in tools and not os.path.lexists(link):
                link.symlink_to(tool)
    return str(host)


# With AppArmor enabled, the install verifies the profile, installs it under
# SANDBOX_APPARMOR_D, checks the copy and loads that copy through sudo before
# the preflight checks it (sudo -n: a CI run cannot answer a password prompt).
def test_with_apparmor_enabled_the_install_loads_the_sandbox_profile_through_sudo(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    # A policy list without the profile: the preflight would stop the install
    # had the step not loaded it first.
    Path(environment["SANDBOX_APPARMOR_POLICY"]).mkdir()
    target = _profile_target(environment)

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "==> Code sandbox security profile" in stdout
    assert SANDBOX_PROFILE_EXPLANATION in stdout
    assert (
        f"  Running: sudo install {_profile_install_shown(environment)}" in stdout
    )
    assert f"  Running: sudo mv -f {target}.new {target}" in stdout
    assert f"  Running: sudo apparmor_parser {_profile_load_args(environment)}" in stdout
    assert _profile_loaded(environment) in stdout
    assert _lines(state / "sudo.argv") == [
        f"-n install {_profile_install_args(environment)}",
        f"-n mv {_profile_mv_args(environment)}",
        f"-n apparmor_parser {_profile_load_args(environment)}",
    ]
    assert _lines(state / "install.argv") == [_profile_install_args(environment)]
    assert _lines(state / "mv.argv") == [_profile_mv_args(environment)]
    assert _lines(state / "apparmor_parser.argv") == [
        _profile_load_args(environment)
    ]
    assert Path(target).is_file()
    assert not Path(f"{target}.new").exists()
    assert "which this host has not loaded" not in stderr
    assert "Could not load the code sandbox security profile" not in stderr


# The installed copy is the shipped file byte for byte, mode 0644, at
# $SANDBOX_APPARMOR_D/fa-code-executor, and the parser loads THAT path (so the
# apparmor service loads the same file at boot), not the checkout's.
def test_the_sandbox_profile_is_installed_as_an_identical_0644_copy_and_that_copy_is_loaded(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    target = Path(_profile_target(environment))

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert target.parent == Path(environment["SANDBOX_APPARMOR_D"])
    assert target.read_bytes() == (ROOT / SANDBOX_PROFILE_SOURCE).read_bytes()
    assert (target.stat().st_mode & 0o777) == 0o644
    loaded = _lines(state / "apparmor_parser.argv")
    assert loaded == [f"-r -W {target}"]
    assert SANDBOX_PROFILE_SOURCE not in loaded[0]
    # Only the profile itself was written under the AppArmor directory.
    assert sorted(path.name for path in target.parent.iterdir()) == [
        "fa-code-executor"
    ]


# A run at a terminal lets sudo ask for the password: no -n on either step.
def test_an_interactive_install_lets_sudo_ask_for_its_password_to_load_the_sandbox_profile(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path)

    # A blank email skips the account; "n" declines the automatic-update opt-in.
    code, stdout, stderr = _run_installer(
        script, environment, typed=b"\nn\n", timeout=120
    )

    assert code == 0, stderr
    assert _profile_loaded(environment) in stdout
    assert _lines(state / "sudo.argv") == [
        f"install {_profile_install_args(environment)}",
        f"mv {_profile_mv_args(environment)}",
        f"apparmor_parser {_profile_load_args(environment)}",
    ]
    assert _lines(state / "install.argv") == [_profile_install_args(environment)]
    assert _lines(state / "apparmor_parser.argv") == [
        _profile_load_args(environment)
    ]


# A second install reinstalls the same copy and reloads it (-r replaces the
# loaded profile) with no error.
def test_a_second_install_reloads_the_sandbox_profile_without_an_error(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")

    runs = [
        _run_installer(script, environment, "--skip-user-creation") for _ in range(2)
    ]

    for code, stdout, stderr in runs:
        assert code == 0, stderr
        assert _profile_loaded(environment) in stdout
        assert "Could not load the code sandbox security profile" not in stderr
    assert _lines(state / "sudo.argv") == [
        f"-n install {_profile_install_args(environment)}",
        f"-n mv {_profile_mv_args(environment)}",
        f"-n apparmor_parser {_profile_load_args(environment)}",
    ] * 2
    assert _lines(state / "install.argv") == [_profile_install_args(environment)] * 2
    assert _lines(state / "apparmor_parser.argv") == [
        _profile_load_args(environment)
    ] * 2


# As root the install runs install and apparmor_parser itself (the parser found
# in the sbin directories when PATH does not hold it), and never sudo.
def test_as_root_the_install_runs_install_and_apparmor_parser_itself(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(
        tmp_path, CI="1", FAGI_STUB_UID="0"
    )
    stubs = Path(environment["PATH"].split(":")[0])
    (stubs / "apparmor_parser").rename(
        Path(environment["SANDBOX_APPARMOR_SBIN"]) / "apparmor_parser"
    )
    environment["PATH"] = f"{stubs}:{_host_path_without(tmp_path, 'apparmor_parser')}"

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert f"  Running: install {_profile_install_shown(environment)}" in stdout
    assert f"  Running: apparmor_parser {_profile_load_args(environment)}" in stdout
    assert _profile_loaded(environment) in stdout
    assert _lines(state / "install.argv") == [_profile_install_args(environment)]
    assert _lines(state / "apparmor_parser.argv") == [
        _profile_load_args(environment)
    ]
    assert not (state / "sudo.argv").exists()


# --skip-sandbox-profile and SKIP_SANDBOX_PROFILE=1 load nothing and name the
# command that loads it later.
@pytest.mark.parametrize(
    ("args", "stub_env"),
    [
        (("--skip-sandbox-profile",), {}),
        ((), {"SKIP_SANDBOX_PROFILE": "1"}),
    ],
    ids=["flag", "environment"],
)
def test_skipping_the_sandbox_profile_loads_nothing_and_names_the_command(
    tmp_path: Path, args: tuple[str, ...], stub_env: dict[str, str]
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1", **stub_env)

    code, stdout, stderr = _run_installer(
        script, environment, *args, "--skip-user-creation"
    )

    assert code == 0, stderr
    assert (
        "Skipped loading the code sandbox security profile fa-code-executor"
        " (--skip-sandbox-profile)." in stderr
    )
    assert "Docker cannot start the code executor" in stderr
    assert (
        f"Load it later with: {SANDBOX_PROFILE_COMMAND} (or re-run ./bin/install)"
        in stderr
    )
    assert SANDBOX_PROFILE_EXPLANATION not in stdout
    _assert_nothing_privileged_ran(state, environment)


# A skipped profile this host visibly has not loaded still stops the install
# at the preflight, which names the fix, unless --force.
def test_a_skipped_sandbox_profile_the_host_has_not_loaded_still_stops_the_install(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    Path(environment["SANDBOX_APPARMOR_POLICY"]).mkdir()

    code, _, stderr = _run_installer(
        script, environment, "--skip-sandbox-profile", "--skip-user-creation"
    )

    assert code == 1
    assert (
        "the AppArmor profile fa-code-executor (CODE_EXECUTOR_APPARMOR_PROFILE,"
        " default fa-code-executor), which this host has not loaded" in stderr
    )
    _assert_nothing_privileged_ran(state, environment)

    code, _, stderr = _run_installer(
        script,
        environment,
        "--skip-sandbox-profile",
        "--force",
        "--skip-user-creation",
    )
    assert code == 0, stderr
    assert "(continuing: --force)" in stderr
    _assert_nothing_privileged_ran(state, environment)


# The only profile the install loads is the enforcing fa-code-executor: set to
# run under the relaxed profile, or unconfined, it loads nothing.
@pytest.mark.parametrize("profile", ["fa-code-executor-relaxed", "unconfined"])
def test_the_install_never_loads_another_sandbox_profile(
    tmp_path: Path, profile: str
) -> None:
    script, environment, state = _sandbox_profile_sandbox(
        tmp_path, CI="1", CODE_EXECUTOR_APPARMOR_PROFILE=profile
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        f"  The code executor is set to run under {profile}"
        " (CODE_EXECUTOR_APPARMOR_PROFILE), so this step loads nothing; see"
        " INSTALLATION.md › Code evals and the sandbox" in stdout.splitlines()
    )
    _assert_nothing_privileged_ran(state, environment)


# Without AppArmor (no enabled flag, or it reads N) the install says in one
# line that the profile is not needed, loads nothing and completes.
@pytest.mark.parametrize("enabled", [None, "N\n"], ids=["missing", "disabled"])
def test_without_apparmor_the_install_loads_no_sandbox_profile(
    tmp_path: Path, enabled: str | None
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_UNAME="Linux", FAGI_STUB_UID="1000"
    )
    if enabled is not None:
        Path(environment["SANDBOX_APPARMOR_ENABLED"]).write_text(
            enabled, encoding="utf-8"
        )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert _sandbox_profile_lines(stdout) == [
        "==> Code sandbox security profile",
        "  ✓ Code sandbox security profile: not needed, AppArmor is not enabled on this host",
    ]
    assert _sandbox_profile_lines(stderr) == []
    _assert_nothing_privileged_ran(state, environment)
    assert not Path(environment["SANDBOX_APPARMOR_D"]).exists()


# Off Linux there is no AppArmor to load into: one line, nothing loaded. (Not
# Darwin here: the installer's macOS paths expect macOS's own tools.)
def test_off_linux_the_install_loads_no_sandbox_profile(tmp_path: Path) -> None:
    script, environment, state = _sandbox_profile_sandbox(
        tmp_path, CI="1", FAGI_STUB_UNAME="FreeBSD"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert _sandbox_profile_lines(stdout) == [
        "==> Code sandbox security profile",
        "  ✓ Code sandbox security profile: not needed on FreeBSD (AppArmor is"
        " Linux-only; Docker runs the code sandbox in its own VM)",
    ]
    assert _sandbox_profile_lines(stderr) == []
    _assert_nothing_privileged_ran(state, environment)


# A parser that fails to load the profile is warned about with its exit code,
# the command and the steps to run by hand, and the install still completes.
def test_a_failed_sandbox_profile_load_warns_with_the_command_and_the_install_continues(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(
        tmp_path, CI="1", FAGI_STUB_APPARMOR_PARSER="fail"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        "Could not load the code sandbox security profile fa-code-executor (exit 4)."
        " Code evaluations will not run until it is loaded:"
        f" {SANDBOX_PROFILE_COMMAND} (or re-run ./bin/install)" in stderr
    )
    assert (
        f"Run by hand, from {os.path.realpath(script.parents[1])}:" in stderr
    )
    assert (
        f"  !     sudo install {_profile_install_shown(environment)}"
        in stderr.splitlines()
    )
    assert (
        f"  !     sudo mv {_profile_mv_args(environment)}".replace(" -- ", " ")
        in stderr.splitlines()
    )
    assert (
        f"  !     sudo apparmor_parser {_profile_load_args(environment)}"
        in stderr.splitlines()
    )
    assert _profile_loaded(environment) not in stdout
    assert _lines(state / "sudo.argv") == [
        f"-n install {_profile_install_args(environment)}",
        f"-n mv {_profile_mv_args(environment)}",
        f"-n apparmor_parser {_profile_load_args(environment)}",
    ]


# sudo -n refused the install step (no passwordless sudo): the parser is never
# run, the exit code is named, and the by-hand steps are printed.
def test_a_sudo_that_cannot_install_the_sandbox_profile_prints_the_steps_to_run_by_hand(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(
        tmp_path, CI="1", FAGI_STUB_INSTALL="fail"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "Could not load the code sandbox security profile fa-code-executor (exit 1)." in stderr
    assert (
        f"Run by hand, from {os.path.realpath(script.parents[1])}:" in stderr
    )
    assert (
        f"  !     sudo install {_profile_install_shown(environment)}"
        in stderr.splitlines()
    )
    assert (
        f"  !     sudo apparmor_parser {_profile_load_args(environment)}"
        in stderr.splitlines()
    )
    assert _profile_loaded(environment) not in stdout
    assert _lines(state / "sudo.argv") == [
        f"-n install {_profile_install_args(environment)}"
    ]
    assert not (state / "apparmor_parser.argv").exists()


# A profile whose bytes are not the ones the release vouches for (here: its
# SHA256SUMS line) is refused before anything privileged runs.
def test_a_tampered_sandbox_profile_is_refused_with_nothing_privileged_run(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    profile = script.parents[1] / SANDBOX_PROFILE_SOURCE
    profile.write_text(
        profile.read_text(encoding="utf-8") + "\n  /** rwix,\n", encoding="utf-8"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "Not loading the code sandbox security profile: " in stderr
    assert (
        f"{SANDBOX_PROFILE_SOURCE} does not match the release's sha256 in"
        " deploy/apparmor/SHA256SUMS" in stderr
    )
    assert SANDBOX_PROFILE_EXPLANATION not in stdout
    _assert_nothing_privileged_ran(state, environment)


# Not a git checkout and no SHA256SUMS: the profile cannot be checked, so it is
# not loaded either.
def test_a_sandbox_profile_that_cannot_be_checked_is_not_loaded(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    (script.parents[1] / "deploy" / "apparmor" / "SHA256SUMS").unlink()

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "Not loading the code sandbox security profile: " in stderr
    assert "cannot be checked: this is not a git checkout" in stderr
    _assert_nothing_privileged_ran(state, environment)


# In a git checkout the profile must equal its blob at HEAD AND the release's
# SHA256SUMS line: a committed copy with its SHA256SUMS loads, a checkout
# without SHA256SUMS or with an edited profile is refused.
def test_in_a_git_checkout_the_sandbox_profile_must_match_its_blob_at_head(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    repo = script.parents[1]
    sums = repo / "deploy" / "apparmor" / "SHA256SUMS"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for command in (
        ["init", "-q"],
        ["add", SANDBOX_PROFILE_SOURCE],
        ["commit", "-q", "-m", "profile"],
    ):
        subprocess.run(
            [*git, *command], cwd=repo, check=True, env=environment, capture_output=True
        )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "matches its git blob at HEAD" in stdout
    assert "and the release's sha256 in deploy/apparmor/SHA256SUMS" in stdout
    assert _lines(state / "apparmor_parser.argv") == [_profile_load_args(environment)]

    # The blob alone does not vouch for the file: without SHA256SUMS nothing runs.
    sums_text = sums.read_bytes()
    sums.unlink()
    for record in ("sudo.argv", "install.argv", "mv.argv", "apparmor_parser.argv"):
        (state / record).unlink()

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "Not loading the code sandbox security profile: " in stderr
    assert "cannot be checked: deploy/apparmor/SHA256SUMS is missing" in stderr
    for record in ("sudo.argv", "install.argv", "mv.argv", "apparmor_parser.argv"):
        assert not (state / record).exists(), record

    sums.write_bytes(sums_text)
    profile = repo / SANDBOX_PROFILE_SOURCE
    profile.write_text(profile.read_text(encoding="utf-8") + "\n# edited\n")

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert "Not loading the code sandbox security profile: " in stderr
    assert f"{SANDBOX_PROFILE_SOURCE} differs from its git blob at HEAD" in stderr
    for record in ("sudo.argv", "install.argv", "mv.argv", "apparmor_parser.argv"):
        assert not (state / record).exists(), record


# The step reports kernel.apparmor_restrict_unprivileged_userns as it reads it
# and leaves the file exactly as it was.
@pytest.mark.parametrize("value", ["1\n", "0\n"])
def test_the_userns_setting_is_reported_and_left_unchanged(
    tmp_path: Path, value: str
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    userns = Path(environment["SANDBOX_USERNS_RESTRICT"])
    userns.write_text(value, encoding="utf-8")
    before = userns.stat().st_mtime_ns

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        f"  kernel.apparmor_restrict_unprivileged_userns={value.strip()}"
        " (read only; this step never changes it)" in stdout
    )
    assert userns.read_text(encoding="utf-8") == value
    assert userns.stat().st_mtime_ns == before
    # sudo only ever ran the install, the rename and the parser.
    assert [line.split()[1] for line in _lines(state / "sudo.argv")] == [
        "install",
        "mv",
        "apparmor_parser",
    ]


# A kernel without the setting is reported as such.
def test_a_kernel_without_the_userns_setting_is_reported_as_not_present(
    tmp_path: Path,
) -> None:
    script, environment, _ = _sandbox_profile_sandbox(tmp_path, CI="1")

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        "  kernel.apparmor_restrict_unprivileged_userns: not present on this kernel"
        " (read only; this step never changes it)" in stdout
    )
    assert not Path(environment["SANDBOX_USERNS_RESTRICT"]).exists()


# Without apparmor_parser on the host the install names the package and the
# command, and loads nothing.
def test_a_host_without_apparmor_parser_is_told_to_install_it(tmp_path: Path) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    stubs = Path(environment["PATH"].split(":")[0])
    (stubs / "apparmor_parser").unlink()
    environment["PATH"] = f"{stubs}:{_host_path_without(tmp_path, 'apparmor_parser')}"

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        "AppArmor is enabled but apparmor_parser is not installed, so the code"
        " sandbox security profile cannot be loaded. Install the apparmor package,"
        f" then run: {SANDBOX_PROFILE_COMMAND} (or re-run ./bin/install)" in stderr
    )
    _assert_nothing_privileged_ran(state, environment)


# A user that is not root on a host without sudo is told to run the step as
# root, and nothing is installed or loaded.
def test_a_host_without_sudo_is_told_to_load_the_sandbox_profile_as_root(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    stubs = Path(environment["PATH"].split(":")[0])
    (stubs / "sudo").unlink()
    environment["PATH"] = (
        f"{stubs}:{_host_path_without(tmp_path, 'sudo', 'apparmor_parser')}"
    )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        "sudo is not available here. As root, run: bash bin/lib/sandbox-profile.sh"
        " (or re-run ./bin/install as root)" in stderr
    )
    _assert_nothing_privileged_ran(state, environment)


# A checkout without the profile file has nothing to load: it says so.
def test_a_checkout_without_the_sandbox_profile_file_loads_nothing(
    tmp_path: Path,
) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path, CI="1")
    (script.parents[1] / "deploy" / "apparmor" / "fa-code-executor").unlink()

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        "deploy/apparmor/fa-code-executor is missing from this checkout, so the code"
        " sandbox security profile cannot be loaded; code evaluations will not run"
        " until it is." in stderr
    )
    _assert_nothing_privileged_ran(state, environment)


# The command the warnings name runs on its own, from any directory: -y makes
# it sudo -n, and --skip-sandbox-profile loads nothing.
def test_the_hand_command_runs_standalone_from_any_directory(tmp_path: Path) -> None:
    script, environment, state = _sandbox_profile_sandbox(tmp_path)
    lib = script.parent / "lib" / "sandbox-profile.sh"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(lib), *args],
            cwd=elsewhere,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )

    skipped = run("--skip-sandbox-profile")
    assert skipped.returncode == 0, skipped.stderr
    assert f"Load it later with: {SANDBOX_PROFILE_COMMAND}" in skipped.stderr
    assert not (state / "sudo.argv").exists()

    loaded = run("-y")
    assert loaded.returncode == 0, loaded.stderr
    assert _profile_loaded(environment) in loaded.stdout
    assert _lines(state / "sudo.argv") == [
        f"-n install {_profile_install_args(environment)}",
        f"-n mv {_profile_mv_args(environment)}",
        f"-n apparmor_parser {_profile_load_args(environment)}",
    ]
    assert _lines(state / "install.argv") == [_profile_install_args(environment)]


# --help lists the flag and its environment equivalent.
def test_install_help_lists_skip_sandbox_profile(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(tmp_path)

    code, stdout, stderr = _run_installer(script, environment, "--help")

    assert code == 0, stderr
    assert "./bin/install --skip-sandbox-profile" in stdout
    assert "Same as SKIP_SANDBOX_PROFILE=1" in stdout


# Windows has no AppArmor: install.ps1 says so in one line and loads nothing.
def test_power_shell_installer_says_the_sandbox_profile_is_not_available_on_windows() -> (
    None
):
    installer = _read(INSTALL_PS1)

    assert (
        "Code sandbox security profile: not available on Windows (AppArmor is"
        " Linux-only); nothing to load here." in installer
    )
    assert "apparmor_parser" not in installer
    assert "skip-sandbox-profile" not in installer


def test_the_telemetry_notice_comes_before_the_admin_email_is_asked(
    tmp_path: Path,
) -> None:
    """The first account's email is part of the registration."""
    script, environment, _ = _installer_sandbox(tmp_path)

    # A blank email skips the account; "n" declines the automatic-update opt-in.
    code, stdout, stderr = _run_installer(
        script, environment, typed=b"\nn\n", timeout=120
    )

    assert code == 0, stderr
    notice = stdout.index("this install registers with api.futureagi.com")
    assert notice < stdout.index("Email    : ")
    # Worded as the telemetry page (https://docs.futureagi.com/docs/self-hosting/configuration/telemetry).
    for fact in (
        "instance id, version and deployment type. It sends no email addresses unless",
        "FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true is set in .env.",
        "usage counts every 6 h",
        "Opt out: --no-telemetry, or FUTURE_AGI_TELEMETRY_DISABLED=true in .env",
        "Opting out sends no deployment telemetry to Future AGI, including registration.",
    ):
        assert fact in stdout
    # Admin emails are opt-in: the default notice does not promise to send them.
    assert "emails and domains of owners" not in stdout


def test_the_telemetry_notice_names_the_admin_emails_when_opted_in(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path)
    (script.parents[1] / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true\n",
        encoding="utf-8",
    )

    # A blank email skips the account; "n" declines the automatic-update opt-in.
    code, stdout, stderr = _run_installer(
        script, environment, typed=b"\nn\n", timeout=120
    )

    assert code == 0, stderr
    notice = stdout.index("this install registers with api.futureagi.com")
    assert notice < stdout.index("Email    : ")
    for fact in (
        "instance id, version and deployment type, plus the emails and domains of owners,",
        "admins and staff/superuser accounts (FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true).",
        "usage counts every 6 h",
        "Opt out: --no-telemetry, or FUTURE_AGI_TELEMETRY_DISABLED=true in .env",
    ):
        assert fact in stdout
    assert "It sends no email addresses" not in stdout


@pytest.mark.parametrize("shares", [False, True])
def test_the_telemetry_notice_says_why_when_and_which_fields(
    tmp_path: Path, shares: bool
) -> None:
    """Worded as site gate DH-007-A (DH-009-A for bin/install.ps1)."""
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    if shares:
        (script.parents[1] / ".env").write_text(
            SANDBOX_ENV_EXAMPLE + "FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true\n",
            encoding="utf-8",
        )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    why = stdout.index(
        "Deployment telemetry is on so Future AGI can count installs and plan "
        "release testing."
    )
    when = stdout.index(
        "When the first owner/admin account exists, this install registers with "
        "api.futureagi.com:"
    )
    assert why < when
    assert (
        "Fields: schema_version, instance_id, version, deployment_type, timestamp,"
        in stdout
    )
    users = "telemetry_disabled=false, users[] (email, domain)."
    assert (users in stdout) is shares
    assert ("telemetry_disabled=false.\n" in stdout) is not shares
    then = "Then it sends usage counts every 6 h and content-free journey events;"
    assert then in stdout


# Padded FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS values, as (where it is set,
# value, whether admin emails are sent). The app trims the value before it
# matches 1/true/yes/on (config.telemetry_shares_admin_emails()), so the
# installers' notices do too.
PADDED_ADMIN_EMAIL_OPT_INS = [
    (".env", " true ", True),
    (".env", "\tOn", True),
    (".env", " 1 ", True),
    ("shell", "\tOn\n", True),
    ("shell", " true ", True),
    (".env", " false ", False),
    (".env", "t rue", False),
]


@pytest.mark.parametrize(("source", "value", "shares"), PADDED_ADMIN_EMAIL_OPT_INS)
def test_the_telemetry_notice_reads_a_padded_admin_email_opt_in_as_the_app_does(
    tmp_path: Path, source: str, value: str, shares: bool
) -> None:
    shell = {}
    if source == "shell":
        shell["FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS"] = value
    script, environment, _ = _installer_sandbox(tmp_path, CI="1", **shell)
    if source == ".env":
        (script.parents[1] / ".env").write_text(
            SANDBOX_ENV_EXAMPLE + f"FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS={value}\n",
            encoding="utf-8",
        )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert "this install registers with api.futureagi.com" in stdout
    assert ("plus the emails and domains of owners," in stdout) is shares
    assert ("It sends no email addresses unless" in stdout) is not shares


def test_power_shell_trims_the_admin_email_opt_in_before_matching() -> None:
    """Static pin, as pwsh is not on every host; the test below runs it."""
    installer = _read(INSTALL_PS1)
    start = installer.index("function Test-TelemetrySharesAdminEmails {")
    helper = installer[start : installer.index("\n}\n", start)]
    assert '"$value".Trim() -match ' in helper


@pytest.mark.parametrize(("source", "value", "shares"), PADDED_ADMIN_EMAIL_OPT_INS)
def test_power_shell_telemetry_notice_reads_a_padded_admin_email_opt_in_as_the_app_does(
    tmp_path: Path, source: str, value: str, shares: bool
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    environment = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    if source == "shell":
        environment["FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS"] = value
    else:
        (tmp_path / ".env").write_text(
            f"FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS={value}\n", encoding="utf-8"
        )
    script = "\n".join(
        [
            f". '{INSTALL_LIB / 'env.ps1'}'",
            "$NoTelemetry = $false",
            "function Step { param($m) }",
            "function Ok { param($m) Write-Output $m }",
            "function Warn { param($m) Write-Output $m }",
            "function Say { param($m) Write-Output $m }",
            _power_shell_section(_read(INSTALL_PS1), "telemetry and unsafe settings"),
            "Show-TelemetryNotice",
        ]
    )

    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "this install registers with api.futureagi.com" in result.stdout
    assert ("plus the emails and domains of owners," in result.stdout) is shares
    assert ("It sends no email addresses unless" in result.stdout) is not shares


# .env values as Compose reads them (its dotenv parser), as (the text after
# "X=", the value Compose gives X). Leading whitespace goes. A value in matching
# double or single quotes is what lies between them; whitespace or a # comment
# may follow the closing quote. An unquoted value ends before " #" (a space,
# then #; a tab does not start a comment) and loses trailing whitespace. The
# installers read .env the same way, so what they print and check is what the
# stack they start runs with.
COMPOSE_DOTENV_VALUES = [
    ('"true"', "true"),
    ("'true'", "true"),
    ("true # opt in", "true"),
    ("true", "true"),
    ("false", "false"),
    ('"false"', "false"),
    # A # with no space before it is part of the value.
    ("abc#def", "abc#def"),
    ("true#x", "true#x"),
    # So is " #" inside quotes.
    ('"a #b"', "a #b"),
    ("'a #b'", "a #b"),
    ('"true" # opt in', "true"),
    ("'true'# opt in", "true"),
    (' "true"', "true"),
    ("  true  ", "true"),
    ("true\r", "true"),
    ('"true"\r', "true"),
    ('" true "', " true "),
    ("true\t# opt in", "true\t# opt in"),
    ("8000 # api", "8000"),
    ('""', ""),
    ('"docker-compose.distributed.yml"', "docker-compose.distributed.yml"),
    ('"CHANGEME-x"', "CHANGEME-x"),
    ("0123abcdef", "0123abcdef"),
    ('pa"ss', 'pa"ss'),
    ("it's", "it's"),
    # Compose refuses an unclosed quote; the installers keep the text as written.
    ('"abc', '"abc'),
]


def _shell_env_value(
    directory: Path, call: str, shell: dict[str, str] | None = None
) -> str:
    """CALL (an env.sh function) under bin/install's shell options."""
    command = f'set -eEuo pipefail; trap "exit 70" ERR; . "$1"; v=$({call})'
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'{command}; printf "[%s]" "$v"',
            "bash",
            INSTALL_LIB / "env.sh",
        ],
        cwd=directory,
        env={"PATH": "/usr/bin:/bin", **(shell or {})},
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("[") and result.stdout.endswith("]")
    return result.stdout[1:-1]


@pytest.mark.parametrize(("text", "value"), COMPOSE_DOTENV_VALUES)
def test_the_shell_installer_reads_an_env_value_as_compose_does(
    tmp_path: Path, text: str, value: str
) -> None:
    (tmp_path / ".env").write_text(f"OTHER=1\nX={text}\n", encoding="utf-8")

    assert _shell_env_value(tmp_path, "env_value X") == value
    assert _shell_env_value(tmp_path, "compose_env_value X") == value


def test_the_shell_installer_takes_a_value_exported_in_the_shell_as_it_is(
    tmp_path: Path,
) -> None:
    """Compose reads quotes and comments in .env, not in the environment."""
    (tmp_path / ".env").write_text("X=from-env-file\n", encoding="utf-8")

    exported = {"X": '"true" # c'}
    assert _shell_env_value(tmp_path, "compose_env_value X", exported) == '"true" # c'


def _power_shell_function(text: str, name: str) -> str:
    start = text.index(f"function {name} {{")
    return text[start : text.index("\n}\n", start)]


def test_power_shell_reads_env_values_through_the_compose_parse() -> None:
    """Static pin, as pwsh is not on every host; the tests below run it."""
    env_ps1 = _read(INSTALL_LIB / "env.ps1")
    assert "ConvertFrom-EnvText" in _power_shell_function(env_ps1, "Get-EnvValue")
    parse = _power_shell_function(env_ps1, "ConvertFrom-EnvText")
    for step in (
        ".TrimStart()",  # leading whitespace goes
        "-match '^[\"'']'",  # a quoted value
        ".IndexOf($quote, 1)",  # ends at its closing quote
        "-like '#*'",  # which a comment may follow
        ".IndexOf(' #', [System.StringComparison]::Ordinal)",  # unquoted: " #"
        ".TrimEnd()",  # and trailing whitespace go
    ):
        assert step in parse, step


def _power_shell_env(
    directory: Path,
    command: str,
    shell: dict[str, str] | None = None,
    *,
    strict: bool = True,
) -> subprocess.CompletedProcess[str]:
    """COMMAND after env.ps1; STRICT: under install.ps1's strict mode."""
    preamble = ["$ErrorActionPreference = 'Stop'", "Set-StrictMode -Version 3.0"]
    script = "\n".join(
        [*(preamble if strict else []), f". '{INSTALL_LIB / 'env.ps1'}'", command]
    )
    return subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        cwd=directory,
        env={"PATH": os.environ["PATH"], "HOME": str(directory), **(shell or {})},
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(("text", "value"), COMPOSE_DOTENV_VALUES)
def test_power_shell_reads_an_env_value_as_compose_does(
    tmp_path: Path, text: str, value: str
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text(f"OTHER=1\nX={text}\n", encoding="utf-8")

    result = _power_shell_env(
        tmp_path,
        "Write-Output ('[' + (Get-EnvValue 'X') + ']|[' + (Get-ComposeEnvValue 'X') + ']')",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.rstrip("\r\n") == f"[{value}]|[{value}]"


def test_power_shell_takes_a_value_exported_in_the_shell_as_it_is(
    tmp_path: Path,
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text("X=from-env-file\n", encoding="utf-8")

    result = _power_shell_env(
        tmp_path,
        "Write-Output ('[' + (Get-ComposeEnvValue 'X') + ']')",
        {"X": '"true" # c'},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.rstrip("\r\n") == '["true" # c]'


# Texts after "X=" that the installers copy as written. A CR is left out: it
# ends the line for PowerShell, and Python's text mode reads it as a newline.
ENV_LINE_TEXTS = [text for text, _ in COMPOSE_DOTENV_VALUES if "\r" not in text]


@pytest.mark.parametrize("text", ENV_LINE_TEXTS)
def test_the_shell_installer_reads_an_env_line_as_written(
    tmp_path: Path, text: str
) -> None:
    (tmp_path / ".env").write_text(f"X=old\nOTHER=1\nX={text}\n", encoding="utf-8")

    assert _shell_env_value(tmp_path, "env_text X") == text
    assert _shell_env_value(tmp_path, "env_text UNSET") == ""


@pytest.mark.parametrize("text", ENV_LINE_TEXTS)
def test_power_shell_reads_an_env_line_as_written(tmp_path: Path, text: str) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text(f"X=old\nOTHER=1\nX={text}\n", encoding="utf-8")

    result = _power_shell_env(
        tmp_path,
        "Write-Output ('[' + (Get-EnvText 'X') + ']|[' + (Get-EnvText 'UNSET') + ']')",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.rstrip("\r\n") == f"[{text}]|[]"


# MINIO_ROOT_PASSWORD lines an operator may write, as (the text after the "=",
# the password Compose gives MinIO). On a fresh install the installers give a
# placeholder S3_SECRET_KEY the same password, so the S3 client can sign in to
# MinIO. They copy the line's text as written: the password itself, written
# without its quotes, would lose a " #" tail, surrounding spaces or the quote
# characters it holds when Compose reads S3_SECRET_KEY.
MINIO_PASSWORD_LINES = [
    ('"a #b"', "a #b"),
    ('" padded "', " padded "),
    ("\"'inner'\"", "'inner'"),
    ("'\"inner\"'", '"inner"'),
    ('"plain"', "plain"),
    ("plain#hash", "plain#hash"),
    ("plain # mine", "plain"),
]


@pytest.mark.parametrize(("text", "password"), MINIO_PASSWORD_LINES)
def test_a_fresh_install_gives_s3_the_password_compose_gives_minio(
    tmp_path: Path, text: str, password: str
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE
        + f"MINIO_ROOT_PASSWORD={text}\n"
        + "S3_SECRET_KEY=CHANGEME-set-by-bin-install\n",
        encoding="utf-8",
    )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert "Aligned S3_SECRET_KEY with MINIO_ROOT_PASSWORD" in stdout
    assert _env_values(repo)["MINIO_ROOT_PASSWORD"] == text
    # Each line as Compose reads it (COMPOSE_DOTENV_VALUES).
    assert _shell_env_value(repo, "env_value MINIO_ROOT_PASSWORD") == password
    assert _shell_env_value(repo, "env_value S3_SECRET_KEY") == password


def test_power_shell_copies_the_minio_password_line_to_s3_as_written() -> None:
    """Static pin, as pwsh is not on every host; the test below runs it."""
    env_ps1 = _read(INSTALL_LIB / "env.ps1")
    assert "Get-EnvText" in _power_shell_function(env_ps1, "Get-EnvValue")
    write_secrets = _power_shell_function(
        _read(INSTALL_LIB / "secrets.ps1"), "Write-Secrets"
    )
    assert (
        "Set-EnvValue 'S3_SECRET_KEY' (Get-EnvText 'MINIO_ROOT_PASSWORD')"
        in write_secrets
    )


@pytest.mark.parametrize(("text", "password"), MINIO_PASSWORD_LINES)
def test_power_shell_gives_s3_the_password_compose_gives_minio(
    tmp_path: Path, text: str, password: str
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text(
        f"MINIO_ROOT_PASSWORD={text}\nS3_SECRET_KEY=CHANGEME-set-by-bin-install\n",
        encoding="utf-8",
    )

    result = _power_shell_write_secrets(tmp_path, True, "")

    assert result.returncode == 0, result.stderr
    assert "Aligned S3_SECRET_KEY with MINIO_ROOT_PASSWORD" in result.stdout
    assert _env_values(tmp_path)["MINIO_ROOT_PASSWORD"] == text
    read = _power_shell_env(
        tmp_path,
        "Write-Output ('[' + (Get-EnvValue 'MINIO_ROOT_PASSWORD') + ']|['"
        " + (Get-EnvValue 'S3_SECRET_KEY') + ']')",
    )
    assert read.returncode == 0, read.stderr
    assert read.stdout.rstrip("\r\n") == f"[{password}]|[{password}]"


# FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS lines in .env, as (the text after the
# =, whether admin emails are sent). The app gets the value Compose reads
# (COMPOSE_DOTENV_VALUES) and trims it before it matches 1/true/yes/on.
QUOTED_OR_COMMENTED_ADMIN_EMAIL_OPT_INS = [
    ('"true"', True),
    ("'true'", True),
    ("true # opt in", True),
    ('"true" # opt in', True),
    ('" yes "', True),
    ("true", True),
    ("false", False),
    ('"false"', False),
    ("true#x", False),
    ('"true #x"', False),
    ("true\t# opt in", False),
]


@pytest.mark.parametrize(("text", "shares"), QUOTED_OR_COMMENTED_ADMIN_EMAIL_OPT_INS)
def test_the_telemetry_notice_reads_a_quoted_or_commented_opt_in_as_compose_does(
    tmp_path: Path, text: str, shares: bool
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    (script.parents[1] / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + f"FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS={text}\n",
        encoding="utf-8",
    )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    assert "this install registers with api.futureagi.com" in stdout
    assert ("plus the emails and domains of owners," in stdout) is shares
    assert ("It sends no email addresses unless" in stdout) is not shares


@pytest.mark.parametrize(("text", "shares"), QUOTED_OR_COMMENTED_ADMIN_EMAIL_OPT_INS)
def test_power_shell_telemetry_notice_reads_a_quoted_or_commented_opt_in_as_compose_does(
    tmp_path: Path, text: str, shares: bool
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    (tmp_path / ".env").write_text(
        f"FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS={text}\n", encoding="utf-8"
    )

    result = _power_shell_env(
        tmp_path,
        "\n".join(
            [
                "$NoTelemetry = $false",
                "function Step { param($m) }",
                "function Ok { param($m) Write-Output $m }",
                "function Warn { param($m) Write-Output $m }",
                "function Say { param($m) Write-Output $m }",
                _power_shell_section(
                    _read(INSTALL_PS1), "telemetry and unsafe settings"
                ),
                "Show-TelemetryNotice",
            ]
        ),
        strict=False,
    )

    assert result.returncode == 0, result.stderr
    assert "this install registers with api.futureagi.com" in result.stdout
    assert ("plus the emails and domains of owners," in result.stdout) is shares
    assert ("It sends no email addresses unless" in result.stdout) is not shares


def test_no_telemetry_is_in_env_before_the_stack_starts(tmp_path: Path) -> None:
    script, environment, state = _installer_sandbox(tmp_path, CI="1")

    code, stdout, stderr = _run_installer(
        script, environment, "--no-telemetry", "--skip-user-creation"
    )

    assert code == 0, stderr
    env_at_up = _read(state / "env_at_up").splitlines()
    assert "FUTURE_AGI_TELEMETRY_DISABLED=true" in env_at_up
    assert "Off (FUTURE_AGI_TELEMETRY_DISABLED=true)" in stdout
    assert "Deployment telemetry sends nothing to Future AGI." in stdout

    # .env keeps it: a later run without the flag stays opted out.
    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")
    assert code == 0, stderr
    assert "Off (FUTURE_AGI_TELEMETRY_DISABLED=true)" in stdout


@pytest.mark.parametrize(
    "name, value, off",
    [
        ("DO_NOT_TRACK", "1", True),
        ("FUTURE_AGI_ANALYTICS", "off", True),
        ("DO_NOT_TRACK", "0", False),
        ("FUTURE_AGI_ANALYTICS", "on", False),
    ],
)
def test_the_telemetry_notice_honours_every_off_switch(
    tmp_path: Path, name: str, value: str, off: bool
) -> None:
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    environment[name] = value

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert ("Off (" in stdout) is off
    assert ("this install registers with" in stdout) is not off


@pytest.mark.parametrize("configured, passed", [(None, "2"), ("10", "10")])
def test_create_user_caps_the_telemetry_registration_it_waits_for(
    tmp_path: Path, configured: str | None, passed: str
) -> None:
    script, environment, state = _installer_sandbox(
        tmp_path,
        CI="1",
        FAGI_ADMIN_EMAIL="abhijai@futureagi.com",
        FAGI_ADMIN_NAME="Abhijai",
        FAGI_ADMIN_PASSWORD="correct-horse-battery",
    )
    if configured:
        (script.parents[1] / ".env").write_text(
            SANDBOX_ENV_EXAMPLE
            + f"FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS={configured}\n",
            encoding="utf-8",
        )

    code, _, stderr = _run_installer(script, environment)

    assert code == 0, stderr
    argv = _lines(state / "create_user.argv")
    assert (
        argv[argv.index("-e") + 1] == f"FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS={passed}"
    )


@pytest.mark.parametrize(
    "value, warned", [("true", True), ("TRUE", True), ("false", False)]
)
def test_an_unsafe_password_reset_setting_is_called_out(
    tmp_path: Path, value: str, warned: bool
) -> None:
    """Older .env.example files turned it on."""
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    (script.parents[1] / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + f"OSS_RETURN_PASSWORD_RESET_LINK={value}\n",
        encoding="utf-8",
    )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    warning = "OSS_RETURN_PASSWORD_RESET_LINK=true hands password-reset links to anyone"
    assert (warning in stderr) == warned


@pytest.mark.parametrize(
    "host_api, bind, looked_up",
    [
        (None, "", False),
        ("http://localhost:8000", "", False),
        ("http://203.0.113.5:8000", "0.0.0.0", True),
        ("https://api.example.com", "", True),
        # The API listens on loopback, so the summary warns instead (OME-609).
        ("http://203.0.113.5:8000", "", False),
    ],
)
def test_the_public_ip_is_looked_up_only_when_it_is_printed(
    tmp_path: Path, host_api: str | None, bind: str, looked_up: bool
) -> None:
    """The lookup tells a third party this host's address."""
    script, environment, state = _installer_sandbox(tmp_path, CI="1")
    if host_api:
        (script.parents[1] / ".env").write_text(
            SANDBOX_ENV_EXAMPLE
            + f"VITE_HOST_API={host_api}\n"
            + (f"BACKEND_BIND={bind}\n" if bind else ""),
            encoding="utf-8",
        )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    lookups = [
        url
        for url in _lines(state / "curl.log")
        if "ifconfig.io" in url or "ipify.org" in url
    ]
    assert bool(lookups) == looked_up


@pytest.mark.parametrize(
    "host_api, expected",
    [
        (None, "http://localhost:8001"),
        ("http://localhost:8000", "http://localhost:8001"),
        ("https://api.example.com", "https://api.example.com"),
    ],
)
def test_a_moved_backend_port_moves_the_url_the_ui_calls(
    tmp_path: Path, host_api: str | None, expected: str
) -> None:
    """Unset, the UI calls http://localhost:8000; a URL naming another host is
    the user's own."""
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_BUSY_PORTS="8000"
    )
    repo = script.parents[1]
    if host_api:
        (repo / ".env").write_text(
            SANDBOX_ENV_EXAMPLE + f"VITE_HOST_API={host_api}\n", encoding="utf-8"
        )

    code, _, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    values = _env_values(repo)
    assert values["BACKEND_PORT"] == "8001"
    assert values["VITE_HOST_API"] == expected


STANDALONE_PORTS = {
    "FRONTEND_PORT": "3000",
    "BACKEND_PORT": "8000",
    "FI_COLLECTOR_OTLP_PORT": "4317",
    "FI_COLLECTOR_OTLP_HTTP_PORT": "4318",
    "AGENTCC_GATEWAY_PORT": "8090",
    "MINIO_API_PORT": "9005",
}


def _standalone_ports(repo: Path) -> dict[str, str]:
    values = _env_values(repo)
    return {var: values.get(var, default) for var, default in STANDALONE_PORTS.items()}


def test_a_switched_port_never_lands_on_another_services_port(tmp_path: Path) -> None:
    """4317 taken: the collector's gRPC port moves past 4318, which its HTTP
    port is set to, instead of onto it."""
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_BUSY_PORTS="4317 8000 8001"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    ports = _standalone_ports(script.parents[1])
    assert ports["FI_COLLECTOR_OTLP_PORT"] == "4319"
    assert ports["FI_COLLECTOR_OTLP_HTTP_PORT"] == "4318"
    assert ports["BACKEND_PORT"] == "8002"
    assert len(set(ports.values())) == len(ports)
    assert "auto-switching to FI_COLLECTOR_OTLP_PORT=4319" in stdout
    assert (state / "env_at_up").exists()


def test_a_rerun_separates_two_ports_an_earlier_run_set_equal(tmp_path: Path) -> None:
    """What an older installer left behind: compose failed with "port is
    already allocated" and nothing listens, so only the settings show it."""
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "FI_COLLECTOR_OTLP_PORT=4318\n", encoding="utf-8"
    )

    code, stdout, stderr = _run_installer(script, environment, "--no-up")

    assert code == 0, stderr
    ports = _standalone_ports(repo)
    assert ports["FI_COLLECTOR_OTLP_PORT"] == "4318"
    assert ports["FI_COLLECTOR_OTLP_HTTP_PORT"] == "4319"
    assert "FI_COLLECTOR_OTLP_HTTP_PORT=4318  is taken by FI_COLLECTOR_OTLP_PORT" in (
        stderr
    )


def test_two_ports_set_equal_are_unresolved_when_the_switch_is_declined(
    tmp_path: Path,
) -> None:
    script, environment, state = _installer_sandbox(tmp_path)
    repo = script.parents[1]
    (repo / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + "MINIO_API_PORT=3000\n", encoding="utf-8"
    )

    code, stdout, _ = _run_installer(script, environment, "--no-up", typed=b"n\n")

    assert code == 1
    assert "MINIO_API_PORT=3000  ←  FRONTEND_PORT (same port)" in stdout
    assert _env_values(repo)["MINIO_API_PORT"] == "3000"
    assert not (state / "env_at_up").exists()


def test_power_shell_installer_reports_two_ports_set_equal() -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwsh is unavailable")
    text = _read(INSTALL_LIB / "ports.ps1")
    check = text[text.index("$conflicts = @()") : text.index("if ($conflicts.Count")]
    script = "\n".join(
        [
            "$portsToCheck = [ordered]@{ 'FI_COLLECTOR_OTLP_PORT' = 4317;"
            " 'FI_COLLECTOR_OTLP_HTTP_PORT' = 4318; 'MINIO_API_PORT' = 9005 }",
            "function Get-EnvValue { param($n)"
            " if ($n -eq 'FI_COLLECTOR_OTLP_PORT') { '4318' } else { '' } }",
            "function Test-PortFree { param([int]$Port) $true }",
            "function Ok { param($m) }",
            "function Warn { param($m) Write-Output $m }",
            "$ownPorts = ''",
            check,
            '$conflicts | ForEach-Object { Write-Output "conflict: $_" }',
        ]
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (
        "conflict: FI_COLLECTOR_OTLP_HTTP_PORT=4318 (same port as"
        " FI_COLLECTOR_OTLP_PORT)" in result.stdout
    )
    assert "MINIO_API_PORT" not in result.stdout


@pytest.mark.parametrize(
    "setting, url",
    [
        ("", "http://localhost:4318"),
        ("FI_COLLECTOR_OTLP_HTTP_PORT=4400\n", "http://localhost:4400"),
        (
            "FI_COLLECTOR_PUBLIC_URL=https://otel.example.com\n",
            "https://otel.example.com",
        ),
    ],
)
def test_the_first_trace_goes_to_the_collector_url_the_app_shows(
    tmp_path: Path, setting: str, url: str
) -> None:
    """The compose files give the app FI_COLLECTOR_PUBLIC_URL with the same
    default; the setup screen and SDK snippet in the UI show it as
    FI_TRACES_URL. FI_BASE_URL stays on the API."""
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    (script.parents[1] / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + setting, encoding="utf-8"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    # SDKs send spans to FI_TRACES_URL and call the API at FI_BASE_URL.
    assert f'FI_TRACES_URL="{url}"' in stdout
    assert f'FI_BASE_URL="{url}"' not in stdout
    assert re.search(r'FI_BASE_URL="http://localhost:[0-9]+"', stdout)
    assert f"     Traces       {url}  (OTLP/HTTP" in stdout


@pytest.mark.parametrize(
    "setting, url",
    [
        ("BASE_URL=https://api.example.com/\n", "https://api.example.com"),
        ("VITE_HOST_API=http://localhost:8100\n", "http://localhost:8100"),
        (
            "VITE_HOST_API=http://localhost:8100\nBASE_URL=https://api.example.com\n",
            "https://api.example.com",
        ),
    ],
)
def test_the_first_trace_calls_the_api_url_the_app_shows(
    tmp_path: Path, setting: str, url: str
) -> None:
    """The in-app SDK snippet's FI_BASE_URL (settings.FI_API_PUBLIC_URL):
    BASE_URL, then VITE_HOST_API, then the published API port, without a
    trailing slash."""
    script, environment, _ = _installer_sandbox(tmp_path, CI="1")
    (script.parents[1] / ".env").write_text(
        SANDBOX_ENV_EXAMPLE + setting, encoding="utf-8"
    )

    code, stdout, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert f'FI_BASE_URL="{url}" FI_TRACES_URL="http://localhost:4318"' in stdout
    assert 'pip install -U "fi-instrumentation-otel>=1.5.0"' in stdout


def _standalone_build(text: str) -> str:
    """The installer's `docker build` of futureagi/standalone, through its
    context (deploy/standalone)."""
    found = re.search(
        r"futureagi/standalone:(?:local|\$tag).*?deploy/standalone'?$",
        text,
        re.S | re.M,
    )
    assert found, "no futureagi/standalone build"
    return found.group(0)


def test_installers_pass_only_build_args_the_standalone_image_declares() -> None:
    dockerfile = _read(ROOT / "deploy" / "standalone" / "Dockerfile")
    declared = set(re.findall(r"^ARG ([A-Z0-9_]+)", dockerfile, re.MULTILINE))
    shell_text = _read(INSTALL_LIB / "build-local.sh")
    powershell_text = _read(INSTALL_LIB / "build-local.ps1")
    shell = set(re.findall(r"--build-arg ([A-Z0-9_]+)=", _standalone_build(shell_text)))
    powershell = set(
        re.findall(r"'--build-arg', '([A-Z0-9_]+)=", _standalone_build(powershell_text))
    )

    # Docker ignores an undeclared build arg with only a warning, which would
    # silently build the standalone image from published components.
    assert len(shell) == 4
    assert shell == powershell
    assert shell <= declared
    # Standalone's app image sits on the slim backend, as the published one
    # does (bin/install is exercised by the from-source tests).
    assert (
        "if (-not $Distributed) { $backendVariant = @('--build-arg', "
        "'IMAGE_VARIANT=slim') }"
    ) in powershell_text


def test_dev_builds_the_local_images_with_the_installers_recipe() -> None:
    """./bin/dev and ./bin/install --from-source must build the same images,
    tags and backend variant."""
    dev = _read(ROOT / "bin" / "dev")
    assert '. "$ROOT/bin/lib/build-local.sh"' in dev
    assert "build_local_images standalone" in dev
    for script in (dev, _read(INSTALL_SH), _read(INSTALL_PS1)):
        assert "docker build" not in script
        assert "--build-arg" not in script


def test_a_checkout_the_docker_vm_cannot_see_fails_preflight(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_MOUNT="hidden"
    )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 1
    assert "Docker cannot see" in stderr
    assert "under $HOME" in stderr


def test_an_emulated_app_image_is_called_out_before_start(tmp_path: Path) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_IMAGE_ARCH="amd64"
    )

    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

    assert code == 0, stderr
    assert (
        "futureagi/standalone:latest is built for amd64 but Docker runs on arm64"
        in stderr
    )
    assert "--from-source builds native images" in stderr


def test_standalone_readiness_waits_on_the_ui_and_fails_fast_on_a_crash_loop(
    tmp_path: Path,
) -> None:
    script, environment, _ = _installer_sandbox(
        tmp_path / "ui", CI="1", FAGI_STUB_UI="down"
    )
    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")
    assert code == 1
    assert "still waiting on the UI on port 3000" in stderr

    script, environment, state = _installer_sandbox(
        tmp_path / "loop",
        CI="1",
        FAGI_STUB_HEALTH="down",
        FAGI_STUB_APP_RESTARTS="climbing",
    )
    code, _, stderr = _run_installer(script, environment, "--skip-user-creation")
    assert code == 1
    assert "The app container keeps restarting" in stderr
    assert _readiness_ticks(state) <= 6


UNINSTALL_SH = ROOT / "bin" / "uninstall"

STUB_UNINSTALL_DOCKER = r"""#!/bin/bash
printf '%s\n' "$*" >> "$FAGI_STUB_STATE/calls"
case " $* " in
  *" config --images "*)
    # This project's resolved stack; builds from source carry the local tag.
    printf 'futureagi/standalone:%s\npostgres:16\nclickhouse/clickhouse-server:25.3-alpine\n' \
      "$FAGI_STUB_TAG"
    exit 0 ;;
esac
case "$1 $2" in
  "compose version") exit 0 ;;
  "volume ls")
    printf 'futureagi_postgres-data\nfutureagi-2_app-data\nfutureagi-2_postgres-data\n' ;;
  "images --filter")
    case "$3" in
      reference=futureagi/*)
        printf 'futureagi/standalone:latest\nfutureagi/standalone:local\n'
        printf 'futureagi/future-agi:local\nfutureagi/future-agi:v1.2.0\n<none>:<none>\n' ;;
    esac ;;
esac
exit 0
"""


def test_uninstall_parses() -> None:
    result = subprocess.run(
        ["bash", "-n", str(UNINSTALL_SH)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("compose_file", "stack", "tag"),
    [
        ("", "standalone install", "latest"),
        ("docker-compose.distributed.yml", "distributed stack", "latest"),
        ("", "standalone install", "local"),
    ],
)
def test_uninstall_purges_its_own_project_in_either_stack(
    tmp_path: Path, compose_file: str, stack: str, tag: str
) -> None:
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    script = repo / "bin" / "uninstall"
    script.write_bytes(UNINSTALL_SH.read_bytes())
    shutil.copytree(INSTALL_LIB, repo / "bin" / "lib")
    (repo / ".env").write_text(
        f"COMPOSE_PROJECT_NAME=futureagi-2\nCOMPOSE_FILE={compose_file}\n",
        encoding="utf-8",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "docker").write_text(STUB_UNINSTALL_DOCKER, encoding="utf-8")
    (stubs / "docker").chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()

    result = subprocess.run(
        ["bash", str(script), "--purge", "-y"],
        cwd=repo,
        env={
            "PATH": f"{stubs}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(state),
            "FAGI_STUB_STATE": str(state),
            "FAGI_STUB_TAG": tag,
        },
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert stack in result.stdout
    calls = _lines(state / "calls")
    assert "compose -p futureagi-2 down --remove-orphans" in calls
    assert "volume rm futureagi-2_app-data futureagi-2_postgres-data" in calls
    # Resolved while .env still selected the stack and its tags.
    assert "compose -p futureagi-2 config --images" in calls
    removed = [call for call in calls if call.startswith("rmi ")]
    if tag == "latest":
        # Only the released images this project uses; never another
        # release, another project's images or third-party ones.
        assert removed == ["rmi futureagi/standalone:latest"]
        assert "built by --from-source" not in output
    else:
        # Builds from source share their tag across checkouts: -y keeps them.
        assert removed == []
        assert "Kept (-y never removes them)" in output
        assert (
            "docker rmi futureagi/future-agi:local futureagi/standalone:local" in output
        )
    assert not (repo / ".env").exists()


def test_startup_guard_admits_create_user_and_still_blocks_unlisted_commands() -> None:
    guarded_management_command = _guarded_management_command()

    assert guarded_management_command(["manage.py", "create_user"]) is None
    assert (
        guarded_management_command(
            ["manage.py", "create_user", "--email", "abhijai@futureagi.com"]
        )
        is None
    )
    assert guarded_management_command(["python", "-m", "django", "create_user"]) is None
    assert guarded_management_command(["manage.py", "shell"]) == "shell"
    assert guarded_management_command(["manage.py", "migrate"]) == "migrate"
    assert guarded_management_command(["gunicorn", "tfc.wsgi"]) is None
    # The Hub's and the rollout's operator commands run on a production
    # install (deploy/README.md, "Omega Hub"); a lookalike name does not.
    for command in (
        [
            "manage.py",
            "omega_hub_maintainer",
            "grant",
            "--email",
            "a@example.com",
            "--by",
            "b@example.com",
        ],
        ["manage.py", "omega_rollout", "status"],
        [
            "python",
            "-m",
            "django",
            "omega_rollout",
            "allow",
            "hub",
            "--org",
            "o",
            "--actor",
            "a@example.com",
        ],
    ):
        assert guarded_management_command(command) is None, command
    assert (
        guarded_management_command(["manage.py", "omega_hub_seed_dev"])
        == "omega_hub_seed_dev"
    )
    assert (
        guarded_management_command(["manage.py", "omega_hub_dev_approve"])
        == "omega_hub_dev_approve"
    )

    from model_hub.apps import explicit_management_mutation_authorized

    assert explicit_management_mutation_authorized(["manage.py", "shell"]) is False


class TestInstallersKeepAPinnedCollector:
    """bin/update pins the distributed stack's fi-collector to a published,
    verified release (FI_COLLECTOR_VERSION in .env). A later install pulls that
    image like every other published one and starts the stack with --no-build,
    so a build from this checkout never replaces it under the release's tag.
    Unset, empty or `local`, Compose builds it from the checkout as before."""

    PINNED_PULL = [
        "pull",
        "agentcc-gateway",
        "backend",
        "fi-collector",
        "frontend",
        "postgres",
    ]
    BUILT_PULL = [
        "pull",
        "--ignore-buildable",
        "agentcc-gateway",
        "backend",
        "frontend",
        "postgres",
    ]
    # Compose's own wait outlasts the installers' two bounds: the schema
    # migrations' limit (INSTALL_MIGRATION_TIMEOUT_SECONDS, 14400 s unless .env
    # sets it) plus the 1200 s the rest of the stack has after them.
    UP_WAIT_TIMEOUT = str(14400 + 1200)
    UP_BUILD = ["up", "-d", "--build", "--wait", "--wait-timeout", UP_WAIT_TIMEOUT]
    UP_NO_BUILD = [
        "up",
        "-d",
        "--no-build",
        "--wait",
        "--wait-timeout",
        UP_WAIT_TIMEOUT,
    ]

    def test_a_rerun_after_bin_update_pulls_the_pinned_collector_and_builds_nothing(
        self, tmp_path: Path
    ) -> None:
        script, environment, state = _installer_sandbox(tmp_path, CI="1")
        repo = script.parents[1]
        code, _, stderr = _run_installer(
            script, environment, "--distributed", "--skip-user-creation"
        )
        assert code == 0, stderr
        assert _lines(state / "pull.argv") == self.BUILT_PULL
        assert _lines(state / "up.argv") == self.UP_BUILD
        # What `bin/update apply` leaves in .env on a distributed install.
        with (repo / ".env").open("a", encoding="utf-8") as env:
            env.write("FI_COLLECTOR_VERSION=v1.52.0\n")

        code, stdout, stderr = _run_installer(
            script, environment, "--skip-user-creation"
        )

        assert code == 0, stderr
        assert "Mode: Distributed" in stdout
        assert _lines(state / "pull.argv") == self.PINNED_PULL
        assert _lines(state / "up.argv") == self.UP_NO_BUILD
        assert not (state / "build.log").exists()
        assert _env_values(repo)["FI_COLLECTOR_VERSION"] == "v1.52.0"

    def test_a_pinned_collector_on_a_fresh_distributed_install_is_pulled(
        self, tmp_path: Path
    ) -> None:
        script, environment, state = _installer_sandbox(tmp_path, CI="1")
        (script.parents[1] / ".env").write_text(
            SANDBOX_ENV_EXAMPLE + "FI_COLLECTOR_VERSION=v1.52.0\n", encoding="utf-8"
        )

        code, _, stderr = _run_installer(
            script, environment, "--distributed", "--skip-user-creation"
        )

        assert code == 0, stderr
        assert _lines(state / "pull.argv") == self.PINNED_PULL
        assert _lines(state / "up.argv") == self.UP_NO_BUILD

    def test_a_tag_exported_in_the_shell_counts_as_compose_reads_it(
        self, tmp_path: Path
    ) -> None:
        script, environment, state = _installer_sandbox(
            tmp_path, CI="1", FI_COLLECTOR_VERSION="v1.52.0"
        )

        code, _, stderr = _run_installer(
            script, environment, "--distributed", "--skip-user-creation"
        )

        assert code == 0, stderr
        assert _lines(state / "pull.argv") == self.PINNED_PULL
        assert _lines(state / "up.argv") == self.UP_NO_BUILD

    @pytest.mark.parametrize(
        "setting",
        ["", "FI_COLLECTOR_VERSION=\n", "FI_COLLECTOR_VERSION=local\n"],
        ids=["unset", "empty", "local"],
    )
    def test_an_unpinned_collector_is_still_built_from_the_checkout(
        self, tmp_path: Path, setting: str
    ) -> None:
        script, environment, state = _installer_sandbox(tmp_path, CI="1")
        (script.parents[1] / ".env").write_text(
            SANDBOX_ENV_EXAMPLE + setting, encoding="utf-8"
        )

        code, _, stderr = _run_installer(
            script, environment, "--distributed", "--skip-user-creation"
        )

        assert code == 0, stderr
        assert _lines(state / "pull.argv") == self.BUILT_PULL
        assert _lines(state / "up.argv") == self.UP_BUILD

    def test_from_source_still_builds_the_collector_over_a_pinned_tag(
        self, tmp_path: Path
    ) -> None:
        script, environment, state = _installer_sandbox(tmp_path, CI="1")
        repo = script.parents[1]
        (repo / ".env").write_text(
            SANDBOX_ENV_EXAMPLE + "FI_COLLECTOR_VERSION=v1.52.0\n", encoding="utf-8"
        )

        code, _, stderr = _run_installer(
            script,
            environment,
            "--distributed",
            "--from-source",
            "--skip-user-creation",
        )

        assert code == 0, stderr
        assert "build -t futureagi/fi-collector:local fi-collector" in _lines(
            state / "build.log"
        )
        assert _env_values(repo)["FI_COLLECTOR_VERSION"] == "local"
        assert _lines(state / "pull.argv") == ["pull", "--ignore-buildable", "postgres"]
        assert _lines(state / "up.argv") == self.UP_BUILD

    def test_a_standalone_install_starts_as_before(self, tmp_path: Path) -> None:
        script, environment, state = _installer_sandbox(tmp_path, CI="1")
        (script.parents[1] / ".env").write_text(
            SANDBOX_ENV_EXAMPLE + "FI_COLLECTOR_VERSION=v1.52.0\n", encoding="utf-8"
        )

        code, _, stderr = _run_installer(script, environment, "--skip-user-creation")

        assert code == 0, stderr
        assert _lines(state / "pull.argv") == ["pull", "app", "clickhouse", "postgres"]
        assert _lines(state / "up.argv") == ["up", "-d"]

    def test_both_installers_start_a_pinned_collector_without_building(self) -> None:
        # The PowerShell installer runs only under pwsh (below); this keeps the
        # two installers' choice in step where pwsh is unavailable.
        shell = _read(INSTALL_SH)
        powershell = _read(INSTALL_PS1)
        # Round 6: both decide from fi-collector's resolved image (asserted in
        # TestInstallersReadThePinFromTheResolvedCollectorImage).
        assert (
            "collector_image=$(awk -F'\\t' '$1 == \"fi-collector\" {print $2; exit}'"
            ' <<<"$SERVICE_IMAGES")' in shell
        )
        # The Distributed `up` runs in bin/lib/startup.sh / startup.ps1, which
        # both installers load first; each passes its build flag through.
        assert 'start_distributed_stack "$build_flag"' in shell
        assert (
            'up_args=(--ansi never up -d "$build_flag" --wait --wait-timeout'
            in _read(INSTALL_LIB / "startup.sh")
        )
        assert "$collectorImage = @($serviceImages | Where-Object" in powershell
        assert "Start-DistributedStack -BuildFlag $buildFlag" in powershell
        assert (
            "@('--ansi', 'never', 'up', '-d', $BuildFlag, '--wait', '--wait-timeout'"
            in _read(INSTALL_LIB / "startup.ps1")
        )
        for installer in (shell, powershell):
            assert "--no-build" in installer
            assert "up -d --build" not in installer

    @staticmethod
    def _power_shell_pull_and_up(
        tmp_path: Path,
        setting: str,
        from_source: bool,
        override: str = "",
        **shell_env: str,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        """install.ps1's build-from-source, pull and bring-up sections under
        pwsh, against the installer tests' stub docker. OVERRIDE, when given,
        is written to docker-compose.override.yml. Build-LocalImages is
        stubbed; the rest of bin/lib/build-local.ps1 runs, so the code
        executor's builds reach the stub docker's build.log."""
        stubs = tmp_path / "stubs"
        stubs.mkdir()
        stub = stubs / "docker"
        stub.write_text(STUB_DOCKER, encoding="utf-8")
        stub.chmod(0o755)
        repo = tmp_path / "repo"
        repo.mkdir()
        # -FromSource reads the executor's base pin from its Dockerfile.
        executor = repo / "futureagi" / "code-executor"
        executor.mkdir(parents=True)
        (executor / "Dockerfile").write_text(
            f"ARG CODE_EXECUTOR_BASE={SANDBOX_EXECUTOR_BASE}\nFROM ${{CODE_EXECUTOR_BASE}}\n",
            encoding="utf-8",
        )
        if override:
            (repo / "docker-compose.override.yml").write_text(
                override, encoding="utf-8"
            )
        (repo / ".env").write_text(
            SANDBOX_ENV_EXAMPLE
            + "COMPOSE_FILE=docker-compose.distributed.yml\n"
            + setting,
            encoding="utf-8",
        )
        state = tmp_path / "state"
        state.mkdir()
        installer = _read(INSTALL_PS1)
        script = "\n".join(
            [
                "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version 3.0",
                f". '{INSTALL_LIB / 'env.ps1'}'",
                "$DcCmd = 'docker'; $DcArgs = @('compose'); $DcText = 'docker compose'",
                "function Invoke-Compose { & $DcCmd @DcArgs @args }",
                "function Invoke-Probe { param($Command) & $Command }",
                "function Append-Log { param($Lines) }",
                f". '{INSTALL_LIB / 'build-local.ps1'}'",
                # install.ps1 loads it at the top: the bring-up section calls
                # its Start-DistributedStack.
                f". '{INSTALL_LIB / 'startup.ps1'}'",
                "function Build-LocalImages { param($Distributed) }",
                "function Step { param($m) }",
                "function Say { param($m) Write-Output $m }",
                "function Ok { param($m) Write-Output $m }",
                "function Warn { param($m) Write-Output $m }",
                "function Die { param($m) Write-Output $m; exit 1 }",
                "function Fail-Preflight { param($m) Die $m }",
                "$Distributed = $true; $IsDistributed = $true; $AppService = 'backend'",
                f"$FromSource = ${str(from_source).lower()}",
                "$VmArch = ''; $projectServices = @(); $projectName = 'futureagi'",
                _power_shell_section(installer, "build from source (-FromSource)"),
                _power_shell_section(installer, "pull"),
                _power_shell_section(installer, "bring up"),
            ]
        )
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", script],
            cwd=repo,
            env={
                "PATH": f"{stubs}:{os.environ['PATH']}",
                "HOME": str(tmp_path),
                "FAGI_STUB_STATE": str(state),
                "FAGI_STUB_PULL": "ok",
                "FAGI_STUB_MISSING_IMAGES": "",
                **shell_env,
            },
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return result, repo, state

    @pytest.mark.parametrize(
        ("setting", "from_source", "shell_env", "pull", "up"),
        [
            pytest.param(
                "FI_COLLECTOR_VERSION=v1.52.0\n",
                False,
                {},
                PINNED_PULL,
                UP_NO_BUILD,
                id="pinned",
            ),
            pytest.param(
                "",
                False,
                {"FI_COLLECTOR_VERSION": "v1.52.0"},
                PINNED_PULL,
                UP_NO_BUILD,
                id="pinned-in-the-shell",
            ),
            pytest.param("", False, {}, BUILT_PULL, UP_BUILD, id="unset"),
            pytest.param(
                "FI_COLLECTOR_VERSION=\n", False, {}, BUILT_PULL, UP_BUILD, id="empty"
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION=local\n",
                False,
                {},
                BUILT_PULL,
                UP_BUILD,
                id="local",
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION=v1.52.0\n",
                True,
                {},
                ["pull", "--ignore-buildable", "postgres"],
                UP_BUILD,
                id="from-source",
            ),
        ],
    )
    def test_power_shell_installer_keeps_a_pinned_collector(
        self,
        tmp_path: Path,
        setting: str,
        from_source: bool,
        shell_env: dict[str, str],
        pull: list[str],
        up: list[str],
    ) -> None:
        if shutil.which("pwsh") is None:
            pytest.skip("pwsh is unavailable")

        result, repo, state = self._power_shell_pull_and_up(
            tmp_path, setting, from_source, **shell_env
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Containers started" in result.stdout
        assert _lines(state / "pull.argv") == pull
        assert _lines(state / "up.argv") == up
        if from_source:
            assert _env_values(repo)["FI_COLLECTOR_VERSION"] == "local"


class TestInstallersReadThePinFromTheResolvedCollectorImage:
    """Round 6 (U28, U29, U30, U34, U35, U36). Whether fi-collector is pinned
    comes from the image Compose resolves for the fi-collector service, never
    from the .env text: Compose reads `export ` and spaced lines, drops quotes
    and comments, and lets the shell, even an empty value, win over .env.
    Pinned (futureagi/fi-collector:<tag>, tag not `local`): pulled with the
    other published images, every other service with `build:` built by name,
    then `up --no-build`. Otherwise exactly as before. --from-source always
    builds, whatever the shell exports."""

    PINNED_PULL = TestInstallersKeepAPinnedCollector.PINNED_PULL
    BUILT_PULL = TestInstallersKeepAPinnedCollector.BUILT_PULL
    UP_BUILD = TestInstallersKeepAPinnedCollector.UP_BUILD
    UP_NO_BUILD = TestInstallersKeepAPinnedCollector.UP_NO_BUILD
    FROM_SOURCE_PULL = ["pull", "--ignore-buildable", "fi-collector", "postgres"]

    # Written as `docker compose config` prints services: a buildable worker
    # with a published-looking tag, a build-only service, and a service sharing
    # the collector's image (as fi-property-catalog-consumer does).
    OVERRIDE = (
        "services:\n"
        "  worker-extra:\n"
        "    build:\n"
        "      context: /checkout/worker\n"
        "    image: example/worker:dev\n"
        "  sidecar:\n"
        "    build:\n"
        "      context: /checkout/sidecar\n"
        "  fi-property-catalog-consumer:\n"
        "    image: futureagi/fi-collector:${FI_COLLECTOR_VERSION:-local}\n"
        "    build:\n"
        "      context: /checkout/fi-collector\n"
    )
    OVERRIDE_PINNED_PULL = [*PINNED_PULL, "fi-property-catalog-consumer"]
    OVERRIDE_BUILD = ["build", "worker-extra", "sidecar"]

    PINNED_LINES = [
        pytest.param("export FI_COLLECTOR_VERSION=v1.52.0\n", id="export"),
        pytest.param("  FI_COLLECTOR_VERSION=v1.52.0\n", id="indented"),
        pytest.param("FI_COLLECTOR_VERSION = v1.52.0\n", id="spaced"),
    ]
    LOCAL_SETTINGS = [
        pytest.param('FI_COLLECTOR_VERSION="local"\n', {}, id="double-quoted"),
        pytest.param("FI_COLLECTOR_VERSION='local'\n", {}, id="single-quoted"),
        pytest.param(
            "FI_COLLECTOR_VERSION=local # built from source\n", {}, id="comment"
        ),
        pytest.param(
            "FI_COLLECTOR_VERSION=v1.53.0\n",
            {"FI_COLLECTOR_VERSION": ""},
            id="emptied-in-the-shell",
        ),
        pytest.param(
            "FI_COLLECTOR_VERSION=v1.53.0\n",
            {"FI_COLLECTOR_VERSION": "local"},
            id="local-in-the-shell",
        ),
    ]

    @staticmethod
    def _install(
        tmp_path: Path, setting: str, *args: str, override: str = "", **env: str
    ) -> tuple[int, str, str, Path, Path]:
        script, environment, state = _installer_sandbox(tmp_path, CI="1", **env)
        repo = script.parents[1]
        (repo / ".env").write_text(SANDBOX_ENV_EXAMPLE + setting, encoding="utf-8")
        if override:
            (repo / "docker-compose.override.yml").write_text(
                override, encoding="utf-8"
            )
        code, stdout, stderr = _run_installer(
            script, environment, "--distributed", "--skip-user-creation", *args
        )
        return code, stdout, stderr, repo, state

    @pytest.mark.parametrize("setting", PINNED_LINES)
    def test_a_pin_compose_reads_from_any_env_line_is_pulled_and_never_built(
        self, tmp_path: Path, setting: str
    ) -> None:
        code, _, stderr, _, state = self._install(tmp_path, setting)

        assert code == 0, stderr
        assert _lines(state / "pull.argv") == self.PINNED_PULL
        assert _lines(state / "up.argv") == self.UP_NO_BUILD
        assert not (state / "compose_build.argv").exists()
        assert not (state / "build.log").exists()

    @pytest.mark.parametrize(("setting", "shell"), LOCAL_SETTINGS)
    def test_a_collector_compose_resolves_to_local_is_built_as_before(
        self, tmp_path: Path, setting: str, shell: dict[str, str]
    ) -> None:
        code, _, stderr, _, state = self._install(tmp_path, setting, **shell)

        assert code == 0, stderr
        assert _lines(state / "pull.argv") == self.BUILT_PULL
        assert _lines(state / "up.argv") == self.UP_BUILD
        assert not (state / "compose_build.argv").exists()

    def test_from_source_builds_whatever_the_shell_exports(
        self, tmp_path: Path
    ) -> None:
        code, _, stderr, repo, state = self._install(
            tmp_path,
            "FI_COLLECTOR_VERSION=v1.52.0\n",
            "--from-source",
            FI_COLLECTOR_VERSION="v1.52.0",
        )

        assert code == 0, stderr
        assert "build -t futureagi/fi-collector:local fi-collector" in _lines(
            state / "build.log"
        )
        assert _env_values(repo)["FI_COLLECTOR_VERSION"] == "local"
        # As before: Compose skips the buildable collector's pull, and
        # `up --build` builds it from this checkout under the exported tag.
        assert _lines(state / "pull.argv") == self.FROM_SOURCE_PULL
        assert _lines(state / "up.argv") == self.UP_BUILD
        assert not (state / "compose_build.argv").exists()

    def test_other_buildable_services_are_built_by_name_and_the_pin_never_is(
        self, tmp_path: Path
    ) -> None:
        code, _, stderr, repo, state = self._install(
            tmp_path, "FI_COLLECTOR_VERSION=v1.52.0\n", override=self.OVERRIDE
        )

        assert code == 0, stderr
        assert _lines(state / "compose_file_at_up") == [
            "docker-compose.distributed.yml:docker-compose.override.yml"
        ]
        # The worker is built rather than pulled; both images sharing the pin
        # are pulled and never built.
        assert _lines(state / "pull.argv") == self.OVERRIDE_PINNED_PULL
        assert _lines(state / "compose_build.argv") == self.OVERRIDE_BUILD
        assert _lines(state / "compose_calls.log") == ["build", "up"]
        assert _lines(state / "up.argv") == self.UP_NO_BUILD
        assert not (state / "build.log").exists()
        assert _env_values(repo)["FI_COLLECTOR_VERSION"] == "v1.52.0"

    def test_an_unpinned_stack_with_an_override_starts_as_before(
        self, tmp_path: Path
    ) -> None:
        code, _, stderr, _, state = self._install(tmp_path, "", override=self.OVERRIDE)

        assert code == 0, stderr
        assert _lines(state / "pull.argv") == [*self.BUILT_PULL, "worker-extra"]
        assert _lines(state / "compose_calls.log") == ["up"]
        assert _lines(state / "up.argv") == self.UP_BUILD

    def test_a_failed_build_of_another_service_stops_before_the_stack_starts(
        self, tmp_path: Path
    ) -> None:
        code, _, stderr, _, state = self._install(
            tmp_path,
            "FI_COLLECTOR_VERSION=v1.52.0\n",
            override=self.OVERRIDE,
            FAGI_STUB_COMPOSE_BUILD="fail",
        )

        assert code == 1
        assert (
            "docker compose build worker-extra sidecar failed; the output above"
            " names the error. Fix it, then re-run ./bin/install." in stderr
        )
        assert not (state / "up.argv").exists()

    def test_both_installers_read_the_resolved_image_not_the_env_file(self) -> None:
        shell = _read(INSTALL_SH)
        powershell = _read(INSTALL_PS1)
        assert "compose_env_value FI_COLLECTOR_VERSION" not in shell
        assert "Get-ComposeEnvValue 'FI_COLLECTOR_VERSION'" not in powershell
        assert "(( DISTRIBUTED == 1 && FROM_SOURCE == 0 ))" in shell
        assert "$IsDistributed -and -not $FromSource -and $collectorImage" in (
            powershell
        )
        assert '$DC build "${build_services[@]}"' in shell
        assert "Invoke-Compose build @buildServices" in powershell

    @pytest.mark.parametrize(
        ("setting", "from_source", "override", "shell_env", "pull", "build", "up"),
        [
            pytest.param(
                "export FI_COLLECTOR_VERSION=v1.52.0\n",
                False,
                "",
                {},
                PINNED_PULL,
                [],
                UP_NO_BUILD,
                id="export",
            ),
            pytest.param(
                "  FI_COLLECTOR_VERSION=v1.52.0\n",
                False,
                "",
                {},
                PINNED_PULL,
                [],
                UP_NO_BUILD,
                id="indented",
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION = v1.52.0\n",
                False,
                "",
                {},
                PINNED_PULL,
                [],
                UP_NO_BUILD,
                id="spaced",
            ),
            pytest.param(
                'FI_COLLECTOR_VERSION="local"\n',
                False,
                "",
                {},
                BUILT_PULL,
                [],
                UP_BUILD,
                id="double-quoted",
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION='local'\n",
                False,
                "",
                {},
                BUILT_PULL,
                [],
                UP_BUILD,
                id="single-quoted",
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION=local # built from source\n",
                False,
                "",
                {},
                BUILT_PULL,
                [],
                UP_BUILD,
                id="comment",
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION=v1.53.0\n",
                False,
                "",
                {"FI_COLLECTOR_VERSION": "local"},
                BUILT_PULL,
                [],
                UP_BUILD,
                id="local-in-the-shell",
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION=v1.52.0\n",
                True,
                "",
                {"FI_COLLECTOR_VERSION": "v1.52.0"},
                FROM_SOURCE_PULL,
                [],
                UP_BUILD,
                id="from-source-over-a-shell-pin",
            ),
            pytest.param(
                "FI_COLLECTOR_VERSION=v1.52.0\n"
                "COMPOSE_FILE=docker-compose.distributed.yml:docker-compose.override.yml\n",
                False,
                OVERRIDE,
                {},
                OVERRIDE_PINNED_PULL,
                OVERRIDE_BUILD,
                UP_NO_BUILD,
                id="override",
            ),
        ],
    )
    def test_power_shell_installer_reads_the_resolved_collector_image(
        self,
        tmp_path: Path,
        setting: str,
        from_source: bool,
        override: str,
        shell_env: dict[str, str],
        pull: list[str],
        build: list[str],
        up: list[str],
    ) -> None:
        if shutil.which("pwsh") is None:
            pytest.skip("pwsh is unavailable")

        result, repo, state = (
            TestInstallersKeepAPinnedCollector._power_shell_pull_and_up(
                tmp_path, setting, from_source, override, **shell_env
            )
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Containers started" in result.stdout
        assert _lines(state / "pull.argv") == pull
        assert _lines(state / "compose_build.argv") == build
        assert _lines(state / "up.argv") == up
        if build:
            assert _lines(state / "compose_calls.log") == ["build", "up"]
        if from_source:
            assert _env_values(repo)["FI_COLLECTOR_VERSION"] == "local"
