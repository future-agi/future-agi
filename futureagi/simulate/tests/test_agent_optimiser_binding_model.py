"""Tests for binding_model in simulate.utils.agent_optimiser._build_evaluation_data."""

import pytest

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.utils.agent_optimiser import _build_evaluation_data

BASELINE_KEYS = frozenset(
    {
        "eval_config_id",
        "eval_template_id",
        "eval_name",
        "eval_template_name",
        "description",
        "criteria",
        "output_type",
        "required_keys",
        "data",
        "mapping",
        "config",
        "eval_tags",
        "model",
        "result",
        "eval_type_id",
        "template_config",
    }
)


def _make_config_and_call(organization, *, template_model, binding_model):
    run_test = RunTest.objects.create(
        name="Optimiser Binding Model Run",
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        organization=organization,
    )
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_calls=1,
        completed_calls=1,
        failed_calls=0,
    )
    template = EvalTemplate.objects.create(
        name="Template A",
        description="Template description",
        criteria="Check quality",
        config={"output": "pass_fail", "required_keys": [], "eval_type_id": 1},
        model=template_model,
        organization=organization,
    )
    config = SimulateEvalConfig.objects.create(
        eval_template=template,
        name="Binding A",
        model=binding_model,
        config={},
        mapping={},
        run_test=run_test,
    )
    scenario = Scenarios.objects.create(
        name="Scenario A",
        source="test",
        organization=organization,
    )
    call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        simulation_call_type="text",
        status="completed",
        call_metadata={},
        eval_outputs={str(config.id): {"output": "Passed"}},
    )
    return config, call


@pytest.mark.django_db
@pytest.mark.parametrize("binding_model", [None, ""], ids=["none", "empty"])
def test_binding_without_model_keeps_empty_binding_model_and_template_model(
    organization, binding_model
):
    config, call = _make_config_and_call(
        organization, template_model="A", binding_model=binding_model
    )

    eval_data = _build_evaluation_data(config, call)

    assert "binding_model" in eval_data
    assert eval_data["binding_model"] == binding_model
    assert eval_data["model"] == "A"


@pytest.mark.django_db
def test_binding_with_model_sets_both_binding_model_and_model(organization):
    config, call = _make_config_and_call(
        organization, template_model="A", binding_model="M"
    )

    eval_data = _build_evaluation_data(config, call)

    assert eval_data["binding_model"] == "M"
    assert eval_data["model"] == "M"


@pytest.mark.django_db
def test_build_evaluation_data_adds_only_binding_model_key(organization):
    config, call = _make_config_and_call(
        organization, template_model="A", binding_model="M"
    )

    eval_data = _build_evaluation_data(config, call)

    assert set(eval_data.keys()) == BASELINE_KEYS | {"binding_model"}
