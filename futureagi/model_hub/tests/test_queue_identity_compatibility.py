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


def test_migration_0152_builds_partial_unique_indexes_concurrently():
    import importlib

    from django.db import migrations

    mod = importlib.import_module(
        "model_hub.migrations.0152_queueitem_telemetry_identity"
    )
    assert mod.Migration.atomic is False
    assert mod.Migration.dependencies == [("model_hub", "0151_annotationexportjob")]
    assert mod.UPDATE_SAFETY["risk_classes"] == ["constraint", "data_migration"]
    assert mod.UPDATE_SAFETY["tables"] == ["postgres:model_hub_queueitem"]

    sdas_ops = [
        op
        for op in mod.Migration.operations
        if isinstance(op, migrations.SeparateDatabaseAndState)
    ]
    assert len(sdas_ops) == 9  # 6 new indexes added + 3 old indexes removed

    for op in sdas_ops[:6]:
        (db_op,) = op.database_operations
        assert isinstance(db_op, migrations.RunSQL)
        assert "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS" in db_op.sql
        assert "DROP INDEX CONCURRENTLY IF EXISTS" in db_op.reverse_sql

    for op in sdas_ops[6:]:
        (db_op,) = op.database_operations
        assert isinstance(db_op, migrations.RunSQL)
        assert "DROP INDEX CONCURRENTLY IF EXISTS" in db_op.sql
        assert "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS" in db_op.reverse_sql


def test_migration_0152_preflight_duplicate_checks_fail_fast_with_offending_keys():
    import importlib
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import MagicMock

    mod = importlib.import_module(
        "model_hub.migrations.0152_queueitem_telemetry_identity"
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
