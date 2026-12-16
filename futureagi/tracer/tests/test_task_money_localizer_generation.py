# ruff: noqa: F811 -- pytest injects fixtures imported from a sibling test module
"""A localization row is reusable; a paid activity belongs to one execution."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.tasks import user_evaluation as tasks
from tracer.models.eval_task import EvalTaskCost
from tracer.models.observation_span import EvalLogger
from tracer.services.eval_tasks.entries import writing_onto_entry
from tracer.tests.test_task_money_r6_followups import owned_localizer  # noqa: F401

pytestmark = pytest.mark.django_db


def dispatch(case, monkeypatch):
    ErrorLocalizerTask.objects.filter(pk=case.task.pk).update(status="pending")
    enqueue = Mock()
    monkeypatch.setattr(tasks.process_single_error_localization, "apply_async", enqueue)
    tasks.error_localizer_task._original_func()
    enqueue.assert_called_once()
    return enqueue.call_args.kwargs["args"]


def advance(case, *, refresh_localizer):
    EvalLogger.objects.filter(pk=case.entry.pk).update(
        output_metadata={"_execution_generation": "G2"},
    )
    case.entry.refresh_from_db()
    if refresh_localizer:
        metadata = tasks._task_localizer_metadata(case.entry)
        ErrorLocalizerTask.objects.filter(pk=case.task.pk).update(
            metadata=metadata,
            status="pending",
            input_data={"text": "new"},
            error_message=None,
            error_analysis={},
            selected_input_key=None,
        )


@pytest.mark.parametrize("refresh_localizer", [False, True])
def test_stale_dispatch_cannot_spend_on_either_generation(
    owned_localizer, monkeypatch, refresh_localizer
):
    case = owned_localizer
    args = dispatch(case, monkeypatch)
    old_metadata = case.entry.output_metadata
    advance(case, refresh_localizer=refresh_localizer)
    # A worker can run in an existing engine context. The primary check must
    # use the database row, not a matching entry id in that ambient context.
    with writing_onto_entry(
        str(case.entry.pk), config_hash="config", output_metadata=old_metadata
    ):
        tasks.process_single_error_localization._original_func(*args)
    case.factory.assert_not_called()
    assert not EvalTaskCost.objects.filter(task_id=case.owner.pk).exists()
    if refresh_localizer:
        case.task.refresh_from_db()
        assert case.task.status == "pending"


@pytest.mark.parametrize("stamped", [False, True])
def test_unversioned_activity_cannot_adopt_current_execution(owned_localizer, stamped):
    case = owned_localizer
    advance(case, refresh_localizer=stamped)
    if not stamped:
        ErrorLocalizerTask.objects.filter(pk=case.task.pk).update(
            metadata={"log_id": "old"}
        )
    tasks.process_single_error_localization._original_func(str(case.task.pk))
    case.factory.assert_not_called()
    assert not EvalTaskCost.objects.filter(task_id=case.owner.pk).exists()
    case.task.refresh_from_db()
    if stamped:
        assert case.task.status == "pending"
    else:
        assert case.task.metadata == {"log_id": "old"}


def test_generation_is_rechecked_after_usage_preflight(owned_localizer, monkeypatch):
    case = owned_localizer
    args = dispatch(case, monkeypatch)

    def preflight(*args):
        advance(case, refresh_localizer=True)
        return SimpleNamespace(allowed=True)

    monkeypatch.setattr("ee.usage.services.metering.check_usage", preflight)
    tasks.process_single_error_localization._original_func(*args)
    case.localizer.localize_errors.assert_not_called()
    assert not EvalTaskCost.objects.filter(task_id=case.owner.pk).exists()
    case.task.refresh_from_db()
    assert case.task.status == "pending"


@pytest.mark.parametrize("outcome", ["completed", "failed", "skipped"])
def test_inflight_worker_cannot_terminalize_replacement(
    owned_localizer, monkeypatch, outcome
):
    case = owned_localizer
    args = dispatch(case, monkeypatch)
    original_event = case.task.metadata["usage_event_id"]

    def during_provider_call():
        advance(case, refresh_localizer=True)
        if outcome == "failed":
            raise RuntimeError("provider failed")
        if outcome == "skipped":
            return SimpleNamespace(
                analysis={}, selected_key=None, skip_reason="unlocalizable"
            )
        return SimpleNamespace(analysis={"old": ["result"]}, selected_key="text")

    case.localizer.localize_errors.side_effect = during_provider_call
    tasks.process_single_error_localization._original_func(*args)
    case.localizer.localize_errors.assert_called_once()
    case.task.refresh_from_db()
    assert case.task.metadata["usage_event_id"] != original_event
    assert case.task.status == "pending"
    assert case.task.input_data == {"text": "new"}
    assert case.task.error_analysis == {}
    assert case.task.error_message is None and case.task.selected_input_key is None
    case.entry.refresh_from_db()
    assert case.entry.output_metadata == {"_execution_generation": "G2"}
    if outcome == "completed":
        charge = EvalTaskCost.objects.get(task_id=case.owner.pk)
        assert str(charge.billable_run_id) == original_event
        assert charge.cost == Decimal("0.25")
