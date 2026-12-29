"""An eval whose judge ran only on the customer's own key costs the run fee.

Who paid is read from where each call was sent: only a call made with the key
the caller passed in counts. A model's name or configuration proves nothing.
"""

import importlib
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import litellm
import pytest

from agentic_eval.core.llm import llm as llm_module
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import OwnerChoices
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_unknown_cost_one_rule import (  # noqa: F401
    TOKENS,
    billing_config,
    child_template,
    run_event,
)
from model_hub.tests.test_unknown_model_cost_billing import (
    PER_RUN_FEE,
    UNKNOWN,
    _runner,
)

# Break the tracer.utils.eval <-> model_hub.tasks import cycle.
importlib.import_module("model_hub.tasks")

pytestmark = pytest.mark.requires_ee

FEE_ONLY = PER_RUN_FEE * 100
PRICED = {"total_cost": 0.5, "pricing_source": "available_models"}
LARGE_TOKENS = {
    "prompt_tokens": 100_000,
    "completion_tokens": 10_000,
    "total_tokens": 110_000,
}
MESSAGES = [{"role": "user", "content": "judge this"}]
BEDROCK_KEY = {
    "aws_access_key_id": "test-access-key-id",
    "aws_secret_access_key": "test-secret",
    "aws_region_name": "us-east-1",
}


def _own_key_evaluator():
    return SimpleNamespace(ran_only_on_own_key=lambda: True)


def _response(*_args, **_kwargs):
    return litellm.ModelResponse(
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "ok"},
            }
        ],
        usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    )


@pytest.fixture
def direct_calls(monkeypatch):
    calls = Mock(side_effect=_response)
    monkeypatch.setattr(llm_module.litellm, "completion", calls)
    return calls


def _judge(*, api_key, provider="openai", model="gpt-5.1"):
    return llm_module.LLM(
        provider=provider,
        model_name=model,
        temperature=0,
        max_tokens=16,
        api_key=api_key,
    )


# --- who paid for the calls ------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "model", "api_key"),
    [
        ("openai", "gpt-5.1", "sk-customer"),
        ("bedrock", "bedrock/anthropic.claude-3-haiku-20240307-v1:0", BEDROCK_KEY),
    ],
    ids=["plain-key", "saved-fields"],
)
def test_a_call_on_the_passed_key_is_the_callers_own(
    direct_calls, provider, model, api_key
):
    llm = _judge(provider=provider, model=model, api_key=api_key)

    llm.call_llm(MESSAGES, provider)

    direct_calls.assert_called_once()
    assert llm.ran_only_on_own_key() is True


def test_a_judge_copy_counts_on_the_same_counter(direct_calls):
    llm = _judge(api_key="sk-customer")

    llm.as_judge().call_llm(MESSAGES, "openai")

    assert llm.ran_only_on_own_key() is True


def test_no_call_is_not_own_key():
    assert _judge(api_key="sk-customer").ran_only_on_own_key() is False


def test_an_object_built_without_init_is_not_own_key():
    llm = llm_module.LLM.__new__(llm_module.LLM)

    assert llm.ran_only_on_own_key() is False


def test_a_call_recorded_by_another_path_ends_own_key(direct_calls):
    llm = _judge(api_key="sk-customer")
    llm.call_llm(MESSAGES, "openai")

    with patch.object(llm_module, "log_to_clickhouse"):
        llm._get_completion_content(MESSAGES)

    assert direct_calls.call_count == 2
    assert llm.ran_only_on_own_key() is False


def test_a_gateway_call_is_not_own_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ours")
    gateway = Mock()
    gateway.chat.completions.create.side_effect = _response
    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_gateway_client", lambda: gateway
    )
    llm = _judge(api_key=None)

    llm.call_llm(MESSAGES, "openai")

    gateway.chat.completions.create.assert_called_once()
    assert llm.ran_only_on_own_key() is False


def test_a_managed_route_call_is_not_own_key(monkeypatch):
    llm = _judge(api_key="sk-customer")
    monkeypatch.setattr(llm, "_managed_route_active", lambda: True)
    monkeypatch.setattr(
        "model_hub.services.model_route.managed_chat_completion", _response
    )

    llm.call_llm(MESSAGES, "openai")

    assert llm.ran_only_on_own_key() is False


