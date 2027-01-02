"""Tests for the reconciler — the single idempotent engine that makes a task's
live entries match its desired state (incl. edge cases)."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

import tracer.services.eval_tasks.reconciler as reconciler_module
import tracer.services.eval_tasks.run_entry as run_entry_module
from model_hub.management.commands import seed_system_evals as seeder
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import (
    EndUser,
    EvalEntryStatus,
    EvalLogger,
    ObservationSpan,
)
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.selectors.eval_tasks.row_resolver import ResolvedRowSet
from tracer.services.eval_tasks.entries import claim_pending_batch, soft_delete_live
from tracer.services.eval_tasks.reconciler import (
    _CONTINUOUS_CURSOR_OVERLAP,
    _advance_continuous_cursor,
    _apply_resolved,
    _continuous_requires_full_reclassification,
    _evals_revision,
    _requeue_and_drop,
    _task_revision,
    reconcile,
)
from tracer.tests._ch_seed import seed_ch_spans, seed_ch_trace_sessions


def _config(project, eval_template, name):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=eval_template,
        config={"threshold": 0.5},
        mapping={"input": "input"},
        filters={},
    )


def _task(
    project,
    *,
    evals=(),
    sampling_rate=100.0,
    run_type=RunType.HISTORICAL,
    spans_limit=1_000_000,
    filters=None,
    row_type=RowType.SPANS,
):
    task = EvalTask.objects.create(
        project=project,
        name="rec-task",
        filters=filters or {},
        sampling_rate=sampling_rate,
        spans_limit=spans_limit,
        run_type=run_type,
        status=EvalTaskStatus.PENDING,
        row_type=row_type,
    )
    for cfg in evals:
        task.evals.add(cfg)
    return task


def _make_spans(project, n, *, observation_type="llm", prefix="s"):
    # Stamp a moment in the past so the seeded span's start_time is strictly
    # before the desired-row query's now() upper bound — otherwise a span
    # created in the same second as the reconcile (as these tests do) is
    # excluded by ``start_time < end_date`` and never materializes.
    seeded_at = timezone.now() - timedelta(minutes=1)
    spans = []
    for i in range(n):
        trace = Trace.objects.create(project=project, name=f"tr-{prefix}-{i}")
        span = ObservationSpan.objects.create(
            id=f"{prefix}-{i}-{uuid.uuid4().hex[:8]}",
            project=project,
            trace=trace,
            name=f"sp-{prefix}-{i}",
            observation_type=observation_type,
        )
        ObservationSpan.objects.filter(id=span.id).update(created_at=seeded_at)
        span.refresh_from_db()
        spans.append(span)
    seed_ch_spans(spans, version_from_created_at=True)
    return spans


def _make_spans_at(project, n, created_at, *, prefix="t"):
    """Like ``_make_spans`` but stamps each span's ``created_at`` (the column the
    continuous forward floor filters on) before seeding CH."""
    spans = []
    for i in range(n):
        trace = Trace.objects.create(project=project, name=f"tr-{prefix}-{i}")
        span = ObservationSpan.objects.create(
            id=f"{prefix}-{i}-{uuid.uuid4().hex[:8]}",
            project=project,
            trace=trace,
            name=f"sp-{prefix}-{i}",
            observation_type="llm",
        )
        ObservationSpan.objects.filter(id=span.id).update(created_at=created_at)
        span.refresh_from_db()
        spans.append(span)
    seed_ch_spans(spans, version_from_created_at=True)
    return spans


def _make_span_with_gap(
    project,
    *,
    start_time,
    created_at,
    observation_type="llm",
    session=None,
    end_user=None,
    prefix="gap",
):
    """Seed ONE root span with an explicit ``start_time`` != ``created_at`` gap
    (ingestion lag) — both set, unlike ``_make_spans_at``. ``observation_type=
    "conversation"`` yields a voiceCalls row; pass ``session`` for a sessions row."""
    trace = Trace.objects.create(project=project, name=f"tr-{prefix}", session=session)
    span = ObservationSpan.objects.create(
        id=f"{prefix}-{uuid.uuid4().hex[:8]}",
        project=project,
        trace=trace,
        name=f"sp-{prefix}",
        observation_type=observation_type,
        parent_span_id=None,
        start_time=start_time,
        end_user=end_user,
    )
    ObservationSpan.objects.filter(id=span.id).update(created_at=created_at)
    span.refresh_from_db()
    seed_ch_spans([span], version_from_created_at=True)
    return span


def _live(task, **f):
    return EvalLogger.objects.filter(eval_task_id=str(task.id), **f)


def _mark(task, status, **f):
    return _live(task, **f).update(status=status)


def _target_type(usage_event):
    return (getattr(usage_event, "properties", None) or {}).get("target_type")


_END_USER_COLUMNS = [
    "project_id",
    "end_user_id",
    "organization_id",
    "user_id",
    "user_id_type",
    "first_seen",
    "version",
    "is_deleted",
]


def _seed_ch_end_users(project, users, *, version):
    """The curated user rows a User ID filter is resolved against, written as
    ingestion writes them: ``users`` maps each label to its ``EndUser``."""
    from tracer.tests._ch_seed import _get_ch_client

    client = _get_ch_client()
    try:
        client.insert(
            "end_users",
            [
                (
                    project.id,
                    user.id,
                    project.organization_id,
                    label,
                    "email",
                    version - timedelta(days=1),
                    version,
                    0,
                )
                for label, user in users.items()
            ],
            column_names=_END_USER_COLUMNS,
        )
    finally:
        client.close()


def _user_filter(op, value=None):
    config = {"col_type": "SYSTEM_METRIC", "filter_type": "text", "filter_op": op}
    if value is not None:
        config["filter_value"] = value
    return {"column_id": "user_id", "filter_config": config}


def _users(project, *labels):
    return {
        label: EndUser.objects.create(
            organization=project.organization,
            workspace=project.workspace,
            project=project,
            user_id=label,
            user_id_type="email",
        )
        for label in labels
    }


def _user_session_task(project, config, filters, *, cursor):
    task = _task(
        project,
        evals=[config],
        run_type=RunType.CONTINUOUS,
        row_type=RowType.SESSIONS,
        filters={"filters": filters},
    )
    EvalTask.objects.filter(id=task.id).update(
        start_time=cursor - timedelta(minutes=50), continuous_cursor=cursor
    )
    task.refresh_from_db()
    return task


def _user_session(project, user, name, now):
    """A session of ``user`` whose one turn arrived eight minutes before ``now``."""
    session = TraceSession.objects.create(project=project, name=name)
    _make_span_with_gap(
        project,
        start_time=now - timedelta(minutes=9),
        created_at=now - timedelta(minutes=8),
        session=session,
        end_user=user,
        prefix=f"user-{name}",
    )
    return session


def _live_sessions(task, **f):
    ids = _live(task, **f).values_list("trace_session_id", flat=True)
    return {str(value) for value in ids}


def _watch_user_lookups(monkeypatch):
    """Every curated user read a pass makes, and every one-label lookup."""
    from tracer.services.clickhouse.v2 import end_user_dict_reader
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    reads, per_label = [], []
    execute = V2AnalyticsQueryService.execute_ch_query
    one_label = end_user_dict_reader.resolve_end_user_ids_by_user_id

    def watched_execute(self, query, *args, **kwargs):
        if "FROM end_users FINAL" in query:
            reads.append(query)
        return execute(self, query, *args, **kwargs)

    def watched_one_label(*args, **kwargs):
        per_label.append(args)
        return one_label(*args, **kwargs)

    monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", watched_execute)
    monkeypatch.setattr(
        end_user_dict_reader, "resolve_end_user_ids_by_user_id", watched_one_label
    )
    return reads, per_label


@pytest.mark.unit
def test_reconcile_reuses_frozen_ceiling_for_requeue(monkeypatch):
    frozen = timezone.now()
    proven = frozen - timedelta(minutes=20)
    task = object()
    observed: dict[str, object] = {}

    monkeypatch.setattr(reconciler_module.timezone, "now", lambda: frozen)
    monkeypatch.setattr(reconciler_module, "_live_count", lambda _task: 0)

    def fake_resolve(_task, *, ceiling):
        observed["resolve"] = ceiling
        return ResolvedRowSet((), (), False, covered_through=proven)

    monkeypatch.setattr(
        reconciler_module,
        "resolve_desired_rows",
        fake_resolve,
    )
    monkeypatch.setattr(
        reconciler_module,
        "materialize_pending",
        lambda _task, row_ids: observed.setdefault("materialize", row_ids),
    )
    monkeypatch.setattr(
        reconciler_module,
        "_advance_continuous_cursor",
        lambda _task, now: observed.setdefault("cursor", now),
    )

    reconciler_module.reconcile(task)

    assert observed == {
        "resolve": frozen,
        "materialize": (),
        "cursor": proven,
    }


@pytest.mark.integration
@pytest.mark.django_db
class TestCreateAndIdempotency:
    def test_create_when_empty(self, project, custom_eval_config):
        _make_spans(project, 5)
        task = _task(project, evals=[custom_eval_config])
        result = reconcile(task)
        assert result.created == 5
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 5

    def test_idempotent(self, project, custom_eval_config):
        _make_spans(project, 5)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        result = reconcile(task)
        assert result.created == 0
        assert result.requeued == 0
        assert result.dropped == 0
        assert _live(task).count() == 5


@pytest.mark.integration
@pytest.mark.django_db
class TestLastRun:
    def test_creating_pass_stamps_last_run(self, project, custom_eval_config):
        _make_spans(project, 3)
        task = _task(project, evals=[custom_eval_config])
        assert task.last_run is None
        t0 = timezone.now()

        assert reconcile(task).created == 3

        task.refresh_from_db()
        assert t0 <= task.last_run <= timezone.now()

    def test_no_op_pass_leaves_last_run_unchanged(self, project, custom_eval_config):
        _make_spans(project, 3)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        old = timezone.now() - timedelta(days=1)
        EvalTask.objects.filter(id=task.id).update(last_run=old)

        assert reconcile(task).created == 0

        task.refresh_from_db()
        assert task.last_run == old

    def test_requeue_only_pass_stamps_last_run(self, project, custom_eval_config):
        _make_spans(project, 3)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        old = timezone.now() - timedelta(days=1)
        EvalTask.objects.filter(id=task.id).update(last_run=old)
        # Edit the eval -> hash changes -> completed entries are requeued.
        custom_eval_config.config = {"threshold": 0.9}
        custom_eval_config.save()
        t0 = timezone.now()

        result = reconcile(task)

        assert (result.created, result.requeued) == (0, 3)
        task.refresh_from_db()
        assert t0 <= task.last_run <= timezone.now()

    def test_last_run_bump_does_not_change_revision(self, project, custom_eval_config):
        _make_spans(project, 3)
        task = _task(project, evals=[custom_eval_config])
        task.refresh_from_db()
        revision = _task_revision(task)

        reconcile(task)

        task.refresh_from_db()
        assert task.last_run is not None
        assert _task_revision(task) == revision
        # A follow-up pass sees the stamped row and must not trip the fence.
        reconcile(task)


@pytest.mark.integration
@pytest.mark.django_db
class TestEvalChanges:
    def test_add_eval_creates_new_pairs(
        self, project, eval_template, custom_eval_config
    ):
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        task.evals.add(_config(project, eval_template, "eval-2"))
        result = reconcile(task)
        assert result.created == 4
        assert _live(task).count() == 8

    def test_remove_eval_drops_pending_keeps_completed(
        self, project, eval_template, custom_eval_config
    ):
        _make_spans(project, 4)
        e2 = _config(project, eval_template, "eval-2")
        task = _task(project, evals=[custom_eval_config, e2])
        reconcile(task)
        # Mark e2's entries completed, then remove e2.
        _mark(task, EvalEntryStatus.COMPLETED, custom_eval_config=e2)
        task.evals.remove(e2)
        reconcile(task)
        # e2 completed rows kept (paid); e2 had no pending left to drop.
        assert _live(task, custom_eval_config=e2).count() == 4
        assert _live(task, custom_eval_config=custom_eval_config).count() == 4

    def test_remove_eval_drops_its_pending(
        self, project, eval_template, custom_eval_config
    ):
        _make_spans(project, 4)
        e2 = _config(project, eval_template, "eval-2")
        task = _task(project, evals=[custom_eval_config, e2])
        reconcile(task)  # all pending
        task.evals.remove(e2)
        reconcile(task)
        assert _live(task, custom_eval_config=e2).count() == 0  # pending dropped
        assert _live(task, custom_eval_config=custom_eval_config).count() == 4

    def test_edit_config_requeues_completed(self, project, custom_eval_config):
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        # Edit the eval -> hash changes -> completed entries are stale.
        custom_eval_config.config = {"threshold": 0.9}
        custom_eval_config.save()
        result = reconcile(task)
        assert result.requeued == 4
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 4
        assert _live(task, status=EvalEntryStatus.COMPLETED).count() == 0

    def test_completed_with_matching_hash_left_untouched(
        self, project, custom_eval_config
    ):
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        result = reconcile(task)  # no config change
        assert result.requeued == 0
        assert _live(task, status=EvalEntryStatus.COMPLETED).count() == 4

    def test_empty_config_hash_treated_as_not_stale(self, project, custom_eval_config):
        # Transient-window guard: legacy completed rows not yet backfilled
        # (config_hash empty) must NOT be re-run, even though "" != current hash.
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        _live(task).update(config_hash=None)  # simulate pre-backfill legacy rows
        result = reconcile(task)
        assert result.requeued == 0
        assert _live(task, status=EvalEntryStatus.COMPLETED).count() == 4

    def test_errored_entries_not_requeued_when_config_unchanged(
        self, project, custom_eval_config
    ):
        # A terminal error under the *current* config is a converged result:
        # re-running it every pass cannot change the outcome (and on a
        # continuous task it would loop forever, re-downloading media).
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.ERRORED)
        result = reconcile(task)
        assert result.requeued == 0
        assert _live(task, status=EvalEntryStatus.ERRORED).count() == 4

    def test_skipped_entries_not_requeued_when_config_unchanged(
        self, project, custom_eval_config
    ):
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.SKIPPED)
        result = reconcile(task)
        assert result.requeued == 0
        assert _live(task, status=EvalEntryStatus.SKIPPED).count() == 4

    def test_errored_and_skipped_entries_requeued_when_config_hash_stale(
        self, project, custom_eval_config
    ):
        # An eval edit (hash changes) is the signal to give failures another go.
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.ERRORED)
        _live(task).update(config_hash="stale-hash")
        result = reconcile(task)
        assert result.requeued == 4
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 4

    def test_requeue_clears_the_previous_runs_error_message(
        self, project, custom_eval_config
    ):
        """A requeue already cleared ``error`` and ``skipped_reason`` but kept
        ``error_message``, so a pending entry carried a message from a run that
        no longer exists. That residue is what made requeued production rows
        readable as fresh inserts, and it is what a user sees on a row that has
        not run yet."""
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _live(task).update(
            status=EvalEntryStatus.ERRORED,
            error=True,
            error_message="Error during evaluation: boom",
            config_hash="stale-hash",
        )

        assert reconcile(task).requeued == 4

        pending = _live(task, status=EvalEntryStatus.PENDING)
        assert pending.count() == 4
        assert list(pending.values_list("error_message", flat=True)) == [None] * 4

    def test_skipped_entry_requeued_when_its_row_changed_in_delta_pass(
        self, project, custom_eval_config
    ):
        # A continuous delta names the rows in the arrival window (candidates).
        # Candidacy alone is not proof of change — the entry must also have
        # terminalized *before* the window floor, which places the row's change
        # version after the state the entry was evaluated against. Here the
        # skipped entry is stamped before the floor, so it gets exactly one more
        # attempt; the other two, stamped after the floor, stay put.
        t = timezone.now()
        spans = _make_spans(project, 3)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.SKIPPED)
        floor = t - timedelta(minutes=5)
        EvalTask.objects.filter(id=task.id).update(
            run_type=RunType.CONTINUOUS, continuous_cursor=floor
        )
        task.refresh_from_db()
        changed = spans[0].id
        # Stale stamp = terminalized before the floor; fresh = after it.
        _live(task, observation_span_id=changed).update(
            updated_at=floor - timedelta(minutes=1)
        )
        _live(task).exclude(observation_span_id=changed).update(
            updated_at=floor + timedelta(minutes=1)
        )
        requeued, dropped = _requeue_and_drop(
            task,
            resolved=ResolvedRowSet(
                # All three are candidates: the overlap re-reads them all.
                candidate_ids=tuple(s.id for s in spans),
                matched_ids=tuple(s.id for s in spans),
                full_state=False,
            ),
        )
        assert (requeued, dropped) == (1, 0)
        assert list(
            _live(task, status=EvalEntryStatus.PENDING).values_list(
                "observation_span_id", flat=True
            )
        ) == [changed]

    def test_unchanged_candidate_stays_terminal_across_consecutive_polls(
        self, project, custom_eval_config
    ):
        # Regression for the overlap re-read. The cursor is parked an overlap
        # behind the ceiling, so a row that arrived inside that window is a
        # candidate on *every* poll while it ages out — candidacy alone would
        # re-run an errored entry (and re-download its media) on each one.
        # Consecutive delta passes over the same unchanged candidates must
        # requeue nothing, even as the floor advances underneath them.
        t = timezone.now()
        spans = _make_spans(project, 3)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.ERRORED)
        EvalTask.objects.filter(id=task.id).update(
            run_type=RunType.CONTINUOUS,
            # A task older than the overlap, so the start floor does not clamp
            # the parked cursor (see _advance_continuous_cursor).
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - _CONTINUOUS_CURSOR_OVERLAP,
        )
        task.refresh_from_db()
        # The entries terminalized just now — after the parked floor, as they
        # always are while their row is still inside the overlap.
        _live(task).update(updated_at=t)
        delta = ResolvedRowSet(
            candidate_ids=tuple(s.id for s in spans),
            matched_ids=tuple(s.id for s in spans),
            full_state=False,
        )

        # Three polls a minute apart: the floor walks forward each time and
        # stays behind the terminal stamps, so nothing is re-run.
        for minute in range(1, 4):
            assert _requeue_and_drop(task, resolved=delta) == (0, 0)
            _advance_continuous_cursor(task, t + timedelta(minutes=minute))
            task.refresh_from_db()

        assert _live(task, status=EvalEntryStatus.ERRORED).count() == 3
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 0

    def test_errored_entry_retried_once_when_floor_passes_its_terminal_stamp(
        self, project, custom_eval_config
    ):
        # The other half of the watermark: converged does not mean frozen. Once
        # the floor has moved past the entry's terminal stamp, a row that is
        # still a candidate must have changed after the entry ran, so it earns
        # exactly one retry — and its new stamp closes the window again.
        t = timezone.now()
        spans = _make_spans(project, 2)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.ERRORED)
        EvalTask.objects.filter(id=task.id).update(
            run_type=RunType.CONTINUOUS,
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=10),
        )
        task.refresh_from_db()
        stamped_at = t - timedelta(minutes=8)
        _live(task).update(updated_at=stamped_at)
        changed = spans[0].id
        delta = ResolvedRowSet(
            # Only one row is still in the arrival/change window.
            candidate_ids=(changed,),
            matched_ids=tuple(s.id for s in spans),
            full_state=False,
        )

        # Floor now sits after the terminal stamp -> the candidate changed.
        EvalTask.objects.filter(id=task.id).update(
            continuous_cursor=t - timedelta(minutes=5)
        )
        task.refresh_from_db()
        assert _requeue_and_drop(task, resolved=delta) == (1, 0)
        assert list(
            _live(task, status=EvalEntryStatus.PENDING).values_list(
                "observation_span_id", flat=True
            )
        ) == [changed]

        # The retry runs and re-stamps the entry (what mark_terminal does);
        # the same candidate must not fire again on the next poll.
        _live(task, observation_span_id=changed).update(
            status=EvalEntryStatus.ERRORED, updated_at=t
        )
        assert _requeue_and_drop(task, resolved=delta) == (0, 0)


@pytest.mark.integration
@pytest.mark.django_db
class TestContinuousReclassification:
    """A cursor-less full pass is expensive (whole history) and re-queues every
    in-scope stale entry, so it must run once per eval-config revision, not on
    every poll. The trigger is the persisted revision marker, never the entry
    table: legacy NULL hashes and out-of-scope completed rows carrying an old
    hash can never be re-stamped and used to latch the trigger permanently."""

    def _continuous_task(self, project, custom_eval_config, *, stamped=False):
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        fields = {"continuous_cursor": task.created_at}
        if stamped:
            fields["reclassified_evals_revision"] = _evals_revision(task)
        EvalTask.objects.filter(id=task.id).update(**fields)
        task.refresh_from_db()
        return task

    def test_unstamped_task_adopts_current_revision_as_baseline(
        self, project, custom_eval_config
    ):
        # Rollout / first-cursor case: nothing is known to have changed, so no
        # surprise full pass (which would re-admit pre-cursor history); the
        # current eval set becomes the baseline the next edit is compared to.
        task = self._continuous_task(project, custom_eval_config)
        assert task.reclassified_evals_revision is None
        assert _continuous_requires_full_reclassification(task) is False
        task.refresh_from_db()
        assert task.reclassified_evals_revision == _evals_revision(task)

    def test_stamped_revision_suppresses_full_pass_despite_stale_rows(
        self, project, custom_eval_config
    ):
        task = self._continuous_task(project, custom_eval_config, stamped=True)
        for config_hash in (None, "stale-hash"):
            EvalLogger.objects.create(
                eval_task_id=str(task.id),
                custom_eval_config=custom_eval_config,
                observation_span_id=uuid.uuid4().hex,
                trace_id=uuid.uuid4(),
                status=EvalEntryStatus.COMPLETED,
                config_hash=config_hash,
            )
        assert _continuous_requires_full_reclassification(task) is False

    def test_eval_config_edit_changes_revision_and_forces_full_pass(
        self, project, custom_eval_config
    ):
        task = self._continuous_task(project, custom_eval_config, stamped=True)
        assert not _live(task).exists()
        assert _continuous_requires_full_reclassification(task) is False
        CustomEvalConfig.objects.filter(id=custom_eval_config.id).update(
            config={"threshold": 0.9}
        )
        task.refresh_from_db()
        assert _continuous_requires_full_reclassification(task) is True

    def test_full_state_pass_stamps_revision_but_delta_does_not(
        self, project, custom_eval_config
    ):
        task = self._continuous_task(project, custom_eval_config)
        now = timezone.now()
        _apply_resolved(task, resolved=ResolvedRowSet((), (), False), now=now)
        task.refresh_from_db()
        assert task.reclassified_evals_revision is None
        _apply_resolved(task, resolved=ResolvedRowSet((), (), True), now=now)
        task.refresh_from_db()
        assert task.reclassified_evals_revision == _evals_revision(task)


@pytest.mark.integration
@pytest.mark.django_db
class TestBuiltInTemplateRefresh:
    """An upgrade rewrites the built-in templates in place. Nobody edited the
    tasks that use them, so none may re-run, and re-bill, its history, on a
    poll, on Resume or on the edit of another eval; an edit its owner did make
    still does."""

    @pytest.fixture
    def seed(self, monkeypatch, settings):
        # The seeder keeps its version in the cache; do not touch the shared one.
        settings.CACHES = {
            **settings.CACHES,
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": __name__,
            },
        }

        def _seed(criteria):
            definition = {
                "eval_id": 900101,
                "name": "refreshed_built_in",
                "criteria": criteria,
                "config": {"output": "Pass/Fail"},
            }
            monkeypatch.setattr(seeder, "load_yaml_evals", lambda: [definition])
            seeder.seed_evals(force=True)
            return EvalTemplate.no_workspace_objects.get(eval_id=900101)

        return _seed

    def _composite_of(self, project, child):
        parent = EvalTemplate.objects.create(
            name="Composite Over Built-in",
            organization=project.organization,
            workspace=project.workspace,
            template_type="composite",
            config={},
        )
        CompositeEvalChild.objects.create(parent=parent, child=child, order=0)
        return parent

    def _completed_task(self, project, template):
        """A task whose three results are older than the cursor overlap."""
        start = timezone.now() - timedelta(hours=1)
        _make_spans_at(project, 3, start + timedelta(minutes=5))
        config = _config(project, template, "built-in")
        task = _task(project, evals=[config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(start_time=start)
        assert reconcile(task).created == 3
        _mark(task, EvalEntryStatus.COMPLETED)
        task.refresh_from_db()
        assert task.reclassified_evals_revision == _evals_revision(task)
        return task, config

    @pytest.mark.parametrize("nested", [False, True], ids=["direct", "composite"])
    def test_refresh_does_not_rerun_completed_history(self, project, seed, nested):
        template = seed("first prompt")
        if nested:
            template = self._composite_of(project, template)
        task, _ = self._completed_task(project, template)
        before = task.reclassified_evals_revision

        seed("second prompt")

        task.refresh_from_db()
        assert task.reclassified_evals_revision != before
        assert task.reclassified_evals_revision == _evals_revision(task)
        result = reconcile(task)
        assert (result.created, result.requeued) == (0, 0)
        assert _live(task, status=EvalEntryStatus.COMPLETED).count() == 3

    @pytest.mark.parametrize("edited", ["before_refresh", "after_refresh"])
    def test_an_edit_made_while_paused_still_gets_its_full_pass(
        self, project, seed, edited
    ):
        task, config = self._completed_task(project, seed("first prompt"))
        EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.PAUSED)
        edit = CustomEvalConfig.objects.filter(id=config.id)

        if edited == "before_refresh":
            edit.update(config={"threshold": 0.9})
        seed("second prompt")
        if edited == "after_refresh":
            edit.update(config={"threshold": 0.9})

        EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.RUNNING)
        assert reconcile(task).requeued == 3
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 3

    def test_an_edit_saved_during_the_refresh_still_gets_its_full_pass(
        self, project, seed
    ):
        template = seed("first prompt")
        task, config = self._completed_task(project, template)

        refresh = reconciler_module.carry_revisions_over_template_refresh
        with refresh([template.id]):
            EvalTemplate.no_workspace_objects.filter(id=template.id).update(
                criteria="second prompt"
            )
            CustomEvalConfig.objects.filter(id=config.id).update(
                config={"threshold": 0.9}
            )

        assert reconcile(task).requeued == 3

    @pytest.mark.parametrize("nested", [False, True], ids=["direct", "composite"])
    def test_resuming_a_historical_task_keeps_its_finished_results(
        self, project, seed, nested
    ):
        template = seed("first prompt")
        if nested:
            template = self._composite_of(project, template)
        _make_spans(project, 3)
        config = _config(project, template, "built-in")
        task = _task(project, evals=[config])
        assert reconcile(task).created == 3
        finished = list(_live(task).values_list("id", flat=True)[:2])
        _mark(task, EvalEntryStatus.COMPLETED, id__in=finished)
        [first_hash] = set(_live(task).values_list("config_hash", flat=True))
        EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.PAUSED)

        # Two upgrades while it is paused.
        seed("second prompt")
        seed("third prompt")

        EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.RUNNING)
        reconcile(task)
        kept = _live(task, status=EvalEntryStatus.COMPLETED)
        assert set(kept.values_list("id", flat=True)) == set(finished)
        # Each result still names the definition that produced it.
        assert set(kept.values_list("config_hash", flat=True)) == {first_hash}
        # The unfinished row runs, under the current definition.
        [pending] = _live(task, status=EvalEntryStatus.PENDING)
        assert pending.config_hash != first_hash

        # An edit of the evaluator itself still runs every row again.
        CustomEvalConfig.objects.filter(id=config.id).update(config={"threshold": 0.9})
        reconcile(task)
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 3

    def test_results_from_before_an_edit_stay_out_of_date(self, project, seed):
        """The edit came between two upgrades and no pass has covered it: the
        second upgrade must not bring the results from before it back."""
        _make_spans(project, 3)
        config = _config(project, seed("first prompt"), "built-in")
        task = _task(project, evals=[config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)

        seed("second prompt")
        CustomEvalConfig.objects.filter(id=config.id).update(config={"threshold": 0.9})
        seed("third prompt")

        assert reconcile(task).requeued == 3

    def test_editing_another_eval_reruns_only_that_eval(self, project, seed):
        task, built_in = self._completed_task(project, seed("first prompt"))
        own_template = EvalTemplate.objects.create(
            name="Own Evaluator",
            organization=project.organization,
            workspace=project.workspace,
            config={},
        )
        own = _config(project, own_template, "own")
        task.evals.add(own)
        assert reconcile(task).created == 3
        _mark(task, EvalEntryStatus.COMPLETED)

        seed("second prompt")
        CustomEvalConfig.objects.filter(id=own.id).update(config={"threshold": 0.9})

        assert reconcile(task).requeued == 3
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 3
        assert _live(
            task, custom_eval_config=own, status=EvalEntryStatus.PENDING
        ).exists()
        assert (
            _live(
                task, custom_eval_config=built_in, status=EvalEntryStatus.COMPLETED
            ).count()
            == 3
        )

    def test_details_an_api_client_stored_are_kept(self, project, seed):
        config = _config(project, seed("first prompt"), "built-in")
        named, listed = (_task(project, evals=[config]) for _ in range(2))
        EvalTask.objects.filter(id=named.id).update(evals_details={"mine": 1})
        EvalTask.objects.filter(id=listed.id).update(evals_details=["mine"])

        seed("second prompt")

        named.refresh_from_db()
        listed.refresh_from_db()
        assert named.evals_details["mine"] == 1
        assert str(config.id) in named.evals_details["refreshed_hashes"]
        assert listed.evals_details == ["mine"]

    @pytest.mark.parametrize("per_eval", [False, True], ids=["whole", "per_eval"])
    @pytest.mark.parametrize("stored", [None, "x", 3, [None], [["x"]], {"x": 1}])
    def test_a_malformed_record_stops_neither_the_refresh_nor_a_pass(
        self, project, seed, stored, per_eval
    ):
        """An API client can write the field, and one task's value must not
        fail the refresh for everyone."""
        _make_spans(project, 1)
        config = _config(project, seed("first prompt"), "built-in")
        task = _task(project, evals=[config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        malformed = {
            "refreshed_hashes": {str(config.id): stored} if per_eval else stored
        }
        EvalTask.objects.filter(id=task.id).update(evals_details=malformed)
        assert reconcile(task).requeued == 0

        seed("second prompt")

        assert reconcile(task).requeued == 0
        task.refresh_from_db()
        assert len(task.evals_details["refreshed_hashes"][str(config.id)]) == 2

    def test_an_unstamped_task_is_left_unstamped(self, project, seed):
        config = _config(project, seed("first prompt"), "built-in")
        task = _task(project, evals=[config], run_type=RunType.CONTINUOUS)

        seed("second prompt")

        task.refresh_from_db()
        assert task.reclassified_evals_revision is None


@pytest.mark.integration
@pytest.mark.django_db
class TestScopeChange:
    def test_scope_shrink_drops_pending_keeps_completed(
        self, project, custom_eval_config
    ):
        _make_spans(project, 40)
        task = _task(project, evals=[custom_eval_config], sampling_rate=100.0)
        reconcile(task)  # 40 pending
        # Mark 10 completed, then shrink scope.
        ids = list(_live(task).values_list("id", flat=True)[:10])
        EvalLogger.objects.filter(id__in=ids).update(status=EvalEntryStatus.COMPLETED)
        task.sampling_rate = 25.0
        task.save()
        reconcile(task)
        # No completed entry was ever dropped (paid data kept).
        assert (
            EvalLogger.all_objects.filter(
                eval_task_id=str(task.id),
                status=EvalEntryStatus.COMPLETED,
                deleted=True,
            ).count()
            == 0
        )
        # Some out-of-scope pending were dropped.
        assert (
            EvalLogger.all_objects.filter(
                eval_task_id=str(task.id), status=EvalEntryStatus.PENDING, deleted=True
            ).count()
            > 0
        )

    def test_zero_rows_creates_nothing(self, project, custom_eval_config):
        task = _task(project, evals=[custom_eval_config])  # no spans seeded
        result = reconcile(task)
        assert result.created == 0
        assert _live(task).count() == 0


@pytest.mark.integration
@pytest.mark.django_db
class TestLifecycleFlows:
    """Lifecycle flows the reconciler is responsible for. (The option table / which
    buttons, immutable validation, continuous->historical window requirement,
    continuous_cursor, and the forward tail are PR 9 / PR 6 concerns.)"""

    def test_delete_and_rerun_recreates_fresh(self, project, custom_eval_config):
        # Delete & rerun = wipe live entries, then reconcile.
        _make_spans(project, 4)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        soft_delete_live(task)
        result = reconcile(task)
        assert result.created == 4
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 4
        # The wiped completed rows are gone (soft-deleted), replaced by fresh pending.
        assert (
            EvalLogger.all_objects.filter(
                eval_task_id=str(task.id),
                status=EvalEntryStatus.COMPLETED,
                deleted=True,
            ).count()
            == 4
        )

    def test_both_evals_and_rows_change_handled_in_one_pass(
        self, project, eval_template, custom_eval_config
    ):
        # Case 3: the reconcile engine handles both axes at once.
        _make_spans(project, 40)
        task = _task(project, evals=[custom_eval_config], sampling_rate=100.0)
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        e2 = _config(project, eval_template, "eval-2")
        task.evals.add(e2)  # evals change
        task.sampling_rate = 50.0  # rows change
        task.save()
        reconcile(task)
        # New eval got entries for the in-scope (rate-50) rows.
        in_scope_e2 = _live(
            task, custom_eval_config=e2, status=EvalEntryStatus.PENDING
        ).count()
        assert 0 < in_scope_e2 < 40
        # No completed result was ever dropped (paid data kept across both axes).
        assert (
            EvalLogger.all_objects.filter(
                eval_task_id=str(task.id),
                custom_eval_config=custom_eval_config,
                status=EvalEntryStatus.COMPLETED,
                deleted=True,
            ).count()
            == 0
        )

    def test_limit_shrink_drops_out_of_scope_pending(self, project, custom_eval_config):
        # Rows change via row limit.
        _make_spans(project, 20)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        task.spans_limit = 5
        task.save()
        reconcile(task)
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 5

    def test_filter_change_drops_out_of_scope_pending(
        self, project, custom_eval_config
    ):
        # Rows change via filters.
        _make_spans(project, 5, observation_type="llm", prefix="llm")
        _make_spans(project, 5, observation_type="tool", prefix="tool")
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        assert _live(task).count() == 10
        task.filters = {"observation_type": ["llm"]}
        task.save()
        reconcile(task)
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 5

    def test_scope_regrow_reuses_completed_without_duplication(
        self, project, custom_eval_config
    ):
        # Out-of-scope completed are kept and reused on regrow.
        _make_spans(project, 40)
        task = _task(project, evals=[custom_eval_config], sampling_rate=100.0)
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        task.sampling_rate = 25.0  # shrink — completed kept (never dropped)
        task.save()
        reconcile(task)
        task.sampling_rate = 100.0  # regrow — kept completed back in scope
        task.save()
        result = reconcile(task)
        # Reused, not recreated: no new rows, no duplicates, all still completed.
        assert result.created == 0
        assert _live(task).count() == 40
        assert _live(task, status=EvalEntryStatus.COMPLETED).count() == 40

    def test_continuous_task_materializes_and_is_idempotent(
        self, project, custom_eval_config
    ):
        # Continuous reconcile materializes the matching slice (no limit). The
        # spans land after the task's start, so the forward floor keeps them in.
        start = timezone.now() - timedelta(hours=1)
        _make_spans_at(project, 5, start + timedelta(minutes=5))
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(start_time=start)
        task.refresh_from_db()
        reconcile(task)
        assert _live(task, status=EvalEntryStatus.PENDING).count() == 5
        result = reconcile(task)
        assert result.created == 0  # idempotent

    def test_continuous_excludes_rows_created_before_start(
        self, project, custom_eval_config
    ):
        # A continuous task starts from its own start point forward: rows that
        # pre-date it are never backfilled, only rows that arrive after.
        start = timezone.now() - timedelta(hours=1)
        old = _make_spans_at(project, 2, start - timedelta(hours=2), prefix="old")
        new = _make_spans_at(project, 3, start + timedelta(minutes=5), prefix="new")
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(start_time=start)
        task.refresh_from_db()

        reconcile(task)

        materialized = set(_live(task).values_list("observation_span_id", flat=True))
        assert {s.id for s in new} <= materialized
        assert not ({s.id for s in old} & materialized)

    def test_continuous_reconcile_advances_cursor(self, project, custom_eval_config):
        # A task older than the overlap parks its watermark just behind now() so
        # the next pass scans only the new tail instead of the whole history.
        start = timezone.now() - timedelta(hours=1)
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(start_time=start)
        task.refresh_from_db()
        assert task.continuous_cursor is None

        reconcile(task)

        task.refresh_from_db()
        assert task.continuous_cursor is not None
        # Advanced forward (well past the hour-old start), but still behind now.
        assert start < task.continuous_cursor < timezone.now()

    def test_continuous_cursor_never_regresses_before_start(
        self, project, custom_eval_config
    ):
        # For a task younger than the overlap, now()-overlap is before its start;
        # the cursor must clamp to the start floor, never pulling pre-start
        # history back into scope on the next pass.
        start = timezone.now()
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(start_time=start)
        task.refresh_from_db()

        reconcile(task)

        task.refresh_from_db()
        assert task.continuous_cursor is not None
        assert task.continuous_cursor >= start

    def test_continuous_voicecalls_ingest_lag_still_materialized(
        self, project, custom_eval_config
    ):
        # Voice call arriving long after it started must still be evaluated: the
        # floor tracks arrival (created_at), not start_time. Floor sits between the
        # two timestamps, so this is RED while the floor binds on start_time.
        t = timezone.now()
        task = _task(
            project,
            evals=[custom_eval_config],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.VOICE_CALLS,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=5),  # the parked arrival floor
        )
        task.refresh_from_db()

        # Positive: started 11m ago (below floor), arrived 1m ago (above floor).
        hit = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=11),
            created_at=t - timedelta(minutes=1),
            observation_type="conversation",
            prefix="lag-hit",
        )
        # Negative: arrived 8m ago, genuinely before the floor -> excluded.
        # Guards against over-correction (a removed lower bound would admit it).
        miss = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=8),
            created_at=t - timedelta(minutes=8),
            observation_type="conversation",
            prefix="lag-miss",
        )

        reconcile(task)

        materialized = set(_live(task).values_list("observation_span_id", flat=True))
        assert hit.id in materialized  # arrival after floor -> evaluated
        assert miss.id not in materialized  # arrival before floor -> excluded

    def test_continuous_spans_ingest_lag_still_materialized(
        self, project, custom_eval_config
    ):
        # Arrival floor for the spans row_type: late arrival materializes; one
        # that truly arrived before the floor stays out (guards over-correction).
        t = timezone.now()
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=5),
        )
        task.refresh_from_db()

        hit = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=11),
            created_at=t - timedelta(minutes=1),
            prefix="s-lag-hit",
        )
        miss = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=8),
            created_at=t - timedelta(minutes=8),
            prefix="s-lag-miss",
        )

        reconcile(task)

        materialized = set(_live(task).values_list("observation_span_id", flat=True))
        assert hit.id in materialized
        assert miss.id not in materialized

    def test_continuous_traces_ingest_lag_still_materialized(
        self, project, custom_eval_config
    ):
        # Arrival-floor semantics for the traces row_type: a trace whose root span
        # arrived after the floor but started before it must be materialized.
        t = timezone.now()
        task = _task(
            project,
            evals=[custom_eval_config],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.TRACES,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=5),
        )
        task.refresh_from_db()

        hit = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=11),
            created_at=t - timedelta(minutes=1),
            prefix="tr-lag-hit",
        )
        miss = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=8),
            created_at=t - timedelta(minutes=8),
            prefix="tr-lag-miss",
        )

        reconcile(task)

        # traces store the root span id in observation_span_id (see entries.py).
        materialized = set(_live(task).values_list("observation_span_id", flat=True))
        assert hit.id in materialized
        assert miss.id not in materialized

    def test_continuous_sessions_ingest_lag_still_materialized(
        self, project, custom_eval_config
    ):
        # Arrival-floor semantics for the sessions row_type: a session whose spans
        # arrived after the floor but started before it must be materialized.
        t = timezone.now()
        task = _task(
            project,
            evals=[custom_eval_config],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.SESSIONS,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=5),
        )
        task.refresh_from_db()

        hit_session = TraceSession.objects.create(project=project, name="sess-hit")
        miss_session = TraceSession.objects.create(project=project, name="sess-miss")
        _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=11),
            created_at=t - timedelta(minutes=1),
            session=hit_session,
            prefix="ss-lag-hit",
        )
        _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=8),
            created_at=t - timedelta(minutes=8),
            session=miss_session,
            prefix="ss-lag-miss",
        )

        reconcile(task)

        # sessions store the session id in trace_session_id (see entries.py).
        materialized = {
            str(x) for x in _live(task).values_list("trace_session_id", flat=True)
        }
        assert str(hit_session.id) in materialized
        assert str(miss_session.id) not in materialized

    @pytest.mark.requires_ee
    def test_continuous_session_is_answered_and_billed_once_as_it_grows(
        self,
        monkeypatch,
        project,
        eval_template,
        custom_eval_config,
        stub_run_eval,
        stub_cost_log,
    ):
        # A live sessions task answers a session once per eval. The dispatch,
        # the answer it persists and its charge are real; only the evaluator
        # is stubbed. A turn that reaches the session after its answers landed
        # and after the cursor moved past them makes the session a candidate
        # again, and its answers are kept, not re-run or charged again.
        base = timezone.now() - timedelta(minutes=20)
        clock = [base]
        # Every timezone.now() reads this clock: the reconcile ceilings, the
        # claim and the answer stamps. It stays behind the real time, so no
        # ClickHouse read sees a row from its own future.
        monkeypatch.setattr(timezone, "now", lambda: clock[0])

        second = _config(project, eval_template, "eval-2")
        task = _task(
            project,
            evals=[custom_eval_config, second],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.SESSIONS,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=base - timedelta(minutes=60),
            continuous_cursor=base - timedelta(minutes=10),
        )
        task.refresh_from_db()
        session = TraceSession.objects.create(project=project, name="sess-grows")
        _make_span_with_gap(
            project,
            start_time=base - timedelta(minutes=10),
            created_at=base - timedelta(minutes=9),
            session=session,
            prefix="grow-turn-1",
        )
        # The session dispatcher reads the curated session.
        seed_ch_trace_sessions([session])

        # The evaluator's inputs are fixed: this test counts how often it runs.
        monkeypatch.setattr(
            "tracer.utils.eval.resolve_session_mapping_lean_first",
            lambda *_args, **_kwargs: {"input": "hello", "output": "world"},
        )
        charges = []

        def charge(**kwargs):
            config = kwargs["config"]
            charges.append((config["session_id"], config["custom_eval_config_id"]))
            return stub_cost_log(**kwargs)

        monkeypatch.setattr(
            "tracer.utils.eval.log_and_deduct_cost_for_api_request", charge
        )
        # The usage events the billing dual-write emits, captured where they
        # leave for the meter; everything before that runs for real.
        emitted = []
        monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

        def session_usage():
            return [event for event in emitted if _target_type(event) == "session"]

        monkeypatch.setattr(
            run_entry_module, "_reseed_eval_clustering", lambda *_args: None
        )
        configs = (custom_eval_config, second)
        pairs = sorted((str(session.id), str(config.id)) for config in configs)

        # First turn: one entry, one answer and one charge per eval.
        assert reconcile(task).created == 2
        targets = _live(task).values_list("trace_session_id", flat=True)
        assert {str(x) for x in targets} == {str(session.id)}
        answered_at = base + timedelta(minutes=1)
        clock[0] = answered_at
        for claimed in claim_pending_batch(task, 10):
            assert run_entry_module.run_entry(claimed) == EvalEntryStatus.COMPLETED
        assert len(stub_run_eval.requests) == 2
        assert sorted(charges) == pairs
        # One emitted usage event per answer, each for its own charge.
        first_usage = session_usage()
        assert len(first_usage) == 2
        assert {event.org_id for event in first_usage} == {str(project.organization_id)}
        assert len({event.properties["log_id"] for event in first_usage}) == 2
        answers = _live(task, status=EvalEntryStatus.COMPLETED, error=False)
        assert answers.count() == 2
        explanations = set(answers.values_list("eval_explanation", flat=True))
        assert explanations == {"stubbed pass"}
        assert set(answers.values_list("updated_at", flat=True)) == {answered_at}

        # A quiet pass moves the cursor past the answers.
        clock[0] = base + timedelta(minutes=8)
        result = reconcile(task)
        assert (result.created, result.requeued, result.dropped) == (0, 0, 0)
        task.refresh_from_db()
        assert task.continuous_cursor > answered_at

        # The session gains a turn that arrives after both.
        turn_2 = _make_span_with_gap(
            project,
            start_time=base + timedelta(minutes=8),
            created_at=base + timedelta(minutes=9),
            session=session,
            prefix="grow-turn-2",
        )
        assert answered_at < task.continuous_cursor < turn_2.created_at
        resolved_sets = []
        resolve = reconciler_module.resolve_desired_rows

        def watched_resolve(task_, *, ceiling):
            resolved = resolve(task_, ceiling=ceiling)
            resolved_sets.append(resolved)
            return resolved

        monkeypatch.setattr(reconciler_module, "resolve_desired_rows", watched_resolve)
        clock[0] = base + timedelta(minutes=12)

        result = reconcile(task)

        # The growth was seen: the session is in this pass's window and matches.
        assert str(session.id) in {str(x) for x in resolved_sets[-1].candidate_ids}
        assert str(session.id) in {str(x) for x in resolved_sets[-1].matched_ids}
        assert (result.created, result.requeued, result.dropped) == (0, 0, 0)
        assert claim_pending_batch(task, 10) == []
        assert len(stub_run_eval.requests) == 2
        assert sorted(charges) == pairs
        assert session_usage() == first_usage
        assert _live(task).count() == 2
        assert answers.count() == 2
        assert set(answers.values_list("updated_at", flat=True)) == {answered_at}

    def test_continuous_session_user_filter_answers_that_users_sessions(
        self,
        monkeypatch,
        project,
        custom_eval_config,
        stub_run_eval,
        stub_cost_log,
    ):
        # A live sessions task saved from the Sessions view's User ID filter
        # keeps the users' labels. A pass resolves them against the curated
        # user rows in one read, so the selected user's session is answered
        # and another user's is not. Only the evaluator and its inputs are
        # stubbed; the curated session is loaded for real.
        t = timezone.now()
        users = _users(project, "alice@example.com", "bob@example.com", "c@x.io")
        _seed_ch_end_users(project, users, version=t - timedelta(hours=2))
        reads, per_label = _watch_user_lookups(monkeypatch)
        task = _user_session_task(
            project,
            custom_eval_config,
            [_user_filter("in", ["alice@example.com", "c@x.io"])],
            cursor=t - timedelta(minutes=10),
        )
        hers = _user_session(project, users["alice@example.com"], "sess-alice", t)
        his = _user_session(project, users["bob@example.com"], "sess-bob", t)

        reconcile(task)

        assert _live_sessions(task) == {str(hers.id)}
        # Every label in one read; none looked up on its own.
        assert len(reads) == 1
        assert per_label == []

        seed_ch_trace_sessions([hers, his])
        monkeypatch.setattr(
            "tracer.utils.eval.resolve_session_mapping_lean_first",
            lambda *_args, **_kwargs: {"input": "hello", "output": "world"},
        )
        monkeypatch.setattr(
            run_entry_module, "_reseed_eval_clustering", lambda *_args: None
        )
        for claimed in claim_pending_batch(task, 10):
            assert run_entry_module.run_entry(claimed) == EvalEntryStatus.COMPLETED
        answered = _live_sessions(task, status=EvalEntryStatus.COMPLETED, error=False)
        assert answered == {str(hers.id)}
        answers = _live(task, status=EvalEntryStatus.COMPLETED, error=False)
        explanations = set(answers.values_list("eval_explanation", flat=True))
        assert explanations == {"stubbed pass"}
        assert len(stub_run_eval.requests) == 1

    def test_continuous_session_user_lookup_waits_for_a_changed_session(
        self, monkeypatch, project, custom_eval_config
    ):
        # A pass with no changed session reads no users: labels are resolved
        # only once a session has to be classified.
        t = timezone.now()
        reads, per_label = _watch_user_lookups(monkeypatch)
        task = _user_session_task(
            project,
            custom_eval_config,
            [_user_filter("equals", "alice@example.com")],
            cursor=t - timedelta(minutes=10),
        )

        result = reconcile(task)

        assert (result.created, result.requeued, result.dropped) == (0, 0, 0)
        assert reads == []
        assert per_label == []

    def test_continuous_session_user_presence_keeps_the_exact_user(
        self, project, custom_eval_config
    ):
        # "User ID is set" beside "User ID equals alice" still means alice: a
        # session of another user is not answered.
        t = timezone.now()
        users = _users(project, "alice@example.com", "bob@example.com")
        _seed_ch_end_users(project, users, version=t - timedelta(hours=2))
        task = _user_session_task(
            project,
            custom_eval_config,
            [
                _user_filter("is_not_null"),
                _user_filter("equals", "alice@example.com"),
            ],
            cursor=t - timedelta(minutes=10),
        )
        hers = _user_session(project, users["alice@example.com"], "sess-alice", t)
        _user_session(project, users["bob@example.com"], "sess-bob", t)

        reconcile(task)

        assert _live_sessions(task) == {str(hers.id)}

    def test_continuous_session_user_filter_naming_no_user_is_refused(
        self, project, custom_eval_config
    ):
        # A saved User ID filter that must match a user but names none would
        # match every session once read. The pass refuses it and answers none.
        from tracer.selectors.eval_tasks.row_resolver import (
            EvalTaskSelectionRejected,
        )

        t = timezone.now()
        users = _users(project, "alice@example.com")
        task = _user_session_task(
            project,
            custom_eval_config,
            [_user_filter("in", [""])],
            cursor=t - timedelta(minutes=10),
        )
        _user_session(project, users["alice@example.com"], "sess-any", t)

        with pytest.raises(EvalTaskSelectionRejected):
            reconcile(task)

        assert not _live(task).exists()

    def test_continuous_session_of_a_relabelled_excluded_user_is_answered(
        self, project, custom_eval_config
    ):
        # "User ID is not bob": once bob's user is relabelled, their session
        # qualifies on the next pass though it gained no turn. The pass finds
        # it from the user change, which it reads because the saved filter
        # names a user.
        t = timezone.now()
        users = _users(project, "bob@example.com")
        bob = users["bob@example.com"]
        _seed_ch_end_users(project, users, version=t - timedelta(hours=2))
        task = _user_session_task(
            project,
            custom_eval_config,
            [_user_filter("not_in", ["bob@example.com"])],
            cursor=t - timedelta(minutes=10),
        )
        his = _user_session(project, bob, "sess-bob", t)

        reconcile(task)

        assert not _live(task).exists()
        task.refresh_from_db()
        # The next pass no longer reads the session's own turn.
        assert task.continuous_cursor > t - timedelta(minutes=8)

        _seed_ch_end_users(
            project,
            {"robert@example.com": bob},
            version=timezone.now() - timedelta(seconds=30),
        )
        reconcile(task)

        assert _live_sessions(task) == {str(his.id)}

    def test_continuous_session_user_row_landing_after_its_session_is_answered(
        self, project, custom_eval_config
    ):
        # "User ID is alice": the user row lands after alice's session (the
        # writers mirror it after the span). Her span carried no hash and no
        # metadata, so the live writer versions the row at the epoch; the next
        # pass still finds the session from the user's arrival.
        from tracer.services.clickhouse.v2.curated_writer import (
            _END_USER_COLUMNS as CURATED_END_USER_COLUMNS,
        )
        from tracer.services.clickhouse.v2.curated_writer import (
            CuratedEndUser,
            _curated_end_user_to_row,
        )
        from tracer.tests._ch_seed import _get_ch_client

        t = timezone.now()
        label = "alice@example.com"
        alice = _users(project, label)[label]
        task = _user_session_task(
            project,
            custom_eval_config,
            [_user_filter("in", [label])],
            cursor=t - timedelta(minutes=10),
        )
        hers = _user_session(project, alice, "sess-alice", t)

        reconcile(task)

        assert not _live(task).exists()
        task.refresh_from_db()
        assert task.continuous_cursor > t - timedelta(minutes=8)

        row = _curated_end_user_to_row(
            CuratedEndUser(
                project_id=project.id,
                end_user_id=alice.id,
                organization_id=project.organization_id,
                user_id=label,
                user_id_type="email",
                user_id_hash=None,
                metadata={},
            )
        )
        assert row[CURATED_END_USER_COLUMNS.index("version")].year == 1970
        client = _get_ch_client()
        try:
            client.insert(
                "end_users", [row], column_names=list(CURATED_END_USER_COLUMNS)
            )
        finally:
            client.close()

        reconcile(task)

        assert _live_sessions(task) == {str(hers.id)}

    def test_continuous_session_user_labels_stay_out_of_driver_logs(
        self, monkeypatch, caplog, capsys, project, custom_eval_config
    ):
        # User labels are external identifiers. The lookup runs with the
        # driver's statement logging and the query span suppressed, and a
        # failed lookup keeps only its error class.
        import logging

        from tfc.telemetry import instrumentation
        from tracer.selectors.eval_tasks.row_resolver import _read_session_user_ids
        from tracer.services.clickhouse import client as ch_client_module
        from tracer.services.clickhouse.v2.query_service import (
            V2AnalyticsQueryService,
        )

        label = f"synthetic-{uuid.uuid4().hex}@example.invalid"
        quiet = []
        execute = V2AnalyticsQueryService.execute_ch_query

        def watched(self, query, *args, **kwargs):
            if "FROM end_users FINAL" in query:
                quiet.append(
                    (
                        ch_client_module._quiet_retained_read.get(),
                        instrumentation._suppress_clickhouse_query_span.get(),
                    )
                )
            return execute(self, query, *args, **kwargs)

        monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", watched)
        t = timezone.now()
        users = _users(project, label)
        _seed_ch_end_users(project, users, version=t - timedelta(hours=2))
        task = _user_session_task(
            project,
            custom_eval_config,
            [_user_filter("equals", label)],
            cursor=t - timedelta(minutes=10),
        )
        mine = _user_session(project, users[label], "sess-synthetic", t)
        caplog.set_level(logging.DEBUG, logger="clickhouse_driver")

        def driver_lines():
            return [
                record.getMessage()
                for record in caplog.records
                if record.name.startswith("clickhouse_driver")
            ]

        reconcile(task)

        assert _live_sessions(task) == {str(mine.id)}
        assert quiet == [(True, True)]
        assert not any(label in line for line in driver_lines())

        # A lookup that fails in ClickHouse: the project id can't be read.
        caplog.clear()
        capsys.readouterr()
        with pytest.raises(RuntimeError) as raised:
            _read_session_user_ids(
                V2AnalyticsQueryService(), "not-a-project-id", (label,), cap_ms=5_000
            )

        assert label not in str(raised.value)
        assert not any(label in line for line in driver_lines())
        assert not any(label in record.getMessage() for record in caplog.records)
        printed = capsys.readouterr()
        assert label not in printed.out + printed.err

    def test_continuous_session_user_lookup_outage_is_retried_not_failed(
        self, monkeypatch, project, custom_eval_config
    ):
        # A brief ClickHouse outage while a User ID label is looked up is the
        # same transient read failure as one during discovery: the pass is
        # retried later from the same cursor, and the task is not failed.
        from clickhouse_driver.errors import NetworkError

        from tracer.selectors.eval_tasks.row_resolver import (
            EvalTaskReadBudgetExceeded,
            EvalTaskSelectionRejected,
        )
        from tracer.services.clickhouse.v2.query_service import (
            V2AnalyticsQueryService,
        )

        execute = V2AnalyticsQueryService.execute_ch_query

        def users_unreachable(self, query, *args, **kwargs):
            # Only the user lookup fails; discovery reads as usual.
            if "FROM end_users FINAL" in query:
                raise NetworkError("Connection refused")
            return execute(self, query, *args, **kwargs)

        monkeypatch.setattr(
            V2AnalyticsQueryService, "execute_ch_query", users_unreachable
        )
        t = timezone.now()
        users = _users(project, "alice@example.com")
        cursor = t - timedelta(minutes=10)
        task = _user_session_task(
            project,
            custom_eval_config,
            [_user_filter("equals", "alice@example.com")],
            cursor=cursor,
        )
        _user_session(project, users["alice@example.com"], "sess-alice", t)

        with pytest.raises(EvalTaskReadBudgetExceeded) as raised:
            reconcile(task)

        # Only a rejection is final; this one is retried.
        assert not isinstance(raised.value, EvalTaskSelectionRejected)
        task.refresh_from_db()
        assert task.continuous_cursor == cursor
        assert not _live(task).exists()

    def test_continuous_evaluates_late_arrival_started_long_ago(
        self, project, custom_eval_config
    ):
        # Spans can start long before they reach us (delayed delivery). A call
        # started days ago but arriving now MUST still be evaluated — no start_time
        # bound may gate the arrival floor, or the bug returns.
        t = timezone.now()
        task = _task(
            project,
            evals=[custom_eval_config],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.VOICE_CALLS,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=5),
        )
        task.refresh_from_db()

        hit = _make_span_with_gap(
            project,
            start_time=t - timedelta(days=3),  # started long ago
            created_at=t - timedelta(minutes=1),  # arrived just now
            observation_type="conversation",
            prefix="old-start-hit",
        )

        reconcile(task)

        materialized = set(_live(task).values_list("observation_span_id", flat=True))
        assert hit.id in materialized

    def test_continuous_stale_date_range_does_not_recap_live_tail(
        self, project, custom_eval_config
    ):
        # A past date_range on a continuous task must not cap the live tail: the
        # arrival floor ignores date_range's end, so a just-arrived call still lands.
        t = timezone.now()
        task = _task(
            project,
            evals=[custom_eval_config],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.VOICE_CALLS,
            filters={
                "date_range": [
                    (t - timedelta(days=7)).isoformat(),
                    (t - timedelta(days=1)).isoformat(),  # ends a day ago
                ]
            },
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=5),
        )
        task.refresh_from_db()

        hit = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=11),
            created_at=t - timedelta(minutes=1),
            observation_type="conversation",
            prefix="dr-hit",
        )

        reconcile(task)

        materialized = set(_live(task).values_list("observation_span_id", flat=True))
        assert hit.id in materialized

    def test_advance_cursor_derives_from_passed_now(self, project, custom_eval_config):
        # The next cursor is computed from the frozen now passed into
        # _advance_continuous_cursor, not a fresh wall-clock read — so a slow pass
        # can't advance the watermark past rows it didn't scan.
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(
            start_time=timezone.now() - timedelta(hours=1)
        )
        task.refresh_from_db()

        frozen = timezone.now() - timedelta(minutes=30)
        _advance_continuous_cursor(task, frozen)

        task.refresh_from_db()
        assert task.continuous_cursor == frozen - _CONTINUOUS_CURSOR_OVERLAP

    def test_continuous_ceiling_excludes_rows_arriving_after_now(
        self, project, custom_eval_config
    ):
        # The window ceiling is the pass's frozen now: a row whose created_at is
        # ahead of now (not yet "arrived") is held for a later pass, not dropped.
        t = timezone.now()
        task = _task(
            project,
            evals=[custom_eval_config],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.VOICE_CALLS,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=5),
        )
        task.refresh_from_db()

        present = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=11),
            created_at=t - timedelta(minutes=1),
            observation_type="conversation",
            prefix="present",
        )
        future = _make_span_with_gap(
            project,
            start_time=t - timedelta(minutes=11),
            created_at=t + timedelta(minutes=5),  # arrives after this pass's now
            observation_type="conversation",
            prefix="future",
        )

        reconcile(task)

        materialized = set(_live(task).values_list("observation_span_id", flat=True))
        assert present.id in materialized
        assert future.id not in materialized

    def test_two_pass_window_catches_later_arrival_no_loss_or_dup(
        self, project, custom_eval_config
    ):
        # End-to-end: a call arriving between two reconcile passes is caught by the
        # second (the frozen-now window steps forward), while pass-1 calls that were
        # drained (completed) are kept — no loss, no duplicate materialization.
        t = timezone.now()
        task = _task(
            project,
            evals=[custom_eval_config],
            run_type=RunType.CONTINUOUS,
            row_type=RowType.VOICE_CALLS,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(minutes=60),
            continuous_cursor=t - timedelta(minutes=10),
        )
        task.refresh_from_db()

        a = _make_span_with_gap(
            project,
            start_time=t - timedelta(hours=2),
            created_at=t - timedelta(minutes=8),
            observation_type="conversation",
            prefix="callA",
        )
        b = _make_span_with_gap(
            project,
            start_time=t - timedelta(hours=2),
            created_at=t - timedelta(minutes=3),
            observation_type="conversation",
            prefix="callB",
        )

        reconcile(task)  # pass 1
        assert set(_live(task).values_list("observation_span_id", flat=True)) == {
            a.id,
            b.id,
        }

        # Drain: the workflow evaluates pending entries before the next reconcile.
        _mark(task, EvalEntryStatus.COMPLETED)

        # A new call arrives after pass 1.
        c = _make_span_with_gap(
            project,
            start_time=t - timedelta(hours=2),
            created_at=t - timedelta(seconds=30),
            observation_type="conversation",
            prefix="callC",
        )

        reconcile(task)  # pass 2

        live = dict(_live(task).values_list("observation_span_id", "status"))
        assert set(live) == {a.id, b.id, c.id}  # all present — no loss
        assert _live(task).count() == 3  # one entry each — no duplicate
        assert live[a.id] == EvalEntryStatus.COMPLETED  # paid work kept
        assert live[c.id] == EvalEntryStatus.PENDING  # newly materialized

    def test_two_pass_window_preserves_pending_older_than_overlap(
        self, project, custom_eval_config
    ):
        # The second continuous desired read is only an arrival delta. Once an
        # identity ages out of that delta, its absence must not be interpreted
        # as full-state proof that still-pending work left task scope.
        t = timezone.now()
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(hours=1),
            continuous_cursor=t - timedelta(minutes=10),
        )
        task.refresh_from_db()
        old_pending = _make_span_with_gap(
            project,
            start_time=t - timedelta(hours=2),
            created_at=t - timedelta(minutes=8),
            prefix="pending-before-overlap",
        )

        reconcile(task)
        assert (
            _live(
                task,
                observation_span_id=old_pending.id,
                status=EvalEntryStatus.PENDING,
            ).count()
            == 1
        )

        # Simulate the next normal poll after the identity is beyond the
        # overlap. This remains an incremental pass, not an edit/full scan.
        EvalTask.objects.filter(id=task.id).update(
            continuous_cursor=t - timedelta(minutes=2)
        )
        task.refresh_from_db()
        result = reconcile(task)

        assert result.dropped == 0
        assert (
            _live(
                task,
                observation_span_id=old_pending.id,
                status=EvalEntryStatus.PENDING,
            ).count()
            == 1
        )

    def test_continuous_config_edit_requeues_identity_older_than_overlap(
        self, project, custom_eval_config
    ):
        # Config hashes are a full-history signal: an edit must requeue an old
        # completed identity even though the arrival-delta read no longer sees
        # that identity.
        t = timezone.now()
        task = _task(project, evals=[custom_eval_config], run_type=RunType.CONTINUOUS)
        EvalTask.objects.filter(id=task.id).update(
            start_time=t - timedelta(hours=1),
            continuous_cursor=t - timedelta(minutes=10),
        )
        task.refresh_from_db()
        old_completed = _make_span_with_gap(
            project,
            start_time=t - timedelta(hours=2),
            created_at=t - timedelta(minutes=8),
            prefix="completed-before-overlap",
        )

        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        # An edit explicitly resets the cursor, selecting a full-state pass
        # instead of treating the normal arrival delta as complete scope.
        EvalTask.objects.filter(id=task.id).update(continuous_cursor=None)
        task.refresh_from_db()
        custom_eval_config.config = {"threshold": 0.9}
        custom_eval_config.save()

        result = reconcile(task)

        assert result.requeued == 1
        assert (
            _live(
                task,
                observation_span_id=old_completed.id,
                status=EvalEntryStatus.PENDING,
            ).count()
            == 1
        )

    def test_historical_to_continuous_keeps_entries(self, project, custom_eval_config):
        # Switching to continuous keeps existing entries (no wipe).
        _make_spans(project, 5)
        task = _task(project, evals=[custom_eval_config])
        reconcile(task)
        _mark(task, EvalEntryStatus.COMPLETED)
        task.run_type = RunType.CONTINUOUS
        task.save()
        reconcile(task)
        assert _live(task, status=EvalEntryStatus.COMPLETED).count() == 5
        assert _live(task).count() == 5  # no duplicates


# Every field of the per-pass line. Counts and window bounds only: a new field
# carrying row ids or row content fails these tests.
_PASS_FIELDS = {
    "event",
    "log_level",
    "task_id",
    "sampled",
    "candidates",
    "matched",
    "created",
    "skipped",
    "requeued",
    "dropped",
    "window_floor",
    "covered_through",
    "duration_ms",
}


def _pass_lines(logs):
    return [line for line in logs if line["event"] == "eval_task_continuous_pass"]


def _continuous_pass_task(project, evals=()):
    task = _task(project, evals=evals, run_type=RunType.CONTINUOUS)
    EvalTask.objects.filter(id=task.id).update(
        start_time=timezone.now() - timedelta(hours=1)
    )
    task.refresh_from_db()
    return task


def _no_materialize(*_args, **_kwargs):
    return 0


def _resolve_to(monkeypatch, resolved):
    monkeypatch.setattr(
        reconciler_module,
        "resolve_desired_rows",
        lambda _task, *, ceiling: resolved,
    )


def _assert_one_pass_line(logs, task, **counts):
    (line,) = _pass_lines(logs)
    assert set(line) == _PASS_FIELDS
    assert line["log_level"] == "info"
    assert line["task_id"] == str(task.id)
    assert line["sampled"] is False
    assert isinstance(line["duration_ms"], int)
    assert line["duration_ms"] >= 0
    for name, value in counts.items():
        assert line[name] == value, name
    return line


@pytest.mark.integration
@pytest.mark.django_db
class TestContinuousPassLog:
    """One summary line per continuous pass, with the pass's own counts."""

    def test_no_candidates(self, monkeypatch, project, custom_eval_config):
        task = _continuous_pass_task(project, evals=[custom_eval_config])
        floor = task.start_time
        proven = timezone.now() - timedelta(minutes=1)
        monkeypatch.setattr(reconciler_module.timezone, "now", lambda: proven)

        with capture_logs() as logs:
            reconcile(task)

        _assert_one_pass_line(
            logs,
            task,
            candidates=0,
            matched=0,
            created=0,
            skipped=0,
            requeued=0,
            dropped=0,
            window_floor=floor.isoformat(),
            covered_through=proven.isoformat(),
        )

    def test_candidates_without_matches(self, monkeypatch, project, custom_eval_config):
        from tracer.selectors.eval_tasks import continuous_candidates

        task = _continuous_pass_task(project, evals=[custom_eval_config])
        now = timezone.now()
        floor = now - timedelta(minutes=20)
        midpoint = now - timedelta(minutes=10)
        EvalTask.objects.filter(pk=task.pk).update(
            continuous_cursor=floor, filters={"observation_type": ["embedding"]}
        )
        _make_spans_at(project, 2, floor + timedelta(minutes=1))
        _make_spans_at(project, 1, midpoint + timedelta(minutes=1))
        monkeypatch.setattr(continuous_candidates, "_MAX_PUBLIC_CANDIDATES", 2)
        monkeypatch.setattr(reconciler_module.timezone, "now", lambda: now)

        with capture_logs() as logs:
            reconcile(task)

        _assert_one_pass_line(
            logs,
            task,
            candidates=2,
            matched=0,
            created=0,
            skipped=0,
            window_floor=floor.isoformat(),
            covered_through=midpoint.isoformat(),
        )
        task.refresh_from_db()
        assert task.continuous_cursor == midpoint - _CONTINUOUS_CURSOR_OVERLAP

    def test_task_without_evals_counts_every_match_as_skipped(
        self, monkeypatch, project
    ):
        task = _continuous_pass_task(project)
        _resolve_to(
            monkeypatch,
            ResolvedRowSet(("row-a", "row-b"), ("row-a", "row-b"), False),
        )

        with capture_logs() as logs:
            result = reconcile(task)

        assert result.skipped == 2
        _assert_one_pass_line(logs, task, candidates=2, matched=2, created=0, skipped=2)

    def test_historical_pass_logs_no_continuous_line(
        self, monkeypatch, project, custom_eval_config
    ):
        task = _task(project, evals=[custom_eval_config])
        _resolve_to(monkeypatch, ResolvedRowSet((), (), True))
        monkeypatch.setattr(reconciler_module, "materialize_pending", _no_materialize)

        with capture_logs() as logs:
            reconcile(task)

        assert _pass_lines(logs) == []


