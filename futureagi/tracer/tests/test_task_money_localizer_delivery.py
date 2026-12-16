# ruff: noqa: F811 -- pytest injects fixtures imported from a sibling test module
"""A delivery failure must not turn retry into a second paid localization."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ee.usage.models.usage import APICallLog
from ee.usage.services.config import BillingConfig
from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.tasks import user_evaluation as tasks
from tracer.models.eval_task import EvalTaskCost
from tracer.models.observation_span import EvalLogger
from tracer.tests.test_task_money_localizer_generation import advance
from tracer.tests.test_task_money_r6_followups import owned_localizer, run_localizer  # noqa: F401

pytestmark = pytest.mark.django_db


def drain(task):
    task.refresh_from_db()
    if "_localizer_retry_at" in task.metadata:
        task.metadata["_localizer_retry_at"] = 0
        task.save(update_fields=["metadata"])
    tasks._task_localizer_drain_outbox()


@pytest.fixture
def debit(owned_localizer, monkeypatch):
    row = APICallLog.objects.create(
        organization=owned_localizer.task.organization,
        cost=1,
        deducted_cost=1,
        status="processing",
    )
    monkeypatch.setattr(
        tasks, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
    )
    return row


@pytest.mark.parametrize("fault", ["pricing", "legacy_status"])
def test_paid_result_settles_despite_delivery_failure(
    owned_localizer, debit, monkeypatch, settings, fault
):
    from ee.usage.services.emitter import emit

    case = owned_localizer
    settings.USAGE_EVENTS_ENABLED = True
    case.localizer.error_agent = SimpleNamespace(
        token_usage={"prompt_tokens": 4, "completion_tokens": 2}
    )
    with monkeypatch.context() as broken:
        if fault == "pricing":
            broken.setattr(
                BillingConfig,
                "get",
                Mock(side_effect=RuntimeError("config unavailable")),
            )
        else:
            broken.setattr(
                APICallLog, "save", Mock(side_effect=RuntimeError("log unavailable"))
            )
        run_localizer(case)
        assert tasks._task_localizer_saved_outcome(case.task)["status"] == "completed"
        assert EvalTaskCost.objects.get(task_id=case.owner.pk).cost == Decimal("0.25")
        if fault == "pricing":
            emit.assert_not_called()

    run_localizer(case)
    drain(case.task)
    case.localizer.localize_errors.assert_called_once()
    tasks.log_and_deduct_cost_for_api_request.assert_called_once()
    debit.refresh_from_db()
    assert debit.status == "success"
    payload = emit.call_args.args[0].model_dump(mode="json")
    assert payload["event_id"] == case.task.metadata["usage_event_id"]
    assert payload["properties"]["raw_cost_usd"] == "0.25"
    assert payload["properties"]["total_tokens"] == 6
    # No consumer receipt yet: repeat the same payload, never reprice it.
    monkeypatch.setattr(
        BillingConfig, "get", Mock(side_effect=AssertionError("repriced"))
    )
    emit.reset_mock()
    drain(case.task)
    emit.assert_called_once()
    assert emit.call_args.args[0].model_dump(mode="json") == payload


def test_stale_generation_retries_swallowed_refund_failure(
    owned_localizer, debit, monkeypatch, settings
):
    from ee.usage.utils.usage_entries import refund_cost_for_api_call

    case = owned_localizer
    settings.USAGE_EVENTS_ENABLED = False  # legacy delivery is independent
    original_id = case.task.metadata["usage_event_id"]

    def during_call():
        advance(case, refresh_localizer=True)
        return SimpleNamespace(analysis={}, skip_reason="nothing to localize")

    case.localizer.localize_errors.side_effect = during_call
    # The real legacy helper catches database errors and returns None.
    failed_refund = Mock(return_value=None)
    monkeypatch.setattr(tasks, "refund_cost_for_api_call", failed_refund)
    run_localizer(case)
    assert (
        case.task.status == "pending"
        and case.task.metadata["usage_event_id"] != original_id
    )
    failed_refund.assert_called_once()
    assert EvalTaskCost.objects.get(billable_run_id=original_id).cost == 0
    monkeypatch.setattr(tasks, "refund_cost_for_api_call", refund_cost_for_api_call)
    drain(case.task)
    drain(case.task)
    assert APICallLog.objects.filter(refund_parent_id=str(debit.pk)).count() == 1
    case.localizer.localize_errors.assert_called_once()
    tasks.log_and_deduct_cost_for_api_request.assert_called_once()


def test_predispatch_mismatch_retries_swallowed_refund_failure(
    owned_localizer, debit, monkeypatch, settings
):
    from ee.usage.utils.usage_entries import refund_cost_for_api_call

    case = owned_localizer
    settings.USAGE_EVENTS_ENABLED = False  # legacy delivery is independent
    localizer = case.localizer

    def build(**kwargs):
        # The generation advances after the gate and debit, before the last recheck.
        advance(case, refresh_localizer=True)
        return localizer

    case.factory.side_effect = build
    # The real legacy helper catches database errors and returns None.
    failed_refund = Mock(return_value=None)
    monkeypatch.setattr(tasks, "refund_cost_for_api_call", failed_refund)
    run_localizer(case)
    failed_refund.assert_called_once()
    localizer.localize_errors.assert_not_called()
    assert case.task.status == "pending"
    assert not APICallLog.objects.filter(refund_parent_id=str(debit.pk)).exists()
    assert "_localizer_legacy" in case.task.metadata

    monkeypatch.setattr(tasks, "refund_cost_for_api_call", refund_cost_for_api_call)
    drain(case.task)
    drain(case.task)
    assert APICallLog.objects.filter(refund_parent_id=str(debit.pk)).count() == 1
    tasks.log_and_deduct_cost_for_api_request.assert_called_once()


def test_predispatch_mismatch_still_refunds_when_intent_cannot_be_stored(
    owned_localizer, debit, monkeypatch, settings
):
    from ee.usage.utils.usage_entries import refund_cost_for_api_call

    case = owned_localizer
    settings.USAGE_EVENTS_ENABLED = False
    localizer = case.localizer

    def build(**kwargs):
        advance(case, refresh_localizer=True)
        # The localizer row disappears before the refund intent can be stored.
        gone = Mock()
        gone.using.side_effect = ErrorLocalizerTask.DoesNotExist("row gone")
        monkeypatch.setattr(ErrorLocalizerTask, "all_objects", gone)
        return localizer

    case.factory.side_effect = build
    monkeypatch.setattr(tasks, "refund_cost_for_api_call", refund_cost_for_api_call)
    run_localizer(case)
    localizer.localize_errors.assert_not_called()
    assert APICallLog.objects.filter(refund_parent_id=str(debit.pk)).count() == 1


def test_ownerless_completion_failure_does_not_emit_or_finalize_debit(
    owned_localizer, debit, monkeypatch, settings
):
    from ee.usage.services.emitter import emit

    case = owned_localizer
    settings.USAGE_EVENTS_ENABLED = True
    case.task.source = "standalone"
    case.task.metadata = {}
    case.task.save(update_fields=["source", "metadata"])
    with monkeypatch.context() as broken:
        broken.setattr(
            ErrorLocalizerTask,
            "mark_as_completed",
            Mock(side_effect=RuntimeError("completion unavailable")),
        )
        with pytest.raises(RuntimeError, match="completion unavailable"):
            tasks.process_single_error_localization._original_func(str(case.task.pk))
    debit.refresh_from_db()
    assert debit.status == "processing"
    emit.assert_not_called()
    tasks.process_single_error_localization._original_func(str(case.task.pk))
    emit.assert_called_once()
    debit.refresh_from_db()
    assert debit.status == "success"


@pytest.mark.parametrize("analysis", [{"segments": ["failed"]}, {}])
def test_ownerless_observe_fence_loss_still_delivers_debit(
    owned_localizer, debit, monkeypatch, settings, analysis
):
    from ee.usage.services.emitter import emit
    from ee.usage.utils.usage_entries import refund_cost_for_api_call

    case = owned_localizer
    settings.USAGE_EVENTS_ENABLED = True
    monkeypatch.setattr(tasks, "refund_cost_for_api_call", refund_cost_for_api_call)
    # A plain Observe span: no owning eval task, so no usage_event_id stamp.
    EvalLogger.all_objects.filter(id=case.entry.id).update(eval_task_id=None)
    case.task.metadata = {"log_id": "L1", "pass_threshold": 0.5}
    case.task.save(update_fields=["metadata"])

    def refreshed_during_call():
        # _create_or_refresh_span_localization rewrites log_id on re-evaluation.
        ErrorLocalizerTask.objects.filter(pk=case.task.pk).update(
            metadata={"log_id": "L2", "pass_threshold": 0.5},
        )
        return SimpleNamespace(
            analysis=analysis, selected_key="text", skip_reason="nothing"
        )

    case.localizer.localize_errors.side_effect = refreshed_during_call
    tasks.process_single_error_localization._original_func(str(case.task.pk))

    case.localizer.localize_errors.assert_called_once()
    case.task.refresh_from_db()
    assert case.task.status == "running"  # the fenced status write lost to the refresh
    debit.refresh_from_db()
    if analysis:
        assert debit.status == "success"
        emit.assert_called_once()
    else:
        assert APICallLog.objects.filter(refund_parent_id=str(debit.pk)).count() == 1
        emit.assert_not_called()
