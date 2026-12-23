"""Experiments that a native run cannot serve keep working on the classic path."""

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeExperimentSnapshot,
    NativeRunBinding,
)
from model_hub.services.native_run_recording import (
    finish_native_run,
    record_attempt,
    start_attempt,
)

pytestmark = pytest.mark.django_db

CREATE = "/model-hub/experiments/v2/"
RERUN = "/model-hub/experiments/v2/re-run/"
START = "tfc.temporal.experiments.start_experiment_v2_workflow"
START_CELLS = "tfc.temporal.experiments.start_rerun_cells_v2_workflow"


@pytest.fixture
def dataset(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="Classic fallback",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name="input",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=column, row=row, value="hello")
    return dataset


@pytest.fixture
def built_in_evaluator(workspace):
    """As seed_system_evals writes one: a system template, no version row."""
    template = EvalTemplate.no_workspace_objects.create(
        name=f"built-in-{uuid.uuid4().hex[:8]}",
        owner="system",
        config={
            "eval_type_id": "IsJson",
            "required_keys": ["text"],
            "output": "Pass/Fail",
        },
    )
    # Saving fills in the test's own organization and workspace.
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    assert not EvalTemplateVersion.objects.filter(eval_template=template).exists()
    return template


@pytest.fixture
def saved_evaluator(organization, workspace):
    """A customer's evaluator with a saved version: only the rows decide the path."""
    template = EvalTemplate.no_workspace_objects.create(
        name=f"own-{uuid.uuid4().hex[:8]}",
        owner="user",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "IsJson",
            "required_keys": ["text"],
            "output": "Pass/Fail",
        },
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot=template.config,
    )
    return template


def _payload(dataset, prompt_version, evaluator=None, **settings):
    return {
        "name": f"exp-{uuid.uuid4().hex[:8]}",
        "dataset_id": str(dataset.id),
        "experiment_type": "llm",
        "prompt_config": [_prompt(prompt_version)],
        "user_eval_metrics": (
            [
                {
                    "template_id": str(evaluator.id),
                    "name": "Is JSON",
                    "config": {"mapping": {"text": "output"}},
                }
            ]
            if evaluator
            else []
        ),
        **settings,
    }


def _prompt(prompt_version, model="gpt-4o"):
    return {
        "prompt_id": str(prompt_version.original_template_id),
        "prompt_version": str(prompt_version.id),
        "model": model,
    }


def _create(auth_client, payload):
    """Create the experiment and end its first run."""
    with patch(START, return_value="wf-first") as start:
        response = auth_client.post(CREATE, payload, format="json")
    assert response.status_code == 200, response.data
    start.assert_called_once()
    experiment = ExperimentsTable.objects.get(
        id=response.data["result"]["experiment_id"]
    )
    experiment.status = StatusType.COMPLETED.value
    experiment.save(update_fields=["status"])
    return experiment


def test_rerun_with_a_built_in_evaluator_runs_again(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )
    assert NativeExperimentSnapshot.objects.filter(experiment=experiment).exists()

    with patch(START, return_value="wf-again") as start:
        response = auth_client.post(
            RERUN, {"experiment_ids": [str(experiment.id)]}, format="json"
        )

    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert start.call_args.kwargs["experiment_id"] == str(experiment.id)
    assert not start.call_args.kwargs.get("native_runs")
    assert not NativeRunBinding.objects.filter(snapshot__experiment=experiment).exists()


def test_edit_with_a_built_in_evaluator_runs_the_changed_prompt(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )

    with patch(START, return_value="wf-edit") as start:
        saved = auth_client.put(
            f"{CREATE}{experiment.id}/",
            {"prompt_config": [_prompt(prompt_version, model="gpt-4o-mini")]},
            format="json",
        )
        assert saved.status_code == 200, saved.data
        start.assert_called_once()
        assert len(start.call_args.kwargs["rerun_prompt_config_ids"]) == 1
        assert not start.call_args.kwargs.get("native_runs")

        # That run is going now: one more edit waits for it.
        start.reset_mock()
        refused = auth_client.put(
            f"{CREATE}{experiment.id}/",
            {"prompt_config": [_prompt(prompt_version, model="gpt-4.1")]},
            format="json",
        )

    assert refused.status_code == 400, refused.data
    assert "still running" in str(refused.data)
    start.assert_not_called()


def test_selected_run_with_a_built_in_evaluator_runs_again(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )
    variant = experiment.experiment_datasets.get()

    with patch(START_CELLS, return_value="wf-cells") as start:
        response = auth_client.post(
            f"{CREATE}{experiment.id}/rerun-cells/",
            {"source_ids": [str(variant.id)]},
            format="json",
        )

    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert start.call_args.kwargs["prompt_config_ids"] == [
        str(variant.prompt_config.id)
    ]


