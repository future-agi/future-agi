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
from tracer.services.eval_tasks.gates import (
    CONDITION_NOT_MET,
    SPEND_REASON,
    SPEND_UNKNOWN_REASON,
)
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


@pytest.fixture
def policy_capped(monkeypatch, settings, observation_span, custom_eval_config):
    """A closed 100% sampling-policy task with four spend-skipped entries whose
    units are all selected. ClickHouse is stubbed: discovery yields nothing and
    the point proof maps each requested span to its own unit."""
    from tracer.models.eval_sampling import EvalSamplingCohort, EvalSamplingMember
    from tracer.services.eval_tasks.sampling import pending, service

    settings.EVAL_SAMPLING_CLOSED_SETTLE_SECONDS = 0
    now = timezone.now()
    task = make_task(project=observation_span.project)
    task.evals.add(custom_eval_config)
    task.run_type = "historical"
    task.sampling_policy = {
        "version": 1,
        "sampling_unit": "span",
        "mode": "closed",
        "window": {
            "start": (now - timedelta(days=1)).isoformat(),
            "end": (now - timedelta(seconds=1)).isoformat(),
        },
        "default": {"target_n": 10},
    }
    task.save()
    policy, version = service.task_policy(task, now=now)
    cohort = EvalSamplingCohort.objects.create(
        task=task, policy_version=version, policy=policy, frozen_at=now, complete=True
    )
    spans = [make_fresh_span(observation_span) for _ in range(4)]
    for span in spans:
        make_row(
            span=span,
            cfg=custom_eval_config,
            task=task,
            status=EvalEntryStatus.SKIPPED,
            skipped_reason=SPEND_REASON,
            output_metadata={
                "_task_selection": {"sampling": {"policy_version": version}}
            },
        )
        EvalSamplingMember.objects.create(
            cohort=cohort,
            unit_key=service.unit_key(f"span:{span.id}"),
            unit_id=f"span:{span.id}",
            stratum="default",
            selected=True,
            inclusion_probability=1.0,
        )
    EvalTaskCost.objects.create(
        task_id=task.id,
        entry_id=uuid.uuid4(),
        billable_run_id=uuid.uuid4(),
        cost=Decimal("1.50"),
    )
    _set_limit(task, Decimal("1.00"))
    monkeypatch.setattr(service, "sampling_clock", lambda: now)
    monkeypatch.setattr(service, "stream_query", lambda *_: iter(()))
    proof = {"out": set(), "calls": []}

    def read_current_rows(_task, _policy, _version, ids, _now):
        proof["calls"].append(list(ids))
        return {i: f"span:{i}" for i in ids if i not in proof["out"]}

    monkeypatch.setattr(pending, "read_current_rows", read_current_rows)
    task.proof = proof
    task.cohort = cohort
    return task


