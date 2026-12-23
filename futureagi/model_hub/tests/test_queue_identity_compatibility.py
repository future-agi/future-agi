"""Regression coverage for project-scoped queue identity at rollout/read time."""

from unittest.mock import patch

import pytest
from django.db import connection

from model_hub.models.annotation_queues import QueueItem
from model_hub.tests.test_score_source_project_pin import (
    SPAN_ID,
    _legacy_queue_item,
    _queues_for_drawer,
)
from model_hub.tests.test_score_source_project_pin import (
    replayed_span as replayed_span,  # noqa: F401
)


@pytest.mark.django_db
def test_scoped_and_unknown_identity_indexes_also_emit_sql_on_pg14():
    # PostgreSQL 14 lacks NULLS NOT DISTINCT. Django silently skips an
    # entire UniqueConstraint that asks for it, even for non-NULL projects.
    with patch.object(
        type(connection.features),
        "supports_nulls_distinct_unique_constraints",
        False,
    ):
        with connection.schema_editor(collect_sql=True, atomic=False) as editor:
            for field in ("trace", "observation_span", "trace_session"):
                constraints = [
                    c for c in QueueItem._meta.constraints if field in c.fields
                ]
                assert any(
                    "project" in c.fields and c.create_sql(QueueItem, editor)
                    for c in constraints
                )
                assert any(
                    "project" not in c.fields and c.create_sql(QueueItem, editor)
                    for c in constraints
                )


@pytest.mark.django_db
def test_pinned_drawer_prefers_the_exact_item_over_an_earlier_unresolved_item(
    user,
    auth_client,
    replayed_span,  # noqa: F811
):
    old = _legacy_queue_item(user, replayed_span, "observation_span")
    item = QueueItem.objects.create(
        queue=old.queue,
        organization=user.organization,
        workspace=replayed_span.older.workspace,
        source_type="observation_span",
        observation_span_id=SPAN_ID,
        project=replayed_span.older,
        order=old.order + 1,
    )
    entries = _queues_for_drawer(
        auth_client, replayed_span, project_id=str(replayed_span.older.pk)
    )
    (entry,) = [e for e in entries if e["queue"]["id"] == str(old.queue_id)]
    assert entry["item"]["id"] == str(item.id)


def test_migration_0153_builds_partial_unique_indexes_concurrently():
    import importlib

    from django.db import migrations

    mod = importlib.import_module(
        "model_hub.migrations.0153_queueitem_telemetry_identity"
    )
    assert mod.Migration.atomic is False
    assert mod.Migration.dependencies == [("model_hub", "0152_score_end_user_feedback")]
    assert mod.UPDATE_SAFETY["risk_classes"] == ["constraint", "data_migration"]
    assert mod.UPDATE_SAFETY["tables"] == ["postgres:model_hub_queueitem"]

    sdas_ops = [
        op
        for op in mod.Migration.operations
        if isinstance(op, migrations.SeparateDatabaseAndState)
    ]
    assert len(sdas_ops) == 1
    (db_op,) = sdas_ops[0].database_operations
    assert isinstance(db_op, migrations.RunPython)
    assert db_op.atomic is False
    assert db_op.code is mod.swap_to_project_scoped_indexes
    assert db_op.reverse_code is mod.swap_to_legacy_indexes
    assert len(mod.NEW_INDEXES) == 6
    assert len(mod.OLD_INDEXES) == 3


