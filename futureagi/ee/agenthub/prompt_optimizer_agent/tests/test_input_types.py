"""Optimization usage logs retain the types of UUID-backed dataset columns."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest

from ee.agenthub.prompt_optimizer_agent.agent_task_v2 import PromptOptimizer
from ee.usage.models.usage import APICallLog, APICallType
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]


@pytest.mark.parametrize(
    ("data_type", "expected_type"),
    [
        ("image", "image"),
        ("audio", "audio"),
        ("text", "text"),
        ("integer", "text"),
        (None, "text"),
    ],
    ids=["image", "audio", "text", "other-type", "missing-column"],
)
def test_feedback_log_preserves_column_input_types(
    organization, workspace, user, data_type, expected_type
):
    dataset = Dataset.no_workspace_objects.create(
        name="Optimizer inputs",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    input_id = uuid4()
    if data_type is not None:
        Column.no_workspace_objects.create(
            id=input_id,
            name="Input",
            dataset=dataset,
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
        )
    output_column = Column.no_workspace_objects.create(
        name="Output",
        dataset=dataset,
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    # The real ORM returns UUIDs, while the metric's JSON mapping stores strings.
    assert isinstance(Column.objects.values("id").get(id=output_column.id)["id"], UUID)
    template = EvalTemplate.no_workspace_objects.create(
        name="Optimizer evaluation",
        organization=organization,
        workspace=workspace,
        criteria="Useful answer",
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["input", "output"],
            "output": "score",
        },
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Optimizer metric",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=template,
        config={"mapping": {"input": str(input_id), "output": str(output_column.id)}},
    )
    optimization = OptimizationDataset.no_workspace_objects.create(
        name="Optimizer", optimize_type="PROMPT_TEMPLATE", dataset=dataset
    )
    optimization.user_eval_template_ids.set([metric])
    APICallType.objects.get_or_create(
        name=APICallTypeChoices.OPTIMISATION_EVALUATION.value
    )
    eval_result = SimpleNamespace(
        eval_results=[
            {"data": "answer", "reason": "Useful", "metrics": [{"value": 0.8}]}
        ]
    )

    with (
        patch("ee.agenthub.prompt_optimizer_agent.agent_task_v2.LLM"),
        patch(
            "model_hub.views.eval_runner.EvaluationRunner._create_eval_instance"
        ) as create_eval,
        patch(
            "ee.usage.utils.usage_entries.check_if_api_call_is_rate_limited",
            return_value=(False, {}),
        ),
    ):
        create_eval.return_value.run.return_value = eval_result
        optimizer = PromptOptimizer(
            prompt="Answer", train_data=[], optimizer=optimization
        )
        judgements, score = optimizer._get_evaluation_feedback(
            [
                {"role": "user", "content": "question"},
                {"role": "assistant", "content": "answer"},
            ]
        )

    log = APICallLog.objects.get(organization=organization, source_id=str(template.id))
    config = json.loads(log.config)
    assert config["input_data_types"] == {"input": expected_type, "output": "text"}
    assert config["mappings"] == {"input": "question", "output": "answer"}
    assert config["output"] == {"output": 0.8, "reason": "Useful"}
    assert log.status == APICallStatusChoices.SUCCESS.value
    assert log.workspace_id == workspace.id
    assert score == 80.0
    assert "Useful" in judgements
    create_eval.return_value.run.assert_called_once_with(
        input="question", output="answer"
    )


# ── A refused metric is "not measured", never a score ───────────────────────


def _refusal():
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    return InputTooLargeNotSent()


def _optimization_with_metrics(organization, workspace, user, names):
    dataset = Dataset.no_workspace_objects.create(
        name="Optimizer inputs",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    columns = [
        Column.no_workspace_objects.create(
            name=column_name,
            dataset=dataset,
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        for column_name in ("Input", "Output")
    ]
    optimization = OptimizationDataset.no_workspace_objects.create(
        name="Optimizer", optimize_type="PROMPT_TEMPLATE", dataset=dataset
    )
    templates = {}
    for name in names:
        templates[name] = EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            criteria=f"{name} criteria",
            config={
                "eval_type_id": "CustomCodeEval",
                "required_keys": ["input", "output"],
                "output": "score",
            },
        )
        metric = UserEvalMetric.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=templates[name],
            config={
                "mapping": {
                    "input": str(columns[0].id),
                    "output": str(columns[1].id),
                }
            },
        )
        optimization.user_eval_template_ids.add(metric)
    APICallType.objects.get_or_create(
        name=APICallTypeChoices.OPTIMISATION_EVALUATION.value
    )
    return optimization, templates


def _feedback(optimization, outcomes):
    """Run the feedback step; ``outcomes`` maps a template name to what its eval's ``run`` does."""
    from model_hub.views.eval_runner import EvaluationRunner

    def create_eval(runner, config, eval_class):
        instance = MagicMock()
        instance.run.side_effect = outcomes[runner.eval_template.name]
        return instance

    with (
        patch("ee.agenthub.prompt_optimizer_agent.agent_task_v2.LLM"),
        patch.object(
            EvaluationRunner,
            "_create_eval_instance",
            autospec=True,
            side_effect=create_eval,
        ),
        patch(
            "ee.usage.utils.usage_entries.check_if_api_call_is_rate_limited",
            return_value=(False, {}),
        ),
    ):
        optimizer = PromptOptimizer(
            prompt="Answer", train_data=[], optimizer=optimization
        )
        return optimizer._get_evaluation_feedback(
            [
                {"role": "user", "content": "question"},
                {"role": "assistant", "content": "answer"},
            ]
        )


