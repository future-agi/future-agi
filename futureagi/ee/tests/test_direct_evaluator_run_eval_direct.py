"""DirectEvaluator._run_eval_direct ends with the evaluation engine's result.

_run_eval_direct scores already-resolved mappings with one run_eval_func
call. A denial the engine raises (a usage limit or any other policy
refusal) is raised to the caller, never scored; a result the engine
returns is scored and keeps its reason; any other engine error ends the
evaluation with score 0.0. run_eval_func is replaced where the method looks
it up, and only the model transports are replaced (see
evaluations/engine/tests/test_version_model_needs_its_own_key); every key
here is synthetic.
"""

from unittest.mock import patch

import pytest

from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator
from ee.tests.test_fix_your_agent_evaluation_errors import (
    JUDGE_REASON,
    OUTPUT,
    pass_fail_template,
    run_eval_func_of,
    usage_limit,
)
from ee.usage.exceptions import UsageLimitExceeded
from evaluations.engine.tests.test_version_model_needs_its_own_key import (
    assert_no_gateway_or_model_library_call,
    make_template,
    transports,
)
from tfc.utils.evaluation_denials import EvaluationDenied

MAPPING = {"output": OUTPUT}

DENIALS = {
    "usage-limit": usage_limit,
    "policy-refusal": lambda: EvaluationDenied(
        "Synthetic budget refusal.", code="budget_exceeded"
    ),
}


def direct_evaluator(template, organization, workspace):
    """A DirectEvaluator as a dataset optimization run builds it."""
    evaluator = DirectEvaluator.__new__(DirectEvaluator)
    evaluator.execution_model = template.model
    evaluator.organization = organization
    evaluator.workspace = workspace
    evaluator.eval_source = "fix_your_agent"
    return evaluator


@pytest.mark.django_db
@pytest.mark.parametrize("denial", sorted(DENIALS))
def test_a_denial_raised_by_the_engine_stops_the_direct_evaluation(
    organization, workspace, denial
):
    """run_eval_func raises a denial: _run_eval_direct raises that denial
    itself and returns no score; no evaluator is built and no model is
    called."""
    template = make_template(organization, workspace)
    evaluator = direct_evaluator(template, organization, workspace)
    error = DENIALS[denial]()

    with (
        transports() as seams,
        patch(run_eval_func_of("direct"), side_effect=error) as run_eval_func,
    ):
        with pytest.raises(EvaluationDenied) as raised:
            evaluator._run_eval_direct(template, MAPPING)

    assert raised.value is error
    if denial == "usage-limit":
        assert isinstance(raised.value, UsageLimitExceeded)
        assert raised.value.code == "FREE_TIER_LIMIT"
    run_eval_func.assert_called_once()
    assert run_eval_func.call_args.kwargs["template"] is template
    assert run_eval_func.call_args.kwargs["mappings"] == MAPPING
    assert seams.get_gateway.call_count == 0
    assert seams.turing.call_count == 0
    assert_no_gateway_or_model_library_call(seams)


@pytest.mark.django_db
def test_a_result_from_the_engine_is_returned_by_the_direct_evaluation(
    organization, workspace
):
    """run_eval_func returns a result: _run_eval_direct scores it and keeps
    its reason; the run goes to the engine with the template's model, the
    organization, the workspace and the evaluator's source."""
    template = pass_fail_template(organization, workspace)
    evaluator = direct_evaluator(template, organization, workspace)

    with (
        transports() as seams,
        patch(
            run_eval_func_of("direct"),
            return_value={"output": "Passed", "reason": JUDGE_REASON},
        ) as run_eval_func,
    ):
        result = evaluator._run_eval_direct(template, MAPPING)

    assert result == (1.0, JUDGE_REASON)
    run_eval_func.assert_called_once()
    kwargs = run_eval_func.call_args.kwargs
    assert kwargs["template"] is template
    assert kwargs["mappings"] == MAPPING
    assert kwargs["model"] == template.model
    assert kwargs["org"] == organization
    assert kwargs["workspace"] == workspace
    assert kwargs["source"] == "fix_your_agent"
    assert seams.get_gateway.call_count == 0
    assert_no_gateway_or_model_library_call(seams)


@pytest.mark.django_db
def test_an_engine_error_that_is_not_a_denial_scores_zero_in_the_direct_evaluation(
    organization, workspace
):
    """run_eval_func fails with an error that is not a denial: the
    evaluation ends with score 0.0 and that error as its reason."""
    template = make_template(organization, workspace)
    evaluator = direct_evaluator(template, organization, workspace)

    with (
        transports(),
        patch(
            run_eval_func_of("direct"),
            side_effect=ValueError("Synthetic engine error"),
        ),
    ):
        score, reason = evaluator._run_eval_direct(template, MAPPING)

    assert score == 0.0
    assert "Synthetic engine error" in reason
