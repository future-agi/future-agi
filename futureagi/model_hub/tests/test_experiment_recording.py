"""Recording changes visibility, never execution or saved evidence."""

import uuid
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.views.experiments import ExperimentsTableV2View

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
KEY = "_futureagi_run_write"
START = "tfc.temporal.experiments.start_experiment_v2_workflow"


def detail_url(experiment):
    return f"/model-hub/experiments/v2/{experiment.id}/"


def record_url(run):
    return f"{detail_url(run.experiment)}runs/{run.id}/record/"


def stored(model, pk):
    return model._base_manager.filter(pk=pk).values().get()


@pytest.fixture
def experiment(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Recording dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    source = ExperimentsTable.no_workspace_objects.create(
        name="Source",
        dataset=dataset,
        user=user,
    )
    return ExperimentsTable.no_workspace_objects.create(
        name="Copy",
        dataset=dataset,
        user=user,
        run_policy={"record": False, "start_from_experiment_id": str(source.id)},
    )


@pytest.fixture
def run(experiment, user):
    version = DatasetVersion.objects.create(dataset=experiment.dataset)
    member = DatasetVersionItem.objects.create(
        dataset_version=version,
        input={"question": "example"},
    )
    return create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        experiment=experiment,
        expected_items=[(member.example_id, 1)],
        model_config={"model": "fixture"},
        metadata={"name": "Saved run"},
    )


def catalog(client, experiment, **params):
    response = client.get(
        f"/model-hub/datasets/{experiment.dataset_id}/runs/",
        params,
    )
    assert response.status_code == 200, response.data
    return response.data["result"]


def test_record_route_is_registered(run):
    assert resolve(record_url(run)).url_name == "experiment-run-record"


def test_record_is_idempotent_and_preserves_evidence(auth_client, run):
    item = ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=run.dataset_version.items.get().example_id,
        status="completed",
        output={"answer": "kept"},
        trace_id="kept-trace",
    )
    before = stored(ExperimentRun, run.id)
    evidence = stored(ExperimentRunItem, item.id)
    experiment_before = stored(ExperimentsTable, run.experiment_id)
    expected = {
        "status": True,
        "result": {
            "run_id": str(run.id),
            "label": "#1",
            "recorded": True,
            "listed": True,
        },
    }
    with patch(START, side_effect=AssertionError("Must not execute")):
        first = auth_client.post(record_url(run), {}, format="json")
        assert first.status_code == 200, first.data
        assert first.data == expected
        once = stored(ExperimentRun, run.id)
        again = auth_client.post(record_url(run), format="json")
        assert again.status_code == 200
        assert again.data == expected
    assert stored(ExperimentRun, run.id) == once
    before["metadata"][KEY]["recording"]["recorded"] = True
    assert once == before
    assert stored(ExperimentRunItem, item.id) == evidence
    assert stored(ExperimentsTable, run.experiment_id) == experiment_before
    row = catalog(auth_client, run.experiment)["results"][0]
    assert row["recorded"] is True
    assert row["listed"] is True
    assert row["expires_at"] is None
    assert (
        row["start_from_experiment_id"]
        == (run.experiment.run_policy["start_from_experiment_id"])
    )


def test_unrecorded_run_has_catalog_and_detail_readback(auth_client, run):
    assert catalog(auth_client, run.experiment)["count"] == 0
    included = catalog(auth_client, run.experiment, include="quick_tests")
    assert included["count"] == 1
    row = included["results"][0]
    assert row["run_id"] == str(run.id)
    assert (row["recorded"], row["listed"], row["expires_at"]) == (
        False,
        False,
        None,
    )
    response = auth_client.get(detail_url(run.experiment))
    assert response.status_code == 200, response.data
    detail = response.data["result"]
    assert detail["record"] is False
    assert (
        detail["start_from_experiment_id"]
        == (run.experiment.run_policy["start_from_experiment_id"])
    )
    assert detail["runs"][0]["run_id"] == str(run.id)
    assert detail["runs"][0]["recorded"] is False


