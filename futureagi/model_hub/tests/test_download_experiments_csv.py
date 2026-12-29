"""Regression tests for experiment CSV download column completeness."""

from __future__ import annotations

import csv
import io
import json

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
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    v1_out = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    v1_eval = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy",
        data_type="text",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
    )
    v1_reason = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy_reason",
        data_type="text",
        source=SourceChoices.EVALUATION_REASON.value,
    )
    v2_out = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    v2_eval = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy",
        data_type="text",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
    )
    v2_reason = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Accuracy_reason",
        data_type="text",
        source=SourceChoices.EVALUATION_REASON.value,
    )

    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Multi Variant Export",
        dataset=dataset,
        snapshot_dataset=dataset,
    )
    edt1 = ExperimentDatasetTable.no_workspace_objects.create(
        name="GPT-4o",
        experiment=experiment,
    )
    edt1.columns.add(v1_out, v1_eval, v1_reason)

    edt2 = ExperimentDatasetTable.no_workspace_objects.create(
        name="Claude",
        experiment=experiment,
    )
    edt2.columns.add(v2_out, v2_eval, v2_reason)

    row = Row.no_workspace_objects.create(
        dataset=dataset,
        order=1,
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=input_col,
        value="What is 2+2?",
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
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v1_eval,
        value="1.0",
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v1_reason,
        value="Exact match",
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
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v2_eval,
        value="0.9",
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=v2_reason,
        value="Equivalent word form",
    )

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        f"/model-hub/experiments/{experiment.id}/download/",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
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


@pytest.mark.django_db
def test_download_experiment_csv_parses_json_string_value_infos(
    user, organization, workspace
) -> None:
    dataset = Dataset.no_workspace_objects.create(
        name="CSV String ValueInfos Dataset",
        organization=organization,
        workspace=workspace,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="question",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    out_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="String ValueInfos Export",
        dataset=dataset,
        snapshot_dataset=dataset,
    )
    edt = ExperimentDatasetTable.no_workspace_objects.create(
        name="GPT-4o",
        experiment=experiment,
    )
    edt.columns.add(out_col)

    row_ok = Row.no_workspace_objects.create(dataset=dataset, order=1)
    row_bad_json = Row.no_workspace_objects.create(dataset=dataset, order=2)
    row_non_dict = Row.no_workspace_objects.create(dataset=dataset, order=3)

    Cell.no_workspace_objects.create(
        dataset=dataset, row=row_ok, column=input_col, value="q1"
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row_ok,
        column=out_col,
        value="a1",
        value_infos=json.dumps(
            {
                "metadata": {
                    "response_time": 245,
                    "usage": {"total_tokens": 42},
                    "cost": {"total_cost": 0.0012},
                }
            }
        ),
    )
    Cell.no_workspace_objects.create(
        dataset=dataset, row=row_bad_json, column=input_col, value="q2"
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row_bad_json,
        column=out_col,
        value="a2",
        value_infos="{not-valid-json",
    )
    Cell.no_workspace_objects.create(
        dataset=dataset, row=row_non_dict, column=input_col, value="q3"
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row_non_dict,
        column=out_col,
        value="a3",
        value_infos=json.dumps(["not", "a", "dict"]),
    )

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        f"/model-hub/experiments/{experiment.id}/download/",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200
    csv_text = b"".join(response.streaming_content).decode("utf-8")
    parsed = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(parsed) == 3

    assert parsed[0]["Output"] == "a1"
    assert parsed[0]["Output - Response Time (ms)"] == "245"
    assert parsed[0]["Output - Total Tokens"] == "42"
    assert parsed[0]["Output - Cost"] == "0.0012"

    assert parsed[1]["Output"] == "a2"
    assert parsed[1]["Output - Response Time (ms)"] == ""
    assert parsed[2]["Output"] == "a3"
    assert parsed[2]["Output - Total Tokens"] == ""


