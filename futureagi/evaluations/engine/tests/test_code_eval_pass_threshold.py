"""A Pass/Fail code evaluation passes a score at or above its threshold.

Only the sandbox call is replaced: the evaluator is built, run and formatted by
the code every run uses. Nothing here needs a database.
"""

from types import SimpleNamespace

import pytest

from agentic_eval.core_evals.fi_evals.function.functions import CodeEvalResultError
from evaluations.engine.formatting import format_eval_value
from evaluations.engine.runner import EvalRequest, run_eval
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.views.eval_runner import EvaluationRunner


@pytest.fixture
def returns(mocker):
    """Set what the evaluation's code returns."""
    execute = mocker.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute"
    )

    def _returns(data):
        execute.return_value = {"status": "success", "data": data}

    return _returns


def _template(pass_threshold=0.5, output="Pass/Fail"):
    return EvalTemplate(
        name="code check",
        pass_threshold=pass_threshold,
        config={
            "eval_type_id": "CustomCodeEval",
            "code": "def evaluate(output, **kwargs):\n    return 1\n",
            "language": "python",
            "output": output,
            "required_keys": [],
        },
    )


def _run(template, **request):
    return run_eval(
        EvalRequest(
            template,
            {"output": "hello"},
            **({"use_working_copy": True} | request),
        )
    )


def _dataset_row_value(result, template):
    """The value of a dataset or experiment cell, which has its own formatter."""
    runner = object.__new__(EvaluationRunner)
    runner.eval_template = template
    return runner.format_output(
        {
            "data": result.data,
            "failure": result.failure,
            "metrics": result.metrics,
            "metadata": result.metadata,
            "output": result.output_type,
        },
        row=SimpleNamespace(id="row"),
    )


@pytest.mark.parametrize(
    "returned, threshold, expected",
    [
        (0.11, 0.5, "Failed"),
        (0.49, 0.5, "Failed"),
        (0.5, 0.5, "Passed"),
        (0.73, 0.5, "Passed"),
        (0.73, 0.8, "Failed"),
        (0.11, 0.1, "Passed"),
        ({"score": 0.11, "reason": "low"}, 0.5, "Failed"),
        ({"result": 0.73, "reason": "high"}, 0.5, "Passed"),
        # No threshold saved: 0.5.
        (0.11, None, "Failed"),
        (0.73, None, "Passed"),
        # True and False are verdicts, whatever the threshold.
        (True, 1.0, "Passed"),
        (True, 0.0, "Passed"),
        (False, 0.5, "Failed"),
        (False, 0.0, "Failed"),
        ({"result": True}, 1.0, "Passed"),
        ({"result": False}, 0.0, "Failed"),
        # How the code executor sends a returned False.
        ({"result": 0.0, "reason": "bool"}, 0.0, "Failed"),
    ],
)
def test_verdict_follows_the_threshold(returns, returned, threshold, expected):
    returns(returned)
    template = _template(threshold)

    result = _run(template)

    assert result.value == expected
    assert result.failure is (expected == "Failed")
    assert _dataset_row_value(result, template) == expected


def test_binding_threshold_wins_over_the_template(returns):
    returns(0.11)

    result = _run(
        _template(0.5), runtime_config={"run_config": {"pass_threshold": 0.1}}
    )

    assert result.value == "Passed"


def test_pinned_version_threshold_wins_over_the_template(returns):
    returns(0.73)
    version = EvalTemplateVersion(pass_threshold=0.9)

    result = _run(_template(0.5), use_working_copy=False, pinned_version=version)

    assert result.value == "Failed"


def test_skipped_row_stays_not_applicable(returns):
    returns({"score": None, "status": "skipped", "reason": "nothing to check"})
    template = _template(0.5)

    result = _run(template)

    assert result.value == "N/A"
    assert _dataset_row_value(result, template) == "N/A"


def test_score_output_keeps_its_number_and_is_not_a_failure(returns):
    returns(0.11)
    template = _template(0.5, output="score")

    result = _run(template)

    assert result.value == 0.11
    assert result.failure is False
    assert _dataset_row_value(result, template) == 0.11


def test_code_that_returns_a_word_is_still_refused(returns):
    returns("passed")

    with pytest.raises(ValueError) as refused:
        _run(_template(0.5))

    assert isinstance(refused.value, CodeEvalResultError)


@pytest.mark.parametrize("threshold", [0.0, 0.5, 1.0])
@pytest.mark.parametrize("failure, expected", [(False, "Passed"), (True, "Failed")])
def test_judge_verdict_does_not_read_the_threshold(threshold, failure, expected):
    """An LLM judge decides its own verdict; formatting only reports it."""
    template = _template(threshold)
    template.config["eval_type_id"] = "CustomPromptEvaluator"
    result = {
        "data": {"result": expected.lower()},
        "failure": failure,
        "metrics": [{"id": "score", "value": 0.4}],
        "output": "Pass/Fail",
    }

    assert format_eval_value(result, template) == expected


@pytest.mark.parametrize("choice", ["Passed", "Failed"])
def test_deterministic_choice_is_the_verdict(choice):
    template = _template(0.5)
    template.config["eval_type_id"] = "DeterministicEvaluator"

    assert (
        format_eval_value({"data": [choice], "output": "Pass/Fail"}, template) == choice
    )


@pytest.mark.parametrize("label", ["good", {"result": "good", "reason": "matched"}])
def test_code_choice_label(returns, label):
    template = _template(output="choices")
    template.choice_scores = {"good": 1, "bad": 0}
    template.choices = list(template.choice_scores)
    returns(label)
    result = _run(template)
    assert result.value == {"choice": "good", "score": 1}
    returns("unknown")
    with pytest.raises(CodeEvalResultError):
        _run(template)


@pytest.mark.parametrize("skip", [True, False])
def test_code_choices_and_skip(returns, skip):
    template = _template(output="choices")
    template.choice_scores = {"good": 1, "bad": 0}
    template.choices = list(template.choice_scores)
    template.multi_choice = True
    returns({"result": None, "status": "skipped"} if skip else ["good", "bad"])
    expected = "N/A" if skip else {"choices": ["good", "bad"], "score": 0.5}
    result = _run(template)
    assert result.value == expected
    assert _dataset_row_value(result, template) == expected
    returns(["good", "unknown"])
    with pytest.raises(CodeEvalResultError):
        _run(template)