def test_another_evaluator_beside_a_built_in_one_scores_the_cells(
    auth_client,
    organization,
    workspace,
    user,
    dataset,
    prompt_version,
    saved_evaluator,
    built_in_evaluator,
):
    """The first run is recorded natively, the built-in evaluator comes later:
    its reruns replace the cells only, so the recorded output is an old one."""
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )
    own = experiment.user_eval_template_ids.get()
    run = NativeRunBinding.objects.get(snapshot__experiment=experiment).run
    row_id = NativeExampleBinding.objects.get(
        snapshot__experiment=experiment
    ).snapshot_row_id
    attempt = {
        "dataset": dataset,
        "run_id": run.id,
        "snapshot_row_id": row_id,
        "attempt_key": "attempt-1",
    }
    start_attempt(**attempt)
    record_attempt(
        **attempt,
        status="completed",
        output="first output",
        score_refs=[
            {
                "metric_id": pin["metric_id"],
                "evaluator_version_id": pin["evaluator_version_id"],
                "status": "assessed",
                "value": 0,
            }
            for pin in run.evaluator_versions
        ],
    )
    assert finish_native_run(dataset=dataset, run_id=run.id).completed_at is not None

    experiment.user_eval_template_ids.add(
        UserEvalMetric.no_workspace_objects.create(
            name="Built-in",
            template=built_in_evaluator,
            dataset=experiment.snapshot_dataset,
            source_id=str(experiment.id),
            user=user,
            organization=organization,
            workspace=workspace,
        )
    )
    score = Column.objects.get(
        dataset_id=experiment.snapshot_dataset_id,
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id__endswith=f"-sourceid-{own.id}",
    )
    Cell.objects.update_or_create(
        dataset_id=experiment.snapshot_dataset_id,
        column=score,
        row_id=row_id,
        defaults={"status": CellStatus.ERROR.value, "value": ""},
    )

    # As the classic grid reruns one failed cell.
    with patch(START_CELLS, return_value="wf-cells") as start:
        response = auth_client.post(
            f"{CREATE}{experiment.id}/rerun-cells/",
            {
                "cells": [{"column_id": str(score.id), "row_id": str(row_id)}],
                "failed_only": True,
            },
            format="json",
        )

    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert start.call_args.kwargs["eval_only"] is True
    assert start.call_args.kwargs["eval_template_ids"] == [str(own.id)]
    assert not start.call_args.kwargs.get("native_runs")
    assert NativeRunBinding.objects.filter(snapshot__experiment=experiment).count() == 1


def test_repeat_trials_with_a_built_in_evaluator_are_refused(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    payload = _payload(dataset, prompt_version, built_in_evaluator, trials=3)

    with patch(START, return_value="wf-first") as start:
        response = auth_client.post(CREATE, payload, format="json")

    assert response.status_code == 400, response.data
    assert "Trials must be 1" in str(response.data)
    start.assert_not_called()
    assert not ExperimentsTable.objects.filter(name=payload["name"]).exists()


@pytest.mark.parametrize("sampled", [False, True])
def test_more_rows_than_a_native_snapshot_holds_still_run(
    sampled, auth_client, dataset, prompt_version, saved_evaluator
):
    Row.objects.bulk_create(
        [Row(dataset=dataset, order=n) for n in range(1, 10_002)], batch_size=2000
    )
    settings = {"sample": {"size": 10_001, "seed": 7}} if sampled else {}

    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator, **settings)
    )

    rows = Row.objects.filter(dataset_id=experiment.snapshot_dataset_id)
    assert rows.count() == (10_001 if sampled else 10_002)
    assert not NativeExperimentSnapshot.objects.filter(experiment=experiment).exists()

    detail = auth_client.get(f"{CREATE}{experiment.id}/")
    assert detail.status_code == 200, detail.data
    assert detail.data["result"]["opens_in_full_results"] is False

    with patch(START, return_value="wf-again") as start:
        response = auth_client.post(
            RERUN, {"experiment_ids": [str(experiment.id)]}, format="json"
        )
    assert response.status_code == 200, response.data
    start.assert_called_once()


def test_repeat_trials_over_too_many_rows_are_refused(
    auth_client, dataset, prompt_version, saved_evaluator
):
    Row.objects.bulk_create(
        [Row(dataset=dataset, order=n) for n in range(1, 10_002)], batch_size=2000
    )
    payload = _payload(dataset, prompt_version, saved_evaluator, trials=2)

    with patch(START, return_value="wf-first") as start:
        response = auth_client.post(CREATE, payload, format="json")

    assert response.status_code == 400, response.data
    assert "Trials must be 1" in str(response.data)
    start.assert_not_called()