def test_migration_0153_rebuilds_invalid_leftover_index_before_dropping_old():
    import importlib
    from types import SimpleNamespace

    mod = importlib.import_module(
        "model_hub.migrations.0153_queueitem_telemetry_identity"
    )

    executed: list[str] = []
    # Simulate an interrupted prior attempt leaving unique_queue_project_trace
    # INVALID, unique_queue_legacy_trace already valid, and the rest absent.
    index_states: dict[str, bool | None] = {
        "unique_queue_project_trace": False,
        "unique_queue_legacy_trace": True,
        "unique_queue_project_observation_span": None,
        "unique_queue_legacy_observation_span": None,
        "unique_queue_project_trace_session": None,
        "unique_queue_legacy_trace_session": None,
    }

    class _FakeCursor:
        def __init__(self) -> None:
            self._last_name: str | None = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params=None) -> None:
            if "pg_index" in sql and params:
                self._last_name = params[0]

        def fetchone(self):
            assert self._last_name is not None
            state = index_states.get(self._last_name)
            return None if state is None else (state,)

        def fetchall(self):
            return []

    def _execute(sql: str) -> None:
        executed.append(sql)
        if sql.startswith("DROP INDEX CONCURRENTLY IF EXISTS "):
            name = sql.split('"')[1]
            index_states[name] = None
        elif sql.startswith("CREATE UNIQUE INDEX CONCURRENTLY "):
            assert "IF NOT EXISTS" not in sql
            name = sql.split('"')[1]
            index_states[name] = True

    editor = SimpleNamespace(
        connection=SimpleNamespace(vendor="postgresql", cursor=lambda: _FakeCursor()),
        execute=_execute,
    )

    mod.swap_to_project_scoped_indexes(None, editor)

    # The INVALID leftover was dropped and recreated without IF NOT EXISTS,
    # while the already-valid index was preserved without rebuild.
    drop_invalid_idx = executed.index(
        'DROP INDEX CONCURRENTLY IF EXISTS "unique_queue_project_trace"'
    )
    create_rebuilt_idx = next(
        i
        for i, stmt in enumerate(executed)
        if stmt.startswith(
            'CREATE UNIQUE INDEX CONCURRENTLY "unique_queue_project_trace" '
        )
    )
    drop_old_idx = executed.index(
        'DROP INDEX CONCURRENTLY IF EXISTS "unique_queue_trace"'
    )
    assert drop_invalid_idx < create_rebuilt_idx < drop_old_idx
    assert not any('"unique_queue_legacy_trace"' in stmt for stmt in executed)

    # If a concurrent build still leaves an index INVALID, old indexes are NOT dropped.
    executed.clear()
    index_states["unique_queue_project_trace"] = False
    failing_editor = SimpleNamespace(
        connection=SimpleNamespace(vendor="postgresql", cursor=lambda: _FakeCursor()),
        execute=lambda sql: executed.append(sql),
    )
    with pytest.raises(RuntimeError, match="unique_queue_project_trace"):
        mod.swap_to_project_scoped_indexes(None, failing_editor)
    assert not any('"unique_queue_trace"' in stmt for stmt in executed)
    # Reverse uses the same indisvalid guard before dropping new indexes.
    rev_executed: list[str] = []
    rev_states: dict[str, bool | None] = {
        "unique_queue_trace": False,
        "unique_queue_observation_span": True,
        "unique_queue_trace_session": None,
    }

    class _RevCursor(_FakeCursor):
        def fetchone(self):
            assert self._last_name is not None
            state = rev_states.get(self._last_name)
            return None if state is None else (state,)

    def _rev_execute(sql: str) -> None:
        rev_executed.append(sql)
        if sql.startswith("DROP INDEX CONCURRENTLY IF EXISTS "):
            rev_states[sql.split('"')[1]] = None
        elif sql.startswith("CREATE UNIQUE INDEX CONCURRENTLY "):
            assert "IF NOT EXISTS" not in sql
            rev_states[sql.split('"')[1]] = True

    rev_editor = SimpleNamespace(
        connection=SimpleNamespace(vendor="postgresql", cursor=lambda: _RevCursor()),
        execute=_rev_execute,
    )
    mod.swap_to_legacy_indexes(None, rev_editor)
    assert rev_executed.index(
        'DROP INDEX CONCURRENTLY IF EXISTS "unique_queue_trace"'
    ) < next(
        i
        for i, stmt in enumerate(rev_executed)
        if stmt.startswith('CREATE UNIQUE INDEX CONCURRENTLY "unique_queue_trace" ')
    )
    assert not any('"unique_queue_observation_span"' in stmt for stmt in rev_executed)
    assert (
        'DROP INDEX CONCURRENTLY IF EXISTS "unique_queue_project_trace"' in rev_executed
    )


