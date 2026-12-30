"""``manage.py bootstrap_install``: the Helm chart's bootstrap Job, whose
steps the Standalone install's deploy/standalone/bin/bootstrap.py runs too.

No datastore is contacted: every step that would reach Postgres, TrajectDB,
Redis or Temporal is replaced, and the tests pin the order, the authorization
contract and the failure behaviour both install paths rely on. What the schema
and capture steps do to real stores is tested in
tracer/services/trajectdb/tests/test_cdc_bootstrap_consistency.py.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS
from tfc.management.commands import bootstrap_install as command

REPO_ROOT = Path(__file__).resolve().parents[3]
CHART = REPO_ROOT / "deploy" / "helm" / "futureagi"
STANDALONE_BOOTSTRAP = REPO_ROOT / "deploy" / "standalone" / "bin" / "bootstrap.py"
# Before any fixture replaces it.
REGISTER_SEARCH_ATTRIBUTES = command.register_search_attributes
TRAJECTDB = {
    "TRAJECTDB_URL": "http://trajectdb.data:4318",
    "TRAJECTDB_DATABASE": "default",
    "TRAJECTDB_API_KEY": "app-secret",
    "TRAJECTDB_API_KEY_FILE": "",
    "TRAJECTDB_ADMIN_API_KEY": "",
    "TRAJECTDB_ADMIN_API_KEY_FILE": "",
    "TRAJECTDB_PG_MIRROR_STATUS_URL": "",
    "TRAJECTDB_TIMEOUT_SECONDS": 30.0,
}


@pytest.fixture
def local_operator(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment the chart gives its bootstrap Job (non-hosted form)."""
    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)


