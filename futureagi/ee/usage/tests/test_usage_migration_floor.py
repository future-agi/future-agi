import pytest
from django.db import connection, migrations
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import override_settings

from .test_deployment_telemetry_migration import CONTRACT, HEARTBEAT, _register, _rows

FLOOR = ("usage", "0030_add_jev_evaluator_call_type")


def _reversible_after_floor(graph):
    history = set(graph.forwards_plan(FLOOR))
    return [
        key
        for key, migration in graph.nodes.items()
        if key[0] == "usage"
        and key not in history
        and all(op.reversible for op in migration.operations)
    ]


@override_settings(MIGRATION_MODULES={})
def test_usage_migrations_after_floor_have_a_top_level_barrier():
    graph = MigrationLoader(None).graph
    assert not _reversible_after_floor(graph)

    # An irreversible nested op alone does not stop Django's reverse preflight.
    probe = migrations.Migration("reversible_probe", "usage")
    probe.operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(migrations.RunSQL.noop)]
        )
    ]
    key = (probe.app_label, probe.name)
    graph.add_node(key, probe)
    graph.add_dependency(probe, key, FLOOR)
    assert _reversible_after_floor(graph) == [key]


def _window_catalog(cursor):
    columns = connection.introspection.get_table_description(cursor, HEARTBEAT)
    cursor.execute(
        """SELECT conname, pg_get_constraintdef(oid), convalidated
           FROM pg_constraint WHERE conrelid = %s::regclass ORDER BY conname""",
        [HEARTBEAT],
    )
    return columns, cursor.fetchall()


@pytest.mark.django_db
@override_settings(MIGRATION_MODULES={})
def test_planned_usage_downgrade_preserves_window_and_history():
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes("usage"))
    # A new loader plans from the recorder, not the pre-migrate applied set.
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan([FLOOR])
    assert (executor.loader.get_migration(*CONTRACT), True) in plan

    with connection.cursor() as cursor:
        notice, digest = "a0" * 32, "f9" * 32
        cursor.execute(
            f"""INSERT INTO {HEARTBEAT} (
                    instance_id, window_start, window_end, received_at, version,
                    features_used, notice_id, content_digest, deployment_type
                ) VALUES (%s, now() - interval '6 hours', now(), now(), '1.2.0',
                          '[]', %s, %s, 'docker')
                RETURNING notice_id, content_digest""",
            [_register(cursor), notice, digest],
        )
        assert cursor.fetchone() == (notice, digest)
        catalog = _window_catalog(cursor)
        windows = _rows(cursor, HEARTBEAT)
        history = _rows(cursor, "django_migrations")

        with pytest.raises(IrreversibleError):
            executor.migrate([FLOOR])

        assert _window_catalog(cursor) == catalog
        assert _rows(cursor, HEARTBEAT) == windows
        assert _rows(cursor, "django_migrations") == history
