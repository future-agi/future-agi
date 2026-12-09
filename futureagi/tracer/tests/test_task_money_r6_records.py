"""Persistent source reruns retain separate ledger executions."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone

import model_hub.tasks  # noqa: F401
from tracer.models.observation_span import EvalLogger
from tracer.services.eval_tasks.entries import engine_entry_run, writing_onto_entry
from tracer.services.eval_tasks.reconciler import _requeue_and_drop


@pytest.mark.django_db
def test_source_requeue_generation_is_durable_and_retry_stable(monkeypatch, custom_eval_config):
    task_id, config_id, span_id = uuid4(), custom_eval_config.id, uuid4()
    entry = EvalLogger(
        eval_task_id=str(task_id), custom_eval_config_id=config_id,
        target_type="span", observation_span_id=span_id, trace_id=uuid4(),
        status="errored", config_hash="same-config",
        output_metadata={"_task_selection": {"keep": True}},
    )
    EvalLogger.all_objects.bulk_create([entry])
    now = timezone.now()
    EvalLogger.all_objects.filter(pk=entry.pk).update(updated_at=now - timedelta(minutes=5))
    config = SimpleNamespace(id=config_id)
    task = SimpleNamespace(
        id=task_id, row_type="spans", run_type="continuous", continuous_cursor=now,
        evals=SimpleNamespace(all=lambda: [config]),
    )
    resolved = SimpleNamespace(matched_ids=[str(span_id)], candidate_ids=[str(span_id)], full_state=False)
    monkeypatch.setattr("tracer.services.eval_tasks.reconciler.resolved_config_hash", lambda _: "same-config")

    from tracer.models.eval_task import EvalTaskCost
    from tracer.services.eval_tasks import costs
    monkeypatch.setattr(costs, "_ee_usage_available", lambda: False)

    def identity():
        entry.refresh_from_db()
        with writing_onto_entry(str(entry.id), task_id=str(task_id), config_hash=entry.config_hash, output_metadata=entry.output_metadata):
            run = engine_entry_run()
            event_id = costs.ledger_run_id({"evaluated": str(span_id), "run": run[0], "evaluator": run[1]})
            costs.record_eval_cost({"total_cost": 0.1}, billable_run_id=event_id)
            return run

    before = identity()
    assert _requeue_and_drop(task, resolved=resolved) == (1, 0)
    first = identity()
    assert entry.output_metadata["_task_selection"] == {"keep": True}
    assert entry.output_metadata["_execution_generation"]
    assert first != before
    # Neither an unchanged reconciliation nor reaper/activity retry changes it.
    assert _requeue_and_drop(task, resolved=resolved) == (0, 0)
    EvalLogger.all_objects.filter(pk=entry.pk).update(status="running", attempts=2)
    assert identity() == first
    EvalLogger.all_objects.filter(pk=entry.pk).update(status="errored")
    assert _requeue_and_drop(task, resolved=resolved) == (1, 0)
    assert identity() != first
    assert EvalTaskCost.objects.filter(task_id=task_id).count() == 3
