"""Source-aware migration authorization at the management-command boundary.

Recording clients only: source existence/selection and permission validation are
real code; schema inspection, row discovery and execution are simulated here.
The migration suites separately cover real schema/Native copy and resume logic.
"""

from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management.base import CommandError

from tracer.management.commands.ch25_cluster_migrate import Command
from tracer.services.clickhouse.v2 import cluster_apply, cluster_commands
from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.tests.test_ch25_cluster_authorization import Admin, Session

CORE = (*migrate._ORDER, "spans")
OPTIONAL = "property_catalog_activations"
MODES = ("plan", "backfill", "reconcile", "cutover_check", "rollback_plan")
AUTHORIZED_MODES = ("backfill", "cutover_check")


@pytest.fixture
def migration_command(monkeypatch, settings, tmp_path):
    events = []
    source = SimpleNamespace(exists=True, tables=set(CORE), closed=False)
    target = Admin()
    target.closed = False
    session = Session(allowed=())
    cfg = {
        "host": "target",
        "http_port": 8123,
        "database": "destination",
        "user": "app",
        "password": "",
    }
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_v2_config", lambda: cfg)
    # One login serves the migration, native application and legacy database.
    settings.CLICKHOUSE = {"CH_USERNAME": "app", "CH_DATABASE": "landing"}
    for key, value in {
        "CH_CLUSTER_ENABLED": "true",
        "CH_CLUSTER_NAME": "cluster",
        "CH_CLUSTER_KEEPER_PREFIX": "/cluster",
        "CH_CLUSTER_SHARDS": "1",
        "CH_CLUSTER_REPLICAS": "2",
        "CH_CLUSTER_INSERT_QUORUM": "2",
    }.items():
        monkeypatch.setenv(key, value)

    def source_query(sql, *, parameters, settings):
        assert sql.startswith("SELECT ")
        assert settings["readonly"] == 2
        assert settings["skip_unavailable_shards"] == 0
        assert parameters == {"db": "old_native"}
        events.append("source-read")
        if "system.databases" in sql:
            rows = [("old_native",)] if source.exists else []
        elif "system.tables" in sql:
            rows = [(name,) for name in source.tables]
        else:
            pytest.fail("Unexpected source query")
        return SimpleNamespace(result_rows=rows)

    source.query = source_query
    source.close = lambda: setattr(source, "closed", True)
    target.close = lambda: setattr(target, "closed", True)
    monkeypatch.setattr(
        "clickhouse_connect.get_client",
        lambda **kwargs: source if kwargs["host"] == "source" else target,
    )
    monkeypatch.setattr(
        "model_hub.apps.explicit_management_mutation_authorized", lambda *a: True
    )

    def inspect(source, target, source_db, target_db, name, **kwargs):
        events.append("inspect")
        return migrate.TableSpec(name, ("id",), "id", "all", None, None, None, False)

    def discover(source, plan):
        events.append("discovered")
        state.plan = plan
        return state.windows

    def preflight(client, topology, *, principals, connect):
        events.append("preflight")
        state.principals = principals
        result = cluster_apply.validate_principals(
            client, topology, principals, connect, hosts={"h1", "h2"}
        )
        events.append("authorized")
        return result

    def connect(principal):
        state.logins.append(principal.user)
        return session

    monkeypatch.setattr(migrate, "storage_incarnation", lambda client, db, names: db)
    monkeypatch.setattr(migrate, "inspect_table", inspect)
    monkeypatch.setattr(migrate, "discover", discover)
    monkeypatch.setattr(cluster_apply, "preflight", preflight)
    monkeypatch.setattr(cluster_apply, "http_session_factory", lambda *a: connect)

    def execution(name, result):
        def execute(*args, **kwargs):
            events.append(name)
            return result

        return execute

    real_backfill = migrate.backfill
    monkeypatch.setattr(migrate, "backfill", execution("backfill", {}))
    monkeypatch.setattr(migrate, "reconcile", execution("reconcile", []))
    monkeypatch.setattr(
        migrate, "cutover_check", execution("cutover_check", (True, []))
    )
    monkeypatch.setattr(migrate, "rollback_plan", execution("rollback_plan", []))
    inventory = tmp_path / "inventory.json"
    inventory.write_text(
        "{}"
    )  # cutover execution (including endpoint checks) is stubbed here
    output = StringIO()
    command = Command(stdout=output)
    checkpoint = tmp_path / "checkpoint.jsonl"

    def invoke(mode, tables=(), extra=()):
        argv = [
            "--source-host",
            "source",
            "--source-database",
            "old_native",
            "--" + mode.replace("_", "-"),
            "--checkpoint",
            str(checkpoint),
            "--watermark",
            "2026-10-01T00:00:00Z",
        ]
        argv += ["--client-inventory", str(inventory)]
        for table in tables:
            argv += ["--table", table]
        argv.extend(extra)
        parser = command.create_parser("manage.py", "ch25_cluster_migrate")
        return command.handle(**vars(parser.parse_args(argv)))

    application_rights = {
        dest
        for p in cluster_commands.application_principals()
        for dest in p.insert_destinations
    }
    session.allowed.update(
        application_rights | {("destination", name) for name in CORE}
    )
    state = SimpleNamespace(
        source=source,
        target=target,
        session=session,
        events=events,
        invoke=invoke,
        checkpoint=checkpoint,
        plan=None,
        principals=[],
        logins=[],
        application_rights=application_rights,
        windows=[],
        real_backfill=real_backfill,
        output=output,
    )
    return state