@pytest.fixture
def recorded_steps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace every step with a recorder; returns the order they ran in."""
    steps: list[str] = []
    monkeypatch.setattr(
        command,
        "datastore_endpoints",
        lambda env=None: [("Postgres", "pg", 5432), ("Temporal", "temporal", 7233)],
    )
    monkeypatch.setattr(
        command,
        "wait_tcp",
        lambda name, host, port, timeout, log, **_: steps.append(f"wait {name}"),
    )
    monkeypatch.setattr(
        command, "migrate_and_seed", lambda log: steps.append("migrate")
    )
    # The second name is the one the Standalone bootstrap calls.
    for name in ("trajectdb_schema", "clickhouse_native_schema"):
        monkeypatch.setattr(
            command, name, lambda log, timeout: steps.append(f"trajectdb {timeout}")
        )
    monkeypatch.setattr(
        command,
        "register_search_attributes",
        lambda log: steps.append("search attributes"),
    )
    monkeypatch.setattr(
        command,
        "change_data_capture",
        lambda log, attempts, delay: steps.append("cdc"),
    )
    monkeypatch.setattr(
        command, "call", lambda name, log, **options: steps.append(name)
    )
    monkeypatch.setattr(command, "first_admin", lambda log: steps.append("first admin"))
    return steps


def test_runs_every_step_in_order(local_operator, recorded_steps) -> None:
    call_command("bootstrap_install", "--schema-timeout", "321")

    assert recorded_steps == [
        "wait Postgres",
        "wait Temporal",
        "migrate",
        "trajectdb 321",
        "search attributes",
        "cdc",
        "register_temporal_schedules",
        "first admin",
    ]


@pytest.mark.skipif(
    not STANDALONE_BOOTSTRAP.is_file(), reason="deploy/ is not in this tree"
)
def test_the_standalone_bootstrap_runs_the_same_steps_in_the_same_order(
    local_operator, recorded_steps, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    call_command("bootstrap_install")
    job = list(recorded_steps)
    # The first admin is the Helm chart's (bootstrap.admin); a Standalone
    # install creates its own with ./bin/install's create_user.
    assert job.pop() == "first admin"
    recorded_steps.clear()
    spec = importlib.util.spec_from_file_location(
        "standalone_bootstrap", STANDALONE_BOOTSTRAP
    )
    standalone = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(standalone)
    # Only its own steps are replaced: no volume, no status file, a first boot
    # of this image on the install's own database, static files collected.
    for name, value in (
        ("READY", tmp_path / ".bootstrap-ok"),
        ("FINGERPRINT", tmp_path / ".bootstrap-fingerprint"),
        ("STATIC_COLLECTED", tmp_path / "static-collected"),
        ("configure_django", lambda: None),
        ("write_status", lambda phase: None),
        ("refuse_foreign_database", lambda: False),
        ("schema_fingerprint", lambda: ("first boot", [])),
    ):
        monkeypatch.setattr(standalone, name, value)
    (tmp_path / "static-collected").touch()
    monkeypatch.setattr("django.setup", lambda: None)

    standalone.main()

    assert recorded_steps == job


@pytest.mark.parametrize(
    ("env", "hint"),
    [
        ({"ENV_TYPE": "local"}, "NO_STARTUP_DB_MUTATIONS=false"),
        ({"ENV_TYPE": "production"}, "STARTUP_DB_MUTATION_MODE=operator"),
        (
            {"ENV_TYPE": "production", "NO_STARTUP_DB_MUTATIONS": "false"},
            "SERVICE_TYPE=bootstrap",
        ),
    ],
)
def test_refuses_to_change_databases_without_authorization(
    monkeypatch: pytest.MonkeyPatch, recorded_steps, env, hint
) -> None:
    for name in ("NO_STARTUP_DB_MUTATIONS", "SERVICE_TYPE", "STARTUP_DB_MUTATION_MODE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(command.BootstrapError, match=hint):
        call_command("bootstrap_install")

    assert recorded_steps == []


def test_hosted_env_type_runs_as_an_operator_job(
    monkeypatch: pytest.MonkeyPatch, recorded_steps
) -> None:
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
    monkeypatch.setenv("SERVICE_TYPE", "bootstrap")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "operator")

    call_command("bootstrap_install")

    assert recorded_steps[-2:] == ["register_temporal_schedules", "first admin"]


@pytest.mark.xfail(
    "bootstrap_install" not in OPERATOR_STARTUP_MUTATION_COMMANDS,
    reason=(
        "`manage.py bootstrap_install` needs 'bootstrap_install' in "
        "model_hub.apps.OPERATOR_STARTUP_MUTATION_COMMANDS, or "
        "ModelHubConfig.ready() refuses to start it"
    ),
    strict=True,
)
@pytest.mark.parametrize(
    "env",
    [
        {"ENV_TYPE": "local", "NO_STARTUP_DB_MUTATIONS": "false"},
        {
            "ENV_TYPE": "production",
            "NO_STARTUP_DB_MUTATIONS": "false",
            "SERVICE_TYPE": "bootstrap",
            "STARTUP_DB_MUTATION_MODE": "operator",
        },
    ],
)
def test_startup_guard_lets_the_bootstrap_job_start(
    monkeypatch: pytest.MonkeyPatch, env
) -> None:
    from model_hub.apps import explicit_management_mutation_authorized

    # The test settings may export a hosted CLOUD_DEPLOYMENT; a self-hosted
    # bootstrap Job never has one.
    for name in ("CLOUD_DEPLOYMENT", "SERVICE_TYPE", "STARTUP_DB_MUTATION_MODE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert explicit_management_mutation_authorized(["manage.py", "bootstrap_install"])


def test_migrate_and_seed_order_and_prompt_label_hook(
    local_operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[tuple[str, dict]] = []
    connected: list[str] = []

    def fake_call_command(name, **options):
        if name == "createcachetable":
            raise RuntimeError("cache table exists in another schema")
        ran.append((name, options))

    monkeypatch.setattr(command, "ensure_known_migrations", lambda _log: [])
    monkeypatch.setattr("django.core.management.call_command", fake_call_command)
    monkeypatch.setattr(
        "django.db.models.signals.post_migrate.connect",
        lambda receiver, sender=None, dispatch_uid=None: connected.append(dispatch_uid),
    )
    logged: list[str] = []

    failed = command.migrate_and_seed(logged.append)

    # createcachetable failing is logged and does not stop the bootstrap,
    # nor does it ask the caller to run migrate again.
    assert failed == []
    assert [name for name, _ in ran] == [
        "migrate",
        "seed_system_evals",
        "seed_system_personas",
        "seed_ready_environments",
    ]
    assert ran[0][1] == {"interactive": False, "verbosity": 1}
    assert connected == ["model_hub_seed_default_prompt_labels"]
    assert any("createcachetable failed (continuing)" in line for line in logged)


def test_ready_environments_failure_never_stops_the_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing(name, log, **options):
        raise CommandError("2 ready environment(s) were not registered")

    monkeypatch.setattr(command, "call", failing)
    logged: list[str] = []

    assert command.ready_environments(logged.append) is False

    assert logged == [
        "seed_ready_environments failed (continuing): "
        "2 ready environment(s) were not registered"
    ]


def test_migrate_and_seed_reports_a_failed_ready_environments_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Standalone bootstrap skips migrate and seeds while its fingerprint is
    # unchanged; this return value is how it knows to run them again.
    def call(name, log, **options):
        if name == "seed_ready_environments":
            raise CommandError("1 ready environment(s) were not registered")

    monkeypatch.setattr(command, "call", call)

    assert command.migrate_and_seed(lambda _: None) == ["seed_ready_environments"]


def test_migrate_and_seed_stops_when_seed_system_personas_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []

    def call(name, log, **options):
        ran.append(name)
        if name == "seed_system_personas":
            raise CommandError("0 of 5 system personas present")

    monkeypatch.setattr(command, "call", call)

    with pytest.raises(CommandError, match="0 of 5 system personas present"):
        command.migrate_and_seed(lambda _: None)

    assert ran == [
        "createcachetable",
        "migrate",
        "seed_system_evals",
        "seed_system_personas",
    ]


def test_ready_environments_refused_authorization_is_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(name, log, **options):
        raise command.BootstrapError("seed_ready_environments is not authorized here.")

    monkeypatch.setattr(command, "call", refused)

    with pytest.raises(command.BootstrapError):
        command.ready_environments(lambda _: None)


def test_wait_tcp_gives_up_with_an_actionable_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_args, **_kwargs):
        raise ConnectionRefusedError

    monkeypatch.setattr(command.socket, "create_connection", refuse)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    logged: list[str] = []
    with pytest.raises(command.BootstrapError, match="TrajectDB at tdb:4318"):
        command.wait_tcp(
            "TrajectDB",
            "tdb",
            4318,
            5,
            logged.append,
            clock=lambda: now[0],
            sleep=sleep,
        )
    assert logged == ["waiting for TrajectDB at tdb:4318"]


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> list:
    """The admin client's ``select_one``: raises what the test queues, in order."""
    from tracer.services.trajectdb import client

    failures: list[Exception] = []

    def select_one() -> None:
        if failures:
            raise failures.pop(0)

    monkeypatch.setattr(
        client,
        "get_trajectdb_client",
        lambda role: SimpleNamespace(role=role, select_one=select_one),
    )
    return failures


