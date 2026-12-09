"""Owning row/run writes retain immutable audit snapshots on PostgreSQL."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from importlib import import_module

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.row_activity import RowActivity
from model_hub.services.experiment_run_writes import (
    RunWriteError,
    pin_run_plan,
    transition_run,
)
from model_hub.tests.test_dataset_audit import (
    URL,
    query,
    read,
    tenants,  # noqa: F401
    version,
)
from model_hub.tests.test_dataset_audit_retention import legacy, sibling


def delete_rows(client, tenant, **data):
    return client.delete(
        f"/model-hub/develops/{tenant['dataset'].pk}/delete_row/",
        data,
        format="json",
    )


@pytest.mark.parametrize("is_legacy", [False, True])
def test_row_delete_snapshot_survives_physical_row_and_dataset_deletion(
    tenants,
    is_legacy,
):
    a, b, clients = tenants
    read(clients["a"], query(a))
    if is_legacy:
        legacy(a)
    other = sibling(a, clients)
    row = a["rows"][0]
    response = delete_rows(clients["a"], a, row_ids=[str(row.pk)])
    assert response.status_code == 200, response.content
    params = query(a, action="dataset.rows_deleted")
    before = read(clients["a"], params)["entries"]
    assert len(before) == 1
    event = RowActivity.objects.get(row=row, subject="row", action="delete")
    assert before[0] == {
        "id": f"row:{event.pk}",
        "at": event.at.isoformat().replace("+00:00", "Z"),
        "action": "dataset.rows_deleted",
        "action_label": "deleted rows",
        "actor": {
            "id": str(a["user"].pk),
            "name": a["user"].name,
            "kind": "user",
        },
        "scope": {
            "kind": "dataset",
            "id": str(a["dataset"].pk),
            "name": a["dataset"].name,
        },
        "target": {"kind": "row", "id": str(row.pk), "label": None},
        "summary": "1 row",
        "changes": {"before": {"deleted": False}, "after": {"deleted": True}},
        "diff": [{"field": "deleted", "before": "false", "after": "true"}],
        "note": None,
        "source": "log",
    }
    assert (
        AuditLog.objects.filter(
            action="dataset.rows_deleted",
            target_id=row.pk,
        ).count()
        == 1
    )
    Row._base_manager.filter(pk=row.pk).delete()
    assert not Row._base_manager.filter(pk=row.pk).exists()
    assert read(clients["a"], params)["entries"] == before
    Dataset._base_manager.filter(pk=a["dataset"].pk).delete()
    assert clients["a"].get(URL, params).status_code == 404
    workspace_params = query(a, "workspace", action="dataset.rows_deleted")
    assert read(clients["a"], workspace_params)["entries"] == before
    assert read(clients["sibling"], query(other, "workspace"))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []


def test_refused_row_deletions_write_no_events(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a))
    row = a["rows"][0]
    assert delete_rows(clients["b"], a, row_ids=[str(row.pk)]).status_code == 404
    response = delete_rows(clients["a"], a, row_ids=[str(b["rows"][0].pk)])
    assert response.status_code == 400
    assert response.json()["error"] == "Some row IDs were not found in this dataset"
    for model, filters, role in (
        (OrganizationMembership, {"organization": a["org"]}, "Viewer"),
        (WorkspaceMembership, {"workspace": a["workspace"]}, "workspace_viewer"),
    ):
        model.no_workspace_objects.filter(user=a["user"], **filters).update(
            level=1,
            role=role,
        )
    a["user"].organization_role = "Viewer"
    a["user"].save(update_fields=["organization_role"])
    response = delete_rows(clients["a"], a, row_ids=[str(row.pk)])
    assert response.status_code == 403
    assert response.json()["error"] == "Workspace write access required."
    assert read(clients["a"], query(a, action="dataset.rows_deleted"))["entries"] == []
    row.refresh_from_db()
    assert row.deleted is False


def test_row_delete_noop_restore_and_rollback_have_exact_snapshot_counts(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a))
    response = delete_rows(clients["a"], a, selected_all_rows=True)
    assert response.status_code == 200
    params = query(a, action="dataset.rows_deleted")
    before = read(clients["a"], params)["entries"]
    assert len(before) == len(a["rows"])
    assert delete_rows(clients["a"], a, selected_all_rows=True).status_code == 200
    assert read(clients["a"], params)["entries"] == before
    row = a["rows"][0]
    Row._base_manager.filter(pk=row.pk).update(deleted=False, deleted_at=None)
    with pytest.raises(RuntimeError, match="abort"), transaction.atomic():
        assert delete_rows(clients["a"], a, row_ids=[str(row.pk)]).status_code == 200
        assert read(clients["a"], params)["total"] == len(before) + 1
        raise RuntimeError("abort")
    assert read(clients["a"], params)["entries"] == before
    row.refresh_from_db()
    assert row.deleted is False
    assert delete_rows(clients["a"], a, row_ids=[str(row.pk)]).status_code == 200
    assert read(clients["a"], params)["total"] == len(before) + 1


def prepared_run(tenant):
    snapshot = version(tenant)
    example = DatasetVersionItem.objects.create(dataset_version=snapshot, input={})
    experiment = ExperimentsTable.objects.create(
        dataset=tenant["dataset"],
        name="Original experiment",
        user=tenant["user"],
    )
    run = ExperimentRun.objects.create(
        experiment=experiment,
        dataset_version=snapshot,
        ordinal=1,
        model_config={"private": "never expose config"},
    )
    scope = {
        "organization_id": tenant["org"].pk,
        "workspace_id": tenant["dataset"].workspace_id,
    }
    pin_run_plan(run_id=run.pk, expected_items=[(example.example_id, 1)], **scope)
    transition_run(run_id=run.pk, status="queued", **scope)
    return run, experiment, scope


@pytest.mark.parametrize("is_legacy", [False, True])
def test_accepted_run_start_keeps_its_snapshot_after_hard_deletion(tenants, is_legacy):
    a, b, clients = tenants
    read(clients["a"], query(a))
    if is_legacy:
        legacy(a)
    other = sibling(a, clients)
    run, experiment, scope = prepared_run(a)
    at = timezone.now()
    transition_run(run_id=run.pk, status="running", now=at, **scope)
    params = query(a, action="experiment.run_started")
    before = read(clients["a"], params)["entries"]
    assert before == [
        {
            "id": f"run:{run.pk}",
            "at": at.isoformat().replace("+00:00", "Z"),
            "action": "experiment.run_started",
            "action_label": "started a run",
            "actor": None,
            "scope": {
                "kind": "experiment",
                "id": str(experiment.pk),
                "name": "Original experiment",
            },
            "target": {"kind": "run", "id": str(run.pk), "label": "#1"},
            "summary": "#1",
            "changes": {"after": {"run": "#1"}},
            "diff": [{"field": "run", "before": "—", "after": "#1"}],
            "note": None,
            "source": "log",
        }
    ]
    experiment_params = {"scope": f"experiment:{experiment.pk}"}
    assert read(clients["a"], experiment_params)["entries"] == before
    assert clients["b"].get(URL, experiment_params).status_code == 404
    transition_run(run_id=run.pk, status="running", **scope)
    ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk).update(name="New")
    assert read(clients["a"], params)["entries"] == before
    ExperimentRun._base_manager.filter(pk=run.pk).delete()
    assert read(clients["a"], experiment_params)["entries"] == before
    Dataset._base_manager.filter(pk=a["dataset"].pk).delete()
    assert clients["a"].get(URL, experiment_params).status_code == 404
    assert (
        read(
            clients["a"],
            query(
                a,
                "workspace",
                action="experiment.run_started",
            ),
        )["entries"]
        == before
    )
    assert read(clients["sibling"], query(other, "workspace"))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []


def test_run_start_refusals_noops_and_rollback_do_not_invent_history(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a))
    run, _, scope = prepared_run(a)
    params = query(a, action="experiment.run_started")
    assert read(clients["a"], params)["entries"] == []
    with pytest.raises(RunWriteError, match="not found"):
        transition_run(
            run_id=run.pk,
            status="running",
            **{
                **scope,
                "organization_id": b["org"].pk,
            },
        )
    with pytest.raises(RunWriteError, match="cannot transition"):
        transition_run(run_id=run.pk, status="partial", **scope)
    assert read(clients["a"], params)["entries"] == []
    with pytest.raises(RuntimeError, match="abort"), transaction.atomic():
        transition_run(run_id=run.pk, status="running", **scope)
        assert read(clients["a"], params)["total"] == 1
        raise RuntimeError("abort")
    assert read(clients["a"], params)["entries"] == []
    run.refresh_from_db()
    assert run.status == "queued"
    assert run.started_at is None
    transition_run(run_id=run.pk, status="running", **scope)
    before = read(clients["a"], params)["entries"]
    transition_run(run_id=run.pk, status="running", **scope)
    assert read(clients["a"], params)["entries"] == before
    assert len(before) == 1
    assert read(clients["b"], query(b, "workspace"))["entries"] == []


@pytest.mark.parametrize("action", ["dataset.rows_deleted", "experiment.run_started"])
def test_snapshot_storage_failure_rolls_back_owning_mutation(tenants, action):
    a, _, clients = tenants
    read(clients["a"], query(a))
    run, _, scope = prepared_run(a)
    row = a["rows"][0]
    # Fail the real SQL insert, not a mocked logger. The source write must fail too.
    with connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE accounts_audit_log ADD CONSTRAINT audit_refuse_test "
            "CHECK (action <> %s) NOT VALID",
            [action],
        )
    try:
        if action == "dataset.rows_deleted":
            response = delete_rows(clients["a"], a, row_ids=[str(row.pk)])
            assert response.status_code == 500
            row.refresh_from_db()
            assert row.deleted is False
            assert (
                RowActivity.objects.filter(
                    row=row,
                    subject="row",
                    action="delete",
                ).count()
                == 0
            )
        else:
            with pytest.raises(IntegrityError), transaction.atomic():
                transition_run(run_id=run.pk, status="running", **scope)
            run.refresh_from_db()
            assert run.status == "queued"
            assert run.started_at is None
        assert read(clients["a"], query(a, action=action))["entries"] == []
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE accounts_audit_log DROP CONSTRAINT audit_refuse_test"
            )


def test_snapshot_backfill_is_exact_and_idempotent(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a))
    row = a["rows"][0]
    assert delete_rows(clients["a"], a, row_ids=[str(row.pk)]).status_code == 200
    run, _, scope = prepared_run(a)
    transition_run(run_id=run.pk, status="running", **scope)
    actions = "dataset.rows_deleted,experiment.run_started"
    expected = read(clients["a"], query(a, action=actions))["entries"]
    assert len(expected) == 2
    AuditLog.objects.filter(
        organization=a["org"],
        action__in=actions.split(","),
    ).delete()
    migration = import_module("model_hub.migrations.0162_dataset_audit_retention")
    # Execute the actual set-based backfill twice, as after an interrupted replay.
    with connection.cursor() as cursor:
        for _ in range(2):
            cursor.execute(migration._rows("model_hub_rowactivity"))
            cursor.execute(migration._runs("model_hub_experimentrun"))
    assert read(clients["a"], query(a, action=actions))["entries"] == expected
    assert (
        AuditLog.objects.filter(
            organization=a["org"],
            action__in=actions.split(","),
        ).count()
        == 2
    )
