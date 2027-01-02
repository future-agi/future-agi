"""The job behind 'Promote to ranked run': every row, every evaluator type, once."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.choices import CellStatus
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services import dataset_preview_promote as promote
from model_hub.services import dataset_preview_promote_job as job
from model_hub.services.experiment_run_writes import transition_run
from model_hub.tests.test_dataset_preview_promote_leaderboard import (
    EVALUATE,
    QUEUE,
    _create_eval_template,
    _promote_url,
    _seed_dataset_with_rows,
)
from model_hub.types import CompositeChildResult
from model_hub.utils.composite_execution import CompositeRunOutcome

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
MAPPING = {"input": "prompt_text", "output": "model_answer"}
CHILDREN = "model_hub.utils.composite_execution"


@pytest.fixture(autouse=True)
def credits():
    with patch(
        "ee.usage.services.metering.check_usage",
        return_value=SimpleNamespace(allowed=True),
    ) as check:
        yield check


@pytest.fixture
def queue():
    with patch(QUEUE) as queued:
        yield queued


@pytest.fixture
def dataset(organization, workspace, user):
    rows = [(f"question {n}", f"answer {n}") for n in range(7)]
    return _seed_dataset_with_rows(organization, workspace, user, rows_data=rows)


@pytest.fixture
def template(organization, workspace):
    return _create_eval_template(organization, workspace)


def start(client, dataset, template, **body):
    return client.post(
        _promote_url(dataset.id),
        {"eval_template_id": str(template.id), "column_mapping": MAPPING, **body},
        format="json",
    )


def progress(client, dataset, run_id):
    response = client.get(_promote_url(dataset.id), {"run_id": run_id})
    assert response.status_code == 200, response.data
    return response.data["result"]


def scored(seen, *, fail_on=()):
    def evaluate(self, row, mappings):
        _, values = self._prepare_mapping_data(row, self._mapping)
        seen.append(values[0])
        if values[0] in fail_on:
            raise RuntimeError("provider down\x00")
        return {"reason": "ok\x00"}, CellStatus.PASS.value, {"score": 0.5}

    return evaluate


def test_every_row_is_scored_once_across_passes(auth_client, dataset, template, queue):
    run_id = start(auth_client, dataset, template).data["result"]["run_id"]
    seen: list[str] = []
    # A pass that has no time left hands the rest to the next one.
    with (
        patch(EVALUATE, scored(seen, fail_on={"question 3"})),
        patch.object(job, "WORKERS", 1),
        patch.object(job, "SCORING_SECONDS", 1000),
        patch.object(job.time, "monotonic", side_effect=[0, 0, 1, 2, 3, *[2000] * 20]),
    ):
        assert job.run_preview_promotion(run_id) == "continued"
    half = progress(auth_client, dataset, run_id)
    assert half["status"] == "running"
    assert half["persisted_score"] is None
    assert 0 < half["progress"]["pending_rows"] < 7
    first, second = (call.kwargs["task_id"] for call in queue.call_args_list)
    assert first == f"preview-promotion-{run_id}"
    assert second.startswith(f"{first}-")

    with patch(EVALUATE, scored(seen, fail_on={"question 3"})):
        assert job.run_preview_promotion(run_id) == "partial"
        # A pass delivered again after the end does nothing.
        assert job.run_preview_promotion(run_id) == "ended"
    assert sorted(seen) == [f"question {n}" for n in range(7)]
    done = progress(auth_client, dataset, run_id)
    assert done["status"] == "partial"
    assert done["persisted_score"] == 0.5
    assert done["progress"] | {"status": None} == {
        "status": None,
        "total_rows": 7,
        "scored_rows": 6,
        "failed_rows": 1,
        "pending_rows": 0,
        "percent_complete": 100.0,
        "stalled": False,
    }


def test_a_row_a_lost_pass_claimed_is_closed_and_never_sent_again(
    auth_client, dataset, template, queue
):
    run_id = start(auth_client, dataset, template).data["result"]["run_id"]
    run = ExperimentRun.no_workspace_objects.get(pk=run_id)
    scope = {
        "organization_id": dataset.organization_id,
        "workspace_id": dataset.workspace_id,
    }
    transition_run(run_id=run.id, status="running", **scope)
    lost = run.dataset_version.items.order_by("created_at", "id").first()
    claimed = job.claim_run_item(
        run_id=run.id, example_id=lost.example_id, receipt_key="lost", **scope
    )
    seen: list[str] = []
    with patch(EVALUATE, scored(seen)), patch.object(job, "PASS_SECONDS", 0):
        # Its worker may still answer: the run waits for it in another pass.
        assert job.run_preview_promotion(run_id) == "continued"
    ExperimentRunItem.no_workspace_objects.filter(pk=claimed.pk).update(
        updated_at=timezone.now() - timedelta(hours=1)
    )
    with patch(EVALUATE, scored(seen)):
        # Nothing is left to claim, so this pass only closes the row.
        assert job.run_preview_promotion(run_id) == "partial"
    assert lost.input["prompt_text"] not in seen
    assert len(seen) == 6
    claimed.refresh_from_db()
    assert claimed.status == "failed"
    assert claimed.error["message"] == job.INTERRUPTED


def test_a_stalled_run_is_resumed_by_its_id_and_a_live_one_is_not(
    auth_client, dataset, template, queue
):
    run_id = start(auth_client, dataset, template).data["result"]["run_id"]
    again = start(auth_client, dataset, template, run_id=run_id)
    assert again.data["result"]["run_id"] == run_id
    assert queue.call_count == 1

    ExperimentRun.no_workspace_objects.filter(pk=run_id).update(
        updated_at=timezone.now() - timedelta(hours=4)
    )
    assert progress(auth_client, dataset, run_id)["progress"]["stalled"] is True
    queue.side_effect = RuntimeError("no broker")
    assert start(auth_client, dataset, template, run_id=run_id).status_code == 503
    # Not queued, so the run still says that it has stopped.
    assert progress(auth_client, dataset, run_id)["progress"]["stalled"] is True
    queue.reset_mock(side_effect=True)
    assert start(auth_client, dataset, template, run_id=run_id).status_code == 200
    # A pass that hangs may still hold the run's own id.
    assert queue.call_args.kwargs["task_id"].startswith(f"preview-promotion-{run_id}-")
    # Queued again, so a second click queues nothing.
    assert progress(auth_client, dataset, run_id)["progress"]["stalled"] is False
    assert start(auth_client, dataset, template, run_id=run_id).status_code == 200
    assert queue.call_count == 1
    assert ExperimentRun.no_workspace_objects.count() == 1


def test_a_stopped_run_and_a_person_without_access_score_nothing(
    auth_client, dataset, template, queue, user
):
    seen: list[str] = []
    stopped = start(auth_client, dataset, template).data["result"]["run_id"]
    transition_run(
        run_id=stopped,
        status="cancelled",
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
    )
    left = start(auth_client, dataset, template).data["result"]["run_id"]
    type(user).objects.filter(pk=user.pk).update(is_active=False)
    with patch(EVALUATE, scored(seen)):
        assert job.run_preview_promotion(stopped) == "ended"
        assert job.run_preview_promotion(left) == "cancelled"
    assert seen == []
    assert ExperimentRun.no_workspace_objects.get(pk=left).status == "cancelled"


def test_a_dataset_larger_than_a_run_is_refused_and_never_cut(
    auth_client, dataset, template, queue
):
    with patch.object(promote, "MAX_PROMOTE_ROWS", 6):
        response = start(auth_client, dataset, template)
    assert response.status_code == 400
    assert "has 7 rows" in str(response.data)
    assert not ExperimentRun.no_workspace_objects.exists()
    assert not DatasetVersion.no_workspace_objects.exists()
    queue.assert_not_called()


def test_no_credits_and_no_queue_leave_no_run_waiting(
    auth_client, dataset, template, queue, credits
):
    credits.return_value = SimpleNamespace(
        allowed=False,
        reason="AI credits are used up.",
        error_code="USAGE_LIMIT",
        dimension="ai_credits",
        current_usage=1,
        limit=1,
        upgrade_cta=None,
    )
    refused = start(auth_client, dataset, template)
    assert refused.status_code == 402
    assert "AI credits are used up." in str(refused.data)
    assert not ExperimentRun.no_workspace_objects.exists()

    credits.return_value = SimpleNamespace(allowed=True)
    queue.side_effect = RuntimeError("no broker")
    failed = start(auth_client, dataset, template)
    assert failed.status_code == 503
    assert "Nothing was charged" in str(failed.data)
    assert ExperimentRun.no_workspace_objects.get().status == "cancelled"


def test_an_agent_reads_the_whole_row_as_its_columns(
    auth_client, organization, workspace, dataset, queue
):
    agent = EvalTemplate.no_workspace_objects.create(
        name="agent_quality",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="agent",
        model="gpt-4o",
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Is {{row.model_answer}} right?",
            "required_keys": [],
            "output": "score",
            "data_injection": {"full_row": True},
        },
    )
    with patch(
        "model_hub.services.eval_run_admission._agents_allowed", return_value=False
    ):
        denied = start(auth_client, dataset, agent, column_mapping={})
    assert denied.status_code == 403
    assert "not available on your plan" in str(denied.data)
    assert not ExperimentRun.no_workspace_objects.exists()
    # Another judge scored these rows earlier; the run keeps the evaluator's own.
    UserEvalMetric.objects.create(
        name="agent_quality (other)",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=agent,
        model="other-model",
        config={"mapping": {}, "run_config": {"model": "other-model"}},
    )
    other = Column.no_workspace_objects.create(
        dataset=dataset, name="Earlier judge", source="evaluation", data_type="text"
    )
    Cell.no_workspace_objects.create(
        dataset=dataset,
        column=other,
        row=Row.no_workspace_objects.get(dataset=dataset, order=3),
        value="prior verdict",
    )
    response = start(auth_client, dataset, agent, column_mapping={})
    assert response.status_code == 200, response.data
    used = UserEvalMetric.objects.get(pk=response.data["result"]["evaluator_metric_id"])
    assert used.model == "gpt-4o"
    run_id = response.data["result"]["run_id"]
    calls = []

    class Agent:
        cost: dict = {}
        token_usage: dict = {}

        def run(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"result": 0.75},
                        "failure": False,
                        "reason": "ok",
                        "metrics": [{"id": "score", "value": 0.75}],
                        "metadata": "{}",
                        "runtime": 1,
                        "model": "turing_large",
                    }
                ]
            )

    with (
        patch.object(
            promote.PreviewPromoteEvaluationRunner,
            "_create_eval_instance",
            return_value=Agent(),
        ),
        patch.object(
            promote.PreviewPromoteEvaluationRunner,
            "_handle_api_call",
            return_value=None,
        ),
        patch.object(promote.PreviewPromoteEvaluationRunner, "_emit_cell_usage"),
    ):
        status = job.run_preview_promotion(run_id)
    errors = list(
        ExperimentRunItem.no_workspace_objects.filter(run_id=run_id).values_list(
            "error", flat=True
        )
    )
    assert status == "completed", errors
    assert progress(auth_client, dataset, run_id)["persisted_score"] == 0.75
    assert "prior verdict" not in str(calls)
    assert {call["row_context"]["model_answer"] for call in calls} == {
        f"answer {n}" for n in range(7)
    }


@pytest.mark.parametrize(
    ("eval_type", "eval_type_id"),
    [
        ("llm", "CustomPromptEvaluator"),
        ("agent", "AgentEvaluator"),
        # The shape of a custom evaluator from before evaluator types.
        ("llm", "DeterministicEvaluator"),
    ],
)
def test_every_row_is_judged_by_the_version_the_run_names(
    auth_client, organization, workspace, dataset, queue, eval_type, eval_type_id
):
    judge = EvalTemplate.no_workspace_objects.create(
        name="tone",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type=eval_type,
        model="gpt-4o",
        criteria="New: {{output}}",
        choices=["new"],
        pass_threshold=0.8,
        config={
            "eval_type_id": eval_type_id,
            "rule_prompt": "New: {{output}}",
            "required_keys": ["output"],
            "output": "score",
        },
    )
    # As the app adds an evaluation: with a copy of the instructions and settings
    # the evaluator had that day.
    added = UserEvalMetric.objects.create(
        name="Tone",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=judge,
        model="turing_large",
        config={
            "mapping": {},
            "config": {
                "eval_type_id": eval_type_id,
                "rule_prompt": "Old: {{output}}",
                "output": "score",
                "choices": ["old"],
            },
            "run_config": {
                "model": "gpt-4o",
                "pass_threshold": 0.1,
                "check_internet": True,
                "choice_scores": {"old": 1.0},
            },
        },
    )
    built = []

    class Judge:
        cost: dict = {}
        token_usage: dict = {}

        def __init__(self, **config):
            built.append(config)

        def run(self, **kwargs):
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"result": 0.5},
                        "failure": False,
                        "reason": "ok",
                        "metrics": [{"id": "score", "value": 0.5}],
                        "metadata": "{}",
                        "runtime": 1,
                        "model": "gpt-4o",
                    }
                ]
            )

    runner = promote.PreviewPromoteEvaluationRunner
    with (
        patch(
            "model_hub.services.eval_run_admission._agents_allowed", return_value=True
        ),
        patch("evaluations.engine.registry.get_eval_class", return_value=Judge),
        patch(
            "evaluations.engine.instance._get_credentials_and_model",
            return_value=("key", "openai", "gpt-4o"),
        ),
        patch.object(runner, "_handle_api_call", return_value=None),
        patch.object(runner, "_emit_cell_usage"),
    ):
        response = start(auth_client, dataset, judge)
        assert response.status_code == 200, response.data
        result = response.data["result"]
        status = job.run_preview_promotion(result["run_id"])
        again = start(auth_client, dataset, judge).data["result"]
    errors = ExperimentRunItem.no_workspace_objects.filter(
        run_id=result["run_id"]
    ).values_list("error", flat=True)
    assert status == "completed", list(errors)
    assert len(built) == 7
    for config in built:
        assert config["rule_prompt"] == "New: {{output}}"
        assert config["choices"] == ["new"]
        assert config["pass_threshold"] == 0.8
        assert not config.get("check_internet")
        if eval_type_id != "DeterministicEvaluator":
            assert config["model"] == "gpt-4o"

    # Kept apart from the results of the evaluation with the old copy, which the
    # run's record never names; every promoted run of the evaluator shares one.
    (pin,) = ExperimentRun.no_workspace_objects.get(
        pk=result["run_id"]
    ).evaluator_versions
    assert pin["binding_config"] == {"mapping": MAPPING}
    assert result["evaluator_metric_id"] != str(added.id)
    assert again["metric_key"] == result["metric_key"]


def test_a_code_evaluator_keeps_the_arguments_only_its_evaluation_has(
    auth_client, organization, workspace, dataset, queue
):
    code = EvalTemplate.no_workspace_objects.create(
        name="length",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="code",
        config={"eval_type_id": "CustomCodeEval", "code": "new", "output": "score"},
    )

    def add(config):
        return UserEvalMetric.objects.create(
            name="Length",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=code,
            config={"mapping": {}, **config},
        )

    def promoted():
        response = start(auth_client, dataset, code)
        assert response.status_code == 200, response.data
        pk = response.data["result"]["evaluator_metric_id"]
        return UserEvalMetric.objects.get(pk=pk)

    # Promoted before it is on the dataset: this hidden evaluation stays the oldest.
    assert promoted().config == {"mapping": MAPPING}
    added = add(
        {
            "params": {"min_words": 3},
            "higher_is_better": False,
            "run_config": {"pass_threshold": 0.1},
        }
    )
    first = promoted()
    assert first.config == {
        "params": {"min_words": 3},
        "higher_is_better": False,
        "mapping": MAPPING,
    }
    assert first.show_in_sidebar is False
    assert promoted().pk == first.pk
    # Changed on the dataset: the next run takes the new ones.
    UserEvalMetric.objects.filter(pk=added.pk).update(
        config={"mapping": {}, "params": {"min_words": 5}}
    )
    assert promoted().config["params"] == {"min_words": 5}
    # Removed with its column kept, then added again: only the new one counts.
    UserEvalMetric.objects.filter(pk=added.pk).update(show_in_sidebar=False)
    add({"params": {"min_words": 7}})
    assert promoted().config["params"] == {"min_words": 7}


def test_archived_rows_are_neither_sent_nor_brought_back(
    auth_client, dataset, template, queue
):
    rows = Row.no_workspace_objects.filter(dataset=dataset).order_by("order")
    archived, *shown = rows
    rows.filter(pk=archived.pk).update(metadata={"status": "archived"})
    result = start(auth_client, dataset, template).data["result"]
    # The page confirmed the rows it shows.
    assert result["progress"]["total_rows"] == 6
    seen: list[str] = []
    with patch(EVALUATE, scored(seen)):
        assert job.run_preview_promotion(result["run_id"]) == "completed"
    assert sorted(seen) == [f"question {n}" for n in range(1, 7)]

    # The version saved for that run still holds them all.
    rows.filter(pk=shown[0].pk).update(deleted=True)
    gone = start(auth_client, dataset, template, row_ids=[str(shown[0].pk)])
    rows.update(metadata={"status": "archived"})
    none_shown = start(auth_client, dataset, template)
    for refused in (gone, none_shown):
        assert refused.status_code == 400
        assert "no rows to evaluate" in str(refused.data)
    assert ExperimentRun.no_workspace_objects.count() == 1


def test_a_failed_cell_is_never_judged_as_an_answer(
    auth_client, dataset, template, queue
):
    note = Column.no_workspace_objects.create(
        dataset=dataset, name="note", data_type="text", source="OTHERS"
    )
    row = Row.no_workspace_objects.get(dataset=dataset, order=5)
    Cell.no_workspace_objects.create(dataset=dataset, column=note, row=row, value="")
    cells = Cell.no_workspace_objects.filter(row__dataset=dataset)
    for order, column in ((2, "model_answer"), (5, "note")):
        cells.filter(row__order=order, column__name=column).update(
            value="RateLimitError", status=CellStatus.ERROR.value
        )
    run_id = start(auth_client, dataset, template).data["result"]["run_id"]
    seen: list[str] = []
    with patch(EVALUATE, scored(seen)):
        assert job.run_preview_promotion(run_id) == "partial"
    # The evaluator does not read the note, so that row is scored.
    assert sorted(seen) == [f"question {n}" for n in range(7) if n != 2]
    done = progress(auth_client, dataset, run_id)
    assert done["progress"]["failed_rows"] == 1
    assert done["persisted_score"] == 0.5
    (failed,) = ExperimentRunItem.no_workspace_objects.filter(
        run_id=run_id, status="failed"
    )
    assert failed.error == {"message": "Evaluation not possible on error cell."}
    run = ExperimentRun.no_workspace_objects.get(pk=run_id)
    items = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version_id=run.dataset_version_id
    )
    assert "RateLimitError" not in str(list(items.values_list("input", flat=True)))


@pytest.mark.parametrize(
    ("mapping", "refused"),
    [
        ({"output": "answer"}, True),
        ({"output": "answer.text"}, True),
        ({"output": "answer[0]"}, True),
        # A column of its own, though its name reads as a path.
        ({"output": "answer.short"}, False),
        ({"output": "question"}, False),
        # Without a mapping every column is an input.
        ({}, True),
    ],
)
def test_a_row_is_refused_when_its_evaluator_reads_the_failed_cell(mapping, refused):
    run = SimpleNamespace(metadata={"column_mapping": mapping})
    item = SimpleNamespace(
        input={"question": "q", "answer.short": "a"},
        metadata={"failed_columns": ["answer"]},
    )
    if refused:
        with pytest.raises(ValueError, match="error cell"):
            job._refuse_failed_inputs(run, item)
    else:
        job._refuse_failed_inputs(run, item)
    item.metadata = {}
    job._refuse_failed_inputs(run, item)


def test_a_failed_evaluation_is_an_input_only_when_it_is_mapped():
    run = SimpleNamespace(metadata={"column_mapping": {}})
    item = SimpleNamespace(
        input={"question": "q"}, metadata={"failed_results": ["Accuracy"]}
    )
    job._refuse_failed_inputs(run, item)
    run.metadata = {"column_mapping": {"output": "Accuracy"}}
    with pytest.raises(ValueError, match="error cell"):
        job._refuse_failed_inputs(run, item)


def test_a_row_with_a_failed_evaluation_is_scored_without_a_mapping(
    auth_client, dataset, template, queue
):
    row = Row.no_workspace_objects.get(dataset=dataset, order=3)
    for name, source in (("Accuracy", "evaluation"), ("Why", "evaluation_reason")):
        column = Column.no_workspace_objects.create(
            dataset=dataset, name=name, data_type="text", source=source
        )
        Cell.no_workspace_objects.create(
            dataset=dataset,
            column=column,
            row=row,
            value="Evaluation failed",
            status=CellStatus.ERROR.value,
        )
    response = start(auth_client, dataset, template, column_mapping={})
    run_id = response.data["result"]["run_id"]
    with patch(EVALUATE, scored([])):
        assert job.run_preview_promotion(run_id) == "completed"
    assert progress(auth_client, dataset, run_id)["progress"]["failed_rows"] == 0
    # The failed result itself is not given to the evaluator.
    run = ExperimentRun.no_workspace_objects.get(pk=run_id)
    inputs = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version_id=run.dataset_version_id
    ).values_list("input", flat=True)
    assert "Evaluation failed" not in str(list(inputs))


def test_a_composite_takes_its_evaluators_and_weights_from_its_version(
    auth_client, organization, workspace, user, dataset, template, queue
):
    # Made before workspaces: the app still offers it in this one.
    old = _create_eval_template(organization, None, name="old")
    composite = EvalTemplate.no_workspace_objects.create(
        name="both",
        organization=organization,
        workspace=workspace,
        owner="user",
        template_type="composite",
        aggregation_enabled=True,
        config={},
    )
    for order, (child, weight) in enumerate(((template, 1.0), (old, 3.0))):
        CompositeEvalChild.objects.create(
            parent=composite, child=child, order=order, weight=weight
        )
    # As the app adds it: with a copy of the weights of that day.
    UserEvalMetric.objects.create(
        name="Both",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=composite,
        config={"mapping": {}, "run_config": {"model": "other"}},
        composite_weight_overrides={str(template.id): 1.0, str(old.id): 1.0},
    )

    def child_result(*, child_template, link, weight, config, **_):
        assert config == {}
        return CompositeChildResult(
            child_id=str(child_template.id),
            child_name=child_template.name,
            order=link.order,
            score=1.0 if child_template.id == old.id else 0.0,
            status="completed",
            weight=weight,
        )

    def run_both():
        run_id = start(auth_client, dataset, composite).data["result"]["run_id"]
        with (
            patch(f"{CHILDREN}._execute_child", side_effect=child_result),
            patch(f"{CHILDREN}._log_composite_usage", return_value=None),
        ):
            job.run_preview_promotion(run_id)
        return progress(auth_client, dataset, run_id)

    result = run_both()
    assert result["status"] == "completed"
    assert result["persisted_score"] == 0.75

    other = Workspace.objects.create(
        name="Other", organization=organization, created_by=user
    )
    EvalTemplate.no_workspace_objects.filter(pk=old.pk).update(workspace=other)
    result = run_both()
    assert result["progress"]["failed_rows"] == 7


def test_a_composite_is_scored_with_the_children_its_version_saved(
    auth_client, organization, workspace, dataset, template, queue
):
    composite = EvalTemplate.no_workspace_objects.create(
        name="both",
        organization=organization,
        workspace=workspace,
        owner="user",
        template_type="composite",
        aggregation_enabled=False,
        config={},
    )
    CompositeEvalChild.objects.create(
        parent=composite, child=template, order=0, weight=2.0
    )
    refused = start(auth_client, dataset, composite)
    assert refused.status_code == 400
    assert "Turn on aggregation" in str(refused.data)
    EvalTemplate.no_workspace_objects.filter(pk=composite.pk).update(
        aggregation_enabled=True
    )
    response = start(auth_client, dataset, composite)
    assert response.status_code == 200, response.data
    run_id = response.data["result"]["run_id"]
    version = EvalTemplateVersion.objects.get(eval_template=composite)
    assert version.config_snapshot["children"][0]["weight"] == 2.0
    # Changed after the request: this run keeps what it was promoted with.
    CompositeEvalChild.objects.filter(parent=composite).update(weight=9.0)
    calls = []

    def children(**kwargs):
        calls.append(kwargs)
        failed = kwargs["mapping"]["input"] == "question 0"
        return CompositeRunOutcome(
            child_results=[
                CompositeChildResult(
                    child_id=str(template.id),
                    child_name=template.name,
                    order=0,
                    status="failed" if failed else "completed",
                    error="No key" if failed else None,
                    weight=2.0,
                )
            ],
            aggregate_score=None if failed else 0.25,
            aggregate_pass=None if failed else False,
            summary="weak",
            error_localizer_results=None,
        )

    with patch.object(job, "execute_composite_children_sync", side_effect=children):
        assert job.run_preview_promotion(run_id) == "partial"
    assert len(calls) == 7
    assert {call["child_links"][0].weight for call in calls} == {2.0}
    assert calls[0]["org"].id == organization.id
    result = progress(auth_client, dataset, run_id)
    assert result["persisted_score"] == 0.25
    assert result["progress"]["failed_rows"] == 1
    failure = ExperimentRunItem.no_workspace_objects.get(run_id=run_id, status="failed")
    assert failure.error == {"message": "No key"}


def test_a_composite_row_with_a_failed_child_is_an_error_and_not_a_score():
    evaluator = job.CompositeRowEvaluator(
        dataset=SimpleNamespace(
            organization=None, organization_id=None, workspace=None
        ),
        template=None,
        version=None,
        metric=SimpleNamespace(id="metric", model=None),
        mapping={},
        pair={"metric_id": "metric"},
    )
    parent = SimpleNamespace(aggregation_enabled=True, config={"jury": None})
    outcome = CompositeRunOutcome(
        child_results=[
            CompositeChildResult(child_id="1", child_name="tone", order=0, score=1.0),
            CompositeChildResult(
                child_id="2",
                child_name="facts",
                order=1,
                status="failed",
                error="No key",
            ),
        ],
        aggregate_score=1.0,
        aggregate_pass=False,
        summary="one failed",
        error_localizer_results=None,
    )
    with (
        patch.object(evaluator, "_definition", return_value=(parent, [])),
        patch.object(job, "execute_composite_children_sync", return_value=outcome),
    ):
        ref, score = evaluator.evaluate_item(SimpleNamespace(input={}))

    assert ref == {
        "metric_id": "metric",
        "status": "error",
        "explanation": "1 of 2 child evaluations failed. facts: No key",
    }
    assert score == {}


def test_progress_is_only_for_a_promoted_run_of_this_dataset(
    auth_client, organization, workspace, user, dataset, template, queue
):
    run_id = start(auth_client, dataset, template).data["result"]["run_id"]
    other = _seed_dataset_with_rows(organization, workspace, user, name="Other")
    url = _promote_url(other.id)
    assert auth_client.get(url, {"run_id": run_id}).status_code == 404
    assert auth_client.get(url, {"run_id": str(uuid.uuid4())}).status_code == 404
    assert auth_client.get(url).status_code == 400


def test_unknown_promoted_column_fails_before_dispatch(
    auth_client, dataset, template, queue
):
    response = start(
        auth_client, dataset, template, column_mapping={"output": "invented"}
    )
    assert response.status_code == 400
    assert "invented" in str(response.data)
    queue.assert_not_called()
    assert not ExperimentRun.no_workspace_objects.exists()


def test_promote_existing_empty_column(auth_client, dataset, template, queue):
    Column.no_workspace_objects.create(
        dataset=dataset, name="notes", source="OTHERS", data_type="text"
    )
    response = start(
        auth_client, dataset, template, column_mapping={**MAPPING, "context": "notes"}
    )
    assert response.status_code == 200, response.data
    queue.assert_called_once()