def test_the_schema_step_leaves_the_mirrors_file_to_the_capture_step(
    admin, monkeypatch: pytest.MonkeyPatch, settings
) -> None:
    from tracer.services.trajectdb import apply_schema

    settings.TRAJECTDB = {**TRAJECTDB, "TRAJECTDB_ADMIN_API_KEY": "admin-secret"}
    seen: dict = {}

    def apply(self, *, selected):
        seen.update(files=selected, key=self.client.api_key, url=self.client.url)
        return [{"file": name, "status": "skipped"} for name in selected[1:]] + [
            {"file": selected[0], "status": "applied"}
        ]

    monkeypatch.setattr(apply_schema.SchemaApplier, "apply", apply)
    logged: list[str] = []

    command.trajectdb_schema(logged.append, 42)

    assert "001_builtin_extensions.sql" in seen["files"]
    assert "003_observed_catalog.sql" in seen["files"]
    # Its views would take the names of the tables the mirror writes to.
    assert "006_cdc_dicts_and_views.sql" not in seen["files"]
    assert (seen["key"], seen["url"]) == ("admin-secret", "http://trajectdb.data:4318/")
    assert logged[0] == "TrajectDB schema ..."
    assert logged[1].endswith("(applied: 001_builtin_extensions.sql)")
    assert command.clickhouse_native_schema is command.trajectdb_schema


def test_a_refused_schema_file_is_fatal_and_named(
    admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracer.services.trajectdb import apply_schema

    def apply(self, *, selected):
        raise apply_schema.TrajectDBError("schema drift for 002_core_tables.sql")

    monkeypatch.setattr(apply_schema.SchemaApplier, "apply", apply)

    with pytest.raises(command.BootstrapError, match="drift for 002_core_tables.sql"):
        command.trajectdb_schema(lambda _: None, 42)


def test_the_schema_step_waits_until_trajectdb_serves(admin) -> None:
    from tracer.services.trajectdb.errors import (
        TrajectDbConnectionError,
        TrajectDbPermissionError,
    )

    now = [0.0]

    def wait() -> None:
        command.wait_trajectdb(
            5, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)
        )

    admin.extend(TrajectDbConnectionError() for _ in range(3))
    wait()
    assert now == [3.0]

    admin.extend(TrajectDbConnectionError() for _ in range(9))
    with pytest.raises(command.BootstrapError, match="not serving after 5s"):
        wait()

    # A wrong key does not get better by waiting.
    admin[:] = [TrajectDbPermissionError(status=401)]
    before = now[0]
    with pytest.raises(command.BootstrapError, match="TRAJECTDB_ADMIN_API_KEY"):
        wait()
    assert now[0] == before


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch, settings, admin) -> SimpleNamespace:
    """The capture step without stores. ``outcomes`` are results or exceptions of
    ``bootstrap_cdc``; ``order`` is what ran."""
    from tracer.services.trajectdb import cdc_bootstrap

    fake = SimpleNamespace(outcomes=[], order=[], schedules=[], triggers=())
    settings.TRAJECTDB = dict(TRAJECTDB)

    def retired_schedules():
        fake.order.append("schedules")
        return fake.schedules

    def retired_triggers(cursor, atomic):
        fake.order.append("triggers")
        return fake.triggers

    def bootstrap(**options):
        fake.order.append("bootstrap")
        fake.options = options
        outcome = fake.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(command, "remove_retired_schedules", retired_schedules)
    monkeypatch.setattr(cdc_bootstrap, "retire_outbox_capture", retired_triggers)
    monkeypatch.setattr(cdc_bootstrap, "bootstrap_cdc", bootstrap)
    monkeypatch.setattr(
        "django.db.connection",
        SimpleNamespace(cursor=lambda: contextlib.nullcontext("cursor")),
    )
    fake.result = cdc_bootstrap.CdcBootstrapResult
    return fake


