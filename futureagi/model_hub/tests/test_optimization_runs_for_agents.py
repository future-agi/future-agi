"""Prompt optimization for an agent: no pointless paid run, and a readable result."""

from unittest.mock import patch
from uuid import uuid4

import pytest

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import registry
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_optimization_trial import DatasetOptimizationTrial
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.tests.test_dataset_optimization import create_optimization_run
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("optimization_license")]
START = "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow"


@pytest.fixture
def tool(user, organization, workspace):
    def call(tool_name, /, **arguments):
        return DjangoAPIExecutor().execute_sync(
            registry.get(tool_name),
            arguments,
            MCPRequestContext(user, organization, workspace),
        )

    return call


@pytest.fixture
def dataset(organization, workspace):
    return Dataset.objects.create(
        name="Support questions", organization=organization, workspace=workspace
    )


@pytest.fixture
def column(dataset):
    def create(name, source):
        return Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=source.value,
        )

    return create


@pytest.fixture
def evaluation(dataset, organization, workspace):
    template = EvalTemplate.objects.create(
        name=f"groundedness-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        criteria="Evaluate {{output}}",
        model="gpt-4o-mini",
    )
    return UserEvalMetric.no_workspace_objects.create(
        name="Groundedness",
        organization=organization,
        workspace=workspace,
        template=template,
        dataset=dataset,
        config={"mapping": {"output": "output"}},
    )


def _arguments(column, *evaluations, **extra):
    return {
        "name": "Tune the support prompt",
        "column_id": str(column.id),
        "optimizer_algorithm": "random_search",
        "optimizer_config": {"num_variations": 1},
        "user_eval_template_ids": [str(metric.id) for metric in evaluations],
        **extra,
    }


def _refusal(tool, arguments):
    with patch(START) as start, pytest.raises(APIExecutionError) as refused:
        tool("create_optimization_run", **arguments)
    assert refused.value.status_code == 400
    start.assert_not_called()
    assert not OptimizeDataset.objects.exists()
    return f"{refused.value} {refused.value.data}"


@pytest.mark.parametrize("sent", [True, False], ids=["empty", "left out"])
def test_a_run_without_evaluations_is_refused(tool, column, sent):
    arguments = _arguments(column("Answer", SourceChoices.RUN_PROMPT))
    if not sent:
        del arguments["user_eval_template_ids"]
    # Left out, the tool's own schema may refuse it before the view does.
    assert "user_eval_template_ids" in _refusal(tool, arguments)


def test_a_column_without_a_prompt_is_refused_and_the_right_one_named(
    tool, column, evaluation
):
    question = column("Question", SourceChoices.OTHERS)

    message = _refusal(tool, _arguments(question, evaluation))
    assert "'Question' has no prompt to optimize" in message
    assert "no run-prompt column yet" in message

    answer = column("Answer", SourceChoices.RUN_PROMPT)
    assert f"Answer ({answer.id})" in _refusal(tool, _arguments(question, evaluation))


def test_a_prompt_column_with_an_evaluation_starts(
    tool, column, evaluation, django_capture_on_commit_callbacks
):
    answer = column("Answer", SourceChoices.RUN_PROMPT)
    with patch(START) as start, django_capture_on_commit_callbacks(execute=True):
        created = tool("create_optimization_run", **_arguments(answer, evaluation))

    run = OptimizeDataset.objects.get()
    start.assert_called_once_with(str(run.id))
    assert created["id"] == str(run.id)


# The settings the tool's guide names for each algorithm.
GUIDE_CONFIGS = {
    "random_search": {"num_variations": 5},
    "bayesian": {"min_examples": 2, "max_examples": 8, "n_trials": 10},
    "metaprompt": {"task_description": "Answer refund questions", "num_rounds": 5},
    "protegi": {
        "beam_size": 3,
        "num_gradients": 4,
        "errors_per_gradient": 4,
        "prompts_per_gradient": 1,
        "num_rounds": 3,
    },
    "promptwizard": {"mutate_rounds": 3, "refine_iterations": 2, "beam_size": 1},
    "gepa": {"max_metric_calls": 150},
}


