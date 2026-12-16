# ruff: noqa: F811 -- pytest injects fixtures imported from a sibling test module
"""A localization's durable charge must precede its retryable result publication."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ee.usage.services.config import BillingConfig
from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.services.localization_errors import (
    LocalizationFailure,
    LocalizationFailureCode,
)
from tracer.models.eval_task import EvalTaskCost
from tracer.tests.test_task_money_r6_followups import owned_localizer, run_localizer  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def enable_billing(settings):
    settings.USAGE_EVENTS_ENABLED = True


def charges(case):
    event_id = case.task.metadata["usage_event_id"]
    from ee.usage.services.emitter import emit

    return (
        EvalTaskCost.objects.get(billable_run_id=event_id),
        [
            call.args[0]
            for call in emit.call_args_list
            if call.args[0].event_id == event_id
        ],
    )


@pytest.mark.parametrize("limit", ["0.10", "1.00"])
def test_completion_retry_replays_first_result_and_durable_charge(
    owned_localizer, monkeypatch, limit
):
    case = owned_localizer
    case.owner.weekly_spend_limit_usd = Decimal(limit)
    case.owner.save(update_fields=["weekly_spend_limit_usd"])
    with monkeypatch.context() as fault:
        fault.setattr(
            ErrorLocalizerTask,
            "mark_as_completed",
            Mock(side_effect=RuntimeError("write interrupted")),
        )
        with pytest.raises(RuntimeError, match="write interrupted"):
            run_localizer(case)

    ledger, events = charges(case)
    assert ledger.cost == Decimal("0.25")
    (event,) = events
    assert Decimal(event.properties["raw_cost_usd"]) == ledger.cost
    assert Decimal(str(event.amount)) == Decimal(
        str(BillingConfig.get().calculate_ai_credits(ledger.cost))
    )

    # This is result delivery, not another paid step, above OR below the limit.
    case.localizer.cost["total_cost"] = 0.75
    case.localizer.localize_errors.return_value = SimpleNamespace(
        analysis={"wrong": True}, selected_key="text"
    )
    spend_gate = Mock(side_effect=AssertionError("retry gated already incurred spend"))
    monkeypatch.setattr("tracer.services.eval_tasks.gates.spend_gate", spend_gate)
    run_localizer(case)
    spend_gate.assert_not_called()
    case.localizer.localize_errors.assert_called_once()
    assert case.task.status == "completed"
    assert case.task.error_analysis == {"segments": ["failed"]}
    _, replayed = charges(case)
    assert replayed
    assert all(item.model_dump() == event.model_dump() for item in replayed)


def test_silent_stream_drop_replays_until_consumer_ack(owned_localizer, monkeypatch):
    from ee.usage.models.usage import UsageEventLog
    from model_hub.tasks import user_evaluation as tasks

    case = owned_localizer
    run_localizer(case)
    _, (first,) = charges(case)  # emitter returned, but no receipt arrived
    observed_at = tasks.time.time()
    monkeypatch.setattr(tasks, "time", SimpleNamespace(time=lambda: observed_at + 301))
    tasks.error_localizer_task._original_func()
    _, (original, replay) = charges(case)
    assert original.model_dump() == replay.model_dump()
    UsageEventLog.objects.create(
        event_id=first.event_id,
        organization_id=case.task.organization_id,
        timestamp=first.timestamp,
        event_type=first.event_type,
        period="2026-11",
        amount_raw=first.amount,
        amount_display=first.amount,
        dimension="ai_credits",
    )
    monkeypatch.setattr(tasks, "time", SimpleNamespace(time=lambda: observed_at + 602))
    tasks.error_localizer_task._original_func()
    assert len(charges(case)[1]) == 2
    case.localizer.localize_errors.assert_called_once()


def test_success_with_incomplete_sdk_usage_is_not_a_known_total(owned_localizer):
    case = owned_localizer
    case.localizer.cost.update(
        requests=1, token_usage={"prompt_tokens": 20, "completion_tokens": 0}
    )
    run_localizer(case)
    ledger, events = charges(case)
    assert case.task.status == "completed"
    assert ledger.cost is None
    assert not events


def test_explicit_unlocalizable_refunds_even_after_provider_usage(owned_localizer):
    case = owned_localizer
    case.localizer.localize_errors.return_value = SimpleNamespace(
        analysis={}, selected_key=None, skip_reason="unlocalizable"
    )
    run_localizer(case)
    ledger, events = charges(case)
    assert case.task.status == "skipped"
    assert ledger.cost == 0
    assert not events


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"prompt_tokens": 20, "completion_tokens": 8}, Decimal("0.25")),
        ({"prompt_tokens": 20, "completion_tokens": 0}, None),
    ],
)
def test_terminal_max_turns_charges_only_resolved_usage(
    owned_localizer, usage, expected
):
    case = owned_localizer
    case.localizer.cost.update(requests=1, token_usage=usage)
    case.localizer.localize_errors.side_effect = LocalizationFailure(
        LocalizationFailureCode.MAX_TURNS
    )
    run_localizer(case)
    ledger, events = charges(case)
    assert case.task.status == "failed"
    assert ledger.cost == expected
    if expected is None:
        assert not events
    else:
        (event,) = events
        assert Decimal(event.properties["raw_cost_usd"]) == expected
        assert Decimal(str(event.amount)) == Decimal(
            str(BillingConfig.get().calculate_ai_credits(expected))
        )


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("provider failed"),
        *(
            LocalizationFailure(code)
            for code in LocalizationFailureCode
            if code
            not in {
                LocalizationFailureCode.MAX_TURNS,
                LocalizationFailureCode.BUDGET_EXHAUSTED,
            }
        ),
    ],
    ids=lambda failure: getattr(
        getattr(failure, "code", None), "value", "unexpected_error"
    ),
)
def test_non_cap_failure_after_provider_usage_records_known_zero_and_refunds(
    owned_localizer, monkeypatch, failure
):
    from ee.usage.models.usage import APICallLog
    from ee.usage.utils.usage_entries import refund_cost_for_api_call
    from model_hub.tasks import user_evaluation as tasks

    case = owned_localizer
    debit = APICallLog.objects.create(
        organization=case.task.organization,
        cost=1,
        deducted_cost=1,
        status="processing",
    )
    monkeypatch.setattr(
        tasks, "log_and_deduct_cost_for_api_request", Mock(return_value=debit)
    )
    monkeypatch.setattr(tasks, "refund_cost_for_api_call", refund_cost_for_api_call)
    # Complete, unambiguous provider usage was incurred before the failure.
    case.localizer.cost.update(
        requests=1, token_usage={"prompt_tokens": 20, "completion_tokens": 8}
    )
    case.localizer.localize_errors.side_effect = failure
    run_localizer(case)

    ledger, events = charges(case)
    event_id = case.task.metadata["usage_event_id"]
    assert case.task.status == "failed"
    # A known free zero (counts as 0 toward the weekly limit), never unknown.
    assert ledger.cost == Decimal("0")
    assert not events
    assert event_id not in (case.task.metadata.get("_localizer_outbox") or {})
    assert case.task.metadata["_localizer_settlement"]["outcome"]["status"] == "failed"
    # The legacy debit is refunded exactly once, and its intent is retired.
    assert APICallLog.objects.filter(refund_parent_id=str(debit.pk)).count() == 1
    assert event_id not in (case.task.metadata.get("_localizer_legacy") or {})
    case.localizer.localize_errors.assert_called_once()