def _measured(*args, **kwargs):
    return SimpleNamespace(
        eval_results=[
            {"data": "answer", "reason": "Useful", "metrics": [{"value": 0.8}]}
        ]
    )


def _log_for(organization, template):
    return APICallLog.objects.get(organization=organization, source_id=str(template.id))


def test_refused_metric_is_not_measured(organization, workspace, user):
    optimization, templates = _optimization_with_metrics(
        organization, workspace, user, ["Measured", "Refused"]
    )

    def refuse(*args, **kwargs):
        raise _refusal()

    judgements, score = _feedback(
        optimization, {"Measured": _measured, "Refused": refuse}
    )

    not_measured = f"Not measured: {_refusal()}"
    assert score == 80.0
    assert "\nCRITERIA:Measured criteria\nJUDGEMENT:Useful\n" in judgements
    assert f"\nCRITERIA:Refused criteria\nJUDGEMENT:{not_measured}\n" in judgements
    refused_log = _log_for(organization, templates["Refused"])
    assert refused_log.status == APICallStatusChoices.ERROR.value
    assert json.loads(refused_log.config)["output"] == {
        "output": None,
        "reason": not_measured,
    }
    assert (
        _log_for(organization, templates["Measured"]).status
        == APICallStatusChoices.SUCCESS.value
    )


def test_every_metric_refused_raises_the_refusal(organization, workspace, user):
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    optimization, templates = _optimization_with_metrics(
        organization, workspace, user, ["Refused"]
    )

    def refuse(*args, **kwargs):
        raise _refusal()

    with pytest.raises(InputTooLargeNotSent):
        _feedback(optimization, {"Refused": refuse})

    assert (
        _log_for(organization, templates["Refused"]).status
        == APICallStatusChoices.ERROR.value
    )


def test_other_metric_errors_are_still_dropped(organization, workspace, user):
    optimization, templates = _optimization_with_metrics(
        organization, workspace, user, ["Measured", "Broken"]
    )

    def broken(*args, **kwargs):
        raise ValueError("eval boom")

    judgements, score = _feedback(
        optimization, {"Measured": _measured, "Broken": broken}
    )

    assert score == 80.0
    assert judgements == "\nCRITERIA:Measured criteria\nJUDGEMENT:Useful\n"
    assert (
        _log_for(organization, templates["Broken"]).status
        == APICallStatusChoices.PROCESSING.value
    )
