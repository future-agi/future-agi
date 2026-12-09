"""Spend follows billable executions, not replaceable task result rows."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

import model_hub.tasks  # noqa: F401 -- break the eval/task import cycle
from tracer.services.eval_tasks.entries import persist_eval_result, writing_onto_entry
from tracer.services.eval_tasks.gates import recorded_spend, spend_limit_reached, upstream_decision

MONDAY = datetime(2026, 11, 16, tzinfo=timezone.utc)


def _record(task_id, entry_id, run_id, cost, when):
    from tracer.services.eval_tasks.costs import record_eval_cost

    with writing_onto_entry(entry_id, task_id=task_id):
        with patch("tracer.services.eval_tasks.costs.timezone.now", return_value=when):
            record_eval_cost(cost, billable_run_id=run_id)


@pytest.mark.django_db
def test_repeated_snapshots_accumulate_but_activity_retries_do_not():
    from tracer.models.eval_task import EvalTaskCost

    task_id, entry_id = uuid4(), uuid4()
    first, second = uuid4(), uuid4()
    _record(task_id, entry_id, first, {"total_cost": "0.60"}, MONDAY)
    _record(task_id, entry_id, second, {"total_cost": "0.60"}, MONDAY + timedelta(hours=1))
    # Even changed retry metadata cannot rewrite the original charge/time.
    _record(task_id, entry_id, first, {"total_cost": "0.01"}, MONDAY + timedelta(days=7))
    assert recorded_spend(task_id, MONDAY) == Decimal("1.20")
    assert recorded_spend(task_id, MONDAY + timedelta(days=7)) == 0
    assert EvalTaskCost.objects.filter(task_id=task_id).count() == 2
    task = SimpleNamespace(id=task_id, weekly_spend_limit_usd=1)
    assert spend_limit_reached(task, now=MONDAY)


@pytest.mark.django_db
def test_claiming_or_deleting_results_cannot_move_or_refund_a_charge():
    from tracer.models.observation_span import EvalLogger

    task_id, entry_id = uuid4(), uuid4()
    _record(task_id, entry_id, uuid4(), {"total_cost": "0.60"}, MONDAY - timedelta(seconds=1))
    # Neither current entry metadata nor its claim time is a spend input. This
    # also permits hard-deleted result rows: the cost has no cascading FK.
    with patch.object(EvalLogger, "all_objects") as results:
        results.filter.side_effect = AssertionError("mutable results are not a ledger")
        assert recorded_spend(task_id, MONDAY) == 0
        assert recorded_spend(task_id, MONDAY - timedelta(days=7)) == Decimal("0.60")
    assert recorded_spend(uuid4(), MONDAY - timedelta(days=7)) == 0


@pytest.mark.django_db
@pytest.mark.parametrize("cost", [None, {}, {"total_cost": None}, {"total_cost": "NaN"}, {"total_cost": -1}])
def test_missing_or_invalid_paid_cost_blocks_with_unknown_reason(cost):
    from tracer.services.eval_tasks.gates import spend_gate

    task_id = uuid4()
    _record(task_id, uuid4(), uuid4(), cost, MONDAY)
    task = SimpleNamespace(id=task_id, weekly_spend_limit_usd=10)
    assert spend_limit_reached(task, now=MONDAY)
    assert spend_gate(task, now=MONDAY) == "spend unknown"
    assert spend_gate(task, now=MONDAY + timedelta(days=7)) is None
    task.weekly_spend_limit_usd = None
    assert spend_gate(task, now=MONDAY) is None


@pytest.mark.django_db
def test_explicit_zero_cost_is_not_unknown():
    task_id = uuid4()
    _record(task_id, uuid4(), uuid4(), {"total_cost": 0}, MONDAY)
    assert recorded_spend(task_id, MONDAY) == 0
    assert not spend_limit_reached(SimpleNamespace(id=task_id, weekly_spend_limit_usd=1), now=MONDAY)


@pytest.mark.django_db
def test_single_eval_billing_records_cost_before_optional_emission():
    from tracer.models.eval_task import EvalTaskCost
    from tracer.utils.eval import _emit_eval_billing

    task_id, entry_id = uuid4(), uuid4()
    kwargs = dict(
        org_id=str(uuid4()), api_call_type="turing_large_evaluator",
        source_id="template", target_type="session", target_id="session",
        result=SimpleNamespace(cost={"total_cost": 0.6}, token_usage={}),
        custom_eval_config=SimpleNamespace(id="cfg", model="turing_large"),
        ws_id=None, api_call_log_row=None,
    )
    with (
        patch("ee.usage.services.emitter.emit", side_effect=RuntimeError("unavailable")),
        patch("ee.usage.services.config.BillingConfig.get_eval_per_run_fee", return_value=0.0005),
    ):
        for revision in ("snapshot-1", "snapshot-2", "snapshot-2"):
            with writing_onto_entry(
                entry_id, task_id=task_id, config_hash="hash",
                output_metadata={"_session_conversation_revision": revision},
            ):
                _emit_eval_billing(**kwargs)
    assert EvalTaskCost.objects.filter(task_id=task_id).count() == 2
    assert sum(EvalTaskCost.objects.filter(task_id=task_id).values_list("cost", flat=True)) == Decimal("1.201")


@pytest.mark.django_db
def test_reclaim_and_result_deletion_leave_incurred_week_unchanged():
    from tracer.models.observation_span import EvalLogger
    from tracer.services.eval_tasks.entries import claim_pending_batch

    task_id = uuid4()
    entry = EvalLogger(
        eval_task_id=str(task_id), target_type="session", trace_session_id=uuid4(),
        status="pending", output_metadata={"cost": {"total_cost": "0.6"}},
    )
    EvalLogger.all_objects.bulk_create([entry])
    _record(task_id, entry.id, uuid4(), {"total_cost": "0.6"}, MONDAY - timedelta(seconds=1))
    EvalLogger.all_objects.filter(id=entry.id).update(updated_at=MONDAY - timedelta(seconds=1))
    with patch("tracer.services.eval_tasks.entries.timezone.now", return_value=MONDAY):
        assert [row.id for row in claim_pending_batch(SimpleNamespace(id=task_id), 1)] == [entry.id]
    assert recorded_spend(task_id, MONDAY) == 0
    # A user deleting the result soft-deletes it (the product path).
    EvalLogger.all_objects.get(id=entry.id).delete()
    assert recorded_spend(task_id, MONDAY - timedelta(days=7)) == Decimal("0.6")


@pytest.mark.django_db
def test_migration_marks_unrecoverable_current_week_spend_unknown_once():
    import importlib
    from django.db import connection
    from tracer.models.eval_task import EvalTaskCost
    from tracer.models.observation_span import EvalLogger

    migration = importlib.import_module("tracer.migrations.0147_evaltask_cost_records")
    task_id = uuid4()
    entries = [
        EvalLogger(
            eval_task_id=str(task_id), target_type="session", trace_session_id=uuid4(),
            status="completed", output_metadata={"children": []},
        )
        for _ in range(2)
    ]
    EvalLogger.all_objects.bulk_create(entries)
    EvalLogger.all_objects.filter(id__in=[row.id for row in entries]).update(updated_at=MONDAY)
    historical = SimpleNamespace(get_model=lambda app, name: {
        "EvalLogger": SimpleNamespace(_base_manager=EvalLogger.all_objects),
        "EvalTaskCost": EvalTaskCost,
    }[name])
    with patch.object(migration.django.utils.timezone, "now", return_value=MONDAY):
        migration.mark_unrecoverable_spend(historical, SimpleNamespace(connection=connection))
        migration.mark_unrecoverable_spend(historical, SimpleNamespace(connection=connection))
    assert EvalTaskCost.objects.filter(task_id=task_id).count() == 1
    assert recorded_spend(task_id, MONDAY) is None
    assert recorded_spend(task_id, MONDAY + timedelta(days=7)) == 0


def test_boolean_to_score_replacement_does_not_trigger_fail_condition():
    from tracer.models.observation_span import EvalLogger
    from tracer.utils.eval import _dual_write_eval_value

    result = SimpleNamespace(
        status="completed", error=False, output_bool=False, output_float=None,
        output_str="old", output_str_list=["old"],
    )
    query = Mock()
    def update(**fields):
        result.__dict__.update(fields)
        return 1
    query.update.side_effect = update
    query.first.return_value = result
    fields = {}
    _dual_write_eval_value(0.9, "score", fields)
    with patch.object(EvalLogger.objects, "filter", return_value=query):
        with writing_onto_entry(uuid4()):
            persist_eval_result(fields)
    assert result.output_bool is None
    assert result.output_str is None
    assert result.output_str_list == []
    assert result.output_float == 0.9
    assert upstream_decision({"operator": "fail"}, result) == "upstream condition not met"


def test_metadata_only_snapshot_write_does_not_clear_completed_values():
    from tracer.models.observation_span import EvalLogger

    query = Mock()
    query.update.return_value = 1
    with patch.object(EvalLogger.objects, "filter", return_value=query):
        with writing_onto_entry(uuid4()):
            persist_eval_result({"output_metadata": {"_session_conversation_revision": "next"}})
    assert not any(key.startswith("output_") and key != "output_metadata" for key in query.update.call_args.kwargs)


def test_ledger_identity_is_stable_for_a_retried_step_without_ee(monkeypatch):
    """Without EE the ledger still records one row per evaluation step; with
    EE it uses exactly the usage event id (None means a fresh id, as billing)."""
    import evaluations.usage_step as usage_step
    from tracer.services.eval_tasks import costs

    step = {
        "evaluated": ("span", "span-1"),
        "run": "entry-1",
        "evaluator": ("task", "config", "hash"),
    }
    monkeypatch.setattr(costs, "_ee_usage_available", lambda: False)
    first = costs.ledger_run_id(step)
    assert first is not None
    assert costs.ledger_run_id(dict(step)) == first
    assert costs.ledger_run_id({**step, "run": "entry-2"}) != first
    assert costs.ledger_run_id({**step, "run": None}) is None
    assert costs.ledger_run_id(None) is None

    monkeypatch.setattr(costs, "_ee_usage_available", lambda: True)
    monkeypatch.setattr(usage_step, "step_event_id", lambda _step: "ee-event-id")
    assert costs.ledger_run_id(step) == "ee-event-id"
    assert costs.ledger_fallback_id(step) is None
    monkeypatch.setattr(usage_step, "step_event_id", lambda _step: None)
    assert costs.ledger_run_id(step) is None