@pytest.mark.parametrize(
    "option,value",
    [
        ("--table", "traces"),
        ("--project-id", "project-a"),
        ("--since", "2025-01-01"),
        ("--until", "2025-01-01"),
    ],
)
def test_global_cutover_refuses_every_scope_before_connection(
    migration_command, option, value
):
    case = migration_command
    with pytest.raises(
        CommandError, match="global cutover requires an unfiltered plan"
    ):
        case.invoke("cutover_check", extra=(option, value))
    assert not case.events and not case.checkpoint.exists()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("optional_present", [False, True])
def test_only_validated_copy_destinations_join_application_rights(
    migration_command, mode, explicit, optional_present
):
    case = migration_command
    tables = (*CORE, OPTIONAL) if optional_present else CORE
    case.source.tables = set(tables)
    case.session.allowed.update(("destination", name) for name in tables)
    if mode == "cutover_check" and explicit:
        with pytest.raises(
            CommandError, match="global cutover requires an unfiltered plan"
        ):
            case.invoke(mode, tables)
        assert not case.events
        return
    case.invoke(mode, tables if explicit else ())
    assert set(case.plan.tables) == set(tables)
    assert case.source.closed and case.target.closed
    if not explicit and not optional_present:
        assert "absent in the source" in case.plan.excluded[OPTIONAL]
    if mode in AUTHORIZED_MODES:
        assert case.events.index("discovered") < case.events.index("preflight")
        assert case.events.index("authorized") < case.events.index(mode)
        assert [p.role for p in case.principals] == [
            "v2-application",
            "legacy-application",
            "migration-writer",
        ]
        assert set(case.principals[-1].insert_destinations) == {
            ("destination", name) for name in tables
        }
        union = case.application_rights | {("destination", name) for name in tables}
        assert set(case.session.queries[1:]) == {
            f"CHECK GRANT INSERT ON `{db}`.`{name}`" for db, name in union
        }
        assert len(case.session.queries) == 1 + len(union)
        assert case.logins == ["app"]  # union checked in one authenticated session
        assert case.session.closed
    else:
        assert "preflight" not in case.events
        assert case.session.queries == []
    assert not case.checkpoint.exists()  # empty recording execution writes nothing


@pytest.mark.parametrize("mode", AUTHORIZED_MODES)
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize(
    "missing",
    [
        None,
        ("destination", "traces"),
        ("destination", OPTIONAL),
        ("destination", "backfill_checkpoints"),
        ("landing", "observation_spans"),
    ],
)
def test_missing_actual_or_application_rights_fail_before_execution(
    migration_command, mode, explicit, missing
):
    case = migration_command
    case.source.tables.add(OPTIONAL)
    case.session.allowed.add(("destination", OPTIONAL))
    if missing is None:
        case.session.allowed.clear()
    else:
        case.session.allowed.remove(missing)
    if mode == "cutover_check" and explicit:
        with pytest.raises(
            CommandError, match="global cutover requires an unfiltered plan"
        ):
            case.invoke(mode, (*CORE, OPTIONAL))
        assert not case.events
        return
    with pytest.raises(CommandError, match="INSERT permission not established"):
        case.invoke(mode, (*CORE, OPTIONAL) if explicit else ())
    assert case.plan is not None  # source validated, never used as an auth bypass
    assert mode not in case.events
    assert "authorized" not in case.events
    assert not case.checkpoint.exists()
    assert case.session.closed and case.source.closed and case.target.closed


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "invalid",
    ["missing-database", "unrelated-schema", "missing-core", "selected-absent"],
)
def test_invalid_source_is_rejected_before_authorization_or_execution(
    migration_command, mode, invalid
):
    case = migration_command
    selected = ()
    if invalid == "missing-database":
        case.source.exists = False
    elif invalid == "unrelated-schema":
        case.source.tables = {"unrelated"}
    elif invalid == "missing-core":
        case.source.tables.remove("spans")
    else:
        selected = (*CORE, OPTIONAL)
    if selected and mode == "cutover_check":
        with pytest.raises(
            CommandError, match="global cutover requires an unfiltered plan"
        ):
            case.invoke(mode, selected)
        assert not case.events
        return
    with pytest.raises(CommandError, match="source database|required source"):
        case.invoke(mode, selected)
    assert "preflight" not in case.events
    assert "inspect" not in case.events
    assert "discovered" not in case.events
    assert mode not in case.events
    assert not case.checkpoint.exists()
    assert case.source.closed and case.target.closed