@pytest.mark.parametrize(
    "scope",
    [
        "organization",
        "workspace",
        "deleted",
        "deleted_experiment",
        "deleted_dataset",
        "wrong_experiment",
        "missing",
    ],
)
def test_unavailable_run_returns_not_found(auth_client, run, scope):
    target = record_url(run)
    dataset = run.experiment.dataset
    if scope == "organization":
        other = Organization.objects.create(name="Other organization")
        Dataset.no_workspace_objects.filter(pk=dataset.id).update(organization=other)
    elif scope == "workspace":
        other = Workspace.no_workspace_objects.create(
            name="Other workspace",
            organization=dataset.organization,
            created_by=run.experiment.user,
            is_default=False,
        )
        Dataset.no_workspace_objects.filter(pk=dataset.id).update(workspace=other)
    elif scope == "deleted":
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(deleted=True)
    elif scope == "deleted_experiment":
        ExperimentsTable.no_workspace_objects.filter(
            pk=run.experiment_id,
        ).update(deleted=True)
    elif scope == "deleted_dataset":
        Dataset.no_workspace_objects.filter(pk=dataset.id).update(deleted=True)
    elif scope == "wrong_experiment":
        other = ExperimentsTable.no_workspace_objects.create(
            name="Other experiment",
            dataset=dataset,
        )
        target = f"{detail_url(other)}runs/{run.id}/record/"
    else:
        target = f"{detail_url(run.experiment)}runs/{uuid.uuid4()}/record/"
    before = stored(ExperimentRun, run.id)
    response = auth_client.post(target, {}, format="json")
    assert response.status_code == 404
    assert response.data == {"status": False, "result": "Run not found"}
    assert stored(ExperimentRun, run.id) == before


def test_quick_test_cannot_be_recorded(auth_client, run):
    run.metadata["kind"] = "quick_test"
    run.save(update_fields=["metadata"])
    before = stored(ExperimentRun, run.id)
    response = auth_client.post(record_url(run), {}, format="json")
    assert response.status_code == 400
    assert response.data == {
        "status": False,
        "result": "A quick test stays off the leaderboard. "
        "Run the change on the dataset to record it.",
    }
    assert stored(ExperimentRun, run.id) == before


def test_record_rejects_unknown_fields(auth_client, run):
    before = stored(ExperimentRun, run.id)
    response = auth_client.post(record_url(run), {"recorded": True}, format="json")
    assert response.status_code == 400
    assert set(response.data["details"]) == {"recorded"}
    assert stored(ExperimentRun, run.id) == before


@pytest.mark.parametrize("operation", ["record", "settings"])
def test_read_only_workspace_cannot_mutate(run, user, workspace, operation):
    path = record_url(run) if operation == "record" else detail_url(run.experiment)
    factory = APIRequestFactory()
    request = (
        factory.post(path, {}, format="json")
        if operation == "record"
        else factory.put(path, {"record": True}, format="json")
    )
    request.organization = run.experiment.dataset.organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    match = resolve(path)
    before = stored(ExperimentRun, run.id)
    settings_before = stored(ExperimentsTable, run.experiment_id)
    with patch.object(type(user), "can_write_to_workspace", return_value=False):
        response = match.func(request, **match.kwargs)
    assert response.status_code == 403
    assert stored(ExperimentRun, run.id) == before
    assert stored(ExperimentsTable, run.experiment_id) == settings_before


def test_settings_update_does_not_enter_execution_or_rewrite_runs(
    auth_client,
    run,
    settings,
):
    settings.EXPERIMENT_SCOPE_ENABLED = True
    before = stored(ExperimentRun, run.id)
    policy_before = run.experiment.run_policy.copy()
    with (
        patch.object(
            ExperimentsTableV2View,
            "_put_transaction",
            side_effect=AssertionError("Must not enter execution"),
        ),
        patch(START, side_effect=AssertionError("Must not execute")),
    ):
        response = auth_client.put(
            detail_url(run.experiment),
            {"record": True, "start_from_experiment_id": None},
            format="json",
        )
    assert response.status_code == 200, response.data
    assert response.data["result"]["record"] is True
    assert response.data["result"]["start_from_experiment_id"] is None
    assert stored(ExperimentRun, run.id) == before
    run.experiment.refresh_from_db()
    assert run.experiment.run_policy == policy_before
    assert run.experiment.run_metadata[KEY]["recording"] == {
        "record": True,
        "start_from_experiment_id": None,
    }
    read = auth_client.get(detail_url(run.experiment))
    assert read.status_code == 200
    assert read.data["result"]["record"] is True
    assert read.data["result"]["start_from_experiment_id"] is None
    assert read.data["result"]["metadata"] == {}
    assert read.data["result"]["runs"][0]["recorded"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"record": {}},
        {"start_from_experiment_id": "not-a-uuid"},
        {"record": False, "prompt_config": []},
    ],
)
def test_invalid_recording_settings_are_atomic(auth_client, experiment, body):
    before = stored(ExperimentsTable, experiment.id)
    response = auth_client.put(detail_url(experiment), body, format="json")
    assert response.status_code == 400
    assert stored(ExperimentsTable, experiment.id) == before


