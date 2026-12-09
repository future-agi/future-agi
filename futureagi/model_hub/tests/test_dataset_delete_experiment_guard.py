"""Deleting a dataset used by experiments must return 409 without deleting them."""

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)
from model_hub.serializers.contracts import ModelHubErrorResponseSerializer

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

DELETE_DATASET_URL = "/model-hub/develops/delete_dataset/"
DATASET_IN_USE_CODE = "dataset_in_use"


def _create_dataset(
    organization,
    workspace,
    user,
    name,
    *,
    source=DatasetSourceChoices.BUILD.value,
):
    return Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        source=source,
        column_order=[],
        column_config={},
    )


def _create_experiment(
    dataset,
    user,
    name,
    *,
    prompt_version=None,
    snapshot_dataset=None,
    run_metadata=None,
    deleted=False,
):
    deleted_at = timezone.now() if deleted else None
    experiment = ExperimentsTable.no_workspace_objects.create(
        name=name,
        dataset=dataset,
        user=user,
        snapshot_dataset=snapshot_dataset,
        run_metadata=run_metadata or {},
        deleted=deleted,
        deleted_at=deleted_at,
    )
    edt = ExperimentDatasetTable.no_workspace_objects.create(
        name=f"{name} variant",
        experiment=experiment,
        deleted=deleted,
        deleted_at=deleted_at,
    )
    epc = None
    if prompt_version is not None:
        epc = ExperimentPromptConfig.no_workspace_objects.create(
            experiment_dataset=edt,
            prompt_template=prompt_version.original_template,
            prompt_version=prompt_version,
            name=f"{name} prompt",
            model="gpt-4o",
            deleted=deleted,
            deleted_at=deleted_at,
        )
    return experiment, edt, epc


def _assert_dataset_in_use_conflict(
    response, *, expected_count, expected_message, forbidden_ids=()
):
    assert response.status_code == status.HTTP_409_CONFLICT
    payload = response.json()
    serializer = ModelHubErrorResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert payload["status"] is False
    assert payload["type"] == "conflict"
    assert payload["code"] == DATASET_IN_USE_CODE
    assert payload["details"] == {"experiment_count": [str(expected_count)]}
    for key in ("result", "message", "detail", "error"):
        assert payload[key] == expected_message
    assert "archive" not in expected_message.lower()
    for raw_id in forbidden_ids:
        assert str(raw_id) not in expected_message


