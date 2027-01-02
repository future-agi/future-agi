"""An error localization on a model with no known price is flagged.

The localizer's cost is ``total_cost: None`` with ``pricing_source: "unknown"``
when its model has no price. The sender read it as ``total_cost or 0``, then
fell through to two attributes no localizer has, and sent a usage event with
nothing to show the price was a guess. Like the other readers it must still
bill 0, keep the amount in ``raw_cost_usd`` and add ``pricing_source:
"unknown"`` to the event, with the billing helper's log line written.
"""

import sys
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core_evals.fi_utils import token_count_helper
from evaluations.tests.activity_usage_support import in_activity

pytestmark = pytest.mark.django_db

UNKNOWN = {
    "total_cost": None,
    "prompt_cost": None,
    "completion_cost": None,
    "pricing_source": "unknown",
}
PRICED = {"total_cost": 0.01}
TASK = "model_hub.tasks.user_evaluation"


@pytest.fixture
def events(monkeypatch):
    """The usage events the sender emits; the usage services are stubs."""
    seen = []

    def stub_module(name, **attrs):
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    stub_module(
        "ee.usage.schemas.event_types",
        BillingEventType=SimpleNamespace(ERROR_LOCALIZER="error_localizer"),
    )
    from ee.usage.schemas.events import stable_evaluation_event_id

    stub_module(
        "ee.usage.schemas.events",
        UsageEvent=dict,
        stable_evaluation_event_id=stable_evaluation_event_id,
    )
    stub_module("ee.usage.services.emitter", emit=seen.append)
    stub_module(
        "ee.usage.services.config",
        BillingConfig=SimpleNamespace(
            get=lambda: SimpleNamespace(
                calculate_ai_credits=lambda amount: float(amount) * 100
            )
        ),
    )
    stub_module(
        "ee.usage.services.metering",
        check_usage=lambda *args, **kwargs: SimpleNamespace(allowed=True),
    )
    stub_module("ee.usage.utils.event_properties", llm_usage_properties=lambda o: {})
    return seen


def _run(localizer, events):
    """Run the sender on a task whose localizer is ``localizer``; give the one
    usage event it emitted."""
    _localize(localizer)
    (event,) = events
    return event


def _localize(localizer, source=None, **patched):
    """``patched`` replaces names of the module that the task runs in."""
    from model_hub.models.error_localizer_model import ErrorLocalizerStatus
    from model_hub.tasks.user_evaluation import process_single_error_localization
    from tfc.constants.api_calls import APICallStatusChoices

    task = MagicMock()
    task.id = "task-123"
    task.status = ErrorLocalizerStatus.RUNNING
    task.workspace = MagicMock()
    task.organization = MagicMock()
    task.eval_template.name = "Test Eval"
    task.eval_template.choices = []
    task.eval_template.description = "Test description"
    task.eval_template.eval_type = "llm"
    task.eval_template.template_type = "single"
    task.eval_template.output_type_normalized = "pass_fail"
    task.eval_template.pass_threshold = 0.5
    task.eval_template.choice_scores = None
    task.input_data = {}
    task.input_keys = []
    task.input_types = {}
    task.eval_result = "Failed"
    task.eval_explanation = "Test failed"
    task.rule_prompt = "Test rule"
    task.metadata = {}
    task.source = source
    api_log = MagicMock(status=APICallStatusChoices.PROCESSING.value)
    localizer.localize_errors = lambda: SimpleNamespace(
        analysis={"input": [{"rank": "1", "text": "x"}]}, selected_key="input"
    )
    with (
        patch(f"{TASK}.ErrorLocalizer", return_value=localizer),
        patch(f"{TASK}.log_and_deduct_cost_for_api_request", return_value=api_log),
        patch(f"{TASK}.Workspace"),
        patch(f"{TASK}.ErrorLocalizerTask") as task_model,
        patch(f"{TASK}.close_old_connections"),
        patch(f"{TASK}.refund_cost_for_api_call") as refund,
        patch.multiple(TASK, **patched) if patched else nullcontext(),
    ):
        task_model.objects.get.return_value = task
        run = getattr(
            process_single_error_localization,
            "_original_func",
            process_single_error_localization,
        )
        run("task-123")
    return refund


def _localizer(**attrs):
    return SimpleNamespace(**attrs)


def test_an_unknown_price_is_flagged_on_the_usage_event(events):
    event = _run(_localizer(cost=dict(UNKNOWN)), events)
    assert event["amount"] == 0
    assert float(event["properties"]["raw_cost_usd"]) == 0
    assert event["properties"]["pricing_source"] == "unknown"


def test_the_amount_comes_from_the_billing_helper_so_its_log_line_is_written(events):
    with patch.object(token_count_helper, "logger") as logger:
        _run(_localizer(cost=dict(UNKNOWN)), events)
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[0] == "eval_cost_unknown"
    assert logger.warning.call_args.kwargs["source"] == "error_localizer"


def test_an_unknown_price_is_not_replaced_by_a_cost_the_localizer_does_not_have(
    events,
):
    """The sender used to fall through to ``localizer.llm`` and
    ``localizer.error_agent``; a priced one there must not hide the unknown."""
    localizer = _localizer(
        cost=dict(UNKNOWN),
        llm=SimpleNamespace(cost=dict(PRICED)),
        error_agent=SimpleNamespace(llm=SimpleNamespace(cost=dict(PRICED))),
    )
    event = _run(localizer, events)
    assert event["amount"] == 0
    assert event["properties"]["pricing_source"] == "unknown"


def test_a_known_price_is_billed_and_not_flagged(events):
    event = _run(_localizer(cost=dict(PRICED)), events)
    assert event["amount"] == pytest.approx(1.0)
    assert float(event["properties"]["raw_cost_usd"]) == pytest.approx(0.01)
    assert "pricing_source" not in event["properties"]


@pytest.mark.parametrize("localizer", [_localizer(cost={}), _localizer()])
def test_a_localizer_with_no_cost_is_a_cost_of_zero_and_not_flagged(events, localizer):
    event = _run(localizer, events)
    assert event["amount"] == 0
    assert "pricing_source" not in event["properties"]


@pytest.mark.parametrize("source", ["DATASET", "OBSERVE", "PLAYGROUND"])
def test_a_result_that_could_not_be_saved_is_refunded_and_not_billed(events, source):
    from model_hub.models.error_localizer_model import ErrorLocalizerSource

    gone = MagicMock()
    gone.objects.get.side_effect = RuntimeError("no such row")
    gone.objects.using.return_value.get.side_effect = RuntimeError("no such row")
    gone.DoesNotExist = LookupError

    refund = _localize(
        _localizer(cost=dict(PRICED)),
        source=getattr(ErrorLocalizerSource, source),
        Cell=gone,
        EvalLogger=gone,
        APICallLog=gone,
    )

    refund.assert_called_once()
    assert events == []


def test_a_second_try_of_a_localization_is_the_same_usage(events):
    localizer = _localizer(cost=dict(PRICED))

    in_activity(lambda: _localize(localizer))
    in_activity(lambda: _localize(localizer), attempt=2)
    first, second = (event["event_id"] for event in events)
    assert first == second

    _localize(localizer)
    assert "event_id" not in events[-1]