def test_capture_removes_the_old_drain_before_its_tables(capture) -> None:
    capture.schedules = ["outbox-cdc-drain"]
    capture.triggers = ("public.model_hub_score.fi_cdc_ins",)
    capture.outcomes = [capture.result("pending", pending=("mirror_unreachable",))]
    logged: list[str] = []

    command.change_data_capture(logged.append, attempts=1, delay=0)

    assert capture.order == ["schedules", "triggers", "bootstrap"]
    assert capture.options["cursor"] == "cursor"
    assert logged == [
        "change data capture ...",
        "removed retired schedules: outbox-cdc-drain",
        "removed retired capture triggers: public.model_hub_score.fi_cdc_ins",
        'change data capture: {"state": "pending", "pending": ["mirror_unreachable"]}',
    ]


def test_a_mirror_that_can_never_run_fails_the_install_where_one_is_configured(
    capture, settings
) -> None:
    blocked = capture.result("blocked", blocked=("wal_level=replica",))
    capture.outcomes = [blocked, blocked]

    command.change_data_capture(lambda _: None, attempts=1, delay=0)

    settings.TRAJECTDB["TRAJECTDB_PG_MIRROR_STATUS_URL"] = "http://mirror:8082/status"
    # Final: trying again cannot change a server setting.
    with pytest.raises(command.BootstrapError, match="wal_level=replica"):
        command.change_data_capture(lambda _: None, attempts=5, delay=0)
    assert capture.outcomes == []


def test_capture_retries_and_hides_driver_messages(capture) -> None:
    capture.outcomes = [
        ConnectionError("postgres://user:pg-secret@pg/db refused"),
        capture.result("ready"),
    ]
    logged: list[str] = []

    command.change_data_capture(logged.append, attempts=2, delay=0)

    assert logged == [
        "change data capture ...",
        "change data capture failed "
        "(RuntimeError: ConnectionError from the CDC bootstrap); retrying in 0s",
        'change data capture: {"state": "ready"}',
    ]


def test_only_the_retired_schedules_that_exist_are_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tfc.temporal.common import client as temporal_client
    from tfc.temporal.schedules import ALL_SCHEDULES, manager

    deleted: list[str] = []

    async def get_client():
        return "temporal"

    async def list_schedules(client):
        return ["outbox-cdc-drain", "tracer-sweep"]

    async def delete(client, name):
        deleted.append(name)
        return True

    monkeypatch.setattr(temporal_client, "get_client", get_client)
    monkeypatch.setattr(manager, "a_list_schedules", list_schedules)
    monkeypatch.setattr(manager, "a_delete_schedule", delete)

    assert command.remove_retired_schedules() == deleted == ["outbox-cdc-drain"]
    # Registration must not bring them back.
    registered = {schedule.schedule_id for schedule in ALL_SCHEDULES}
    assert registered.isdisjoint(command.RETIRED_SCHEDULES)


def test_with_retries_retries_transient_errors_only() -> None:
    calls: list[int] = []

    def flaky() -> None:
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("temporal not serving yet")

    command.with_retries(
        "step", flaky, lambda _: None, attempts=5, sleep=lambda _: None
    )
    assert len(calls) == 3

    def final() -> None:
        calls.append(1)
        raise command.BootstrapError("configuration is wrong")

    calls.clear()
    with pytest.raises(command.BootstrapError):
        command.with_retries(
            "step", final, lambda _: None, attempts=5, sleep=lambda _: None
        )
    assert len(calls) == 1