@pytest.mark.django_db
def test_download_legacy_experiment_csv_excludes_other_experiment_eval_and_reason_columns(
    user, organization, workspace
) -> None:
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

    dataset = Dataset.no_workspace_objects.create(
        name="Legacy Shared Dataset",
        organization=organization,
        workspace=workspace,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="question",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="Legacy Shared Metric",
        organization=organization,
        workspace=workspace,
        config={"eval_type_id": "CustomPromptEvaluator"},
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Shared Accuracy",
        dataset=dataset,
        template=template,
        organization=organization,
        workspace=workspace,
        user=user,
    )
    base_eval_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Base Accuracy",
        data_type="text",
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )
    base_reason_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Base Accuracy_reason",
        data_type="text",
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{base_eval_col.id}-sourceid-{metric.id}",
    )

    # Experiment A (legacy: snapshot_dataset=None)
    exp_a_out = Column.no_workspace_objects.create(
        dataset=dataset,
        name="ExpA Output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    exp_a_eval = Column.no_workspace_objects.create(
        dataset=dataset,
        name="ExpA Accuracy",
        data_type="text",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id=f"cfg-a-sourceid-{metric.id}",
    )
    exp_a_reason = Column.no_workspace_objects.create(
        dataset=dataset,
        name="ExpA Accuracy_reason",
        data_type="text",
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{exp_a_eval.id}-sourceid-{metric.id}",
    )
    exp_a = ExperimentsTable.no_workspace_objects.create(
        name="Legacy Exp A",
        dataset=dataset,
        snapshot_dataset=None,
    )
    edt_a = ExperimentDatasetTable.no_workspace_objects.create(
        name="Variant A",
        experiment=exp_a,
    )
    edt_a.columns.add(exp_a_out, exp_a_eval, exp_a_reason)
    exp_a.experiments_datasets.add(edt_a)
    exp_a.user_eval_template_ids.add(metric)

    # Experiment B (legacy: snapshot_dataset=None) on the same shared base dataset
    exp_b_out = Column.no_workspace_objects.create(
        dataset=dataset,
        name="ExpB Output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    exp_b_eval = Column.no_workspace_objects.create(
        dataset=dataset,
        name="ExpB Accuracy",
        data_type="text",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id=f"cfg-b-sourceid-{metric.id}",
    )
    exp_b_reason = Column.no_workspace_objects.create(
        dataset=dataset,
        name="ExpB Accuracy_reason",
        data_type="text",
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{exp_b_eval.id}-sourceid-{metric.id}",
    )
    exp_b = ExperimentsTable.no_workspace_objects.create(
        name="Legacy Exp B",
        dataset=dataset,
        snapshot_dataset=None,
    )
    edt_b = ExperimentDatasetTable.no_workspace_objects.create(
        name="Variant B",
        experiment=exp_b,
    )
    edt_b.columns.add(exp_b_out, exp_b_eval, exp_b_reason)
    exp_b.experiments_datasets.add(edt_b)
    exp_b.user_eval_template_ids.add(metric)

    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    for col, val in [
        (input_col, "q1"),
        (base_eval_col, "0.8"),
        (base_reason_col, "base reason"),
        (exp_a_out, "a-out"),
        (exp_a_eval, "0.1"),
        (exp_a_reason, "a-reason"),
        (exp_b_out, "b-out"),
        (exp_b_eval, "0.95"),
        (exp_b_reason, "b-reason"),
    ]:
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=col, value=val
        )

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        f"/model-hub/experiments/{exp_b.id}/download/",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200
    csv_text = b"".join(response.streaming_content).decode("utf-8")
    parsed = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(parsed) == 1
    row_dict = parsed[0]

    # B's own columns and shared base dataset EVALUATION + reason columns are present
    assert row_dict["question"] == "q1"
    assert row_dict["Base Accuracy"] == "0.8"
    assert row_dict["Base Accuracy_reason"] == "base reason"
    assert row_dict["ExpB Output"] == "b-out"
    assert row_dict["ExpB Accuracy"] == "0.95"
    assert row_dict["ExpB Accuracy_reason"] == "b-reason"

    # A's EXPERIMENT_EVALUATION and reason columns must NOT leak into B's CSV
    assert "ExpA Output" not in row_dict
    assert "ExpA Accuracy" not in row_dict
    assert "ExpA Accuracy_reason" not in row_dict


@pytest.mark.django_db
def test_download_experiment_csv_handles_unknown_price_cells(
    user, organization, workspace
) -> None:
    dataset = Dataset.no_workspace_objects.create(
        name="CSV Unknown Price Dataset",
        organization=organization,
        workspace=workspace,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="question",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    out_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Unknown Price Export",
        dataset=dataset,
        snapshot_dataset=dataset,
    )
    edt = ExperimentDatasetTable.no_workspace_objects.create(
        name="CustomModel",
        experiment=experiment,
    )
    edt.columns.add(out_col)

    row_unknown = Row.no_workspace_objects.create(dataset=dataset, order=1)
    row_null_cost = Row.no_workspace_objects.create(dataset=dataset, order=2)

    Cell.no_workspace_objects.create(
        dataset=dataset, row=row_unknown, column=input_col, value="q1"
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row_unknown,
        column=out_col,
        value="a1",
        value_infos={
            "metadata": {
                "cost": {
                    "completion_cost": None,
                    "prompt_cost": None,
                    "total_cost": None,
                    "pricing_source": "unknown",
                }
            }
        },
    )
    Cell.no_workspace_objects.create(
        dataset=dataset, row=row_null_cost, column=input_col, value="q2"
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row_null_cost,
        column=out_col,
        value="a2",
        value_infos={"metadata": {"cost": {"total_cost": None}}},
    )

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        f"/model-hub/experiments/{experiment.id}/download/",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200
    csv_text = b"".join(response.streaming_content).decode("utf-8")
    parsed = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(parsed) == 2
    assert parsed[0]["Output - Cost"] == "Price unknown"
    assert parsed[1]["Output - Cost"] == ""
    assert "pricing_source" not in csv_text
