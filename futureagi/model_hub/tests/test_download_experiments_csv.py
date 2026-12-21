"""Regression tests for experiment CSV download column completeness."""

from __future__ import annotations

import csv
import io

import pytest
from rest_framework.test import APIClient

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row, SourceChoices
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable


@pytest.mark.django_db
def test_download_experiment_csv_preserves_multi_variant_eval_reason_and_metadata(
    user, organization, workspace
) -> None:
    dataset = Dataset.no_workspace_objects.create(
        name="CSV Export Dataset",
        organization=organization,
        workspace=workspace,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="question",
        source=SourceChoices.OTHERS.value,
        organization=organization,
        workspace=workspace,
    )
    v1_out = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Output",
        source=SourceChoices.EXPERIMENT.value,
        organization=organization,
        workspace=workspace,
    )
    v1_eval = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        organization=organization,
        workspace=workspace,
    )
    v1_reason = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy_reason",
        source=SourceChoices.EVALUATION_REASON.value,
        organization=organization,
        workspace=workspace,
    )
    v2_out = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Output",
        source=SourceChoices.EXPERIMENT.value,
        organization=organization,
        workspace=workspace,
    )
    v2_eval = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        organization=organization,
        workspace=workspace,
    )
    v2_reason = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy_reason",
        source=SourceChoices.EVALUATION_REASON.value,
        organization=organization,
        workspace=workspace,
    )

    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Multi Variant Export",
        dataset=dataset,
        snapshot_dataset=dataset,
        organization=organization,
        workspace=workspace,
    )
    edt1 = ExperimentDatasetTable.no_workspace_objects.create(
        name="GPT-4o",
        experiment=experiment,
        organization=organization,
        workspace=workspace,
    )
    edt1.columns.add(v1_out, v1_eval, v1_reason)

    edt2 = ExperimentDatasetTable.no_workspace_objects.create(
        name="Claude",
        experiment=experiment,
        organization=organization,
        workspace=workspace,
    )
    edt2.columns.add(v2_out, v2_eval, v2_reason)

    row = Row.no_workspace_objects.create(
        dataset=dataset,
        order=1,
        organization=organization,
        workspace=workspace,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=input_col,
        value="What is 2+2?",
        organization=organization,
        workspace=workspace,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v1_out,
        value="4",
        value_infos={
            "metadata": {
                "response_time": 120,
                "usage": {"total_tokens": 25},
                "cost": {"total_cost": 0.0005},
            }
        },
        organization=organization,
        workspace=workspace,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v1_eval,
        value="1.0",
        organization=organization,
        workspace=workspace,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v1_reason,
        value="Exact match",
        organization=organization,
        workspace=workspace,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v2_out,
        value="Four",
        value_infos={
            "metadata": {
                "response_time": 180,
                "usage": {"total_tokens": 30},
                "cost": {"total_cost": 0.0008},
            }
        },
        organization=organization,
        workspace=workspace,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v2_eval,
        value="0.9",
        organization=organization,
        workspace=workspace,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v2_reason,
        value="Equivalent word form",
        organization=organization,
        workspace=workspace,
    )

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        f"/model-hub/experiments/{experiment.id}/download/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200
    csv_text = b"".join(response.streaming_content).decode("utf-8")
    parsed = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(parsed) == 1
    row_dict = parsed[0]

    assert row_dict["question"] == "What is 2+2?"
    assert row_dict["GPT-4o - Output"] == "4"
    assert row_dict["GPT-4o - Output - Response Time (ms)"] == "120"
    assert row_dict["GPT-4o - Output - Total Tokens"] == "25"
    assert row_dict["GPT-4o - Output - Cost"] == "0.0005"
    assert row_dict["GPT-4o - Accuracy"] == "1.0"
    assert row_dict["GPT-4o - Accuracy_reason"] == "Exact match"

    assert row_dict["Claude - Output"] == "Four"
    assert row_dict["Claude - Output - Response Time (ms)"] == "180"
    assert row_dict["Claude - Output - Total Tokens"] == "30"
    assert row_dict["Claude - Output - Cost"] == "0.0008"
    assert row_dict["Claude - Accuracy"] == "0.9"
    assert row_dict["Claude - Accuracy_reason"] == "Equivalent word form"