def test_datastore_endpoints_follow_the_configured_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        command,
        "settings",
        SimpleNamespace(
            DATABASES={"default": {"HOST": "pg.data", "PORT": "5432"}},
            REDIS_URL="redis://:secret@redis.data:6380/0",
            TRAJECTDB=TRAJECTDB,
        ),
    )
    env = {
        "PG_HOST": "pg.data",
        "PG_PORT": "5432",
        "TEMPORAL_HOST": "temporal-frontend.temporal:7233",
    }

    assert command.datastore_endpoints(env) == [
        ("Postgres", "pg.data", 5432),
        ("TrajectDB", "trajectdb.data", 4318),
        ("Redis", "redis.data", 6380),
        ("Temporal", "temporal-frontend.temporal", 7233),
    ]


def test_trajectdb_endpoint_uses_the_schemes_port_and_needs_a_host(settings) -> None:
    for url, expected in (
        ("https://tdb.example.com", ("tdb.example.com", 443)),
        ("http://tdb", ("tdb", 80)),
    ):
        settings.TRAJECTDB = {"TRAJECTDB_URL": url}
        assert command.trajectdb_endpoint() == expected
    settings.TRAJECTDB = {"TRAJECTDB_URL": "trajectdb:4318"}
    with pytest.raises(command.BootstrapError, match="TRAJECTDB_URL"):
        command.trajectdb_endpoint()


def test_summary_never_prints_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        command,
        "settings",
        SimpleNamespace(
            DATABASES={
                "default": {
                    "HOST": "pg",
                    "PORT": "5432",
                    "NAME": "futureagi",
                    "USER": "futureagi",
                    "PASSWORD": "pg-secret",
                }
            },
            REDIS_URL="redis://:redis-secret@redis:6379/0",
            TRAJECTDB=TRAJECTDB,
        ),
    )
    text = "\n".join(command.summary({"FUTURE_AGI_VERSION": "v9.9.9"}))

    assert "v9.9.9" in text
    assert "trajectdb.data:4318/default" in text
    for secret in ("pg-secret", "redis-secret", "app-secret"):
        assert secret not in text


@pytest.mark.skipif(not CHART.is_dir(), reason="the Helm chart is not in this tree")
def test_the_helm_chart_bootstrap_job_runs_this_command() -> None:
    job = (CHART / "templates" / "bootstrap" / "job.yaml").read_text()

    assert '"manage.py", "bootstrap_install"' in job
    assert "NO_STARTUP_DB_MUTATIONS" in (CHART / "templates" / "_env.tpl").read_text()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("temporal-frontend:7234", ("temporal-frontend", 7234)),
        ("temporal-frontend", ("temporal-frontend", 7233)),
        ("[fd00::1]:7234", ("fd00::1", 7234)),
        ("[fd00::1]", ("fd00::1", 7233)),
    ],
)
def test_endpoint_takes_host_and_port_or_a_bare_host(value, expected) -> None:
    assert command.endpoint(value, 7233) == expected


@pytest.mark.parametrize(
    "value", ["temporal:grpc", "temporal:", ":7233", "[fd00::1]:port"]
)
def test_endpoint_refuses_a_port_that_is_not_a_number(value) -> None:
    # Otherwise the whole value is a hostname and the wait times out.
    with pytest.raises(command.BootstrapError, match="the port must be a number"):
        command.endpoint(value, 7233)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("redis://:secret@redis.data:6380/0", ("redis.data", 6380)),
        ("redis://redis.data/0", ("redis.data", 6379)),
        ("redis://redis.data:port/0", None),
        ("unix:///run/redis.sock", None),
        ("", None),
    ],
)
def test_url_endpoint_needs_a_host_and_a_numeric_port(url, expected) -> None:
    assert command.url_endpoint(url, 6379) == expected