def test_delete_dataset_with_experiments_returns_409_naming_count_and_preserves_experiments(
    auth_client, organization, workspace, user, prompt_version
):
    dataset = _create_dataset(
        organization, workspace, user, "Dataset With Experiments"
    )
    snapshot_a = _create_dataset(
        organization,
        workspace,
        user,
        "Snapshot A",
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    snapshot_b = _create_dataset(
        organization,
        workspace,
        user,
        "Snapshot B",
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    exp_a, edt_a, epc_a = _create_experiment(
        dataset,
        user,
        "Experiment A",
        prompt_version=prompt_version,
        snapshot_dataset=snapshot_a,
    )
    exp_b, edt_b, epc_b = _create_experiment(
        dataset,
        user,
        "Experiment B",
        prompt_version=prompt_version,
        snapshot_dataset=snapshot_b,
    )

    response = auth_client.delete(
        DELETE_DATASET_URL,
        {"dataset_ids": [str(dataset.id)]},
        format="json",
    )

    _assert_dataset_in_use_conflict(
        response,
        expected_count=2,
        expected_message=(
            "This dataset is used by 2 experiments. "
            "Delete those experiments first, then delete the dataset."
        ),
        forbidden_ids=(dataset.id, exp_a.id, exp_b.id),
    )

    stored_dataset = Dataset.all_objects.get(pk=dataset.pk)
    assert stored_dataset.deleted is False
    assert stored_dataset.deleted_at is None

    for exp, edt, epc, snapshot in (
        (exp_a, edt_a, epc_a, snapshot_a),
        (exp_b, edt_b, epc_b, snapshot_b),
    ):
        stored_exp = ExperimentsTable.all_objects.get(pk=exp.pk)
        stored_edt = ExperimentDatasetTable.all_objects.get(pk=edt.pk)
        stored_epc = ExperimentPromptConfig.all_objects.get(pk=epc.pk)
        stored_snapshot = Dataset.all_objects.get(pk=snapshot.pk)
        assert stored_exp.deleted is False
        assert stored_exp.deleted_at is None
        assert stored_edt.deleted is False
        assert stored_edt.deleted_at is None
        assert stored_epc.deleted is False
        assert stored_epc.deleted_at is None
        assert stored_snapshot.deleted is False
        assert stored_snapshot.deleted_at is None


def test_delete_dataset_with_single_experiment_returns_409_with_singular_count(
    auth_client, organization, workspace, user
):
    dataset = _create_dataset(
        organization, workspace, user, "Dataset With One Experiment"
    )
    exp, edt, _ = _create_experiment(dataset, user, "Solo Experiment")

    response = auth_client.delete(
        DELETE_DATASET_URL,
        {"dataset_ids": [str(dataset.id)]},
        format="json",
    )

    _assert_dataset_in_use_conflict(
        response,
        expected_count=1,
        expected_message=(
            "This dataset is used by 1 experiment. "
            "Delete that experiment first, then delete the dataset."
        ),
        forbidden_ids=(dataset.id, exp.id),
    )
    assert Dataset.all_objects.get(pk=dataset.pk).deleted is False
    assert ExperimentsTable.all_objects.get(pk=exp.pk).deleted is False
    assert ExperimentDatasetTable.all_objects.get(pk=edt.pk).deleted is False


def test_bulk_delete_refuses_entire_batch_when_any_dataset_has_experiments(
    auth_client, organization, workspace, user
):
    unused = _create_dataset(organization, workspace, user, "Unused Dataset")
    used = _create_dataset(organization, workspace, user, "Used Dataset")
    exp_a, _, _ = _create_experiment(used, user, "Batch Experiment 1")
    exp_b, _, _ = _create_experiment(used, user, "Batch Experiment 2")

    response = auth_client.delete(
        DELETE_DATASET_URL,
        {"dataset_ids": [str(unused.id), str(used.id)]},
        format="json",
    )

    _assert_dataset_in_use_conflict(
        response,
        expected_count=2,
        expected_message=(
            "These datasets are used by 2 experiments. "
            "Delete those experiments first, then delete the datasets."
        ),
        forbidden_ids=(unused.id, used.id, exp_a.id, exp_b.id),
    )
    assert Dataset.all_objects.get(pk=unused.pk).deleted is False
    assert Dataset.all_objects.get(pk=used.pk).deleted is False
    assert ExperimentsTable.all_objects.get(pk=exp_a.pk).deleted is False
    assert ExperimentsTable.all_objects.get(pk=exp_b.pk).deleted is False


def test_delete_dataset_ignores_already_deleted_experiments_and_quick_tests(
    auth_client, organization, workspace, user
):
    dataset = _create_dataset(
        organization, workspace, user, "Dataset With Retired And Quick Test"
    )
    _create_experiment(dataset, user, "Retired Experiment", deleted=True)
    quick_test, quick_edt, _ = _create_experiment(
        dataset,
        user,
        "Quick test host",
        run_metadata={"kind": "quick_test"},
    )

    response = auth_client.delete(
        DELETE_DATASET_URL,
        {"dataset_ids": [str(dataset.id)]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    stored_dataset = Dataset.all_objects.get(pk=dataset.pk)
    assert stored_dataset.deleted is True
    assert stored_dataset.deleted_at is not None
    assert ExperimentsTable.all_objects.get(pk=quick_test.pk).deleted is False
    assert ExperimentDatasetTable.all_objects.get(pk=quick_edt.pk).deleted is False


def test_delete_dataset_succeeds_after_its_experiments_are_soft_deleted(
    auth_client, organization, workspace, user
):
    dataset = _create_dataset(
        organization, workspace, user, "Dataset Deletable After Experiment Removal"
    )
    exp, _, _ = _create_experiment(dataset, user, "Blocking Experiment")

    refused = auth_client.delete(
        DELETE_DATASET_URL,
        {"dataset_ids": [str(dataset.id)]},
        format="json",
    )
    _assert_dataset_in_use_conflict(
        refused,
        expected_count=1,
        expected_message=(
            "This dataset is used by 1 experiment. "
            "Delete that experiment first, then delete the dataset."
        ),
        forbidden_ids=(dataset.id, exp.id),
    )
    assert Dataset.all_objects.get(pk=dataset.pk).deleted is False
    assert ExperimentsTable.all_objects.get(pk=exp.pk).deleted is False

    ExperimentsTable.all_objects.filter(pk=exp.pk).update(
        deleted=True, deleted_at=timezone.now()
    )

    deleted = auth_client.delete(
        DELETE_DATASET_URL,
        {"dataset_ids": [str(dataset.id)]},
        format="json",
    )
    assert deleted.status_code == status.HTTP_200_OK
    stored_dataset = Dataset.all_objects.get(pk=dataset.pk)
    assert stored_dataset.deleted is True
    assert stored_dataset.deleted_at is not None


def test_delete_snapshot_dataset_of_live_experiment_returns_409(
    auth_client, organization, workspace, user
):
    source = _create_dataset(organization, workspace, user, "Source Dataset")
    snapshot = _create_dataset(
        organization,
        workspace,
        user,
        "Live Experiment Snapshot",
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    exp, _, _ = _create_experiment(
        source, user, "Snapshot Owner Experiment", snapshot_dataset=snapshot
    )

    response = auth_client.delete(
        DELETE_DATASET_URL,
        {"dataset_ids": [str(snapshot.id)]},
        format="json",
    )

    _assert_dataset_in_use_conflict(
        response,
        expected_count=1,
        expected_message=(
            "This dataset is used by 1 experiment. "
            "Delete that experiment first, then delete the dataset."
        ),
        forbidden_ids=(source.id, snapshot.id, exp.id),
    )
    assert Dataset.all_objects.get(pk=snapshot.pk).deleted is False
    assert ExperimentsTable.all_objects.get(pk=exp.pk).deleted is False