def test_a_key_filled_from_our_environment_is_not_own_key(monkeypatch, direct_calls):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-ours")
    llm = _judge(provider="openrouter", model="openrouter/openai/gpt-5.1", api_key=None)

    llm.call_llm(MESSAGES, "openrouter")

    assert llm.ran_only_on_own_key() is False


def test_a_passed_key_that_is_one_of_our_secrets_is_not_own_key(
    monkeypatch, direct_calls
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ours")
    llm = _judge(api_key="sk-ours")

    llm.call_llm(MESSAGES, "openai")

    assert llm.ran_only_on_own_key() is False


def test_only_a_true_answer_is_own_key():
    from evaluations.engine.billing import paid_with_own_key

    assert paid_with_own_key(_own_key_evaluator()) is True
    assert paid_with_own_key(Mock()) is False
    assert paid_with_own_key(SimpleNamespace()) is False
    assert paid_with_own_key(None) is False


# --- through the factory every eval path builds its evaluator with --------


def _template(organization, workspace, **config):
    return EvalTemplate.no_workspace_objects.create(
        name=f"own-key-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Is {{output}} polite?",
            "output": "Pass/Fail",
            **config,
        },
    )


def _verdict(*_args, **_kwargs):
    return litellm.ModelResponse(
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"result": "Pass", "explanation": "ok"}',
                },
            }
        ],
        usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    )


def _built_and_run(organization, workspace, model):
    from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
        CustomPromptEvaluator,
    )
    from evaluations.engine.instance import create_eval_instance

    evaluator, _ = create_eval_instance(
        CustomPromptEvaluator,
        _template(organization, workspace),
        model=model,
        organization_id=organization.id,
        workspace_id=workspace.id,
    )
    evaluator.run(output="hello")
    return evaluator


@pytest.fixture
def our_gateway(monkeypatch):
    """The platform gateway, answering whatever does not go to a saved key."""
    gateway = Mock()
    gateway.chat.completions.create.side_effect = _verdict
    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_gateway_client", lambda: gateway
    )
    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_async_gateway_client", lambda: None
    )
    return gateway


@pytest.fixture
def saved_key_calls(monkeypatch):
    calls = Mock(side_effect=_verdict)
    monkeypatch.setattr(llm_module.litellm, "completion", calls)
    return calls


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("saved_provider", "model"),
    [
        ("openai", "gpt-4o"),
        # No Anthropic key: the judge is routed through the saved OpenRouter one.
        ("openrouter", "claude-sonnet-4-5-20250929"),
    ],
    ids=["provider-key", "openrouter-reroute"],
)
def test_a_judge_built_on_a_saved_provider_key_is_own_key(
    organization, workspace, our_gateway, saved_key_calls, saved_provider, model
):
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=saved_provider,
        key="sk-customer-saved",
    )

    evaluator = _built_and_run(organization, workspace, model)

    saved_key_calls.assert_called()
    our_gateway.chat.completions.create.assert_not_called()
    assert evaluator.ran_only_on_own_key() is True


@pytest.mark.django_db
def test_a_judge_on_a_custom_model_is_own_key(
    organization, workspace, our_gateway, saved_key_calls
):
    CustomAIModel.objects.create(
        user_model_id="my-judge",
        provider="openai",
        organization=organization,
        workspace=workspace,
        key_config={"key": "sk-customer-saved"},
        input_token_cost=1,
        output_token_cost=1,
    )

    evaluator = _built_and_run(organization, workspace, "my-judge")

    saved_key_calls.assert_called()
    assert evaluator.ran_only_on_own_key() is True


@pytest.mark.django_db
def test_a_turing_judge_is_charged_as_before(organization, workspace, our_gateway):
    from ee.turing.client import TuringClient

    answer = _verdict().model_dump()
    with patch.object(
        TuringClient, "_call_managed_gateway", return_value=answer
    ) as turing:
        evaluator = _built_and_run(organization, workspace, "turing_large")

    turing.assert_called()
    assert evaluator.ran_only_on_own_key() is False


def test_agent_evaluators_are_charged_as_before():
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
    from evaluations.engine.billing import paid_with_own_key

    assert paid_with_own_key(AgentEvaluator.__new__(AgentEvaluator)) is False


# --- what each sender charges ---------------------------------------------


