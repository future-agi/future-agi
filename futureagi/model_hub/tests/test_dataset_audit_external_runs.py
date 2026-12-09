"""Public external runs retain dataset-owned starts without an experiment."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from importlib import import_module
from uuid import uuid4

import pytest
from django.db import connection
from django.utils import timezone

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.tests.test_dataset_audit import (
    URL,
    query,
    read,
    tenants,  # noqa: F401
    version,
)
from model_hub.tests.test_dataset_audit_retention import legacy, save_version, sibling

CREATE_URL = "/model-hub/experiment-runs/"
ACTION = "experiment.run_started"


def external_run(client, tenant, *, explicit_null=False):
    snapshot = save_version(client, tenant)
    example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=snapshot,
        input={"case": "fixture"},
    )
    body = {
        "run_id": str(uuid4()),
        "dataset_version_id": str(snapshot.pk),
        "expected_items": [{"example_id": str(example.example_id)}],
        "model_config": {"private": "unpublished configuration"},
        "metadata": {"private": "unpublished metadata"},
    }
    if explicit_null:
        body["experiment_id"] = None
    response = client.post(CREATE_URL, body, format="json")
    assert response.status_code == 200, response.content
    header = response.json()["result"]
    assert header["id"] == body["run_id"]
    assert header["dataset_version_id"] == str(snapshot.pk)
    assert header["experiment_id"] is None
    assert header["status"] == "draft"
    assert header["started_at"] is None
    run = ExperimentRun.no_workspace_objects.get(pk=header["id"])
    results = {
        "items": [
            {
                "example_id": str(example.example_id),
                "receipt_key": "external-result",
                "status": "completed",
                "output": {"private": "unpublished output"},
            }
        ]
    }
    return run, body, header, results


def results_url(run):
    return f"{CREATE_URL}{run.pk}/results/"


def ingest(client, run, results):
    response = client.post(results_url(run), results, format="json")
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["run"]["experiment_id"] is None
    assert result["run"]["status"] == "completed"
    assert len(result["items"]) == 1
    return result


def expected_entry(tenant, run, at, label):
    return {
        "id": f"run:{run.pk}",
        "at": at,
        "action": ACTION,
        "action_label": "started a run",
        "actor": None,
        "scope": {
            "kind": "dataset",
            "id": str(tenant["dataset"].pk),
            "name": tenant["dataset"].name,
        },
        "target": {"kind": "run", "id": str(run.pk), "label": label},
        "summary": label,
        "changes": {"after": {"run": label}},
        "diff": [{"field": "run", "before": "—", "after": label}],
        "note": None,
        "source": "log",
    }


def backfill_runs():
    migration = import_module("model_hub.migrations.0162_dataset_audit_retention")
    with connection.cursor() as cursor:
        cursor.execute(migration._runs("model_hub_experimentrun"))


@pytest.mark.parametrize("explicit_null", [False, True])
@pytest.mark.parametrize("is_legacy", [False, True])
def test_public_run_without_experiment_retains_exact_start_after_deletion(
    tenants,
    explicit_null,
    is_legacy,
):
    a, b, clients = tenants
    params = query(a, action=ACTION)
    assert read(clients["a"], params)["entries"] == []
    if is_legacy:
        legacy(a)
    other = sibling(a, clients)
    run, body, draft, results = external_run(
        clients["a"],
        a,
        explicit_null=explicit_null,
    )
    assert read(clients["a"], params)["entries"] == []
    replay = clients["a"].post(CREATE_URL, body, format="json")
    assert replay.status_code == 200
    assert replay.json()["result"] == draft
    assert AuditLog.objects.filter(action=ACTION, target_id=run.pk).count() == 0

    for name, tenant in (("b", b), ("sibling", other)):
        refused = clients[name].post(CREATE_URL, body, format="json")
        assert refused.status_code == 404
        assert refused.json()["error"] == "Dataset version not found"
        refused = clients[name].post(results_url(run), results, format="json")
        assert refused.status_code == 404
        assert refused.json()["error"] == "Experiment run not found"
        assert clients[name].get(URL, params).status_code == 404
        assert read(clients[name], query(tenant, "workspace"))["entries"] == []
    run.refresh_from_db()
    assert run.status == "draft"
    assert run.started_at is None
    assert AuditLog.objects.filter(action=ACTION, target_id=run.pk).count() == 0

    result = ingest(clients["a"], run, results)
    assert result["run"]["label"] == "#1"
    expected = [expected_entry(a, run, result["run"]["started_at"], "#1")]
    page = read(clients["a"], params)
    assert page["entries"] == expected
    assert page["total"] == 1
    assert page["next_cursor"] is None
    # Actor facets include the authenticated version save, not only run starts.
    assert page["actors"] == [{"id": str(a["user"].pk), "name": a["user"].name}]
    assert next(g["count"] for g in page["groups"] if g["key"] == "runs") == 1
    workspace_params = query(a, "workspace", action=ACTION)
    assert read(clients["a"], workspace_params)["entries"] == expected
    log = AuditLog.objects.get(action=ACTION, target_id=run.pk)
    assert log.organization_id == a["org"].pk
    assert log.metadata == {
        "dataset_id": str(a["dataset"].pk),
        "dataset_name": a["dataset"].name,
        "workspace_id": None if is_legacy else str(a["workspace"].pk),
        "legacy_workspace_organization_id": str(a["org"].pk) if is_legacy else None,
        "record_id": f"run:{run.pk}",
        "experiment_id": None,
        "experiment_name": None,
        "actor_id": None,
        "actor_name": None,
    }
    replay = ingest(clients["a"], run, results)
    assert replay["run"]["started_at"] == result["run"]["started_at"]
    assert replay["items"] == result["items"]
    replay = clients["a"].post(CREATE_URL, body, format="json")
    assert replay.status_code == 200
    assert replay.json()["result"]["started_at"] == result["run"]["started_at"]
    assert AuditLog.objects.filter(action=ACTION, target_id=run.pk).count() == 1
    assert read(clients["a"], params)["entries"] == expected

    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=a["dataset"],
        name="Unrelated experiment",
        user=a["user"],
    )
    assert (
        read(
            clients["a"],
            {
                "scope": f"experiment:{experiment.pk}",
                "action": ACTION,
            },
        )["entries"]
        == []
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(name="Renamed")
    assert read(clients["a"], params)["entries"] == expected
    ExperimentRun._base_manager.filter(pk=run.pk).delete()
    assert not ExperimentRun._base_manager.filter(pk=run.pk).exists()
    assert not ExperimentRunItem._base_manager.filter(run_id=run.pk).exists()
    assert read(clients["a"], params)["entries"] == expected
    DatasetVersion._base_manager.filter(pk=run.dataset_version_id).delete()
    assert not DatasetVersion._base_manager.filter(pk=run.dataset_version_id).exists()
    assert read(clients["a"], params)["entries"] == expected
    Dataset._base_manager.filter(pk=a["dataset"].pk).delete()
    assert not Dataset._base_manager.filter(pk=a["dataset"].pk).exists()
    assert clients["a"].get(URL, params).status_code == 404
    assert read(clients["a"], workspace_params)["entries"] == expected
    assert read(clients["sibling"], query(other, "workspace"))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []


@pytest.mark.parametrize("is_legacy", [False, True])
def test_public_run_without_experiment_projects_and_backfills_once(tenants, is_legacy):
    a, b, clients = tenants
    params = query(a, action=ACTION)
    read(clients["a"], params)
    if is_legacy:
        legacy(a)
    other = sibling(a, clients)
    run, _, _, results = external_run(clients["a"], a)
    result = ingest(clients["a"], run, results)
    expected = [expected_entry(a, run, result["run"]["started_at"], "#1")]
    assert read(clients["a"], params)["entries"] == expected
    log = AuditLog.objects.get(action=ACTION, target_id=run.pk)
    AuditLog.objects.filter(pk=log.pk).delete()
    projected = [{**expected[0], "source": "record"}]
    assert read(clients["a"], params)["entries"] == projected
    workspace_params = query(a, "workspace", action=ACTION)
    assert read(clients["a"], workspace_params)["entries"] == projected
    assert read(clients["sibling"], query(other, "workspace"))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []
    for _ in range(2):
        backfill_runs()
        assert read(clients["a"], params)["entries"] == expected
        retained = AuditLog.objects.get(action=ACTION, target_id=run.pk)
        assert retained.pk == log.pk
        assert retained.created_at == log.created_at
        assert retained.metadata == log.metadata
    ExperimentRun._base_manager.filter(pk=run.pk).delete()
    Dataset._base_manager.filter(pk=a["dataset"].pk).delete()
    assert not Dataset._base_manager.filter(pk=a["dataset"].pk).exists()
    assert read(clients["a"], workspace_params)["entries"] == expected
    assert read(clients["sibling"], query(other, "workspace"))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []


@pytest.mark.parametrize("ordinal", [None, 7])
def test_inserted_start_without_experiment_keeps_dataset_scope(tenants, ordinal):
    a, _, clients = tenants
    params = query(a, action=ACTION)
    read(clients["a"], params)
    at = timezone.now()
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=version(a),
        started_at=at,
        ordinal=ordinal,
        status="running",
    )
    label = str(run.pk) if ordinal is None else "#7"
    expected = [expected_entry(a, run, at.isoformat().replace("+00:00", "Z"), label)]
    assert read(clients["a"], params)["entries"] == expected
    AuditLog.objects.filter(action=ACTION, target_id=run.pk).delete()
    projected = [{**expected[0], "source": "record"}]
    assert read(clients["a"], params)["entries"] == projected
    backfill_runs()
    assert read(clients["a"], params)["entries"] == expected


@pytest.mark.parametrize("ownership", ["same_workspace", "sibling", "foreign"])
def test_experiment_version_mismatch_is_neither_recorded_nor_projected(
    tenants,
    ownership,
):
    a, b, clients = tenants
    params = query(a, action=ACTION)
    read(clients["a"], params)
    other = b if ownership == "foreign" else a
    other_client = clients["b"] if ownership == "foreign" else clients["a"]
    if ownership == "sibling":
        other = sibling(a, clients)
        other_client = clients["sibling"]
    if ownership != "foreign":
        other = {
            **other,
            "dataset": Dataset.no_workspace_objects.create(
                name="Different dataset",
                organization=other["org"],
                workspace=other["workspace"],
                user=other["user"],
            ),
        }
    snapshots = [version(a), version(other)]
    experiments = [
        ExperimentsTable.no_workspace_objects.create(
            dataset=tenant["dataset"],
            user=tenant["user"],
            name="Dataset experiment",
        )
        for tenant in (a, other)
    ]
    at = timezone.now()
    valid = ExperimentRun.no_workspace_objects.create(
        dataset_version=snapshots[0],
        experiment=experiments[0],
        started_at=at,
    )
    invalid = [
        ExperimentRun.no_workspace_objects.create(
            dataset_version=snapshots[index],
            experiment=experiments[1 - index],
            started_at=at,
        )
        for index in (0, 1)
    ]
    expected = read(clients["a"], params)["entries"]
    assert len(expected) == 1
    assert expected[0]["id"] == f"run:{valid.pk}"
    assert expected[0]["scope"] == {
        "kind": "experiment",
        "id": str(experiments[0].pk),
        "name": experiments[0].name,
    }
    for _ in range(2):
        backfill_runs()
        assert (
            AuditLog.objects.filter(
                action=ACTION,
                target_id__in=[run.pk for run in invalid],
            ).count()
            == 0
        )
        assert read(clients["a"], params)["entries"] == expected
        assert read(other_client, query(other, action=ACTION))["entries"] == []
        assert (
            read(
                other_client,
                {
                    "scope": f"experiment:{experiments[1].pk}",
                    "action": ACTION,
                },
            )["entries"]
            == []
        )
    AuditLog.objects.filter(action=ACTION, target_id=valid.pk).delete()
    projected = [{**expected[0], "source": "record"}]
    assert read(clients["a"], params)["entries"] == projected
    assert read(other_client, query(other, action=ACTION))["entries"] == []


def test_refused_public_results_without_experiment_leave_no_start(tenants):
    a, _, clients = tenants
    params = query(a, action=ACTION)
    read(clients["a"], params)
    run, body, _, results = external_run(clients["a"], a)
    invalid = {
        "items": [
            results["items"][0],
            {
                **results["items"][0],
                "example_id": str(uuid4()),
                "receipt_key": "unknown",
            },
        ]
    }
    refused = clients["a"].post(results_url(run), invalid, format="json")
    assert refused.status_code == 409
    run.refresh_from_db()
    assert run.status == "draft"
    assert run.started_at is None
    assert ExperimentRunItem.no_workspace_objects.filter(run=run).count() == 0
    assert AuditLog.objects.filter(action=ACTION, target_id=run.pk).count() == 0
    assert read(clients["a"], params)["entries"] == []
    OrganizationMembership.no_workspace_objects.filter(
        user=a["user"],
        organization=a["org"],
    ).update(level=1, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=a["user"],
        workspace=a["workspace"],
    ).update(level=1, role="workspace_viewer")
    for url, payload in ((CREATE_URL, body), (results_url(run), results)):
        refused = clients["a"].post(url, payload, format="json")
        assert refused.status_code == 403
        assert refused.json()["error"] == "Workspace write access required"
    run.refresh_from_db()
    assert run.started_at is None
    assert read(clients["a"], params)["entries"] == []
    assert AuditLog.objects.filter(action=ACTION, target_id=run.pk).count() == 0