@pytest.mark.parametrize("redis_url", ["", "unix:///run/redis.sock"])
def test_datastore_endpoints_fall_back_to_redis_host_and_the_defaults(
    monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    monkeypatch.setattr(
        command,
        "settings",
        SimpleNamespace(
            DATABASES={"default": {"HOST": "pgbouncer", "PORT": 6432}},
            REDIS_URL=redis_url,
            TRAJECTDB=TRAJECTDB,
        ),
    )
    env = {
        "PG_HOST": "postgres",
        "PG_PORT": "",
        "REDIS_HOST": "cache",
        "REDIS_PORT": "6390",
    }

    # A pooler in front of Postgres: both it and Postgres itself are waited for.
    assert command.datastore_endpoints(env) == [
        ("Postgres", "pgbouncer", 6432),
        ("Postgres", "postgres", 5432),
        ("TrajectDB", "trajectdb.data", 4318),
        ("Redis", "cache", 6390),
        ("Temporal", "localhost", 7233),
    ]


def test_wait_tcp_returns_once_the_port_accepts_and_announces_every_30s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[tuple[str, int]] = []
    closed: list[bool] = []

    def connect(address, timeout):
        attempts.append(address)
        if len(attempts) <= 3:
            raise ConnectionRefusedError
        return SimpleNamespace(close=lambda: closed.append(True))

    monkeypatch.setattr(command.socket, "create_connection", connect)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += 20 * seconds

    logged: list[str] = []
    command.wait_tcp(
        "Redis", "redis", 6379, 100, logged.append, clock=lambda: now[0], sleep=sleep
    )

    assert attempts == [("redis", 6379)] * 4
    assert closed == [True]
    # At 0 s and 40 s; not again at 20 s.
    assert logged == ["waiting for Redis at redis:6379"] * 2


@pytest.fixture
def unauthorized(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hosted process without the operator/bootstrap pair."""
    for name in ("NO_STARTUP_DB_MUTATIONS", "SERVICE_TYPE", "STARTUP_DB_MUTATION_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENV_TYPE", "production")


def test_call_refuses_a_mutation_command_this_process_may_not_run(
    unauthorized, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(
        "django.core.management.call_command",
        lambda name, **options: ran.append(name),
    )

    with pytest.raises(
        command.BootstrapError,
        match="migrate is not authorized here.*SERVICE_TYPE=bootstrap",
    ):
        command.call("migrate", lambda _: None)
    # A failing createcachetable is otherwise logged and skipped; a refusal
    # stops the bootstrap before migrate.
    with pytest.raises(
        command.BootstrapError, match="createcachetable is not authorized"
    ):
        command.migrate_and_seed(lambda _: None)
    assert ran == []

    # Commands outside the mutation allowlist need no authorization.
    command.call("check", lambda _: None)
    assert ran == ["check"]


class FakeOperatorService:
    """Temporal's operator API: the namespace's custom search attributes."""

    def __init__(self, existing) -> None:
        self.existing = set(existing)
        self.requests: list[tuple] = []

    async def list_search_attributes(self, request):
        self.requests.append(("list", request.namespace))
        return SimpleNamespace(custom_attributes=dict.fromkeys(self.existing, 2))

    async def add_search_attributes(self, request):
        added = sorted(request.search_attributes)
        self.requests.append(("add", request.namespace, added))
        self.existing.update(added)


def test_register_search_attributes_adds_only_the_missing_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tfc.temporal
    from tfc.temporal.common import client as temporal_client
    from tfc.temporal.eval_tasks.search_attributes import SEARCH_ATTRIBUTE_NAMES

    service = FakeOperatorService(SEARCH_ATTRIBUTE_NAMES[:1])

    async def get_client():
        return SimpleNamespace(operator_service=service)

    monkeypatch.setattr(temporal_client, "get_client", get_client)
    monkeypatch.setattr(tfc.temporal, "TEMPORAL_NAMESPACE", "futureagi-helm")
    logged: list[str] = []

    command.register_search_attributes(logged.append)
    command.register_search_attributes(logged.append)

    assert service.requests == [
        ("list", "futureagi-helm"),
        ("add", "futureagi-helm", sorted(SEARCH_ATTRIBUTE_NAMES[1:])),
        ("list", "futureagi-helm"),  # Verify the add before returning.
        ("list", "futureagi-helm"),  # The second registration is a no-op.
    ]
    assert logged == [
        "registered the eval-task search attributes",
        "eval-task search attributes already registered",
    ]


def test_the_job_retries_search_attributes_until_temporal_serves(
    local_operator, recorded_steps, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tfc.temporal.common import client as temporal_client
    from tfc.temporal.eval_tasks.search_attributes import SEARCH_ATTRIBUTE_NAMES

    connects: list[int] = []

    async def get_client():
        connects.append(1)
        if len(connects) == 1:
            raise RuntimeError("Temporal not serving yet")
        return SimpleNamespace(
            operator_service=FakeOperatorService(SEARCH_ATTRIBUTE_NAMES)
        )

    monkeypatch.setattr(temporal_client, "get_client", get_client)
    monkeypatch.setattr(
        command, "register_search_attributes", REGISTER_SEARCH_ATTRIBUTES
    )
    sleeps: list[float] = []
    with_retries = command.with_retries
    monkeypatch.setattr(
        command,
        "with_retries",
        lambda *args, **kwargs: with_retries(*args, **kwargs, sleep=sleeps.append),
    )
    out = io.StringIO()

    call_command("bootstrap_install", "--temporal-attempts", "2", stdout=out)

    assert len(connects) == 2 and sleeps == [5]
    lines = out.getvalue().splitlines()
    assert (
        "[bootstrap] Temporal search attributes failed "
        "(RuntimeError: Temporal not serving yet); retrying in 5s"
    ) in lines
    assert "[bootstrap] eval-task search attributes already registered" in lines
    assert recorded_steps[-3:] == ["cdc", "register_temporal_schedules", "first admin"]

    # Out of attempts: the Job fails before change data capture, without
    # sleeping after its last attempt.
    connects.clear()
    recorded_steps.clear()
    sleeps.clear()
    with pytest.raises(RuntimeError, match="Temporal not serving yet"):
        call_command("bootstrap_install", "--temporal-attempts", "1", stdout=out)
    assert "cdc" not in recorded_steps
    assert sleeps == []


class _Users:
    """Stands in for the user model's manager: remembers existing emails."""

    def __init__(self, existing=()):
        self.existing = {email.lower() for email in existing}
        self.objects = self

    def filter(self, email__iexact):
        return SimpleNamespace(exists=lambda: email__iexact.lower() in self.existing)


@pytest.fixture
def signups(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """The sign-ups create_owner_account makes, with no user in the way."""
    created: list[dict] = []
    monkeypatch.setattr("accounts.utils.User.objects.filter", _Users().filter)
    monkeypatch.setattr("accounts.utils.first_signup", created.append)
    return created


ADMIN_ENV = {
    "FAGI_ADMIN_EMAIL": " Owner@Example.com ",
    "FAGI_ADMIN_NAME": "Owner",
    "FAGI_ADMIN_PASSWORD": "long-enough-1",
}


def test_first_admin_is_created_once_from_the_environment(monkeypatch, signups) -> None:
    monkeypatch.setattr("django.contrib.auth.get_user_model", lambda: _Users())
    logs: list[str] = []

    command.first_admin(logs.append, env=ADMIN_ENV)

    assert signups == [
        {
            "email": "Owner@Example.com",
            "full_name": "Owner",
            "password": "long-enough-1",
            "allow_email": True,
        }
    ]
    assert logs == ["first admin Owner@Example.com created"]


def test_an_existing_first_admin_is_left_unchanged(monkeypatch, signups) -> None:
    monkeypatch.setattr(
        "django.contrib.auth.get_user_model", lambda: _Users(["owner@example.com"])
    )
    logs: list[str] = []

    command.first_admin(logs.append, env=ADMIN_ENV)

    assert signups == []
    assert logs == ["first admin Owner@Example.com already exists: left unchanged"]


def test_no_first_admin_without_an_email(signups) -> None:
    command.first_admin(lambda line: None, env={"FAGI_ADMIN_PASSWORD": "long-enough-1"})

    assert signups == []


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"FAGI_ADMIN_NAME": ""}, "all required"),
        ({"FAGI_ADMIN_PASSWORD": "short"}, "too short"),
        # Long enough, but AUTH_PASSWORD_VALIDATORS reject them.
        ({"FAGI_ADMIN_PASSWORD": "password"}, "too common"),
        ({"FAGI_ADMIN_PASSWORD": "qwertyuiop"}, "too common"),
        ({"FAGI_ADMIN_PASSWORD": "12345678"}, "entirely numeric"),
        ({"FAGI_ADMIN_PASSWORD": "Owner@Example.com"}, "too similar"),
    ],
)
def test_first_admin_needs_a_name_and_a_password_the_validators_accept(
    monkeypatch, signups, overrides, reason
) -> None:
    monkeypatch.setattr("django.contrib.auth.get_user_model", lambda: _Users())

    with pytest.raises(command.BootstrapError, match=reason) as refused:
        command.first_admin(lambda line: None, env={**ADMIN_ENV, **overrides})
    assert "bootstrap.admin.existingSecret" in str(refused.value)
    assert signups == []


