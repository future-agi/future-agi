"""Raising a task's weekly spend limit puts the entries the cap skipped back
to pending; entries skipped for any other reason stay skipped."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

import tracer.services.eval_tasks.reconciler as reconciler_module
from tracer.models.eval_task import EvalTask, EvalTaskCost, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.selectors.eval_tasks import progress
from tracer.selectors.eval_tasks.row_resolver import ResolvedRowSet
from tracer.services.eval_tasks.configuration import update_task_configuration
from tracer.services.eval_tasks.gates import SPEND_REASON, SPEND_UNKNOWN_REASON
from tracer.services.eval_tasks.reconciler import reconcile
from tracer.tests.eval_task_factories import make_fresh_span, make_row, make_task

OTHER_REASON = "upstream condition not met"


def _live(task, **f):
    return EvalLogger.objects.filter(eval_task_id=str(task.id), **f)


@pytest.fixture
def capped(monkeypatch, observation_span, custom_eval_config):
    """A task with four entries the cap skipped, 1.50 USD recorded this week,
    and a reconcile pass that resolves exactly those rows (no ClickHouse)."""
    task = make_task(project=observation_span.project)
    task.evals.add(custom_eval_config)
    spans = [make_fresh_span(observation_span) for _ in range(4)]
    for span in spans:
        make_row(
            span=span,
            cfg=custom_eval_config,
            task=task,
            status=EvalEntryStatus.SKIPPED,
            skipped_reason=SPEND_REASON,
        )
    EvalTaskCost.objects.create(
        task_id=task.id,
        entry_id=uuid.uuid4(),
        billable_run_id=uuid.uuid4(),
        cost=Decimal("1.50"),
    )
    EvalTask.objects.filter(id=task.id).update(weekly_spend_limit_usd=Decimal("1.00"))
    ids = tuple(s.id for s in spans)
    monkeypatch.setattr(
        reconciler_module,
        "resolve_desired_rows",
        lambda _task, *, ceiling: ResolvedRowSet((), ids, False),
    )
    monkeypatch.setattr(reconciler_module, "materialize_pending", lambda *a, **k: 0)
    return task


def _set_limit(task, limit):
    """As every edit of a task stores it (None removes the limit)."""
    update_task_configuration(task, {"weekly_spend_limit_usd": limit})


@pytest.mark.django_db
class TestSpendLimitRequeue:
    def test_raised_limit_requeues_cap_skipped_entries(self, capped):
        _set_limit(capped, Decimal("5.00"))
        result = reconcile(capped)
        assert result.requeued == 4
        assert _live(capped, status=EvalEntryStatus.PENDING).count() == 4
        assert _live(capped, skipped_reason__isnull=False).count() == 0

    def test_removed_limit_requeues_cap_skipped_entries(self, capped):
        _set_limit(capped, None)
        reconcile(capped)
        assert _live(capped, status=EvalEntryStatus.PENDING).count() == 4

    def test_a_continuous_task_without_a_limit_is_never_searched(
        self, capped, monkeypatch
    ):
        """It passes every 30 seconds, and the search reads all it ever skipped."""
        searched = []
        search = progress.rows_skipped_for
        monkeypatch.setattr(
            progress,
            "rows_skipped_for",
            lambda task, reasons: searched.append(reasons) or search(task, reasons),
        )
        EvalTask.objects.filter(id=capped.id).update(weekly_spend_limit_usd=None)
        reconcile(capped)
        assert searched == []
        # A historical task passes once a run, and asks then.
        EvalTask.objects.filter(id=capped.id).update(run_type=RunType.HISTORICAL)
        assert reconcile(capped).requeued == 4
        assert len(searched) == 1

    def test_removed_limit_requeues_entries_skipped_for_unknown_spend(self, capped):
        EvalTaskCost.objects.filter(task_id=capped.id).update(cost=None)
        _live(capped).update(skipped_reason=SPEND_UNKNOWN_REASON)
        # A raised limit cannot open the gate while a cost is unknown.
        _set_limit(capped, Decimal("5.00"))
        assert reconcile(capped).requeued == 0
        assert _live(capped, skipped_reason=SPEND_UNKNOWN_REASON).count() == 4
        _set_limit(capped, None)
        reconcile(capped)
        assert _live(capped, status=EvalEntryStatus.PENDING).count() == 4

    def test_a_new_week_requeues_cap_skipped_entries(self, capped):
        EvalTaskCost.objects.filter(task_id=capped.id).update(
            incurred_at=timezone.now() - timedelta(days=8)
        )
        assert reconcile(capped).requeued == 4
        assert _live(capped, status=EvalEntryStatus.PENDING).count() == 4

    def test_a_full_pass_requeues_only_rows_still_in_scope(self, capped, monkeypatch):
        ids = tuple(
            e.observation_span_id for e in _live(capped).order_by("observation_span_id")
        )
        monkeypatch.setattr(
            reconciler_module,
            "resolve_desired_rows",
            lambda _task, *, ceiling: ResolvedRowSet((), ids[:3], True),
        )
        _set_limit(capped, Decimal("5.00"))
        assert reconcile(capped).requeued == 3
        pending = _live(capped, status=EvalEntryStatus.PENDING)
        assert sorted(e.observation_span_id for e in pending) == sorted(ids[:3])

    def test_a_full_pass_after_the_limit_is_removed_drops_rows_out_of_scope(
        self, capped, monkeypatch
    ):
        ids = tuple(
            e.observation_span_id for e in _live(capped).order_by("observation_span_id")
        )
        monkeypatch.setattr(
            reconciler_module,
            "resolve_desired_rows",
            lambda _task, *, ceiling: ResolvedRowSet((), ids[:3], True),
        )
        _set_limit(capped, None)
        reconcile(capped)
        pending = _live(capped, status=EvalEntryStatus.PENDING)
        assert sorted(e.observation_span_id for e in pending) == sorted(ids[:3])

    def test_completed_entries_are_not_run_again(self, capped):
        paid = _live(capped).order_by("id").first()
        _live(capped, id=paid.id).update(
            status=EvalEntryStatus.COMPLETED, skipped_reason=None
        )
        _set_limit(capped, None)
        reconcile(capped)
        assert _live(capped, status=EvalEntryStatus.PENDING).count() == 3
        paid.refresh_from_db()
        assert paid.status == EvalEntryStatus.COMPLETED

    def test_limit_still_below_spend_keeps_entries_skipped(self, capped):
        _set_limit(capped, Decimal("1.20"))
        result = reconcile(capped)
        assert result.requeued == 0
        assert _live(capped, status=EvalEntryStatus.SKIPPED).count() == 4

    def test_other_skip_reasons_stay_skipped(self, capped):
        first = _live(capped).order_by("id").first()
        _live(capped, id=first.id).update(skipped_reason=OTHER_REASON)
        _set_limit(capped, Decimal("5.00"))
        reconcile(capped)
        assert _live(capped, status=EvalEntryStatus.PENDING).count() == 3
        kept = _live(capped, status=EvalEntryStatus.SKIPPED)
        assert [e.skipped_reason for e in kept] == [OTHER_REASON]

    def test_entries_of_a_removed_eval_stay_skipped(self, capped, custom_eval_config):
        capped.evals.remove(custom_eval_config)
        _set_limit(capped, None)
        reconcile(capped)
        assert _live(capped, status=EvalEntryStatus.PENDING).count() == 0
        assert _live(capped, skipped_reason=SPEND_REASON).count() == 4

    def test_rows_out_of_scope_stay_skipped(self, capped, monkeypatch):
        ids = tuple(
            e.observation_span_id for e in _live(capped).order_by("observation_span_id")
        )
        monkeypatch.setattr(
            reconciler_module,
            "resolve_desired_rows",
            lambda _task, *, ceiling: ResolvedRowSet(ids, ids[:2], True),
        )
        _set_limit(capped, Decimal("5.00"))
        reconcile(capped)
        pending = _live(capped, status=EvalEntryStatus.PENDING)
        assert sorted(e.observation_span_id for e in pending) == sorted(ids[:2])
        assert _live(capped, skipped_reason=SPEND_REASON).count() == 2