@pytest.mark.django_db(transaction=True)
def test_migration_0153_live_pg_rebuilds_invalid_index_and_blocks_duplicates(
    user,
    replayed_span,  # noqa: F811
):
    import importlib

    from django.db import IntegrityError

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL-only concurrent index validity test")

    mod = importlib.import_module(
        "model_hub.migrations.0153_queueitem_telemetry_identity"
    )
    item = _legacy_queue_item(user, replayed_span, "trace")
    item.project = replayed_span.older
    item.save(update_fields=["project"])

    # Simulate an interrupted concurrent build leaving unique_queue_project_trace
    # marked INVALID in pg_index (just like a cancelled CREATE INDEX CONCURRENTLY).
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE pg_index SET indisvalid = FALSE
            WHERE indexrelid = to_regclass('unique_queue_project_trace')
              AND indrelid = '"model_hub_queueitem"'::regclass
            """
        )
    try:
        with connection.schema_editor(atomic=False) as editor:
            assert mod._index_is_valid(editor, "unique_queue_project_trace") is False
            mod.swap_to_project_scoped_indexes(None, editor)
            assert mod._index_is_valid(editor, "unique_queue_project_trace") is True

        # With the rebuilt valid index in place, a duplicate active
        # (queue, project, trace) row must be rejected by PostgreSQL.
        with pytest.raises(IntegrityError):
            QueueItem.objects.create(
                queue=item.queue,
                organization=user.organization,
                workspace=item.workspace,
                source_type="trace",
                trace_id=item.trace_id,
                project=item.project,
                order=item.order + 1,
            )
    finally:
        with connection.schema_editor(atomic=False) as editor:
            for name, columns, where_clause in mod.NEW_INDEXES:
                mod._ensure_unique_index_concurrently(
                    editor, name, columns, where_clause
                )


def test_migration_0153_preflight_duplicate_checks_fail_fast_with_offending_keys():
    import importlib
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import MagicMock

    mod = importlib.import_module(
        "model_hub.migrations.0153_queueitem_telemetry_identity"
    )

    def _schema_editor_with_results(results: list[list[tuple[Any, ...]]]) -> Any:
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchall.side_effect = results
        conn = SimpleNamespace(cursor=lambda: cursor)
        return SimpleNamespace(connection=conn)

    # Clean data passes both forward and reverse preflight checks.
    mod.preflight_check_new_uniqueness(None, _schema_editor_with_results([[]] * 6))
    mod.preflight_check_old_uniqueness(None, _schema_editor_with_results([[]] * 3))

    # Forward preflight raises RuntimeError naming offending (queue_id, project_id, fk).
    with pytest.raises(RuntimeError, match="unique_queue_project_trace") as exc_info:
        mod.preflight_check_new_uniqueness(
            None,
            _schema_editor_with_results(
                [[("q-1", "p-1", "t-1", 2)], [], [], [], [], []]
            ),
        )
    assert "queue_id=q-1, project_id=p-1, trace_id=t-1, count=2" in str(exc_info.value)

    # Reverse preflight raises RuntimeError naming offending (queue_id, fk) collisions.
    with pytest.raises(RuntimeError, match="unique_queue_trace") as rev_exc:
        mod.preflight_check_old_uniqueness(
            None,
            _schema_editor_with_results([[("q-2", "t-2", 2)], [], []]),
        )
    assert "queue_id=q-2, trace_id=t-2, count=2" in str(rev_exc.value)