@pytest.mark.parametrize("mode", AUTHORIZED_MODES)
@pytest.mark.parametrize("stage", ["inspect_table", "discover"])
def test_incompatible_schema_or_failed_discovery_cannot_authorize_a_plan(
    migration_command, monkeypatch, mode, stage
):
    case = migration_command

    def fail(*args, **kwargs):
        raise migrate.MigrationError("source validation failed")

    monkeypatch.setattr(migrate, stage, fail)
    with pytest.raises(CommandError, match="source validation failed"):
        case.invoke(mode)
    assert "preflight" not in case.events
    assert mode not in case.events
    assert not case.checkpoint.exists()
    assert case.source.closed and case.target.closed


@pytest.mark.parametrize("mode", AUTHORIZED_MODES)
def test_source_aware_plan_preserves_checkpoint_binding(migration_command, mode):
    case = migration_command
    migrate.Checkpoint(case.checkpoint, "different-plan").record("old-chunk", rows=1)
    before = case.checkpoint.read_bytes()
    with pytest.raises(CommandError, match="different plan"):
        case.invoke(mode)
    assert "authorized" in case.events
    assert mode not in case.events
    assert case.checkpoint.read_bytes() == before


def test_resume_rechecks_fingerprint_and_permissions_and_refuses_scope_change(
    migration_command, monkeypatch
):
    case = migration_command
    case.windows = [migrate.Window("traces", None, None, 1, 1)]
    case.invoke("backfill")
    identity = case.plan.identity
    chunk = migrate.chunk_id(case.windows[0], 0)
    migrate.Checkpoint(case.checkpoint, identity).record(chunk, rows=1, source=[1, 17])
    before = case.checkpoint.read_bytes()
    # Exercise the real resume path. These recording clients have no raw copy
    # methods: replaying an already completed chunk would fail this test.
    monkeypatch.setattr(migrate, "backfill", case.real_backfill)
    monkeypatch.setattr(migrate, "fingerprint", lambda *a: (1, 17))
    with pytest.raises(CommandError, match="different plan"):
        case.invoke("backfill", CORE)
    case.invoke("backfill")
    assert case.plan.identity == identity
    assert case.checkpoint.read_bytes() == before
    assert set(migrate.Checkpoint(case.checkpoint, identity).done) == {chunk}
    assert "'skipped_done': 1" in case.output.getvalue()
    # A completed checkpoint must not bypass fresh authorization on resume.
    case.session.allowed.clear()
    with pytest.raises(CommandError, match="INSERT permission"):
        case.invoke("backfill")
    assert case.checkpoint.read_bytes() == before


@pytest.mark.parametrize("mode", AUTHORIZED_MODES)
@pytest.mark.parametrize("selected", [CORE, ("traces",)])
def test_explicit_selection_does_not_require_present_unselected_optional_table(
    migration_command, mode, selected
):
    case = migration_command
    case.source.tables.add(OPTIONAL)
    assert ("destination", OPTIONAL) not in case.session.allowed
    if mode == "cutover_check":
        with pytest.raises(
            CommandError, match="global cutover requires an unfiltered plan"
        ):
            case.invoke(mode, selected)
        assert not case.events
        return
    case.invoke(mode, selected)
    assert set(case.plan.tables) == set(selected)
    assert set(case.principals[-1].insert_destinations) == {
        ("destination", name) for name in selected
    }
    assert not any(OPTIONAL in sql for sql in case.session.queries)


@pytest.mark.parametrize("mode", ["plan", "reconcile", "rollback_plan"])
def test_read_only_modes_do_not_require_insert_privileges(migration_command, mode):
    case = migration_command
    case.session.allowed.clear()
    case.invoke(mode)
    assert "preflight" not in case.events
    assert case.session.queries == []
    assert not case.checkpoint.exists()
