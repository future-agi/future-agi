"""Tests for optimizer prompt text remapping and dataset_from_experiment copy guards."""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.run_prompt import RunPrompter
from model_hub.utils.optimizer_prompt_text import (
    optimizer_column_references,
    remap_optimizer_messages,
)


def test_optimizer_column_references_finds_direct_nested_and_split_uuids():
    direct_id = uuid.uuid4()
    nested_id = uuid.uuid4()
    split_id = uuid.uuid4()
    split_str = str(split_id)

    messages = [
        {"role": "system", "content": f"Direct {{{{ {direct_id} }}}}"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"Nested {{{{{nested_id}.answer}}}} and {{"},
                {"type": "text", "text": f"{{{split_str[:12]}"},
                {"type": "text", "text": f"{split_str[12:]}}}}}"},
            ],
        },
    ]

    refs = optimizer_column_references(messages)
    assert refs == {direct_id, nested_id, split_id}


def test_remap_optimizer_messages_rewrites_mapped_ids_and_preserves_unknown_ids():
    mapped_old = uuid.uuid4()
    mapped_new = uuid.uuid4()
    unknown_id = uuid.uuid4()
    old_str = str(mapped_old)

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"Start {{{{{old_str[:10]}"},
                {
                    "type": "text",
                    "text": f"{old_str[10:]}.path}}}} keep {{{{{unknown_id}}}}}",
                },
            ],
        }
    ]

    remapped = remap_optimizer_messages(messages, {str(mapped_old): str(mapped_new)})
    refs = optimizer_column_references(remapped)
    assert refs == {mapped_new, unknown_id}
    # Original messages are not mutated in place.
    assert optimizer_column_references(messages) == {mapped_old, unknown_id}


def _patch_usage_success(monkeypatch):
    class _FakeLogEntry:
        status = None

        def save(self):
            return None

    monkeypatch.setattr(
        "model_hub.views.datasets.create.dataset_from_experiment.log_and_deduct_cost_for_resource_request",
        lambda **kwargs: _FakeLogEntry(),
    )
    monkeypatch.setattr(
        "model_hub.views.datasets.create.dataset_from_experiment.dataset_add_refusal",
        lambda entry: None,
    )
    monkeypatch.setattr(
        "model_hub.views.datasets.create.dataset_from_experiment.get_recommendations",
        lambda dataset: {},
    )


@pytest.mark.django_db
def test_create_dataset_from_experiment_refuses_foreign_column_and_rolls_back(
    auth_client, organization, workspace, user, monkeypatch
):
    _patch_usage_success(monkeypatch)
    other_workspace = Workspace.objects.create(
        name="Other Copy Guard Workspace",
        organization=organization,
        created_by=user,
    )
    source_dataset = Dataset.no_workspace_objects.create(
        name="Guard Source Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    foreign_dataset = Dataset.no_workspace_objects.create(
        name="Foreign Guard Dataset",
        organization=organization,
        workspace=other_workspace,
        user=user,
    )
    input_column = Column.no_workspace_objects.create(
        dataset=source_dataset,
        name="input",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    foreign_column = Column.no_workspace_objects.create(
        dataset=foreign_dataset,
        name="stolen",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Guard Experiment",
        dataset=source_dataset,
        snapshot_dataset=source_dataset,
        column=input_column,
        status=StatusType.COMPLETED.value,
        prompt_config=[],
        user=user,
    )
    experiment_dataset = ExperimentDatasetTable.no_workspace_objects.create(
        name="Guard Experiment Table",
        experiment=experiment,
        status=StatusType.COMPLETED.value,
    )
    experiment_dataset.columns.add(foreign_column)
    experiment.experiments_datasets.add(experiment_dataset)

    response = auth_client.post(
        f"/model-hub/develops/{experiment_dataset.id}/create-dataset/",
        {"name": "Refused Foreign Column Dataset", "model_type": "GenerativeLLM"},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not Dataset.no_workspace_objects.filter(
        name="Refused Foreign Column Dataset",
        organization=organization,
        deleted=False,
    ).exists()


@pytest.mark.django_db
def test_create_dataset_from_experiment_refuses_dangling_prompt_column_and_rolls_back(
    auth_client, organization, workspace, user, monkeypatch
):
    _patch_usage_success(monkeypatch)
    source_dataset = Dataset.no_workspace_objects.create(
        name="Prompt Guard Source Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    foreign_col_id = uuid.uuid4()
    run_prompter = RunPrompter.no_workspace_objects.create(
        dataset=source_dataset,
        model="gpt-4o",
        name="Guard Prompt",
        organization=organization,
        workspace=workspace,
        messages=[{"role": "user", "content": f"Read {{{{{foreign_col_id}}}}}"}],
    )
    prompt_column = Column.no_workspace_objects.create(
        dataset=source_dataset,
        name="prompt_out",
        data_type="text",
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(run_prompter.id),
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Prompt Guard Experiment",
        dataset=source_dataset,
        snapshot_dataset=source_dataset,
        column=prompt_column,
        status=StatusType.COMPLETED.value,
        prompt_config=[],
        user=user,
    )
    experiment_dataset = ExperimentDatasetTable.no_workspace_objects.create(
        name="Prompt Guard Table",
        experiment=experiment,
        status=StatusType.COMPLETED.value,
    )
    experiment_dataset.columns.add(prompt_column)
    experiment.experiments_datasets.add(experiment_dataset)

    response = auth_client.post(
        f"/model-hub/develops/{experiment_dataset.id}/create-dataset/",
        {"name": "Refused Dangling Prompt Dataset", "model_type": "GenerativeLLM"},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not Dataset.no_workspace_objects.filter(
        name="Refused Dangling Prompt Dataset",
        organization=organization,
        deleted=False,
    ).exists()


@pytest.mark.django_db
def test_create_dataset_from_experiment_keeps_column_of_missing_eval_binding(
    auth_client, organization, workspace, user, monkeypatch
):
    _patch_usage_success(monkeypatch)
    source_dataset = Dataset.no_workspace_objects.create(
        name="Missing Eval Source Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    input_column = Column.no_workspace_objects.create(
        dataset=source_dataset,
        name="input",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    broken_eval_column = Column.no_workspace_objects.create(
        dataset=source_dataset,
        name="broken_eval",
        data_type="text",
        source=SourceChoices.EVALUATION.value,
        source_id=str(uuid.uuid4()),
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Missing Eval Experiment",
        dataset=source_dataset,
        snapshot_dataset=source_dataset,
        column=input_column,
        status=StatusType.COMPLETED.value,
        prompt_config=[],
        user=user,
    )
    experiment_dataset = ExperimentDatasetTable.no_workspace_objects.create(
        name="Missing Eval Table",
        experiment=experiment,
        status=StatusType.COMPLETED.value,
    )
    experiment_dataset.columns.add(broken_eval_column)
    experiment.experiments_datasets.add(experiment_dataset)

    response = auth_client.post(
        f"/model-hub/develops/{experiment_dataset.id}/create-dataset/",
        {"name": "Missing Eval Dataset", "model_type": "GenerativeLLM"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    column = Column.no_workspace_objects.get(
        dataset__name="Missing Eval Dataset",
        dataset__organization=organization,
        name="broken_eval",
    )
    assert column.source == SourceChoices.EVALUATION.value
    assert column.source_id is None