@pytest.mark.parametrize("email", ["owner", "owner@example"])
def test_first_admin_refuses_a_malformed_email_with_guidance(
    monkeypatch, signups, email
) -> None:
    monkeypatch.setattr("django.contrib.auth.get_user_model", lambda: _Users())

    with pytest.raises(command.BootstrapError, match="valid email") as refused:
        command.first_admin(
            lambda line: None, env={**ADMIN_ENV, "FAGI_ADMIN_EMAIL": email}
        )
    assert "bootstrap.admin.existingSecret" in str(refused.value)
    assert signups == []


@pytest.mark.django_db
def test_first_admin_signs_up_the_owner_once_against_the_real_user_model() -> None:
    from accounts.models import User

    env = {**ADMIN_ENV, "FAGI_ADMIN_PASSWORD": "Bootstrap-Passw0rd!"}
    logs: list[str] = []

    command.first_admin(logs.append, env=env)
    command.first_admin(
        logs.append, env={**env, "FAGI_ADMIN_PASSWORD": "Changed-Passw0rd!"}
    )

    owner = User.objects.get(email="owner@example.com")
    assert owner.name == "Owner"
    assert owner.organization_role == "Owner"
    assert owner.is_active
    assert owner.check_password("Bootstrap-Passw0rd!")
    assert User.objects.filter(email__iexact="owner@example.com").count() == 1
    assert logs == [
        "first admin Owner@Example.com created",
        "first admin Owner@Example.com already exists: left unchanged",
    ]


