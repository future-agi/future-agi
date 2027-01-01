import errno
import importlib.util
import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[2] / "entrypoint.sh"
HEALTHCHECK = Path(__file__).resolve().parents[2] / "docker" / "healthcheck.py"


def _guard_source() -> str:
    source = ENTRYPOINT.read_text()
    start = source.index("# Hosted application startup is mutation-free by default.")
    end = source.index("# Disable bytecode compilation")
    return source[start:end]


def _startup_source() -> str:
    source = ENTRYPOINT.read_text()
    start = source.index("# Run startup checks for services that need them")
    end = source.index("should_register_temporal_schedules()", start)
    return source[start:end]


def _run_guard(
    value: str | None,
    *,
    env_type: str = "development",
    service_type: str = "backend",
    mutation_mode: str | None = None,
    cloud_deployment: str | None = None,
    fast_startup: str = "false",
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["ENV_TYPE"] = env_type
    env["SERVICE_TYPE"] = service_type
    if value is None:
        env.pop("NO_STARTUP_DB_MUTATIONS", None)
    else:
        env["NO_STARTUP_DB_MUTATIONS"] = value
    if mutation_mode is None:
        env.pop("STARTUP_DB_MUTATION_MODE", None)
    else:
        env["STARTUP_DB_MUTATION_MODE"] = mutation_mode
    if cloud_deployment is None:
        env.pop("CLOUD_DEPLOYMENT", None)
    else:
        env["CLOUD_DEPLOYMENT"] = cloud_deployment
    return subprocess.run(
        ["bash"],
        input=(
            f"FAST_STARTUP={fast_startup}\n"
            f"{_guard_source()}\n"
            'printf "%s:%s:%s" "$NO_STARTUP_DB_MUTATIONS" "$FAST_STARTUP" '
            '"$STARTUP_DB_MUTATION_MODE"\n'
        ),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "false:false:disabled"),
        ("false", "false:false:disabled"),
        ("true", "true:false:disabled"),
    ],
)
def test_entrypoint_guard_development_default_and_explicit_modes(value, expected):
    completed = _run_guard(value)

    assert completed.returncode == 0
    assert completed.stdout.endswith(expected)


@pytest.mark.parametrize("value", ["", "TRUE", "False", " true ", "1", "yes"])
def test_entrypoint_guard_rejects_ambiguous_values(value):
    completed = _run_guard(value)

    assert completed.returncode == 64
    assert "must be exactly 'true' or 'false'" in completed.stdout


@pytest.mark.parametrize("env_type", ["prod", "production", "staging"])
def test_entrypoint_hosted_startup_defaults_to_mutation_free(env_type):
    completed = _run_guard(None, env_type=env_type)

    assert completed.returncode == 0
    assert completed.stdout.endswith("true:false:disabled")


@pytest.mark.parametrize("cloud_deployment", ["US", "EU", "DEV"])
def test_entrypoint_cloud_deployment_defaults_to_mutation_free(cloud_deployment):
    completed = _run_guard(None, cloud_deployment=cloud_deployment)

    assert completed.returncode == 0
    assert completed.stdout.endswith("true:false:disabled")


@pytest.mark.parametrize(
    ("service_type", "mutation_mode"),
    [
        ("backend", "disabled"),
        ("backend", "operator"),
        ("bootstrap", "disabled"),
        ("temporal-schedules", "disabled"),
    ],
)
def test_entrypoint_hosted_false_requires_dedicated_operator_job(
    service_type, mutation_mode
):
    completed = _run_guard(
        "false",
        env_type="production",
        service_type=service_type,
        mutation_mode=mutation_mode,
    )

    assert completed.returncode == 64
    assert "hosted database mutations require" in completed.stdout


def test_entrypoint_hosted_operator_bootstrap_is_explicitly_allowed():
    completed = _run_guard(
        None,
        env_type="production",
        service_type="bootstrap",
        mutation_mode="operator",
        fast_startup="true",
    )

    assert completed.returncode == 0
    assert completed.stdout.endswith("false:false:operator")


def test_entrypoint_hosted_operator_bootstrap_rejects_explicit_mutation_guard():
    completed = _run_guard(
        "true",
        env_type="production",
        service_type="bootstrap",
        mutation_mode="operator",
    )

    assert completed.returncode == 64
    assert (
        "operator bootstrap requires NO_STARTUP_DB_MUTATIONS=false" in completed.stdout
    )


@pytest.mark.parametrize("mutation_mode", [None, "disabled"])
def test_entrypoint_hosted_bootstrap_without_operator_mode_fails_instead_of_noop(
    mutation_mode,
):
    completed = _run_guard(
        None,
        env_type="production",
        service_type="bootstrap",
        mutation_mode=mutation_mode,
    )

    assert completed.returncode == 64
    assert (
        "hosted bootstrap requires STARTUP_DB_MUTATION_MODE=operator"
        in completed.stdout
    )


def test_entrypoint_rejects_unknown_mutation_mode():
    completed = _run_guard(None, mutation_mode="enabled")

    assert completed.returncode == 64
    assert "STARTUP_DB_MUTATION_MODE must be exactly" in completed.stdout


def test_entrypoint_mutation_guard_does_not_force_fast_startup():
    assert 'elif [ "$NO_STARTUP_DB_MUTATIONS" = "true" ]; then' not in _guard_source()
    assert "\n    FAST_STARTUP=true\n" not in _guard_source()