def test_start_from_requires_same_visible_dataset(auth_client, experiment):
    other = Dataset.no_workspace_objects.create(
        name="Other dataset",
        organization=experiment.dataset.organization,
        workspace=experiment.dataset.workspace,
    )
    source = ExperimentsTable.no_workspace_objects.create(name="Other", dataset=other)
    before = stored(ExperimentsTable, experiment.id)
    for source_id in (source.id, experiment.id, uuid.uuid4()):
        response = auth_client.put(
            detail_url(experiment),
            {"start_from_experiment_id": str(source_id)},
            format="json",
        )
        assert response.status_code == 404
        assert response.data["result"] == "Source experiment not found"
        assert stored(ExperimentsTable, experiment.id) == before


def test_creation_replay_preserves_the_original_recording_snapshot(
    auth_client,
    run,
    user,
):
    before = stored(ExperimentRun, run.id)
    experiment = run.experiment
    policy_before = experiment.run_policy.copy()
    response = auth_client.put(
        detail_url(experiment),
        {"record": True, "start_from_experiment_id": None},
        format="json",
    )
    assert response.status_code == 200, response.data
    experiment.refresh_from_db()
    assert experiment.run_policy == policy_before
    member = run.dataset_version.items.get()
    replay = create_experiment_run(
        run_id=run.id,
        dataset_version=run.dataset_version,
        created_by=user,
        task_kind="external",
        experiment=experiment,
        expected_items=[(member.example_id, 1)],
        model_config={"model": "fixture"},
        metadata={"name": "Saved run"},
    )
    assert replay.id == run.id
    assert stored(ExperimentRun, run.id) == before
    assert replay.metadata[KEY]["recording"]["recorded"] is False
    newer = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=run.dataset_version,
        created_by=user,
        task_kind="external",
        experiment=experiment,
        expected_items=[(member.example_id, 1)],
        model_config={"model": "fixture"},
        metadata={"name": "Saved run"},
    )
    assert newer.metadata[KEY]["recording"] == {
        "recorded": True,
        "start_from_experiment_id": None,
    }
    assert stored(ExperimentRun, run.id) == before


def test_recording_settings_preserve_private_and_public_metadata(
    auth_client,
    experiment,
    settings,
):
    from model_hub.services.experiment_run_scope import run_settings_writes

    settings.EXPERIMENT_SCOPE_ENABLED = True
    experiment.run_metadata = {"note": "kept", KEY: {"other": "server-owned"}}
    experiment.save(update_fields=["run_metadata"])
    policy_before = experiment.run_policy.copy()
    response = auth_client.put(
        detail_url(experiment),
        {"record": True},
        format="json",
    )
    assert response.status_code == 200, response.data
    assert response.data["result"]["record"] is True
    assert (
        response.data["result"]["start_from_experiment_id"]
        == (policy_before["start_from_experiment_id"])
    )
    assert response.data["result"]["metadata"] == {"note": "kept"}
    experiment.refresh_from_db()
    expected = {
        "note": "kept",
        KEY: {
            "other": "server-owned",
            "recording": {**policy_before, "record": True},
        },
    }
    assert experiment.run_policy == policy_before
    assert experiment.run_metadata == expected
    assert run_settings_writes(experiment, {"metadata": {"note": "new"}}) == {
        "run_metadata": {**expected, "note": "new"},
    }
