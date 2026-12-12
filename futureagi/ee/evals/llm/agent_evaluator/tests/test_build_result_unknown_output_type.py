"""Unrecognised output types must fail closed instead of passing."""

import json
from types import SimpleNamespace

import pytest

from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator, GradingError
from evaluations.engine.instance import prepare_eval_config


@pytest.fixture
def evaluator():
    return AgentEvaluator(
        rule_prompt="check that the response is correct",
        model="turing_large",
        output_type="Pass/Fail",
        organization_id="org-1",
        workspace_id="ws-1",
    )


def _agent_result(result):
    content = json.dumps({"result": result, "explanation": "x"})
    return {"content": content, "tool_calls": []}


def test_unknown_output_type_raises(evaluator):
    evaluator._output_type = "bogus"
    with pytest.raises(GradingError) as exc:
        evaluator._build_result(_agent_result("Pass"), runtime_ms=10)
    assert exc.value.code == "invalid_output"


def test_unknown_output_type_with_reverse_output_raises(evaluator):
    evaluator._output_type = "bogus"
    evaluator._reverse_output = True
    with pytest.raises(GradingError) as exc:
        evaluator._build_result(_agent_result("Pass"), runtime_ms=10)
    assert exc.value.code == "invalid_output"


def test_choices_without_choices_rejects_non_pass_fail(evaluator):
    evaluator._output_type = "choices"
    evaluator._choices = []
    with pytest.raises(GradingError) as exc:
        evaluator._build_result(_agent_result("banana"), runtime_ms=10)
    assert exc.value.code == "invalid_output"


def test_choices_without_choices_uses_pass_fail(evaluator):
    evaluator._output_type = "choices"
    evaluator._choices = []
    failed = evaluator._build_result(_agent_result("Fail"), runtime_ms=10)
    passed = evaluator._build_result(_agent_result("Pass"), runtime_ms=10)
    assert failed["failure"] is True
    assert passed["failure"] is False


def test_reason_output_type_records_without_a_verdict(evaluator):
    evaluator._output_type = "reason"
    result = evaluator._build_result(_agent_result("any explanation"), runtime_ms=10)
    assert result["failure"] is False


def _agent_template(**config):
    return SimpleNamespace(
        config={"eval_type_id": "AgentEvaluator", "rule_prompt": "r", **config},
        choice_scores=None,
        choices=None,
        pass_threshold=None,
        organization=None,
        workspace=None,
        multi_choice=False,
    )


@pytest.mark.parametrize("config", [{}, {"output": ""}, {"output": None}])
def test_agent_template_without_output_reads_as_pass_fail(config):
    prepared, _criteria = prepare_eval_config(
        _agent_template(**config), {}, model="turing_large"
    )
    assert prepared["output_type"] == "Pass/Fail"


def test_agent_template_keeps_reason_output():
    prepared, _criteria = prepare_eval_config(
        _agent_template(output="reason"), {}, model="turing_large"
    )
    assert prepared["output_type"] == "reason"
