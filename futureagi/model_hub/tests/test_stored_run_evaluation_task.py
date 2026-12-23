"""Re-scoring an uploaded run: the queued job reaches its worker and is scored."""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evaluations.engine import instance
from model_hub.models.choices import ModelChoices
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_ingestion import (
    ExternalRunResultInput,
    ingest_external_run_results,
)
from model_hub.services.external_run_evaluations import StoredEvaluationRunner
from model_hub.tasks import user_evaluation
from model_hub.views import eval_runner
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

ANSWERS = ["Paris", "Berlin"]


@pytest.fixture
def uploaded_run(organization, workspace, user):
    """A completed uploaded run pinned to version 1, and a newer version 2."""
    tenant = {"organization": organization, "workspace": workspace}
    dataset = Dataset.objects.create(
        name="Uploaded answers",
        user=user,
        column_order=[],
        column_config={},
        **tenant,
    )
    version = DatasetVersion.objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.objects.create(
            dataset_version=version, input={"number": number}
        )
        for number in range(len(ANSWERS))
    ]
    config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "score",
        "required_keys": ["answer"],
        "rule_prompt": "Grade {{ answer }}.",
    }
    template = EvalTemplate.no_workspace_objects.create(
        name="answer_grade",
        owner="user",
        eval_type="llm",
        template_type="single",
        model=ModelChoices.TURING_LARGE.value,
        config=config,
        output_type_normalized="percentage",
        **tenant,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=config,
        model=template.model,
        user=user,
        **tenant,
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Answer grade",
        template=template,
        dataset=dataset,
        user=user,
        config={"mapping": {"answer": "output"}, "config": {}},
        **tenant,
    )
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        expected_items=[(example.example_id, 1) for example in examples],
        evaluator_metrics=[metric],
    )
    ingested = ingest_external_run_results(
        run_id=run.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
        results=[
            ExternalRunResultInput(
                example_id=example.example_id,
                trial_number=1,
                receipt_key=f"upload-{number}",
                status="completed",
                output=answer,
            )
            for number, (example, answer) in enumerate(
                zip(examples, ANSWERS, strict=True)
            )
        ],
    )
    assert ingested.run.status == "completed"
    newer = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={**config, "rule_prompt": "Grade {{ answer }} strictly."},
        model=template.model,
        user=user,
        **tenant,
    )
    return run, metric, newer


@pytest.fixture
def queued(uploaded_run, auth_client, monkeypatch, django_capture_on_commit_callbacks):
    """The child run and the job that the evaluate route really publishes."""
    run, metric, newer = uploaded_run
    publish = Mock()
    monkeypatch.setattr(
        user_evaluation.process_evaluation_single_task, "apply_async", publish
    )
    child_id = uuid.uuid4()
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            f"/model-hub/experiment-runs/{run.id}/evaluate/",
            {
                "run_id": str(child_id),
                "evaluator_metric_id": str(metric.id),
                "evaluator_version_id": str(newer.id),
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["id"] == str(child_id)
    assert response.json()["result"]["status"] == "queued"
    publish.assert_called_once()
    (payload,) = publish.call_args.kwargs["args"]
    assert payload == {"type": "stored_run", "run_id": str(child_id)}
    # The worker closes stale connections; here that is the test's own one.
    monkeypatch.setattr(user_evaluation, "close_old_connections", lambda: None)
    return child_id, payload


def deliver(payload):
    # A worker has no request, so no workspace is bound while it runs.
    clear_workspace_context()
    return user_evaluation.process_evaluation_single_task._original_func(payload)


def scores(child_id):
    return [
        ref
        for item in ExperimentRunItem.no_workspace_objects.filter(run_id=child_id)
        for ref in item.score_refs
    ]


def test_queued_rescore_is_scored_once_with_the_selected_version(
    uploaded_run, queued, monkeypatch
):
    _, metric, newer = uploaded_run
    child_id, payload = queued
    invoke = Mock(
        return_value=SimpleNamespace(
            eval_results=[
                {
                    "metrics": [{"id": "accuracy", "value": 0.75}],
                    # A judge can write NUL or a lone surrogate; the store refuses both.
                    "reason": "Mostly\x00 right\ud800",
                    "metadata": {},
                }
            ]
        )
    )
    evaluator = SimpleNamespace(run=invoke, cost={}, token_usage={})
    build = Mock(return_value=(evaluator, None))
    monkeypatch.setattr(instance, "create_eval_instance", build)
    monkeypatch.setattr(eval_runner, "log_and_deduct_cost_for_api_request", None)
    charge = Mock()
    monkeypatch.setattr(StoredEvaluationRunner, "_emit_cell_usage", charge)

    finished = {"run_id": str(child_id), "status": "completed"}
    assert deliver(payload) == finished
    # A second delivery of the same job must not call or charge again.
    assert deliver(payload) == finished

    child = ExperimentRun.no_workspace_objects.get(pk=child_id)
    assert child.status == "completed"
    assert child.completed_at is not None
    score = {
        "metric_id": str(metric.id),
        "evaluator_version_id": str(newer.id),
        "explanation": "Mostly right?",
        "status": "assessed",
        "value": 0.75,
    }
    assert scores(child_id) == [score, score]
    assert {call.kwargs["answer"] for call in invoke.call_args_list} == set(ANSWERS)
    built_versions = {call.kwargs["version_number"] for call in build.call_args_list}
    assert built_versions == {newer.version_number}
    assert invoke.call_count == charge.call_count == len(ANSWERS)


def test_failed_item_is_recorded_as_an_error_and_the_run_finishes(queued, monkeypatch):
    child_id, payload = queued
    calls = []

    def evaluate(self, item):
        calls.append(item.id)
        if len(calls) == 1:
            raise RuntimeError("private provider diagnostic")
        return {**self._pair, "status": "assessed", "value": 1.0}

    monkeypatch.setattr(StoredEvaluationRunner, "evaluate", evaluate)

    finished = {"run_id": str(child_id), "status": "completed"}
    assert deliver(payload) == finished
    assert deliver(payload) == finished

    recorded = scores(child_id)
    assert sorted(ref["status"] for ref in recorded) == ["assessed", "error"]
    assert "private provider diagnostic" not in str(recorded)
    assert len(calls) == len(ANSWERS)


def test_retry_after_a_stopped_worker_does_not_repeat_the_open_call(
    queued, monkeypatch
):
    child_id, payload = queued
    # SystemExit stands for a worker that stops while a call is open.
    evaluate = Mock(side_effect=SystemExit)
    monkeypatch.setattr(StoredEvaluationRunner, "evaluate", evaluate)

    with pytest.raises(SystemExit):
        deliver(payload)
    assert deliver(payload) == {"run_id": str(child_id), "status": "running"}

    evaluate.assert_called_once()
    assert scores(child_id) == []