@pytest.mark.parametrize("algorithm", GUIDE_CONFIGS)
@pytest.mark.parametrize("with_config", [True, False])
def test_the_settings_in_the_guide_are_accepted(
    tool, column, evaluation, algorithm, with_config
):
    arguments = _arguments(
        column("Answer", SourceChoices.RUN_PROMPT),
        evaluation,
        optimizer_algorithm=algorithm,
        optimizer_config=GUIDE_CONFIGS[algorithm],
    )
    if not with_config:
        del arguments["optimizer_config"]
    with patch(START):
        assert tool("create_optimization_run", **arguments)["id"]


def test_the_web_api_still_starts_what_it_started_before(
    auth_client, column, django_capture_on_commit_callbacks
):
    question = column("Question", SourceChoices.OTHERS)
    with patch(START) as start, django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            "/model-hub/dataset-optimization/", _arguments(question), format="json"
        )
    assert response.status_code == 201, response.content
    start.assert_called_once()


def test_the_result_holds_the_winner_whole_and_the_prompt_it_started_from(
    tool, auth_client, column
):
    run = create_optimization_run(column("Answer", SourceChoices.RUN_PROMPT))
    prompts = {0: "Answer the customer.", 1: "a" * 9_000, 2: "b" * 9_000}
    for number, prompt in prompts.items():
        DatasetOptimizationTrial.objects.create(
            optimization_run=run,
            trial_number=number,
            is_baseline=number == 0,
            prompt=prompt,
            average_score=number / 10,
        )

    answer = tool("get_optimization_run", id=str(run.id))

    assert answer["baseline_prompt"] == prompts[0]
    winner, loser = answer["table"]
    assert winner["is_best"] and winner["prompt"] == prompts[2]
    assert loser["prompt"].endswith("[shortened]") and len(loser["prompt"]) < 600

    web = auth_client.get(f"/model-hub/dataset-optimization/{run.id}/").json()["result"]
    assert "baseline_prompt" not in web
    assert [row["prompt"] for row in web["table"]] == [prompts[1], prompts[2]]


def test_a_long_run_still_shows_the_whole_winner(tool, column):
    run = create_optimization_run(column("Answer", SourceChoices.RUN_PROMPT))
    DatasetOptimizationTrial.objects.bulk_create(
        DatasetOptimizationTrial(
            optimization_run=run,
            trial_number=number,
            prompt=str(number % 10) * 6_000,
            average_score=number / 200,
        )
        for number in range(1, 121)
    )

    answer = tool("get_optimization_run", id=str(run.id))

    assert "_mcp" not in answer
    assert answer["trial_count"] == 120 and len(answer["table"]) == 50
    assert answer["table"][0]["prompt"] == "0" * 6_000
    assert answer["table"][0]["trial"] == "Trial 120"


def test_a_page_after_the_last_one_is_not_a_failure_to_try_again(tool, column):
    create_optimization_run(column("Answer", SourceChoices.RUN_PROMPT))
    assert tool("list_optimization_runs", page=1)["metadata"]["total_rows"] == 1
    with pytest.raises(APIExecutionError, match="no such page: the list has 1 runs"):
        tool("list_optimization_runs", page=2)


def test_a_run_that_found_nothing_better_can_be_told_from_one_that_did(tool, column):
    """is_best marks the best trial even when the starting prompt scored higher."""
    run = create_optimization_run(column("Answer", SourceChoices.RUN_PROMPT))
    for number, score in enumerate((0.9, 0.4, 0.5)):
        DatasetOptimizationTrial.objects.create(
            optimization_run=run,
            trial_number=number,
            is_baseline=number == 0,
            prompt=f"prompt {number}",
            average_score=score,
        )

    answer = tool("get_optimization_run", id=str(run.id))

    best = answer["table"][0]
    assert best["is_best"] and best["prompt"] == "prompt 2"
    assert best["score_percentage_change"] < 0
    assert answer["baseline_prompt"] == "prompt 0"
