"""A template can list an input in both required_keys and optional_keys."""

import pytest

from evaluations.engine import EvalRequest, run_eval
from evaluations.engine.registry import get_eval_class
from model_hub.models.evals_metric import EvalTemplate


@pytest.fixture(
    params=[
        pytest.param("AgentEvaluator", marks=pytest.mark.requires_ee),
        "CustomPromptEvaluator",
    ]
)
def template(request, mocker):
    evaluator = get_eval_class(request.param)
    verdict = '{"result": "Pass", "explanation": "ok"}'
    if request.param == "AgentEvaluator":
        mocker.patch.object(evaluator, "_run_agent", return_value={"content": verdict})
    else:
        mocker.patch(
            "evaluations.engine.instance._get_credentials",
            return_value=(None, "openai"),
        )
        mocker.patch.object(evaluator, "_init_client")
        mocker.patch.object(evaluator, "call_llm", return_value=verdict)

    return EvalTemplate(
        name="Check conversation",
        config={
            "eval_type_id": request.param,
            "model": "gpt-4o-mini",
            "output": "Pass/Fail",
            "rule_prompt": "Judge {{conversation}} using {{transcript}} if provided.",
            "required_keys": ["conversation", "transcript"],
            "optional_keys": ["transcript"],
        },
    )


@pytest.mark.parametrize(
    "optional", [{}, {"transcript": ""}], ids=["unmapped", "empty"]
)
def test_run_allows_missing_optional_input(template, optional):
    inputs = {"conversation": "Hello", **optional}
    result = run_eval(EvalRequest(template, inputs, use_working_copy=True))

    assert result.value == "Passed"


def test_run_still_requires_conversation(template):
    with pytest.raises(ValueError, match="conversation"):
        run_eval(EvalRequest(template, {"transcript": "Hello"}, use_working_copy=True))