def _cell_event(cost, instance_extra):
    instance = SimpleNamespace(
        cost=cost, token_usage=LARGE_TOKENS, _effective_model="gpt-4o", **instance_extra
    )
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        _runner()._emit_cell_usage(
            instance, SimpleNamespace(log_id="log-1"), SimpleNamespace(id="row-1")
        )
    emit.assert_called_once()
    return emit.call_args.args[0]


def _assert_own_key_event(event, amount=FEE_ONLY):
    assert event.amount == pytest.approx(amount)
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)
    assert event.properties["eval_charge"] == "fee_only"
    assert "pricing_source" not in event.properties
    # The fee is still to be charged: the event sets no billing mode.
    assert "billing_mode" not in event.properties


@pytest.mark.parametrize("cost", [PRICED, UNKNOWN], ids=["priced", "unknown-price"])
def test_an_own_key_dataset_cell_records_the_fee_alone(cost):
    event = _cell_event(dict(cost), {"ran_only_on_own_key": lambda: True})

    # A dataset cell is sent as one run, with the cost recorded beside it.
    _assert_own_key_event(event, amount=1)


def test_a_dataset_cell_on_our_key_keeps_the_model_cost():
    event = _cell_event(dict(PRICED), {})

    assert event.amount == 1
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(0.5 + PER_RUN_FEE)
    assert "eval_charge" not in event.properties


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("source", "cost"),
    [
        ("dataset", PRICED),
        ("dataset", UNKNOWN),
        # A composite child that reports no cost is priced from its tokens.
        ("composite_eval", {"total_cost": 0.0}),
        ("composite_eval", UNKNOWN),
    ],
    ids=["priced", "unknown-price", "composite-no-cost", "composite-unknown"],
)
def test_an_own_key_playground_eval_charges_the_fee(
    run_event,  # noqa: F811
    source,
    cost,
):
    event = run_event(
        source=source,
        cost=dict(cost),
        token_usage=LARGE_TOKENS,
        model="gpt-4o",
        own_key=True,
    )

    _assert_own_key_event(event)
    assert "llm_cost_usd" not in event.properties


@pytest.mark.django_db
def test_a_composite_child_on_our_key_is_still_priced_from_its_tokens(
    run_event,  # noqa: F811
):
    event = run_event(
        source="composite_eval",
        cost={"total_cost": 0.0},
        token_usage=LARGE_TOKENS,
        model="turing_large",
    )

    assert event.amount == pytest.approx((0.825 + PER_RUN_FEE) * 100)


