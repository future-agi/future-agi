"""A code check run for another platform is counted as a check, not as a judge run.

The limit check, the logged row and the usage event all name what ran: a check
asks no model, whatever model its configuration names.
"""

from unittest.mock import patch

import pytest

from model_hub.models.evals_metric import EvalTemplate
from tfc.tests import usage_refusal_fixtures
from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
from tracer.utils.external_eval import (
    _execute_evaluation_on_external_platform,
    _log_and_deduct_cost_for_external_eval,
)

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

usage_refusals = usage_refusal_fixtures.usage_refusals


@pytest.fixture
def configured(user, workspace):
    def make(model=None, **template):
        return ExternalEvalConfig.objects.create(
            organization=user.organization,
            workspace=workspace,
            eval_template=EvalTemplate.objects.create(
                organization=user.organization,
                workspace=workspace,
                **{"name": "valid-json", **template},
            ),
            name="external",
            config={},
            mapping={"text": '{"a": 1}'},
            model=model,
            platform="langfuse",
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "http://langfuse.test",
            },
            status=StatusChoices.PENDING,
        )

    return make


def _run(work):
    """What ``work`` was checked under, and the usage events it sent."""
    from ee.usage.services.metering import check_usage

    checked = []

    def check(org_id, event_type, amount=0):
        checked.append(event_type)
        return check_usage(org_id, event_type, amount)

    with (
        patch("ee.usage.services.metering.check_usage", side_effect=check),
        patch("ee.usage.services.emitter.emit") as emit,
        patch("tracer.utils.external_eval._send_eval_result"),
    ):
        work()
    return checked, [call.args[0] for call in emit.call_args_list]


def _logged(config):
    from ee.usage.models.usage import APICallLog

    return APICallLog.objects.get(source="tracer", source_id=config.id).api_call_type


IS_JSON = {
    "eval_type_id": "IsJson",
    "output": "Pass/Fail",
    "required_keys": ["text"],
    "config": {},
}


@pytest.mark.parametrize("eval_type", ["code", "llm"])
@pytest.mark.parametrize("model", [None, "gpt-4o", "turing_flash"])
def test_a_code_check_is_one_check(configured, model, eval_type):
    config = configured(model, eval_type=eval_type, config=IS_JSON)
    checked, events = _run(lambda: _execute_evaluation_on_external_platform(config))
    config.refresh_from_db()
    assert config.eval_results["value"] == "Passed"
    assert checked == ["code_evaluator"]
    assert _logged(config).name == "code_evaluator"
    [event] = events
    assert event.event_type == "code_evaluator"
    assert event.amount == 1


def test_a_code_check_that_could_not_be_built_is_still_a_check(configured):
    config = configured(eval_type="code", config=IS_JSON)

    def run():
        with (
            patch(
                "tracer.utils.external_eval.EvaluationRunner._create_eval_instance",
                side_effect=RuntimeError("stop"),
            ),
            pytest.raises(RuntimeError, match="stop"),
        ):
            _execute_evaluation_on_external_platform(config)

    _, [event] = _run(run)
    assert event.event_type == "code_evaluator"


def test_only_what_runs_code_is_a_check(configured):
    """A judge can carry the name of a check, and a composite is typed "code" as
    soon as one of its children is a check: both stay on the judge limit."""
    check = configured(eval_type="code", config=IS_JSON)
    judge = configured(
        name="regex",
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
    )
    composite = configured(
        name="mixed", eval_type="code", template_type="composite", config={}
    )
    billed = {}
    for name, config in (("check", check), ("judge", judge), ("composite", composite)):
        checked, events = _run(
            lambda config=config: _log_and_deduct_cost_for_external_eval(
                config, False, emit_usage=config is not composite
            )
        )
        billed[name] = (
            checked,
            _logged(config).name,
            [event.event_type for event in events],
        )
    large = "turing_large_evaluator"
    assert billed == {
        "check": (["code_evaluator"], "code_evaluator", ["code_evaluator"]),
        "judge": ([large], large, [large]),
        "composite": ([large], large, []),
    }


def test_a_refused_run_is_reported_once_and_logs_no_call(configured, usage_refusals):
    from ee.usage.models.usage import APICallLog
    from ee.usage.schemas.events import CheckResult

    config = configured(eval_type="code", config=IS_JSON)
    paused = CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        reason="Usage is paused",
        dimension="ai_credits",
    )
    with (
        patch("ee.usage.services.metering.check_usage", return_value=paused),
        pytest.raises(ValueError, match="Usage is paused"),
    ):
        _log_and_deduct_cost_for_external_eval(config, False)

    assert not APICallLog.objects.filter(source="tracer", source_id=config.id).exists()
    usage_refusals.assert_one_warning(config.organization_id)