@pytest.mark.integration
@pytest.mark.django_db
class TestContinuousPassLogMaterialized:
    """Counts that come from real materialization against seeded CH spans."""

    def test_matches_are_created(self, monkeypatch, project, custom_eval_config):
        spans = _make_spans(project, 2, prefix="pass-created")
        ids = tuple(span.id for span in spans)
        task = _continuous_pass_task(project, evals=[custom_eval_config])
        _resolve_to(
            monkeypatch,
            ResolvedRowSet((*ids, "changed-not-matching"), ids, False),
        )

        with capture_logs() as logs:
            result = reconcile(task)

        assert result.created == 2
        _assert_one_pass_line(
            logs,
            task,
            candidates=3,
            matched=2,
            created=2,
            skipped=0,
            requeued=0,
            dropped=0,
        )

    def test_match_without_a_span_is_skipped(
        self, monkeypatch, project, custom_eval_config
    ):
        (span,) = _make_spans(project, 1, prefix="pass-skipped")
        missing = f"missing-{uuid.uuid4().hex[:8]}"
        task = _continuous_pass_task(project, evals=[custom_eval_config])
        _resolve_to(
            monkeypatch,
            ResolvedRowSet((span.id, missing), (span.id, missing), False),
        )

        with capture_logs() as logs:
            result = reconcile(task)

        assert result.created == 1
        assert result.skipped == 1
        _assert_one_pass_line(logs, task, candidates=2, matched=2, created=1, skipped=1)
        assert _live(task, observation_span_id=missing).count() == 0