def _tracer_events(evaluator, cost):
    from tracer.utils.eval import _emit_eval_billing

    with (
        patch("tracer.utils.eval._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        _emit_eval_billing(
            org_id="org-1",
            api_call_type="custom_prompt_evaluator",
            source_id="source-1",
            target_type="span",
            result=SimpleNamespace(
                cost=cost,
                token_usage=TOKENS,
                evaluator=evaluator,
                model_used="gpt-4o",
            ),
            custom_eval_config=None,
            ws_id=None,
            api_call_log_row=None,
            model="gpt-4o",
        )
    return [call.args[0] for call in emit.call_args_list]


@pytest.mark.parametrize("cost", [PRICED, UNKNOWN], ids=["priced", "unknown-price"])
def test_an_own_key_tracer_eval_charges_the_fee(cost):
    [event] = _tracer_events(_own_key_evaluator(), dict(cost))

    _assert_own_key_event(event)


@pytest.mark.parametrize("cost", [PRICED, UNKNOWN], ids=["priced", "unknown-price"])
def test_an_own_key_sdk_eval_records_the_fee_alone(monkeypatch, cost):
    from sdk.tests.test_run_billed_eval import _engine_result, _template
    from sdk.utils import evaluations

    result = _engine_result()
    result.cost = dict(cost)
    result.evaluator = _own_key_evaluator()
    monkeypatch.setattr("evaluations.engine.run_eval", Mock(return_value=result))
    emit = Mock()
    monkeypatch.setattr("ee.usage.services.emitter.emit", emit)
    monkeypatch.setattr(evaluations, "_emit_jev_usage", Mock(return_value=False))
    monkeypatch.setattr(
        evaluations,
        "_log_and_deduct_cost_for_standalone_eval",
        Mock(return_value=None),
    )

    evaluations.run_billed_eval(
        _template(),
        {},
        None,
        SimpleNamespace(id="org-id"),
        None,
        None,
        reference_id="node-1",
        source="agent_playground",
    )

    emit.assert_called_once()
    _assert_own_key_event(emit.call_args.args[0], amount=1)


# --- the weekly spend limit of an eval task ---------------------------------


@pytest.mark.parametrize(
    "cost", [PRICED, UNKNOWN, None], ids=["priced", "unknown-price", "none"]
)
def test_the_spend_limit_counts_the_fee_for_own_key(cost):
    from tracer.services.eval_tasks.costs import billable_eval_cost

    assert billable_eval_cost(cost, _own_key_evaluator()) == Decimal("0.0005")


def test_the_spend_limit_still_stops_on_an_unknown_price_on_our_key():
    from tracer.services.eval_tasks.costs import billable_eval_cost

    assert billable_eval_cost(dict(UNKNOWN), SimpleNamespace()) is None


def test_without_billing_own_key_costs_nothing_even_unpriced(monkeypatch):
    import sys

    from tracer.services.eval_tasks.costs import billable_eval_cost

    monkeypatch.setitem(sys.modules, "ee.usage.services.config", None)

    assert billable_eval_cost(dict(UNKNOWN), _own_key_evaluator()) == Decimal("0")
    assert billable_eval_cost(dict(PRICED), SimpleNamespace()) == Decimal("0.5")


# --- senders that send no amount of their own ------------------------------


def _external_events(evaluator, run_error=None):
    """The events one external-platform eval run sends."""
    from tracer.utils import external_eval as module

    config = SimpleNamespace(
        id=uuid.uuid4(),
        eval_template=SimpleNamespace(
            name="t",
            template_type="single",
            config={"eval_type_id": "CustomPromptEvaluator"},
        ),
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace=None,
        model="gpt-5.1",
        platform="langfuse",
        config={},
        mapping={},
        save=Mock(),
    )
    runner = Mock()
    runner._create_eval_instance.return_value = evaluator
    with (
        patch.object(module, "_validate_external_platform_destination"),
        patch.object(module, "_log_and_deduct_cost_for_external_eval") as log,
        patch.object(module, "EvaluationRunner", return_value=runner),
        patch.object(
            module,
            "_run_external_platform_evaluation",
            return_value={"value": "Passed", "reason": "ok"},
            side_effect=run_error,
        ),
        patch.object(module, "_send_eval_result"),
        patch("evaluations.engine.registry.get_eval_class"),
        patch(
            "evaluations.engine.version_switch.build_from_version_enabled",
            return_value=False,
        ),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        log.return_value = None
        if run_error is None:
            module._execute_evaluation_on_external_platform(config)
        else:
            with pytest.raises(type(run_error)):
                module._execute_evaluation_on_external_platform(config)
    return [call.args[0] for call in emit.call_args_list]


@pytest.mark.parametrize("run_error", [None, ValueError("bad verdict")])
def test_an_own_key_external_eval_charges_the_fee(run_error):
    [event] = _external_events(_own_key_evaluator(), run_error)

    _assert_own_key_event(event)


def test_an_external_eval_on_our_key_sends_no_amount_of_its_own():
    [event] = _external_events(SimpleNamespace(ran_only_on_own_key=lambda: False))

    assert event.amount == 1
    assert "eval_charge" not in event.properties


def _prompt_eval_events(organization, workspace, evaluator, **template_config):
    """The events one prompt template eval sends."""
    from model_hub.views import prompt_template as module

    template = _template(organization, workspace, **template_config)
    evaluation = SimpleNamespace(
        eval_template=template,
        prompt_template=SimpleNamespace(
            workspace=workspace, organization_id=organization.id
        ),
        config={},
        kb_id=None,
        mapping={},
    )
    evaluator.run = Mock()
    version = Mock()
    version.filter.return_value.order_by.return_value.first.return_value = (
        SimpleNamespace(id=uuid.uuid4())
    )
    with (
        patch.object(module, "model_to_dict", return_value={}),
        patch.object(module.PromptVersion, "objects", version),
        patch.object(module, "log_and_deduct_cost_for_api_request", None),
        patch.object(
            module.EvaluationRunner, "_create_eval_instance", return_value=evaluator
        ),
        patch.object(module.EvaluationRunner, "map_fields", return_value={}),
        patch.object(module.EvaluationRunner, "format_output", return_value="Pass"),
        patch(
            "model_hub.utils.eval_input_validation.validate_eval_inputs",
            return_value=(None, {}),
        ),
        patch("model_hub.services.ground_truth_service.GroundTruthService"),
        patch(
            "evaluations.engine.formatting.extract_raw_result",
            return_value={"reason": "ok", "metadata": {}},
        ),
        patch("evaluations.engine.runner._resolve_effective_multi_choice"),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        module.PromptTemplateViewSet().run_evaluation(
            evaluation,
            "an answer",
            [{"role": "user", "content": "hi"}],
            {},
            organization.id,
            template=SimpleNamespace(
                id=uuid.uuid4(),
                workspace=workspace,
                workspace_id=workspace.id,
                organization_id=organization.id,
            ),
        )
    return [call.args[0] for call in emit.call_args_list]


@pytest.mark.django_db
def test_an_own_key_prompt_template_eval_charges_the_fee(organization, workspace):
    [event] = _prompt_eval_events(organization, workspace, _own_key_evaluator())

    _assert_own_key_event(event)
    assert event.event_type == "turing_large_evaluator"
    # The amount is a part of a credit: read as a count, it is a part of a run.
    assert "count_is_runs" not in event.properties
    assert "unit" not in event.properties


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("config", "event_type", "unit"),
    [
        ({}, "turing_large_evaluator", "run"),
        ({"model": "turing_flash"}, "turing_flash_evaluator", "run"),
        ({"model": "protect"}, "protect_evaluator", "run"),
        (
            {"eval_type_id": "Contains", "function_eval": True},
            "code_evaluator",
            "check",
        ),
    ],
)
def test_a_prompt_template_eval_on_our_key_is_one_run_of_its_evaluator(
    organization, workspace, config, event_type, unit
):
    [event] = _prompt_eval_events(
        organization,
        workspace,
        SimpleNamespace(ran_only_on_own_key=lambda: False),
        **config,
    )

    assert event.event_type == event_type
    assert event.amount == 1
    assert event.properties["unit"] == unit
    assert event.properties["count_is_runs"] is True
    assert "eval_charge" not in event.properties
    # Plans that count credits count none for a run with this flag.
    assert "pricing_source" not in event.properties


@pytest.mark.django_db
def test_a_jev_prompt_template_eval_is_charged_as_everywhere_else(
    organization, workspace
):
    from ee.jev.tests.test_metering import instance

    events = _prompt_eval_events(
        organization, workspace, instance(), model="jev-latest"
    )

    assert {event.event_type for event in events} == {"jev_evaluator"}
    # The attempt that failed is recorded, and costs nothing.
    assert [event.amount for event in events] == [0, pytest.approx(FEE_ONLY)]


def _config_read_fails():
    return patch(
        "ee.usage.services.config.BillingConfig.get",
        side_effect=RuntimeError("config unreadable"),
    )


def test_an_external_eval_event_that_cannot_be_built_is_logged():
    from tracer.utils import external_eval as module

    with _config_read_fails(), patch.object(module, "logger") as logger:
        events = _external_events(_own_key_evaluator())

    assert events == []
    assert logger.warning.call_args.args == ("external_eval_usage_event_failed",)


@pytest.mark.django_db
def test_a_prompt_template_eval_event_that_cannot_be_built_is_logged(
    organization, workspace
):
    from model_hub.views import prompt_template as module

    with _config_read_fails(), patch.object(module, "logger") as logger:
        events = _prompt_eval_events(organization, workspace, _own_key_evaluator())

    assert events == []
    assert logger.warning.call_args.args == ("prompt_eval_usage_event_failed",)


def test_the_counts_are_read_under_the_usage_lock(direct_calls):
    judge = _judge(api_key="sk-customer")
    judge.call_llm([{"role": "user", "content": "hi"}], "openai")
    lock = MagicMock()
    judge._usage_lock = lock

    assert judge.ran_only_on_own_key() is True
    lock.__enter__.assert_called_once()


@pytest.mark.parametrize("nested", [["us-east-1", "sk-ours"], ("sk-ours",)])
def test_a_secret_of_ours_inside_a_list_is_not_own_key(monkeypatch, nested):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ours")
    judge = _judge(api_key={"key": "sk-customer", "anything": nested})

    assert judge._sends_callers_key() is False