def test_entrypoint_mutation_free_full_startup_executes_only_read_only_setup():
    completed = subprocess.run(
        ["bash"],
        input=(
            "FAST_STARTUP=false\n"
            "NO_STARTUP_DB_MUTATIONS=true\n"
            "SERVICE_TYPE=backend\n"
            "ENV_TYPE=prod\n"
            'wait_for_db() { echo "READ:wait_for_db"; }\n'
            'collect_static() { echo "LOCAL:collect_static"; }\n'
            'validate_django() { echo "READ:validate_django"; }\n'
            'create_cache_table() { echo "MUTATION:create_cache_table"; }\n'
            'run_migrations() { echo "MUTATION:run_migrations"; }\n'
            'python() { echo "MUTATION:python $*"; }\n'
            f"{_startup_source()}\n"
        ),
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "READ:wait_for_db" in completed.stdout
    assert "LOCAL:collect_static" in completed.stdout
    assert "READ:validate_django" in completed.stdout
    assert "MUTATION:" not in completed.stdout


def test_entrypoint_mutation_free_setup_and_schedule_registration_are_guarded():
    source = ENTRYPOINT.read_text()
    startup_boundary = source.index('if [ "$FAST_STARTUP" != "true" ]; then')
    schedule_function = source.index(
        "should_register_temporal_schedules()", startup_boundary
    )
    schedule_boundary = source.index(
        'if [ "$NO_STARTUP_DB_MUTATIONS" = "true" ]; then', schedule_function
    )

    assert startup_boundary < schedule_function < schedule_boundary
    startup_block = source[startup_boundary:schedule_function]
    assert "wait_for_db" in startup_block
    mutation_free_branch = startup_block.index(
        'if [ "$NO_STARTUP_DB_MUTATIONS" = "true" ]; then'
    )
    mutating_branch = startup_block.index("    else\n", mutation_free_branch)
    for mutation in (
        "bootstrap_postgres",
        "create_cache_table",
        "run_migrations",
    ):
        assert mutation not in startup_block[mutation_free_branch:mutating_branch]
        assert mutation in startup_block[mutating_branch:]
    schedule_block = source[schedule_boundary : source.index("# Start the appropriate")]
    assert "skipping Temporal schedule registration" in schedule_block
    assert "python manage.py register_temporal_schedules" in schedule_block


def test_entrypoint_guard_defaults_by_environment_without_loose_expansion():
    source = ENTRYPOINT.read_text()

    assert "NO_STARTUP_DB_MUTATIONS:-true" not in source
    assert "CLOUD_STARTUP" in _guard_source()
    assert "NO_STARTUP_DB_MUTATIONS=true" in _guard_source()
    assert "NO_STARTUP_DB_MUTATIONS=false" in _guard_source()


def test_entrypoint_exposes_one_shot_bootstrap_service():
    source = ENTRYPOINT.read_text()

    assert '"backend"|"worker"|"beat"|"grpc")' in source
    assert 'if [ "$SERVICE_TYPE" = "bootstrap" ]; then' in source
    assert 'python manage.py bootstrap_postgres "${bootstrap_args[@]}"' in source
    assert (
        '"bootstrap")\n        echo "One-shot database bootstrap completed successfully"'
        in source
    )
    # Single-process bootstrap runs wait, cache table, migrate, seeds, and
    # optional checks/schedules inside one Django process, never ephemeral
    # collectstatic or duplicate schedule registration.
    block = source[
        source.index("bootstrap_registered_schedules=false") : source.index(
            "# Start the appropriate service"
        )
    ]
    completed = subprocess.run(
        ["bash"],
        input=(
            "set -e\n"
            "FAST_STARTUP=false\n"
            "NO_STARTUP_DB_MUTATIONS=false\n"
            "SERVICE_TYPE=bootstrap\n"
            "ENV_TYPE=local\n"
            "DB_WAIT_TIMEOUT=45\n"
            "REGISTER_TEMPORAL_SCHEDULES=true\n"
            'wait_for_db() { echo "CALL:wait_for_db"; }\n'
            'collect_static() { echo "CALL:collect_static"; }\n'
            'validate_django() { echo "CALL:validate_django"; }\n'
            'create_cache_table() { echo "CALL:create_cache_table"; }\n'
            'run_migrations() { echo "CALL:run_migrations"; }\n'
            'python() { echo "CALL:python $*"; }\n'
            f"{block}\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    calls = [line for line in completed.stdout.splitlines() if line.startswith("CALL:")]
    assert calls == [
        "CALL:python manage.py bootstrap_postgres --wait-timeout 45 --with-temporal-schedules"
    ]

    # When REGISTER_TEMPORAL_SCHEDULES=false, no --with-temporal-schedules flag
    # is passed and no follow-up register_temporal_schedules runs.
    completed_no_sched = subprocess.run(
        ["bash"],
        input=(
            "set -e\n"
            "FAST_STARTUP=false\n"
            "NO_STARTUP_DB_MUTATIONS=false\n"
            "SERVICE_TYPE=bootstrap\n"
            "ENV_TYPE=prod\n"
            "DB_WAIT_TIMEOUT=60\n"
            "REGISTER_TEMPORAL_SCHEDULES=false\n"
            'wait_for_db() { echo "CALL:wait_for_db"; }\n'
            'collect_static() { echo "CALL:collect_static"; }\n'
            'validate_django() { echo "CALL:validate_django"; }\n'
            'create_cache_table() { echo "CALL:create_cache_table"; }\n'
            'run_migrations() { echo "CALL:run_migrations"; }\n'
            'python() { echo "CALL:python $*"; }\n'
            f"{block}\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed_no_sched.returncode == 0, completed_no_sched.stderr
    calls_no_sched = [
        line
        for line in completed_no_sched.stdout.splitlines()
        if line.startswith("CALL:")
    ]
    assert calls_no_sched == [
        "CALL:python manage.py bootstrap_postgres --wait-timeout 60 --validate-deploy"
    ]

    # When NO_STARTUP_DB_MUTATIONS=true and FAST_STARTUP=false, bootstrap
    # still waits for the database without running any mutation command.
    completed_guarded = subprocess.run(
        ["bash"],
        input=(
            "set -e\n"
            "FAST_STARTUP=false\n"
            "NO_STARTUP_DB_MUTATIONS=true\n"
            "SERVICE_TYPE=bootstrap\n"
            "ENV_TYPE=local\n"
            "DB_WAIT_TIMEOUT=30\n"
            "REGISTER_TEMPORAL_SCHEDULES=true\n"
            'wait_for_db() { echo "CALL:wait_for_db"; }\n'
            'collect_static() { echo "CALL:collect_static"; }\n'
            'validate_django() { echo "CALL:validate_django"; }\n'
            'create_cache_table() { echo "CALL:create_cache_table"; }\n'
            'run_migrations() { echo "CALL:run_migrations"; }\n'
            'python() { echo "CALL:python $*"; }\n'
            f"{block}\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed_guarded.returncode == 0, completed_guarded.stderr
    calls_guarded = [
        line
        for line in completed_guarded.stdout.splitlines()
        if line.startswith("CALL:")
    ]
    assert calls_guarded == ["CALL:wait_for_db"]


def test_entrypoint_mutation_free_backend_still_collects_static_assets():
    source = ENTRYPOINT.read_text()
    static_guard = source.index(
        'if [ "$FAST_STARTUP" = "true" ] && [ "$NO_STARTUP_DB_MUTATIONS" = "true" ] && [ "$SERVICE_TYPE" = "backend" ]; then'
    )

    assert "collect_static" in source[static_guard : static_guard + 220]


@pytest.mark.parametrize(
    ("service", "guard", "register", "result", "exit_code", "calls"),
    [
        ("bootstrap", "false", "true", 7, 1, 1),
        ("bootstrap", "false", "true", 0, 0, 1),
        ("backend", "false", "true", 7, 0, 1),
        ("bootstrap", "true", "true", 7, 0, 0),
        ("backend", "true", "true", 7, 0, 0),
        ("bootstrap", "false", "false", 7, 0, 0),
    ],
)
def test_single_bootstrap_registrar_cannot_succeed_without_schedules(
    service, guard, register, result, exit_code, calls
):
    source = ENTRYPOINT.read_text()
    block = source[
        source.index("should_register_temporal_schedules()") : source.index(
            "# Start the appropriate service"
        )
    ]
    completed = subprocess.run(
        ["bash"],
        input=(
            f"set -e\nSERVICE_TYPE={service}\nNO_STARTUP_DB_MUTATIONS={guard}\n"
            f"REGISTER_TEMPORAL_SCHEDULES={register}\n"
            f'python() {{ echo "SCHEDULE_CALL:$*"; return {result}; }}\n'
            f'{block}\necho "CONTINUED"\n'
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == exit_code
    assert (
        completed.stdout.count("SCHEDULE_CALL:manage.py register_temporal_schedules")
        == calls
    )
    assert ("CONTINUED" in completed.stdout) == (exit_code == 0)


def _run_schedule_registrar(
    *, guard: str, result: int = 0, register: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run registration and the service dispatch exactly as the image does."""
    source = ENTRYPOINT.read_text()
    block = source[source.index("should_register_temporal_schedules()") :]
    register_line = (
        "" if register is None else f"REGISTER_TEMPORAL_SCHEDULES={register}\n"
    )
    return subprocess.run(
        ["bash"],
        input=(
            f"set -e\nSERVICE_TYPE=temporal-schedules\nENV_TYPE=prod\n"
            f"NO_STARTUP_DB_MUTATIONS={guard}\n{register_line}"
            f'python() {{ echo "SCHEDULE_CALL:$*"; return {result}; }}\n'
            f"{block}\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


@pytest.mark.parametrize("guard", ["true", "false"])
@pytest.mark.parametrize("register", [None, "true", "false"])
def test_schedule_registrar_registers_every_deploy_without_db_mutations(
    guard, register
):
    # Production pods run with NO_STARTUP_DB_MUTATIONS=true, which is why
    # sweep-stranded-eval-tasks (v1.41.2) was never created there. The
    # one-shot registrar must register regardless, and exactly once.
    completed = _run_schedule_registrar(guard=guard, register=register)

    assert completed.returncode == 0, completed.stdout
    assert completed.stdout.count("SCHEDULE_CALL:") == 1
    assert "SCHEDULE_CALL:manage.py register_temporal_schedules\n" in completed.stdout
    assert "Temporal schedule registration completed" in completed.stdout
    assert "Unknown SERVICE_TYPE" not in completed.stdout


def test_schedule_registrar_fails_the_job_when_registration_fails():
    completed = _run_schedule_registrar(guard="true", result=7)

    assert completed.returncode == 1
    assert "Temporal schedule registration failed" in completed.stdout
    assert "Temporal schedule registration completed" not in completed.stdout


@pytest.mark.parametrize("guard", ["true", "false"])
def test_schedule_registrar_startup_touches_no_database(guard):
    completed = subprocess.run(
        ["bash"],
        input=(
            "FAST_STARTUP=false\n"
            f"NO_STARTUP_DB_MUTATIONS={guard}\n"
            "SERVICE_TYPE=temporal-schedules\n"
            "ENV_TYPE=prod\n"
            'wait_for_db() { echo "DB:wait_for_db"; }\n'
            'collect_static() { echo "DB:collect_static"; }\n'
            'validate_django() { echo "DB:validate_django"; }\n'
            'create_cache_table() { echo "DB:create_cache_table"; }\n'
            'run_migrations() { echo "DB:run_migrations"; }\n'
            'python() { echo "DB:python $*"; }\n'
            f"{_startup_source()}\n"
        ),
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "DB:" not in completed.stdout


@pytest.mark.parametrize(
    ("env_type", "args", "wait_status", "register_status", "expected_status"),
    [
        ("production", [], 0, 0, 0),
        ("development", [], 0, 0, 0),  # even with schedule registration enabled
        ("staging", [], 17, 0, 17),
        ("prod", [], 0, 23, 23),
        ("prod", ["--verbosity=2"], 0, 0, 64),
    ],
    ids=["hosted", "local", "unreachable", "registration-failed", "extra-argument"],
)
def test_search_attribute_registrar_only_waits_and_registers(
    tmp_path, env_type, args, wait_status, register_status, expected_status
):
    # Exercise the full entrypoint with an isolated backend directory. Record
    # every management command, including any unexpected DB or schedule setup.
    calls = tmp_path / "calls"
    calls.touch()
    (tmp_path / "python").symlink_to(sys.executable)
    helpers = tmp_path / "tfc/management/commands"
    helpers.mkdir(parents=True)
    (helpers / "bootstrap_install.py").write_text(
        "def endpoint(value, default_port):\n"
        "    assert value == 'registrar-host:8723' and default_port == 7233\n"
        "    return 'registrar-host', 8723\n"
        "def wait_tcp(name, host, port, timeout, log):\n"
        "    assert (host, port) == ('registrar-host', 8723) and 0 < timeout <= 600\n"
        "    with open('calls', 'a') as f: print('wait', file=f)\n"
        f"    if {wait_status}: raise SystemExit({wait_status})\n"
    )
    (tmp_path / "manage.py").write_text(
        "import sys\nwith open('calls', 'a') as f: print(*sys.argv[1:], file=f)\n"
        f"sys.exit({register_status})\n"
    )
    source = ENTRYPOINT.read_text().replace("cd /app/backend", 'cd "$PWD"')
    completed = subprocess.run(
        ["bash", "-c", source, "entrypoint.sh", *args],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "SERVICE_TYPE": "temporal-search-attributes",
            "ENV_TYPE": env_type,
            "TEMPORAL_HOST": "registrar-host:8723",
            "REGISTER_TEMPORAL_SCHEDULES": "true",
        },
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == expected_status, (completed.stdout, completed.stderr)
    expected_calls = [] if args else ["wait"]
    if not args and not wait_status:
        expected_calls.append("register_eval_task_search_attributes")
    assert calls.read_text().splitlines() == expected_calls


def _run_wait_for_db(output: str, status: int) -> subprocess.CompletedProcess[str]:
    source = ENTRYPOINT.read_text()
    start = source.index("# Reduce failed database check output")
    block = source[start : source.index("# Function to run migrations", start)]
    env = {**os.environ, "FAKE_DB_OUTPUT": output, "FAKE_DB_STATUS": str(status)}
    return subprocess.run(
        ["bash"],
        input=(
            "set -e\nDB_WAIT_TIMEOUT=4\nsleep() { :; }\n"
            'python() { if [ -n "$FAKE_DB_OUTPUT" ]; then '
            'printf \'%s\\n\' "$FAKE_DB_OUTPUT" >&2; fi; return "$FAKE_DB_STATUS"; }\n'
            f'{block}\nwait_for_db\necho "CONTINUED"\n'
        ),
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def test_wait_for_db_shows_redacted_real_error_on_timeout():
    output = (
        "Traceback (most recent call last):\n"
        '  File "/app/backend/manage.py", line 22, in <module>\n'
        "    raise OperationalError(dsn)\n"
        "django.db.utils.OperationalError: connection to server at "
        '"db" (172.18.0.2), port 5432 failed: FATAL:  password authentication '
        'failed for user "fa" dsn=postgresql://fa:uri-secret@db:5432/fa '
        "'password': 'quoted secret' PGPASSWORD=env-secret password=dsn;tail-secret\n"
        "\tIs the server running on that host and accepting TCP/IP connections?\n"
    )
    completed = _run_wait_for_db(output, 1)

    assert completed.returncode == 1
    assert "CONTINUED" not in completed.stdout
    assert completed.stdout.count("Database not ready, waiting...") == 2
    assert "ERROR: Database connection timeout after 4s" in completed.stdout
    expected = (
        "Last database error: django.db.utils.OperationalError: connection to "
        'server at "db" (172.18.0.2), port 5432 failed: FATAL:  password '
        'authentication failed for user "fa" dsn=*** '
        "'password': *** PGPASSWORD=***\n"
    )
    assert expected in completed.stdout
    combined = completed.stdout + completed.stderr
    for secret in (
        "uri-secret",
        "dsn;",
        "tail-secret",
        "env-secret",
        "quoted secret",
        "postgresql://",
        "fa:",
    ):
        assert secret not in combined
    assert "volume" not in combined.lower()


def _summarize_db_error(output: str) -> str:
    source = ENTRYPOINT.read_text()
    start = source.index("# Reduce failed database check output")
    block = source[start : source.index("# Function to wait for database", start)]
    completed = subprocess.run(
        ["bash"],
        input=f'{block}\ndb_error_summary "$FAKE_DB_OUTPUT"\n',
        env={**os.environ, "FAKE_DB_OUTPUT": output},
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    return completed.stdout


@pytest.mark.parametrize(
    ("output", "expected", "secret"),
    [
        (
            "OperationalError: password='it\\'s secret' rejected",
            "OperationalError: password=*** rejected",
            "secret",
        ),
        (
            'OperationalError: password="it\\"s secret" rejected',
            "OperationalError: password=*** rejected",
            "secret",
        ),
        (
            "OperationalError: password='open sesame",
            "OperationalError: password=***",
            "sesame",
        ),
        (
            "OperationalError: password=open sesame",
            "OperationalError: password=***",
            "sesame",
        ),
        (
            "OperationalError: password=p:ss@word tail",
            "OperationalError: password=***",
            "ss@word",
        ),
        (
            "OperationalError: could not connect to fa:pw-secret@db:5432",
            "OperationalError: could not connect to ***@db:5432",
            "pw-secret",
        ),
        (
            "OperationalError: passwd=pw-secret",
            "OperationalError: passwd=***",
            "pw-secret",
        ),
        (
            "OperationalError: PASSWD=pw-secret",
            "OperationalError: PASSWD=***",
            "pw-secret",
        ),
        (
            "OperationalError: pwd=pw-secret",
            "OperationalError: pwd=***",
            "pw-secret",
        ),
        (
            "OperationalError: PGPASSWORD=env-secret",
            "OperationalError: PGPASSWORD=***",
            "env-secret",
        ),
        (
            "OperationalError: 'password': 'quoted secret', 'host': 'db'",
            "OperationalError: 'password': ***, 'host': 'db'",
            "quoted secret",
        ),
    ],
    ids=[
        "single-quoted-escaped-quote",
        "double-quoted-escaped-quote",
        "unterminated-quote",
        "unquoted-with-space",
        "password-before-user-secret-host",
        "user-secret-host",
        "passwd",
        "passwd-upper",
        "pwd",
        "pgpassword",
        "quoted-keeps-tail",
    ],
)
def test_db_error_summary_redacts_password_forms(output, expected, secret):
    summary = _summarize_db_error(output)

    assert summary == f"{expected}\n"
    assert secret not in summary


def test_wait_for_db_reports_elapsed_seconds():
    completed = _run_wait_for_db("OperationalError: down", 1)

    assert "Database not ready, waiting... (0s/4s): OperationalError: down" in (
        completed.stdout
    )
    assert "Database not ready, waiting... (2s/4s): OperationalError: down" in (
        completed.stdout
    )


def test_wait_for_db_prefers_the_cause_over_a_trailing_hint():
    completed = _run_wait_for_db(
        'FATAL:  database "tfc" does not exist\nHINT:  check PG_DB\n', 1
    )

    assert completed.returncode == 1
    expected = 'Last database error: FATAL:  database "tfc" does not exist\n'
    assert expected in completed.stdout


def test_wait_for_db_without_output_still_times_out():
    completed = _run_wait_for_db("", 1)

    assert completed.returncode == 1
    assert completed.stdout.count("Database not ready, waiting...") == 2
    assert "ERROR: Database connection timeout after 4s" in completed.stdout
    assert "Last database error: no output" in completed.stdout


def test_wait_for_db_returns_when_database_is_ready():
    completed = _run_wait_for_db("System check identified no issues (0 silenced).", 0)

    assert completed.returncode == 0
    assert "Database is ready!" in completed.stdout
    assert "CONTINUED" in completed.stdout


def test_backend_forwards_sigterm_so_granian_drains_in_flight_requests(tmp_path):
    # The runtime signals only PID 1 (this script). A foreground granian never
    # saw SIGTERM: bash defers its trap until the child exits, so the pod was
    # SIGKILLed with requests in flight at the end of the grace period.
    stub = tmp_path / "granian"
    stub.write_text(
        "#!/bin/bash\n"
        "trap 'echo GRANIAN_TERM; exit 0' TERM\n"
        "echo GRANIAN_UP\n"
        "for _ in $(seq 1 50); do sleep 0.1; done\n"
        "echo GRANIAN_EXITED_UNSIGNALLED\n"
    )
    stub.chmod(0o755)
    source = ENTRYPOINT.read_text()
    script = tmp_path / "backend.sh"
    script.write_text(
        "set -e\nSERVICE_TYPE=backend\nENV_TYPE=prod\nNO_STARTUP_DB_MUTATIONS=true\n"
        "ENABLE_HTTP=true\nENABLE_GRPC=false\nGRANIAN_WORKERS=1\nGRANIAN_THREADS=1\n"
        f"{source[source.index('should_register_temporal_schedules()') :]}"
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    process = subprocess.Popen(
        ["bash", str(script)], stdout=subprocess.PIPE, text=True, env=env
    )
    try:
        for line in process.stdout:
            if line.strip() == "GRANIAN_UP":
                break
        time.sleep(0.3)  # let the script reach its wait, as a pod would
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
    finally:
        process.kill()

    assert "GRANIAN_TERM" in output
    assert "GRANIAN_EXITED_UNSIGNALLED" not in output
    assert process.returncode == 0


def test_backend_stops_an_http_server_still_draining_at_the_deadline(tmp_path):
    # A server that ignores TERM (a worker stuck in a long stream) is stopped
    # with KILL once the drain deadline passes, so the drain ends before the
    # pod's grace period rather than at its SIGKILL.
    stub = tmp_path / "granian"
    stub.write_text(
        "#!/bin/bash\n"
        "trap 'echo GRANIAN_TERM' TERM\n"
        "echo GRANIAN_UP\n"
        "for _ in $(seq 1 150); do sleep 0.1; done\n"
        "echo GRANIAN_EXITED_UNSIGNALLED\n"
    )
    stub.chmod(0o755)
    source = ENTRYPOINT.read_text()
    script = tmp_path / "backend.sh"
    script.write_text(
        "set -e\nSERVICE_TYPE=backend\nENV_TYPE=prod\nNO_STARTUP_DB_MUTATIONS=true\n"
        "ENABLE_HTTP=true\nENABLE_GRPC=false\nGRANIAN_WORKERS=4\nGRANIAN_THREADS=1\n"
        "BACKEND_DRAIN_TIMEOUT_SECONDS=2\n"
        f"{source[source.index('should_register_temporal_schedules()') :]}"
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    process = subprocess.Popen(
        ["bash", str(script)], stdout=subprocess.PIPE, text=True, env=env
    )
    try:
        for line in process.stdout:
            if line.strip() == "GRANIAN_UP":
                break
        time.sleep(0.3)  # let the script reach its wait, as a pod would
        signalled = time.monotonic()
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=12)
        elapsed = time.monotonic() - signalled
    finally:
        process.kill()

    assert "GRANIAN_TERM" in output
    assert "still draining at the deadline" in output
    assert "GRANIAN_EXITED_UNSIGNALLED" not in output
    assert process.returncode == 0
    # Stopped at the deadline (2 s, counted in whole seconds), well before the
    # stub would have finished on its own (15 s).
    assert 1 <= elapsed < 8


def _collect_static_source() -> str:
    source = ENTRYPOINT.read_text()
    start = source.index("collect_static() {")
    end = source.index("# Function to validate Django settings", start)
    return source[start:end]


def _run_collect_static(
    *,
    marker: Path,
    static_dir: Path,
    python_exit: int = 0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash"],
        input=(
            "set -e\n"
            f'STATIC_COLLECTED_MARKER="{marker}"\n'
            f'STATIC_ROOT_DIR="{static_dir}"\n'
            f'python() {{ echo "CALL:python $*"; return {python_exit}; }}\n'
            f"{_collect_static_source()}\n"
            "collect_static\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def test_collect_static_skips_when_marker_and_nonempty_static_dir_exist(tmp_path):
    marker = tmp_path / "static-collected"
    marker.touch()
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "admin.css").write_text("body {}")

    completed = _run_collect_static(marker=marker, static_dir=static_dir)

    assert completed.returncode == 0, completed.stderr
    assert "skipping collectstatic" in completed.stdout
    assert "CALL:python" not in completed.stdout


def test_collect_static_runs_when_static_dir_is_empty_despite_marker(tmp_path):
    # Fail-safe for an empty volume or bind mount placed over STATIC_ROOT.
    marker = tmp_path / "static-collected"
    marker.touch()
    static_dir = tmp_path / "static"
    static_dir.mkdir()

    completed = _run_collect_static(marker=marker, static_dir=static_dir)

    assert completed.returncode == 0, completed.stderr
    assert "CALL:python manage.py collectstatic --noinput --clear" in completed.stdout


def test_collect_static_runs_when_static_dir_is_missing_despite_marker(tmp_path):
    marker = tmp_path / "static-collected"
    marker.touch()
    static_dir = tmp_path / "missing-static"

    completed = _run_collect_static(marker=marker, static_dir=static_dir)

    assert completed.returncode == 0, completed.stderr
    assert "CALL:python manage.py collectstatic --noinput --clear" in completed.stdout


def test_collect_static_runs_when_marker_is_missing_even_if_static_dir_populated(
    tmp_path,
):
    marker = tmp_path / "missing-marker"
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "stale.css").write_text("body {}")

    completed = _run_collect_static(marker=marker, static_dir=static_dir)

    assert completed.returncode == 0, completed.stderr
    assert "CALL:python manage.py collectstatic --noinput --clear" in completed.stdout


def test_dockerfile_oss_bakes_static_collected_marker_and_cleans_build_logs():
    dockerfile = (ENTRYPOINT.parent / "Dockerfile.oss").read_text()

    assert 'if [ "${IMAGE_VARIANT:-standard}" != "slim" ]; then' in dockerfile
    assert "FUTURE_AGI_TELEMETRY_DISABLED=true" in dockerfile
    assert "python manage.py collectstatic --noinput --clear -v 0" in dockerfile
    assert "touch /etc/futureagi/static-collected" in dockerfile
    assert "find tfc/logs logs -mindepth 1 -delete" in dockerfile
    assert "chown -R appuser:appuser static" in dockerfile


def _run_temporal_worker_branch(
    tmp_path: Path,
    *,
    env_type: str = "local",
    reload: str | None = None,
    all_queues: str = "false",
    task_queue: str = "default",
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    worker_stub = bin_dir / "temporal-worker"
    worker_stub.write_text('#!/bin/bash\necho "CALL:temporal-worker $*"\n')
    worker_stub.chmod(0o755)
    watch_stub = tmp_path / "watchfiles"
    watch_stub.write_text('#!/bin/bash\necho "CALL:watchfiles $*"\n')
    watch_stub.chmod(0o755)
    (tmp_path / "tfc").mkdir(exist_ok=True)

    source = ENTRYPOINT.read_text()
    defaults = source[
        source.index("GRANIAN_RELOAD=") : source.index("DB_WAIT_TIMEOUT=")
    ]
    tail = source[source.index("should_register_temporal_schedules()") :]
    script = tmp_path / "run.sh"
    reload_line = "" if reload is None else f'TEMPORAL_WORKER_RELOAD="{reload}"\n'
    script.write_text(
        "set -e\n"
        f'ENV_TYPE="{env_type}"\n'
        'SERVICE_TYPE="temporal-worker"\n'
        'NO_STARTUP_DB_MUTATIONS="true"\n'
        f'TEMPORAL_ALL_QUEUES="{all_queues}"\n'
        f'TEMPORAL_TASK_QUEUE="{task_queue}"\n'
        f"{reload_line}"
        f"{defaults}\n"
        f"{tail}\n"
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    for key in (
        "TEMPORAL_WORKER_RELOAD",
        "TEMPORAL_TARGET_MEMORY_USAGE",
        "TEMPORAL_EXCLUDED_QUEUES",
    ):
        env.pop(key, None)
    return subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def test_entrypoint_temporal_worker_reload_false_bypasses_watchfiles(tmp_path):
    all_q = _run_temporal_worker_branch(
        tmp_path, reload="false", all_queues="true", task_queue="default"
    )
    assert all_q.returncode == 0, all_q.stderr
    assert "CALL:temporal-worker --task-queue default --all-queues" in all_q.stdout
    assert "CALL:watchfiles" not in all_q.stdout

    single_q = _run_temporal_worker_branch(
        tmp_path, reload="false", all_queues="false", task_queue="simulation_runner"
    )
    assert single_q.returncode == 0, single_q.stderr
    assert "CALL:temporal-worker --task-queue simulation_runner" in single_q.stdout
    assert "--all-queues" not in single_q.stdout
    assert "CALL:watchfiles" not in single_q.stdout


def test_entrypoint_temporal_worker_defaults_to_direct_exec_without_watchfiles(
    tmp_path,
):
    completed = _run_temporal_worker_branch(
        tmp_path, env_type="local", reload=None, all_queues="true"
    )
    assert completed.returncode == 0, completed.stderr
    assert "CALL:temporal-worker --task-queue default --all-queues" in completed.stdout
    assert "CALL:watchfiles" not in completed.stdout


@pytest.mark.parametrize(
    ("env_type", "reload", "all_queues"),
    [
        ("local", "true", "true"),
        ("development", "1", "false"),
    ],
)
def test_entrypoint_temporal_worker_reload_opt_in_runs_watchfiles_in_dev(
    tmp_path, env_type, reload, all_queues
):
    completed = _run_temporal_worker_branch(
        tmp_path, env_type=env_type, reload=reload, all_queues=all_queues
    )
    assert completed.returncode == 0, completed.stderr
    assert "CALL:watchfiles --filter python" in completed.stdout
    assert "CALL:temporal-worker" not in completed.stdout
    if all_queues == "true":
        assert "--all-queues" in completed.stdout


@pytest.mark.parametrize(
    "env_type",
    ["prod", "production", "staging", "PROD", "PRODUCTION", "STAGING"],
)
def test_entrypoint_temporal_worker_ignores_reload_in_production_envs(
    tmp_path, env_type
):
    completed = _run_temporal_worker_branch(
        tmp_path, env_type=env_type, reload="true", all_queues="true"
    )
    assert completed.returncode == 0, completed.stderr
    assert "CALL:temporal-worker --task-queue default --all-queues" in completed.stdout
    assert "CALL:watchfiles" not in completed.stdout


def test_entrypoint_shell_syntax_valid():
    completed = subprocess.run(
        ["bash", "-n", str(ENTRYPOINT)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("env_type", ["prod", "production", "staging", "PRODUCTION"])
def test_entrypoint_production_env_variants_run_production_backend_and_startup(
    tmp_path, env_type
):
    backend_startup = subprocess.run(
        ["bash"],
        input=(
            "FAST_STARTUP=false\n"
            "NO_STARTUP_DB_MUTATIONS=true\n"
            "SERVICE_TYPE=backend\n"
            f'ENV_TYPE="{env_type}"\n'
            'wait_for_db() { echo "READ:wait_for_db"; }\n'
            'collect_static() { echo "LOCAL:collect_static"; }\n'
            'validate_django() { echo "READ:validate_django"; }\n'
            f"{_startup_source()}\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert backend_startup.returncode == 0, backend_startup.stderr
    assert "READ:validate_django" in backend_startup.stdout

    bootstrap_startup = subprocess.run(
        ["bash"],
        input=(
            "FAST_STARTUP=false\n"
            "NO_STARTUP_DB_MUTATIONS=false\n"
            "SERVICE_TYPE=bootstrap\n"
            f'ENV_TYPE="{env_type}"\n'
            'wait_for_db() { echo "READ:wait_for_db"; }\n'
            'python() { echo "CALL:python $*"; }\n'
            f"{_startup_source()}\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert bootstrap_startup.returncode == 0, bootstrap_startup.stderr
    assert "--validate-deploy" in bootstrap_startup.stdout

    granian_stub = tmp_path / "granian"
    granian_stub.write_text('#!/bin/bash\necho "CALL:granian $*"\n')
    granian_stub.chmod(0o755)
    python_stub = tmp_path / "python"
    python_stub.write_text('#!/bin/bash\necho "CALL:python $*"\n')
    python_stub.chmod(0o755)

    source = ENTRYPOINT.read_text()
    defaults = source[
        source.index("GRANIAN_RELOAD=") : source.index("DB_WAIT_TIMEOUT=")
    ]
    tail = source[source.index("should_register_temporal_schedules()") :]
    script = tmp_path / "backend_env.sh"
    script.write_text(
        "set -e\n"
        f'ENV_TYPE="{env_type}"\n'
        'SERVICE_TYPE="backend"\n'
        'NO_STARTUP_DB_MUTATIONS="true"\n'
        'ENABLE_HTTP="true"\n'
        'ENABLE_GRPC="true"\n'
        'GRANIAN_WORKERS="2"\n'
        'GRANIAN_THREADS="2"\n'
        f"{defaults}\n"
        f"{tail}\n"
        "wait\n"
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    env.pop("GRANIAN_RELOAD", None)
    backend_run = subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert backend_run.returncode == 0, backend_run.stderr
    assert "CALL:granian " in backend_run.stdout
    assert "--reload" not in backend_run.stdout
    assert "CALL:python manage.py grpcrunaioserver" in backend_run.stdout
    assert "grpcrunaioserver --dev" not in backend_run.stdout


def test_entrypoint_local_backend_keeps_dev_reload_and_grpc_dev(tmp_path):
    granian_stub = tmp_path / "granian"
    granian_stub.write_text('#!/bin/bash\necho "CALL:granian $*"\n')
    granian_stub.chmod(0o755)
    python_stub = tmp_path / "python"
    python_stub.write_text('#!/bin/bash\necho "CALL:python $*"\n')
    python_stub.chmod(0o755)

    source = ENTRYPOINT.read_text()
    defaults = source[
        source.index("GRANIAN_RELOAD=") : source.index("DB_WAIT_TIMEOUT=")
    ]
    tail = source[source.index("should_register_temporal_schedules()") :]
    script = tmp_path / "backend_local.sh"
    script.write_text(
        "set -e\n"
        'ENV_TYPE="local"\n'
        'SERVICE_TYPE="backend"\n'
        'NO_STARTUP_DB_MUTATIONS="true"\n'
        'ENABLE_HTTP="true"\n'
        'ENABLE_GRPC="true"\n'
        'GRANIAN_WORKERS="1"\n'
        'GRANIAN_THREADS="1"\n'
        f"{defaults}\n"
        f"{tail}\n"
        "wait\n"
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    env.pop("GRANIAN_RELOAD", None)
    backend_run = subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert backend_run.returncode == 0, backend_run.stderr
    assert "--reload" in backend_run.stdout
    assert "CALL:python manage.py grpcrunaioserver --dev" in backend_run.stdout


def _load_healthcheck():
    spec = importlib.util.spec_from_file_location("futureagi_healthcheck", HEALTHCHECK)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _write_fake_proc(
    proc_root: Path,
    pid: str,
    argv: list[bytes],
    state: str = "S",
    ppid: str = "1",
    starttime: int = 100,
) -> None:
    proc_dir = proc_root / pid
    proc_dir.mkdir(parents=True, exist_ok=True)
    (proc_dir / "cmdline").write_bytes(b"\0".join(argv) + b"\0")
    (proc_dir / "stat").write_text(
        f"{pid} (python) {state} {ppid} 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 "
        f"{starttime}\n"
    )


def test_healthcheck_watchfiles_pid1_requires_live_temporal_worker_child(
    tmp_path, monkeypatch, capsys
):
    healthcheck = _load_healthcheck()
    proc_root = tmp_path / "proc"
    _write_fake_proc(
        proc_root,
        "1",
        [
            b"/usr/local/bin/python",
            b"/usr/local/bin/watchfiles",
            b"--filter",
            b"python",
            b"python manage.py start_temporal_worker --task-queue default --all-queues",
            b"./tfc",
        ],
        ppid="0",
    )
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    # Child missing after crash / OOM kill -> unhealthy.
    assert healthcheck.main([]) == 1
    err = capsys.readouterr().err
    assert "temporal worker process is not running under watchfiles" in err

    # Zombie child -> still unhealthy.
    _write_fake_proc(
        proc_root,
        "42",
        [b"python", b"manage.py", b"start_temporal_worker", b"--all-queues"],
        state="Z",
        ppid="1",
    )
    assert healthcheck.main([]) == 1

    # Live child -> healthy.
    _write_fake_proc(
        proc_root,
        "42",
        [b"python", b"manage.py", b"start_temporal_worker", b"--all-queues"],
        state="S",
        ppid="1",
    )
    assert healthcheck.main([]) == 0


def test_healthcheck_watchfiles_under_init_requires_descendant_temporal_worker(
    tmp_path, monkeypatch
):
    healthcheck = _load_healthcheck()
    proc_root = tmp_path / "proc"
    _write_fake_proc(
        proc_root, "1", [b"/sbin/docker-init", b"--", b"/app/entrypoint.sh"], ppid="0"
    )
    _write_fake_proc(
        proc_root,
        "7",
        [
            b"/usr/local/bin/python",
            b"/usr/local/bin/watchfiles",
            b"--filter",
            b"python",
            b"python manage.py start_temporal_worker --task-queue default",
            b"./tfc",
        ],
        ppid="1",
    )
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    # Missing worker -> unhealthy.
    assert healthcheck.main([]) == 1

    # Unrelated worker whose PPID chain does not descend from PID 7 -> rejected.
    _write_fake_proc(
        proc_root,
        "99",
        [
            b"python",
            b"manage.py",
            b"start_temporal_worker",
            b"--task-queue",
            b"default",
        ],
        state="S",
        ppid="1",
    )
    assert healthcheck.main([]) == 1

    # Direct child of watchfiles PID 7 -> healthy.
    _write_fake_proc(
        proc_root,
        "19",
        [
            b"python",
            b"manage.py",
            b"start_temporal_worker",
            b"--task-queue",
            b"default",
        ],
        state="S",
        ppid="7",
    )
    assert healthcheck.main([]) == 0

    # Shell-wrapped grandchild under watchfiles PID 7 -> healthy while shell lives.
    _write_fake_proc(
        proc_root,
        "12",
        [b"/bin/sh", b"-c", b"python manage.py start_temporal_worker"],
        state="S",
        ppid="7",
    )
    _write_fake_proc(
        proc_root,
        "19",
        [
            b"python",
            b"manage.py",
            b"start_temporal_worker",
            b"--task-queue",
            b"default",
        ],
        state="S",
        ppid="12",
    )
    assert healthcheck.main([]) == 0

    # Zombie intermediate shell breaks live ancestry -> unhealthy.
    _write_fake_proc(
        proc_root,
        "12",
        [b"/bin/sh", b"-c", b"python manage.py start_temporal_worker"],
        state="Z",
        ppid="7",
    )
    assert healthcheck.main([]) == 1


def test_healthcheck_temporal_worker_fails_closed_on_procfs_errors(
    tmp_path, monkeypatch
):
    healthcheck = _load_healthcheck()
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    # Missing PROC_ROOT -> unhealthy (fail closed).
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(tmp_path / "missing-proc"))
    assert healthcheck.main([]) == 1

    # Existing PROC_ROOT without readable /proc/1/cmdline -> unhealthy.
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    assert healthcheck.main([]) == 1

    # Unreadable /proc listing -> unhealthy.
    _write_fake_proc(
        proc_root,
        "1",
        [b"python3", b"./bin/temporal-worker", b"--task-queue", b"default"],
        ppid="0",
    )

    def _raise_listdir(_path):
        raise PermissionError("procfs denied")

    with monkeypatch.context() as mp:
        mp.setattr(healthcheck.os, "listdir", _raise_listdir)
        assert healthcheck.main([]) == 1

    # Unreadable or malformed worker stat under watchfiles -> unhealthy.
    _write_fake_proc(
        proc_root,
        "1",
        [
            b"/usr/local/bin/python",
            b"/usr/local/bin/watchfiles",
            b"--filter",
            b"python",
            b"python manage.py start_temporal_worker",
        ],
        ppid="0",
    )
    _write_fake_proc(
        proc_root,
        "42",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="1",
    )
    # Malformed stat (missing ')', truncated < 20 fields, nonnumeric starttime,
    # invalid state token, or dead state 'x') -> fail closed.
    for bad_stat in (
        "42 python S bad-ppid\n",
        "42 (python) S 1 1 1 0 -1 0\n",
        "42 (python) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 abc\n",
        "42 (python) ? 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 120\n",
        "42 (python) Q 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 120\n",
        "42 (python) BOGUS 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 120\n",
        "42 (python) x 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 120\n",
    ):
        (proc_root / "42" / "stat").write_text(bad_stat)
        assert healthcheck.main([]) == 1

    # Unreadable worker stat (PermissionError) -> fail closed.
    _write_fake_proc(
        proc_root,
        "42",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="1",
        starttime=120,
    )
    real_open = open
    worker_stat = str(proc_root / "42" / "stat")

    def _deny_worker_stat(path, *args, **kwargs):
        if str(path) == worker_stat:
            raise PermissionError(errno.EACCES, "stat unreadable")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _deny_worker_stat)
        assert healthcheck.main([]) == 1

    # Unreadable unrelated PID cmdline (EACCES) fails closed even when a valid
    # worker exists; a vanished transient PID (ENOENT/ESRCH) still passes.
    _write_fake_proc(
        proc_root,
        "55",
        [b"python", b"-c", b"pass"],
        state="S",
        ppid="1",
        starttime=125,
    )
    unrelated_cmdline = str(proc_root / "55" / "cmdline")

    def _deny_unrelated_cmdline(path, *args, **kwargs):
        if str(path) == unrelated_cmdline:
            raise PermissionError(errno.EACCES, "cmdline denied")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _deny_unrelated_cmdline)
        assert healthcheck.main([]) == 1

    def _vanish_unrelated_cmdline(path, *args, **kwargs):
        if str(path) == unrelated_cmdline:
            raise FileNotFoundError(errno.ENOENT, "process exited")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _vanish_unrelated_cmdline)
        assert healthcheck.main([]) == 0

    def _esrch_unrelated_cmdline(path, *args, **kwargs):
        if str(path) == unrelated_cmdline:
            raise ProcessLookupError(errno.ESRCH, "no such process")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _esrch_unrelated_cmdline)
        assert healthcheck.main([]) == 0

    # Unreadable worker stat on a second worker fails closed even when PID 42
    # is valid, and malformed readable stat fails closed too.
    _write_fake_proc(
        proc_root,
        "43",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="1",
        starttime=130,
    )
    second_worker_stat = str(proc_root / "43" / "stat")

    def _deny_second_worker_stat(path, *args, **kwargs):
        if str(path) == second_worker_stat:
            raise PermissionError(errno.EACCES, "second stat denied")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _deny_second_worker_stat)
        assert healthcheck.main([]) == 1

    (proc_root / "43" / "stat").write_text("43 malformed\n")
    assert healthcheck.main([]) == 1

    # Unreadable supervisor stat under init -> fail closed.
    (proc_root / "43" / "stat").unlink()
    (proc_root / "43" / "cmdline").unlink()
    (proc_root / "43").rmdir()
    _write_fake_proc(
        proc_root, "1", [b"/sbin/docker-init", b"--", b"/app/entrypoint.sh"], ppid="0"
    )
    _write_fake_proc(
        proc_root,
        "7",
        [
            b"/usr/local/bin/python",
            b"/usr/local/bin/watchfiles",
            b"--filter",
            b"python",
            b"python manage.py start_temporal_worker",
        ],
        ppid="1",
    )
    supervisor_stat = str(proc_root / "7" / "stat")

    def _deny_supervisor_stat(path, *args, **kwargs):
        if str(path) == supervisor_stat:
            raise PermissionError(errno.EACCES, "supervisor stat unreadable")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _deny_supervisor_stat)
        assert healthcheck.main([]) == 1


def test_healthcheck_rejects_supervisor_pid_reuse_between_discovery_and_ancestry(
    tmp_path, monkeypatch
):
    healthcheck = _load_healthcheck()
    proc_root = tmp_path / "proc"
    _write_fake_proc(
        proc_root,
        "1",
        [b"/sbin/docker-init", b"--", b"/app/entrypoint.sh"],
        ppid="0",
        starttime=10,
    )
    _write_fake_proc(
        proc_root,
        "7",
        [
            b"/usr/local/bin/python",
            b"/usr/local/bin/watchfiles",
            b"--filter",
            b"python",
            b"python manage.py start_temporal_worker",
        ],
        ppid="1",
        starttime=100,
    )
    _write_fake_proc(
        proc_root,
        "19",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="7",
        starttime=120,
    )
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    # Baseline valid tree passes.
    assert healthcheck.main([]) == 0

    # Child predating supervisor starttime is rejected.
    _write_fake_proc(
        proc_root,
        "19",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="7",
        starttime=90,
    )
    assert healthcheck.main([]) == 1
    _write_fake_proc(
        proc_root,
        "19",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="7",
        starttime=120,
    )

    real_open = open
    sup_cmdline = str(proc_root / "7" / "cmdline")
    sup_stat = str(proc_root / "7" / "stat")

    # Case 1: PID 7 cmdline changes to another process before ancestry recheck.
    cmdline_reads = 0

    def _swap_sup_cmdline(path, *args, **kwargs):
        nonlocal cmdline_reads
        if str(path) == sup_cmdline:
            cmdline_reads += 1
            if cmdline_reads >= 2:
                return io.BytesIO(b"/bin/sleep\x0060\x00")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _swap_sup_cmdline)
        assert healthcheck.main([]) == 1

    # Case 2: PID 7 is reused by a newer watchfiles instance (changed starttime).
    stat_reads = 0
    reused_stat = "7 (python) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 250\n"

    def _swap_sup_stat(path, *args, **kwargs):
        nonlocal stat_reads
        if str(path) == sup_stat:
            stat_reads += 1
            if stat_reads >= 2:
                return io.StringIO(reused_stat)
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _swap_sup_stat)
        assert healthcheck.main([]) == 1


def test_healthcheck_rejects_worker_pid_reuse_before_revalidation(
    tmp_path, monkeypatch
):
    healthcheck = _load_healthcheck()
    proc_root = tmp_path / "proc"
    _write_fake_proc(
        proc_root,
        "1",
        [
            b"/usr/local/bin/python",
            b"/usr/local/bin/watchfiles",
            b"--filter",
            b"python",
            b"python manage.py start_temporal_worker",
        ],
        ppid="0",
        starttime=100,
    )
    _write_fake_proc(
        proc_root,
        "42",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="1",
        starttime=120,
    )
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    assert healthcheck.main([]) == 0

    real_open = open
    worker_cmdline = str(proc_root / "42" / "cmdline")
    worker_stat = str(proc_root / "42" / "stat")

    # Case 1: worker PID 42 is reused by an unrelated child of PID 1 right
    # before post-ancestry worker revalidation (3rd cmdline read).
    cmdline_reads = 0

    def _swap_worker_cmdline(path, *args, **kwargs):
        nonlocal cmdline_reads
        if str(path) == worker_cmdline:
            cmdline_reads += 1
            if cmdline_reads >= 3:
                return io.BytesIO(b"/bin/sleep\x0060\x00")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _swap_worker_cmdline)
        assert healthcheck.main([]) == 1
    assert cmdline_reads == 3

    # Case 2: worker PID 42 is reused by a newer worker instance (different
    # starttime) right before post-ancestry revalidation (3rd stat read).
    stat_reads = 0
    reused_worker_stat = "42 (python) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 260\n"

    def _swap_worker_stat(path, *args, **kwargs):
        nonlocal stat_reads
        if str(path) == worker_stat:
            stat_reads += 1
            if stat_reads >= 3:
                return io.StringIO(reused_worker_stat)
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _swap_worker_stat)
        assert healthcheck.main([]) == 1
    assert stat_reads == 3


def test_healthcheck_shell_wrapper_alone_or_with_zombie_worker_is_unhealthy(
    tmp_path, monkeypatch
):
    healthcheck = _load_healthcheck()
    proc_root = tmp_path / "proc"
    _write_fake_proc(
        proc_root,
        "1",
        [
            b"/usr/local/bin/python",
            b"/usr/local/bin/watchfiles",
            b"--filter",
            b"python",
            b"python manage.py start_temporal_worker --task-queue default",
            b"./tfc",
        ],
        ppid="0",
        starttime=100,
    )
    _write_fake_proc(
        proc_root,
        "12",
        [b"/bin/sh", b"-c", b"python manage.py start_temporal_worker"],
        state="S",
        ppid="1",
        starttime=110,
    )
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    # Live shell wrapper alone with no Python worker child -> unhealthy.
    assert healthcheck.main([]) == 1

    # Shell wrapper with extra exact argv tokens or python -c -> still unhealthy.
    _write_fake_proc(
        proc_root,
        "12",
        [
            b"/bin/bash",
            b"-c",
            b"sleep 60",
            b"python",
            b"manage.py",
            b"start_temporal_worker",
        ],
        state="S",
        ppid="1",
        starttime=110,
    )
    assert healthcheck.main([]) == 1

    _write_fake_proc(
        proc_root,
        "12",
        [
            b"python",
            b"-c",
            b"import time; time.sleep(60)",
            b"manage.py",
            b"start_temporal_worker",
        ],
        state="S",
        ppid="1",
        starttime=110,
    )
    assert healthcheck.main([]) == 1

    # Restore shell wrapper and add zombie Python worker child -> unhealthy.
    _write_fake_proc(
        proc_root,
        "12",
        [b"/bin/sh", b"-c", b"python manage.py start_temporal_worker"],
        state="S",
        ppid="1",
        starttime=110,
    )
    _write_fake_proc(
        proc_root,
        "19",
        [
            b"python",
            b"manage.py",
            b"start_temporal_worker",
            b"--task-queue",
            b"default",
        ],
        state="Z",
        ppid="12",
        starttime=120,
    )
    assert healthcheck.main([]) == 1

    # Replacing zombie child with a live Python worker under /bin/sh -> healthy.
    _write_fake_proc(
        proc_root,
        "19",
        [
            b"/usr/local/bin/python3",
            b"-u",
            b"-Wonce",
            b"/app/manage.py",
            b"start_temporal_worker",
            b"--task-queue",
            b"default",
        ],
        state="S",
        ppid="12",
        starttime=120,
    )
    assert healthcheck.main([]) == 0

    # Direct helper checks for valid Python launchers vs rejected wrappers.
    env_argv = [
        b"/usr/bin/env",
        b"PYTHONUNBUFFERED=1",
        b"python3",
        b"manage.py",
        b"start_temporal_worker",
    ]
    assert healthcheck._is_temporal_worker_process(env_argv)
    assert healthcheck._is_temporal_worker_process(
        [b"python", b"-m", b"django", b"start_temporal_worker"]
    )
    assert not healthcheck._is_temporal_worker_process(
        [b"/usr/bin/env", b"sh", b"-c", b"python manage.py start_temporal_worker"]
    )
    assert not healthcheck._is_temporal_worker_process(
        [b"python", b"manage.py", b"shell", b"-c", b"start_temporal_worker"]
    )
    assert not healthcheck._is_temporal_worker_process(
        [b"python", b"-m", b"http.server", b"start_temporal_worker"]
    )

    # Worker PID reused by a shell wrapper before revalidation -> unhealthy.
    real_open = open
    worker_cmdline = str(proc_root / "19" / "cmdline")
    cmdline_reads = 0

    def _swap_to_shell(path, *args, **kwargs):
        nonlocal cmdline_reads
        if str(path) == worker_cmdline:
            cmdline_reads += 1
            if cmdline_reads >= 3:
                return io.BytesIO(
                    b"/bin/sh\x00-c\x00python manage.py start_temporal_worker\x00"
                )
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _swap_to_shell)
        assert healthcheck.main([]) == 1
    assert cmdline_reads == 3


def test_healthcheck_dead_non_pid1_watchfiles_supervisor_fails_closed(
    tmp_path, monkeypatch
):
    healthcheck = _load_healthcheck()
    proc_root = tmp_path / "proc"
    _write_fake_proc(
        proc_root,
        "1",
        [b"/sbin/docker-init", b"--", b"/app/entrypoint.sh"],
        ppid="0",
        starttime=10,
    )
    watchfiles_argv = [
        b"/usr/local/bin/python",
        b"/usr/local/bin/watchfiles",
        b"--filter",
        b"python",
        b"python manage.py start_temporal_worker",
        b"./tfc",
    ]
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    # Dead non-PID-1 watchfiles supervisor (Z, X, or x) must fail closed rather
    # than leaving supervisors empty and reporting healthy.
    for dead_state in ("Z", "X", "x"):
        _write_fake_proc(
            proc_root,
            "7",
            watchfiles_argv,
            state=dead_state,
            ppid="1",
            starttime=100,
        )
        assert healthcheck.main([]) == 1

    # Even with an unrelated live worker under init, a dead watchfiles
    # supervisor still fails closed.
    _write_fake_proc(
        proc_root,
        "99",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="1",
        starttime=115,
    )
    assert healthcheck.main([]) == 1

    # Vanished non-PID-1 watchfiles supervisor stat (ENOENT) also fails closed.
    _write_fake_proc(
        proc_root, "7", watchfiles_argv, state="S", ppid="1", starttime=100
    )
    real_open = open
    sup_stat = str(proc_root / "7" / "stat")

    def _vanish_sup_stat(path, *args, **kwargs):
        if str(path) == sup_stat:
            raise FileNotFoundError(errno.ENOENT, "supervisor exited")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _vanish_sup_stat)
        assert healthcheck.main([]) == 1

    # Live non-PID-1 watchfiles supervisor with live descendant worker -> healthy.
    _write_fake_proc(
        proc_root,
        "19",
        [b"python", b"manage.py", b"start_temporal_worker"],
        state="S",
        ppid="7",
        starttime=120,
    )
    assert healthcheck.main([]) == 0


def test_healthcheck_direct_temporal_worker_pid1_is_healthy(tmp_path, monkeypatch):
    healthcheck = _load_healthcheck()
    proc_root = tmp_path / "proc"
    _write_fake_proc(
        proc_root,
        "1",
        [b"python3", b"./bin/temporal-worker", b"--task-queue", b"default"],
        ppid="0",
    )
    monkeypatch.setattr(healthcheck, "PROC_ROOT", str(proc_root))
    monkeypatch.setenv("SERVICE_TYPE", "temporal-worker")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    assert healthcheck.main([]) == 0


def test_entrypoint_run_migrations_uses_default_direct_when_pg_direct_host_is_set():
    source = ENTRYPOINT.read_text()
    start = source.index("run_migrations() {")
    end = source.index("\n}\n", start) + 3
    func_source = source[start:end]

    def _run(pg_direct_host: str | None) -> list[str]:
        env = os.environ.copy()
        if pg_direct_host is None:
            env.pop("PG_DIRECT_HOST", None)
        else:
            env["PG_DIRECT_HOST"] = pg_direct_host
        completed = subprocess.run(
            ["bash"],
            input=(
                "set -e\n"
                "SERVICE_TYPE=bootstrap\n"
                'python() { echo "CALL:python $*"; }\n'
                f"{func_source}\n"
                "run_migrations\n"
            ),
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        return [
            line for line in completed.stdout.splitlines() if line.startswith("CALL:")
        ]

    assert _run(None) == [
        "CALL:python manage.py migrate --noinput",
        "CALL:python manage.py waitlist_reconcile",
    ]
    assert _run("pg-direct.internal") == [
        "CALL:python manage.py migrate --noinput --database=default_direct",
        "CALL:python manage.py waitlist_reconcile",
    ]
