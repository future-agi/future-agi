import pytest

from evaluations.engine.instance import prepare_eval_config
from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.few_shot_examples import expand_static_few_shot_examples


def _create_dataset_with_rows(organization, name="few-shot-source", row_count=2):
    dataset = Dataset.objects.create(
        name=name,
        organization=organization,
    )
    input_column = Column.objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )
    output_column = Column.objects.create(
        name="output",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )
    score_column = Column.objects.create(
        name="score",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )

    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(row_count)]
    values = [
        (f"input {i + 1}", f"output {i + 1}", "Passed" if i % 2 == 0 else "Failed")
        for i in range(row_count)
    ]
    for row, (input_value, output_value, score_value) in zip(rows, values, strict=True):
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=input_column,
            value=input_value,
        )
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=output_column,
            value=output_value,
        )
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=score_column,
            value=score_value,
        )

    return dataset


@pytest.mark.django_db
def test_expand_static_few_shot_examples_resolves_dataset_refs(
    organization,
):
    dataset = _create_dataset_with_rows(organization)

    examples = expand_static_few_shot_examples(
        [{"id": str(dataset.id), "name": dataset.name}],
        organization=organization,
    )

    assert examples == [
        {"input": "input 1", "output": "output 1", "score": "Passed"},
        {"input": "input 2", "output": "output 2", "score": "Failed"},
    ]


@pytest.mark.django_db
def test_expand_static_few_shot_examples_preserves_literal_examples(
    organization,
):
    dataset = _create_dataset_with_rows(organization)
    literal = {"input": "literal input", "output": "literal output"}

    examples = expand_static_few_shot_examples(
        [literal, {"id": str(dataset.id), "name": dataset.name}],
        organization=organization,
    )

    assert examples[0] == literal
    assert examples[1:] == [
        {"input": "input 1", "output": "output 1", "score": "Passed"},
        {"input": "input 2", "output": "output 2", "score": "Failed"},
    ]


@pytest.mark.django_db
def test_expand_static_few_shot_examples_caps_dataset_rows(organization):
    dataset = _create_dataset_with_rows(
        organization,
        row_count=25,
    )

    examples = expand_static_few_shot_examples(
        [{"id": str(dataset.id), "name": dataset.name}],
        organization=organization,
    )

    assert len(examples) == 20
    assert examples[-1] == {
        "input": "input 20",
        "output": "output 20",
        "score": "Failed",
    }


@pytest.mark.django_db
def test_expand_static_few_shot_examples_batches_dataset_queries(
    organization,
    django_assert_num_queries,
):
    first_dataset = _create_dataset_with_rows(organization, name="first")
    second_dataset = _create_dataset_with_rows(organization, name="second")

    with django_assert_num_queries(4):
        examples = expand_static_few_shot_examples(
            [
                {"id": str(first_dataset.id), "name": first_dataset.name},
                {"id": str(second_dataset.id), "name": second_dataset.name},
            ],
            organization=organization,
        )

    assert examples == [
        {"input": "input 1", "output": "output 1", "score": "Passed"},
        {"input": "input 2", "output": "output 2", "score": "Failed"},
        {"input": "input 1", "output": "output 1", "score": "Passed"},
        {"input": "input 2", "output": "output 2", "score": "Failed"},
    ]


@pytest.mark.django_db
def test_prepare_eval_config_expands_few_shot_dataset_refs(organization):
    dataset = _create_dataset_with_rows(organization)
    template = EvalTemplate.no_workspace_objects.create(
        name="few-shot-eval",
        organization=organization,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        criteria="Check {{output}}",
        model="turing_small",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Check {{output}}",
            "few_shot_examples": [{"id": str(dataset.id), "name": dataset.name}],
        },
    )

    config, _ = prepare_eval_config(
        eval_template=template,
        config={},
        model="turing_small",
        organization_id=str(organization.id),
    )

    assert config["few_shot_examples"] == [
        {"input": "input 1", "output": "output 1", "score": "Passed"},
        {"input": "input 2", "output": "output 2", "score": "Failed"},
    ]


@pytest.mark.django_db
def test_prepare_eval_config_expands_few_shot_dataset_refs_for_agent_evaluator(
    organization,
):
    dataset = _create_dataset_with_rows(organization)
    template = EvalTemplate.no_workspace_objects.create(
        name="agent-few-shot-eval",
        organization=organization,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        criteria="Check {{output}}",
        model="turing_small",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Check {{output}}",
            "few_shot_examples": [{"id": str(dataset.id), "name": dataset.name}],
        },
    )

    config, _ = prepare_eval_config(
        eval_template=template,
        config={},
        model="turing_small",
        organization_id=str(organization.id),
    )

    assert config["few_shot_examples"] == [
        {"input": "input 1", "output": "output 1", "score": "Passed"},
        {"input": "input 2", "output": "output 2", "score": "Failed"},
    ]


@pytest.mark.django_db
def test_eval_runner_prepare_eval_config_expands_few_shot_for_agent_evaluator(
    organization,
):
    from model_hub.views.eval_runner import EvaluationRunner

    dataset = _create_dataset_with_rows(organization)
    template = EvalTemplate.no_workspace_objects.create(
        name="agent-runner-few-shot-eval",
        organization=organization,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        criteria="Check {{output}}",
        model="turing_small",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Check {{output}}",
            "few_shot_examples": [{"id": str(dataset.id), "name": dataset.name}],
        },
    )

    runner = EvaluationRunner(
        user_eval_metric_id=None,
        is_only_eval=True,
        format_output=True,
        organization_id=organization.id,
        workspace_id=None,
    )
    runner.eval_template = template
    runner.user_eval_metric = None
    runner._get_effective_eval_config = lambda: template.config

    config = runner._prepare_eval_config({}, model="turing_small")

    assert config["few_shot_examples"] == [
        {"input": "input 1", "output": "output 1", "score": "Passed"},
        {"input": "input 2", "output": "output 2", "score": "Failed"},
    ]


def test_agent_evaluator_renders_static_few_shot_examples_in_prompt():
    from unittest.mock import MagicMock

    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    captured: dict = {}

    def _fake_run_agent(rendered_prompt, **kwargs):
        captured["rendered_prompt"] = rendered_prompt
        captured["few_shot_text"] = kwargs.get("few_shot_text", "")
        captured["few_shot_count"] = kwargs.get("few_shot_count", 0)
        return {"verdict": "Pass", "explanation": "ok"}

    evaluator = AgentEvaluator(
        rule_prompt="Check {{output}}",
        model="turing_small",
        few_shot_examples=[
            {"input": "sample question", "output": "sample answer", "score": "Passed"},
        ],
    )
    evaluator._run_agent = _fake_run_agent
    evaluator._build_result = MagicMock(return_value={"output": "Pass"})

    evaluator._evaluate(
        False,
        output="candidate answer",
        required_keys=["output"],
        few_shots=[
            {"type": "text", "text": "Feedback: prefer concise responses"},
        ],
    )

    assert captured["rendered_prompt"].startswith("Check candidate answer")
    assert "## Few-Shot Examples" in captured["few_shot_text"]
    assert "sample question" in captured["few_shot_text"]
    assert "sample answer" in captured["few_shot_text"]
    assert "Score: Passed" in captured["few_shot_text"]
    assert "Feedback: prefer concise responses" in captured["few_shot_text"]
    assert captured["few_shot_count"] == 2