@pytest.mark.django_db
class TestContinuousDeltaScope:
    """Continuous delta passes scope requeue/drop reads to candidate rows and
    retire removed-eval pending rows through the indexed pending queryset."""

    def _ready_continuous_task(
        self, project, evals, *, row_type=RowType.SPANS, cursor_offset_minutes=5
    ):
        now = timezone.now()
        task = _task(
            project,
            evals=evals,
            run_type=RunType.CONTINUOUS,
            row_type=row_type,
        )
        EvalTask.objects.filter(id=task.id).update(
            start_time=now - timedelta(hours=1),
            continuous_cursor=now - timedelta(minutes=cursor_offset_minutes),
            reclassified_evals_revision=_evals_revision(task),
        )
        task.refresh_from_db()
        return task

    def _run_idle_delta_queries(self, monkeypatch, project, custom_eval_config, count):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from tracer.services.eval_tasks.config_hash import resolved_config_hash

        task = self._ready_continuous_task(project, [custom_eval_config])
        cfg_hash = resolved_config_hash(custom_eval_config)
        EvalLogger.objects.bulk_create(
            [
                EvalLogger(
                    eval_task_id=str(task.id),
                    custom_eval_config=custom_eval_config,
                    observation_span_id=uuid.uuid4().hex,
                    trace_id=uuid.uuid4(),
                    status=EvalEntryStatus.COMPLETED,
                    config_hash=cfg_hash,
                )
                for _ in range(count)
            ]
        )
        _resolve_to(monkeypatch, ResolvedRowSet((), (), False))

        with CaptureQueriesContext(connection) as ctx:
            result = reconcile(task, require_running=True)

        assert (result.created, result.requeued, result.dropped) == (0, 0, 0)
        logger_selects = [
            q["sql"]
            for q in ctx.captured_queries
            if q["sql"].lstrip().upper().startswith("SELECT")
            and "tracer_eval_logger" in q["sql"]
        ]
        for sql in logger_selects:
            lowered = sql.lower()
            is_count = "count(" in lowered
            has_status = '"status"' in lowered or ".status" in lowered
            has_identity_in = " in (" in lowered
            assert is_count or has_status or has_identity_in, sql
        return len(logger_selects)

    def test_idle_delta_does_not_scan_task_history(
        self, monkeypatch, project, custom_eval_config
    ):
        small_queries = self._run_idle_delta_queries(
            monkeypatch, project, custom_eval_config, count=1
        )
        large_queries = self._run_idle_delta_queries(
            monkeypatch, project, custom_eval_config, count=200
        )
        assert small_queries == large_queries

    def test_delta_scopes_requeue_to_candidates(
        self, monkeypatch, project, custom_eval_config
    ):
        from tracer.services.eval_tasks.config_hash import resolved_config_hash

        task = self._ready_continuous_task(project, [custom_eval_config])
        cfg_hash = resolved_config_hash(custom_eval_config)
        span_a = uuid.uuid4().hex
        span_b = uuid.uuid4().hex
        old_stamp = task.continuous_cursor - timedelta(minutes=10)
        for span_id in (span_a, span_b):
            entry = EvalLogger.objects.create(
                eval_task_id=str(task.id),
                custom_eval_config=custom_eval_config,
                observation_span_id=span_id,
                trace_id=uuid.uuid4(),
                status=EvalEntryStatus.ERRORED,
                config_hash=cfg_hash,
            )
            EvalLogger.objects.filter(id=entry.id).update(updated_at=old_stamp)

        _resolve_to(monkeypatch, ResolvedRowSet((span_a,), (span_a,), False))
        monkeypatch.setattr(reconciler_module, "materialize_pending", _no_materialize)

        result = reconcile(task, require_running=True)

        assert result.requeued == 1
        assert (
            _live(task, observation_span_id=span_a).get().status
            == EvalEntryStatus.PENDING
        )
        assert (
            _live(task, observation_span_id=span_b).get().status
            == EvalEntryStatus.ERRORED
        )

    def test_delta_still_drops_pending_of_removed_eval(
        self, monkeypatch, project, eval_template, custom_eval_config
    ):
        removed_cfg = _config(project, eval_template, "removed-eval")
        task = self._ready_continuous_task(project, [custom_eval_config])
        EvalLogger.objects.create(
            eval_task_id=str(task.id),
            custom_eval_config=removed_cfg,
            observation_span_id=uuid.uuid4().hex,
            trace_id=uuid.uuid4(),
            status=EvalEntryStatus.PENDING,
        )
        seen_cursors = []

        def _fake_resolve(resolved_task, *, ceiling):
            seen_cursors.append(resolved_task.continuous_cursor)
            return ResolvedRowSet((), (), False)

        monkeypatch.setattr(reconciler_module, "resolve_desired_rows", _fake_resolve)
        monkeypatch.setattr(reconciler_module, "materialize_pending", _no_materialize)

        result = reconcile(task, require_running=True)

        assert seen_cursors and seen_cursors[0] is not None
        assert result.dropped == 1
        assert _live(task, custom_eval_config=removed_cfg).count() == 0

    def test_voice_calls_delta_scoped_by_span(
        self, monkeypatch, project, custom_eval_config
    ):
        from tracer.services.eval_tasks.config_hash import resolved_config_hash

        task = self._ready_continuous_task(
            project, [custom_eval_config], row_type=RowType.VOICE_CALLS
        )
        cfg_hash = resolved_config_hash(custom_eval_config)
        span_a = uuid.uuid4().hex
        span_b = uuid.uuid4().hex
        old_stamp = task.continuous_cursor - timedelta(minutes=10)
        for span_id in (span_a, span_b):
            entry = EvalLogger.objects.create(
                eval_task_id=str(task.id),
                custom_eval_config=custom_eval_config,
                observation_span_id=span_id,
                trace_id=uuid.uuid4(),
                status=EvalEntryStatus.ERRORED,
                config_hash=cfg_hash,
            )
            EvalLogger.objects.filter(id=entry.id).update(updated_at=old_stamp)

        _resolve_to(monkeypatch, ResolvedRowSet((span_a,), (span_a,), False))
        monkeypatch.setattr(reconciler_module, "materialize_pending", _no_materialize)

        result = reconcile(task, require_running=True)

        assert result.requeued == 1
        assert (
            _live(task, observation_span_id=span_a).get().status
            == EvalEntryStatus.PENDING
        )
        assert (
            _live(task, observation_span_id=span_b).get().status
            == EvalEntryStatus.ERRORED
        )
