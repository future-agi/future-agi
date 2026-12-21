"""Live PostgreSQL tests for migration 0144_datasets_experiments_v2_triggers.

Verifies all 9 statement-level transition-table triggers, pinned search_path,
row/cell activity capture (including truncation and purge), deterministic
accounts_audit_log retention, and migration reverse/re-apply idempotency.
"""

from __future__ import annotations

import json
import uuid

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from accounts.models import AuditLog, Organization, Workspace
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.row_activity import RowActivity

EXPECTED_TRIGGERS = {
    ("mh_row_activity_create", "model_hub_row"),
    ("mh_row_activity_update", "model_hub_row"),
    ("mh_cell_activity_create", "model_hub_cell"),
    ("mh_cell_activity_update", "model_hub_cell"),
    ("mh_cell_activity_delete", "model_hub_cell"),
    ("mh_row_activity_purge", "model_hub_row"),
    ("mh_audit_row_retained", "model_hub_rowactivity"),
    ("mh_audit_run_inserted", "model_hub_experimentrun"),
    ("mh_audit_run_started", "model_hub_experimentrun"),
}


def _installed_triggers():
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT t.tgname, c.relname, p.proconfig
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE t.tgname LIKE 'mh_%'
            """
        )
        return cur.fetchall()


def _make_dataset(suffix: str):
    org = Organization.objects.create(name=f"Trigger Org {suffix}")
    ws = Workspace.objects.create(
        name=f"Trigger WS {suffix}",
        organization=org,
        is_default=True,
        is_active=True,
    )
    dataset = Dataset.objects.create(
        name=f"Trigger DS {suffix}",
        organization=org,
        workspace=ws,
    )
    column = Column.objects.create(
        dataset=dataset,
        name="prompt",
        data_type="text",
        source="OTHERS",
    )
    return org, ws, dataset, column


@pytest.mark.django_db
def test_all_nine_triggers_exist_with_pinned_search_path():
    rows = _installed_triggers()
    found = {(name, table) for name, table, _ in rows}
    assert found == EXPECTED_TRIGGERS
    for name, _, proconfig in rows:
        assert proconfig, f"{name} missing proconfig search_path pin"
        assert any(item.startswith("search_path=pg_catalog,") for item in proconfig), (
            f"{name} proconfig does not pin pg_catalog: {proconfig}"
        )


@pytest.mark.django_db
def test_row_and_cell_activity_triggers_and_truncation():
    suffix = uuid.uuid4().hex[:8]
    _, _, dataset, column = _make_dataset(suffix)

    actor_payload = json.dumps(
        {"id": "user-42", "name": "Alice Tester", "origin": "import"}
    )
    with connection.cursor() as cur:
        cur.execute(
            "SELECT set_config('futureagi.row_activity_actor', %s, true)",
            [actor_payload],
        )

    row = Row.objects.create(dataset=dataset, order=0)
    create_events = list(
        RowActivity.objects.filter(row=row, subject="row", action="create")
    )
    assert len(create_events) == 1
    assert create_events[0].actor_id == "user-42"
    assert create_events[0].actor == "Alice Tester"
    assert create_events[0].origin == "import"

    # Cell create with value > 2048 chars sets after_truncated=True
    long_val = "x" * 2100
    cell = Cell.objects.create(row=row, column=column, dataset=dataset, value=long_val)
    cell_create = RowActivity.objects.get(row=row, subject="cell", action="create")
    assert cell_create.cell_id == cell.id
    assert cell_create.column_id == column.id
    assert cell_create.column_name == "prompt"
    assert cell_create.after_value is not None
    assert len(cell_create.after_value) == 2048
    assert cell_create.after_truncated is True
    assert cell_create.before_truncated is False

    # Cell edit captures before/after values and truncation flags
    Cell.objects.filter(pk=cell.pk).update(value="short")
    cell_edit = RowActivity.objects.get(row=row, subject="cell", action="edit")
    assert cell_edit.before_value is not None
    assert len(cell_edit.before_value) == 2048
    assert cell_edit.before_truncated is True
    assert cell_edit.after_value == "short"
    assert cell_edit.after_truncated is False

    # Cell soft-delete and restore
    Cell.objects.filter(pk=cell.pk).update(deleted=True)
    cell_del = RowActivity.objects.get(row=row, subject="cell", action="delete")
    assert cell_del.before_value == "short"
    assert cell_del.after_value is None

    Cell._base_manager.filter(pk=cell.pk).update(deleted=False)
    cell_res = RowActivity.objects.get(row=row, subject="cell", action="restore")
    assert cell_res.before_value is None
    assert cell_res.after_value == "short"

    # Hard-deleting an active cell records a cell delete event
    cell.delete()
    assert (
        RowActivity.objects.filter(row=row, subject="cell", action="delete").count()
        == 2
    )


@pytest.mark.django_db
def test_row_soft_delete_retains_audit_log_across_hard_purge():
    suffix = uuid.uuid4().hex[:8]
    org, ws, dataset, _ = _make_dataset(suffix)
    row = Row.objects.create(dataset=dataset, order=0)

    # Soft-delete emits row/delete activity -> mh_audit_row_retained writes AuditLog
    Row.objects.filter(pk=row.pk).update(deleted=True)
    assert (
        RowActivity.objects.filter(row=row, subject="row", action="delete").count() == 1
    )
    audit_entries = list(
        AuditLog.objects.filter(
            organization=org,
            action="dataset.rows_deleted",
            target_id=row.id,
        )
    )
    assert len(audit_entries) == 1
    assert audit_entries[0].scope == "workspace"
    assert audit_entries[0].metadata["dataset_id"] == str(dataset.id)
    assert audit_entries[0].metadata["workspace_id"] == str(ws.id)

    # Restore emits row/restore activity
    Row._base_manager.filter(pk=row.pk).update(deleted=False)
    assert (
        RowActivity.objects.filter(row=row, subject="row", action="restore").count()
        == 1
    )

    # Hard purge removes RowActivity via mh_row_activity_purge, keeping AuditLog
    row_id = row.id
    Row.objects.filter(pk=row_id).delete()
    assert RowActivity.objects.filter(row_id=row_id).count() == 0
    assert (
        AuditLog.objects.filter(
            organization=org,
            action="dataset.rows_deleted",
            target_id=row_id,
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_experiment_run_audit_triggers_on_insert_and_start_once():
    suffix = uuid.uuid4().hex[:8]
    org, ws, dataset, _ = _make_dataset(suffix)
    version = DatasetVersion.objects.create(
        dataset=dataset,
        organization=org,
        workspace=ws,
    )
    experiment = ExperimentsTable.objects.create(
        name=f"Trigger Exp {suffix}",
        dataset=dataset,
    )

    # 1. Insert already-started run -> mh_audit_run_inserted writes 1 audit row
    now = timezone.now()
    started_run = ExperimentRun.objects.create(
        dataset_version=version,
        experiment=experiment,
        ordinal=1,
        started_at=now,
    )
    assert (
        AuditLog.objects.filter(
            organization=org,
            action="experiment.run_started",
            target_id=started_run.id,
        ).count()
        == 1
    )

    # 2. Insert queued run (started_at=None) -> no audit row until started_at is set
    queued_run = ExperimentRun.objects.create(
        dataset_version=version,
        experiment=experiment,
        ordinal=2,
        started_at=None,
    )
    assert (
        AuditLog.objects.filter(
            organization=org,
            action="experiment.run_started",
            target_id=queued_run.id,
        ).count()
        == 0
    )

    # Transition started_at NULL -> non-null -> mh_audit_run_started writes 1 row
    ExperimentRun.objects.filter(pk=queued_run.pk).update(started_at=now)
    assert (
        AuditLog.objects.filter(
            organization=org,
            action="experiment.run_started",
            target_id=queued_run.id,
        ).count()
        == 1
    )

    # Subsequent update does NOT duplicate audit entry
    ExperimentRun.objects.filter(pk=queued_run.pk).update(started_at=timezone.now())
    assert (
        AuditLog.objects.filter(
            organization=org,
            action="experiment.run_started",
            target_id=queued_run.id,
        ).count()
        == 1
    )


@pytest.mark.django_db(transaction=True)
def test_migration_0144_reverse_and_reapply_is_idempotent_and_preserves_audit():
    suffix = uuid.uuid4().hex[:8]
    org, _, dataset, _ = _make_dataset(suffix)
    row = Row.objects.create(dataset=dataset, order=0)
    Row.objects.filter(pk=row.pk).update(deleted=True)
    assert (
        AuditLog.objects.filter(
            organization=org,
            action="dataset.rows_deleted",
            target_id=row.id,
        ).count()
        == 1
    )

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([("model_hub", "0143_evaltemplate_multi_choice_blank")])
        assert _installed_triggers() == []
        # Retained audit rows survive reverse migration
        assert (
            AuditLog.objects.filter(
                organization=org,
                action="dataset.rows_deleted",
                target_id=row.id,
            ).count()
            == 1
        )
    finally:
        # Back to every app's leaf, not to 0144: migrating to 0143 also unapplied
        # each later model_hub migration and the other apps' migrations on them.
        MigrationExecutor(connection).migrate(latest)

    reapplied = {(name, table) for name, table, _ in _installed_triggers()}
    assert reapplied == EXPECTED_TRIGGERS
    # The tests after this one share the schema: every migration is applied again.
    restored = MigrationExecutor(connection)
    assert restored.migration_plan(restored.loader.graph.leaf_nodes()) == []