@pytest.mark.django_db
def test_a_password_the_validators_reject_fails_the_job_with_guidance() -> None:
    from accounts.models import User

    with pytest.raises(command.BootstrapError, match="too common"):
        command.first_admin(
            lambda line: None, env={**ADMIN_ENV, "FAGI_ADMIN_PASSWORD": "password"}
        )
    assert not User.objects.filter(email__iexact="owner@example.com").exists()


@pytest.mark.django_db
def test_migration_guard_refuses_unknown_applied_migration_before_migrate(
    local_operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db.migrations.recorder import MigrationRecorder

    MigrationRecorder.Migration.objects.create(
        app="model_hub", name="9999_ghost_future_migration"
    )
    ran: list[str] = []
    monkeypatch.setattr(
        "django.core.management.call_command",
        lambda name, **_options: ran.append(name),
    )
    monkeypatch.delenv(command.ALLOW_UNKNOWN_MIGRATIONS, raising=False)

    with pytest.raises(command.BootstrapError) as caught:
        command.migrate_and_seed(lambda _msg: None)

    message = str(caught.value)
    assert "model_hub/9999_ghost_future_migration" in message
    assert command.ALLOW_UNKNOWN_MIGRATIONS in message
    assert "migrate" not in ran


@pytest.mark.django_db
def test_migration_guard_allows_explicit_env_override(
    local_operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db.migrations.recorder import MigrationRecorder

    MigrationRecorder.Migration.objects.create(
        app="model_hub", name="9999_ghost_future_migration"
    )
    ran: list[str] = []
    monkeypatch.setattr(
        "django.core.management.call_command",
        lambda name, **_options: ran.append(name),
    )
    monkeypatch.setenv(command.ALLOW_UNKNOWN_MIGRATIONS, "true")
    logs: list[str] = []

    command.migrate_and_seed(logs.append)

    assert "migrate" in ran
    assert any(
        command.ALLOW_UNKNOWN_MIGRATIONS in line
        and "model_hub/9999_ghost_future_migration" in line
        for line in logs
    )


@pytest.mark.django_db
def test_migration_guard_allows_known_rename_0113_to_0114(
    local_operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db.migrations.recorder import MigrationRecorder

    logs: list[str] = []
    assert command.ensure_known_migrations(logs.append) == []
    assert logs == []

    MigrationRecorder.Migration.objects.create(
        app="model_hub", name="0113_backfill_eval_version_is_default"
    )
    ran: list[str] = []
    monkeypatch.setattr(
        "django.core.management.call_command",
        lambda name, **_options: ran.append(name),
    )
    monkeypatch.delenv(command.ALLOW_UNKNOWN_MIGRATIONS, raising=False)

    command.migrate_and_seed(logs.append)

    assert "migrate" in ran
    assert not any("WARNING:" in line for line in logs)


@pytest.mark.django_db
def test_migration_guard_allows_historical_v167_v168_accounts_migrations(
    local_operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db.migrations.recorder import MigrationRecorder

    MigrationRecorder.Migration.objects.create(
        app="accounts", name="0039_launch_waitlist"
    )
    MigrationRecorder.Migration.objects.create(
        app="accounts", name="0044_merge_0039_launch_waitlist_and_0043"
    )
    monkeypatch.delenv(command.ALLOW_UNKNOWN_MIGRATIONS, raising=False)
    logs: list[str] = []

    assert command.unknown_applied_migrations() == []
    assert command.ensure_known_migrations(logs.append) == []
    assert logs == []

    # Unallowlisted missing migrations are still refused alongside historical rows.
    MigrationRecorder.Migration.objects.create(
        app="model_hub", name="9999_ghost_future_migration"
    )
    with pytest.raises(command.BootstrapError) as caught:
        command.ensure_known_migrations(logs.append)
    message = str(caught.value)
    assert "model_hub/9999_ghost_future_migration" in message
    assert "0039_launch_waitlist" not in message
    assert "0044_merge_0039_launch_waitlist_and_0043" not in message
