"""Each evaluator run of a version evaluation is checked against the plan first and
counted after, like any other evaluation run. Only the engine is replaced here."""

import sys
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.version_evaluations import (
    VersionEvaluationError,
    _pin_evaluators,
    run_evaluator_version,
)

ORGANIZATION = uuid.uuid4()
WORKSPACE = uuid.uuid4()
JUDGE = "gpt-4o"


def pinned(*, model=JUDGE, saved_model=JUDGE, eval_type="llm"):
    """An evaluator that runs ``model`` now, and a version saved with ``saved_model``."""
    # What bills a run goes by the evaluator the template names, before its type.
    evaluator = "CustomCodeEval" if eval_type == "code" else "CustomPromptEvaluator"
    config = {"eval_type_id": evaluator, "output": "Pass/Fail"}
    template = EvalTemplate(
        name="grounded",
        eval_type=eval_type,
        template_type="single",
        model=model,
        config={**config, "model": model},
    )
    version = EvalTemplateVersion(
        eval_template=template,
        version_number=1,
        model=saved_model,
        config_snapshot={**config, "model": saved_model},
    )
    return template, version


def finished(**result):
    return SimpleNamespace(
        **{
            "value": "Passed",
            "failure": None,
            "model_used": JUDGE,
            "evaluator": object(),
            "cost": {"total_cost": 0.002, "prompt_cost": 0, "completion_cost": 0},
            "token_usage": {
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "total_tokens": 110,
            },
            **result,
        }
    )


def run(template, version):
    return run_evaluator_version(
        template,
        version,
        {"input": "question", "output": "answer", "expected": ""},
        ORGANIZATION,
        WORKSPACE,
    )


@pytest.fixture
def usage():
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ) as check,
        patch("evaluations.engine.runner.run_eval", return_value=finished()) as engine,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        yield SimpleNamespace(check=check, engine=engine, emit=emit)


def test_a_reached_limit_is_an_error_without_a_run(usage):
    usage.check.return_value = SimpleNamespace(
        allowed=False,
        reason="Free tier AI credits limit reached.",
        error_code="FREE_TIER_LIMIT",
        dimension="ai_credits",
        current_usage=2000,
        limit=2000,
        upgrade_cta=None,
    )
    assert run(*pinned()) == ("error", None)
    assert usage.check.call_args.args == (str(ORGANIZATION), "turing_large_evaluator")
    usage.engine.assert_not_called()
    usage.emit.assert_not_called()


def test_an_agent_evaluator_needs_the_plan_that_runs_agents(usage):
    with patch(
        "model_hub.services.eval_run_admission._agents_allowed", return_value=False
    ):
        assert run(*pinned(eval_type="agent")) == ("error", None)
    usage.engine.assert_not_called()
    usage.emit.assert_not_called()


@pytest.mark.parametrize(
    "eval_type, event_type, unit",
    [("llm", "turing_large_evaluator", "run"), ("code", "code_evaluator", "check")],
)
def test_a_finished_run_is_counted_once(usage, eval_type, event_type, unit):
    from ee.usage.services.config import BillingConfig

    template, version = pinned(eval_type=eval_type)
    assert run(template, version) == ("assessed", 1)
    (call,) = usage.emit.call_args_list
    event = call.args[0]
    assert (event.org_id, event.event_type) == (str(ORGANIZATION), event_type)
    assert event.amount == 1
    cost = 0.002 + BillingConfig.get().get_eval_per_run_fee()
    assert float(event.properties.pop("raw_cost_usd")) == pytest.approx(cost)
    # Ids and counts only: nothing of what was evaluated or answered.
    assert event.properties == {
        "source": "version_evaluation",
        "source_id": str(template.id),
        "workspace_id": str(WORKSPACE),
        "unit": unit,
        "count_is_runs": True,
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "total_tokens": 110,
    }


@pytest.mark.parametrize("value, number", [("Failed", 0), (0.2, 0.2)])
def test_a_failed_judgement_is_counted_and_keeps_its_value(usage, value, number):
    usage.engine.return_value = finished(value=value, failure=True)
    assert run(*pinned()) == ("assessed", number)
    usage.emit.assert_called_once()


def test_a_model_without_a_price_is_named_so(usage):
    usage.engine.return_value = finished(
        cost={"total_cost": None, "pricing_source": "unknown"}
    )
    assert run(*pinned()) == ("assessed", 1)
    assert usage.emit.call_args.args[0].properties["pricing_source"] == "unknown"


def test_a_run_that_did_not_finish_is_not_counted(usage):
    usage.engine.side_effect = RuntimeError("the provider is down")
    assert run(*pinned()) == ("error", None)
    usage.engine.assert_called_once()
    usage.emit.assert_not_called()


@pytest.mark.parametrize(
    "from_version, checked_as",
    [(0, "turing_flash_evaluator"), (1, "turing_small_evaluator")],
)
def test_the_model_that_runs_is_the_one_checked_and_counted(
    usage, settings, from_version, checked_as
):
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = from_version
    usage.engine.return_value = finished(model_used=None)
    with patch("tfc.ee_gates._turing_denied_off_cloud", return_value=False):
        answer = run(*pinned(model="turing_flash", saved_model="turing_small"))
    assert answer == ("assessed", 1)
    assert usage.check.call_args.args[1] == checked_as
    assert usage.emit.call_args.args[0].event_type == checked_as


@pytest.mark.django_db
def test_only_an_evaluator_with_a_pass_rule_is_accepted(organization, workspace):
    """A score without a rule gives no verdict, so its runs would be paid in vain."""
    template = EvalTemplate.no_workspace_objects.create(
        name="grounded",
        owner="user",
        organization=organization,
        workspace=workspace,
        config={"output": "Pass/Fail"},
    )
    for number, output_type in ((1, "pass_fail"), (2, "percentage")):
        EvalTemplateVersion.all_objects.create(
            eval_template=template,
            organization=organization,
            workspace=workspace,
            version_number=number,
            output_type_normalized=output_type,
            pass_threshold=0.5,
        )

    def pin(number):
        chosen = [{"templateId": template.id, "version": number}]
        return _pin_evaluators(chosen, organization.id, workspace.id)

    assert [entry["version"] for entry in pin(1)] == [1]
    with pytest.raises(VersionEvaluationError) as refused:
        pin(2)
    assert (refused.value.code, refused.value.status) == ("invalid_request", 400)


def test_a_lost_count_never_fails_the_case(usage):
    usage.emit.side_effect = RuntimeError("no stream")
    assert run(*pinned()) == ("assessed", 1)
    usage.emit.assert_called_once()


def test_a_deployment_without_billing_scores_as_well(usage):
    absent = (
        "ee.usage.services.metering",
        "ee.usage.services.emitter",
        "ee.usage.services.config",
        "ee.usage.schemas.events",
    )
    with patch.dict(sys.modules, dict.fromkeys(absent)):
        assert run(*pinned()) == ("assessed", 1)
    usage.engine.assert_called_once()