@pytest.mark.django_db
class TestSpendLimitRequeuePolicy:
    def test_raised_limit_requeues_cap_skipped_entries(self, policy_capped):
        _set_limit(policy_capped, Decimal("5.00"))
        result = reconcile(policy_capped)
        assert (result.requeued, result.dropped) == (4, 0)
        assert _live(policy_capped, status=EvalEntryStatus.PENDING).count() == 4
        assert _live(policy_capped, skipped_reason__isnull=False).count() == 0

    def test_removed_limit_requeues_cap_skipped_entries(self, policy_capped):
        _set_limit(policy_capped, None)
        assert reconcile(policy_capped).requeued == 4
        assert _live(policy_capped, status=EvalEntryStatus.PENDING).count() == 4

    def test_a_new_week_requeues_cap_skipped_entries(self, policy_capped):
        EvalTaskCost.objects.filter(task_id=policy_capped.id).update(
            incurred_at=timezone.now() - timedelta(days=8)
        )
        assert reconcile(policy_capped).requeued == 4

    def test_limit_still_blocking_keeps_entries_skipped_without_reads(
        self, policy_capped
    ):
        assert reconcile(policy_capped).requeued == 0
        assert _live(policy_capped, skipped_reason=SPEND_REASON).count() == 4
        assert policy_capped.proof["calls"] == []

    def test_rows_the_run_condition_left_out_are_asked_again(self, policy_capped):
        """The limit still blocks, which says nothing about the run condition."""
        left_out = _live(policy_capped).order_by("id").first()
        _live(policy_capped, id=left_out.id).update(skipped_reason=CONDITION_NOT_MET)
        assert reconcile(policy_capped).requeued == 1
        pending = _live(policy_capped, status=EvalEntryStatus.PENDING)
        assert [e.id for e in pending] == [left_out.id]

    def test_other_skip_reasons_stay_skipped(self, policy_capped):
        first = _live(policy_capped).order_by("id").first()
        _live(policy_capped, id=first.id).update(skipped_reason=OTHER_REASON)
        _set_limit(policy_capped, None)
        assert reconcile(policy_capped).requeued == 3
        kept = _live(policy_capped, status=EvalEntryStatus.SKIPPED)
        assert [e.skipped_reason for e in kept] == [OTHER_REASON]

    def test_out_of_scope_entry_stays_skipped_and_is_not_read_again(
        self, policy_capped
    ):
        out = _live(policy_capped).order_by("id").first()
        policy_capped.proof["out"].add(out.observation_span_id)
        _set_limit(policy_capped, None)
        result = reconcile(policy_capped)
        assert (result.requeued, result.dropped) == (3, 0)
        out_before = EvalLogger.all_objects.get(pk=out.pk)
        assert out_before.status == EvalEntryStatus.SKIPPED
        assert out_before.skipped_reason == SPEND_REASON
        assert not out_before.deleted
        assert out_before.updated_at == out.updated_at

        policy_capped.proof["calls"].clear()
        second = reconcile(policy_capped)
        assert (second.requeued, second.dropped) == (0, 0)
        read = [i for call in policy_capped.proof["calls"] for i in call]
        assert out.observation_span_id not in read
        out_after = EvalLogger.all_objects.get(pk=out.pk)
        assert out_after.status == EvalEntryStatus.SKIPPED
        assert not out_after.deleted
        assert out_after.updated_at == out.updated_at

    def test_a_new_terminal_stamp_proves_a_marked_entry_again(self, policy_capped):
        out = _live(policy_capped).order_by("id").first()
        policy_capped.proof["out"].add(out.observation_span_id)
        _set_limit(policy_capped, None)
        reconcile(policy_capped)
        _live(policy_capped, id=out.id).update(
            updated_at=timezone.now() + timedelta(seconds=1)
        )
        policy_capped.proof["out"].clear()
        assert reconcile(policy_capped).requeued == 1
        assert _live(policy_capped, id=out.id).get().status == EvalEntryStatus.PENDING

    def test_a_new_policy_version_proves_a_marked_entry_again(self, policy_capped):
        from tracer.models.eval_sampling import EvalSamplingCohort, EvalSamplingMember
        from tracer.services.eval_tasks.sampling import service

        out = _live(policy_capped).order_by("id").first()
        policy_capped.proof["out"].add(out.observation_span_id)
        _set_limit(policy_capped, None)
        reconcile(policy_capped)
        marked = _live(policy_capped, id=out.id).get()
        assert marked.status == EvalEntryStatus.SKIPPED

        policy_capped.sampling_policy["default"]["target_n"] = 20
        policy_capped.save(update_fields=["sampling_policy"])
        policy, version = service.task_policy(
            policy_capped, now=service.sampling_clock()
        )
        assert version != policy_capped.cohort.policy_version
        cohort = EvalSamplingCohort.objects.create(
            task=policy_capped,
            policy_version=version,
            policy=policy,
            frozen_at=policy_capped.cohort.frozen_at,
            complete=True,
        )
        EvalSamplingMember.objects.create(
            cohort=cohort,
            unit_key=service.unit_key(f"span:{out.observation_span_id}"),
            unit_id=f"span:{out.observation_span_id}",
            stratum="default",
            selected=True,
            inclusion_probability=1.0,
        )
        policy_capped.proof["out"].clear()
        policy_capped.proof["calls"].clear()

        assert reconcile(policy_capped).requeued == 1
        read = [i for call in policy_capped.proof["calls"] for i in call]
        assert out.observation_span_id in read
        after = _live(policy_capped, id=out.id).get()
        assert after.status == EvalEntryStatus.PENDING
        assert after.skipped_reason is None

    def test_proof_is_paged(self, policy_capped, monkeypatch):
        from tracer.services.eval_tasks.sampling import pending

        monkeypatch.setattr(pending, "BATCH_SIZE", 2)
        _set_limit(policy_capped, None)
        assert reconcile(policy_capped).requeued == 4
        assert policy_capped.proof["calls"]
        assert all(len(call) <= 2 for call in policy_capped.proof["calls"])
