"""Durable issue evaluator shared by publication wakes and the five-minute sweep."""

import copy
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID

import psycopg
import structlog
from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import BigIntegerField, F, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone
from temporalio import activity

from tfc.temporal.common.db_limits import local_limits
from tfc.temporal.drop_in import temporal_activity
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.services.feed_escalation_inputs import (
    CountUnavailable,
    count_occurrences,
    evidence_since,
)
from tracer.services.feed_escalation_policy import (
    ALGORITHM_VERSION,
    CADENCE,
    evaluate,
    settled_boundary,
)
from tracer.services.feed_escalation_settings import get_policy_snapshot, lock_policy

logger = structlog.get_logger(__name__)

# Rows written before 0117, or by old pods during the rollout, carry legacy
# ownership. Open ones join automation and become system-owned on the first
# enabled write; resolved and acknowledged values stay out of it.
AUTOMATIC_ORIGINS = ("system", "legacy_unknown")

# The occurrence count ran past its statement limit or waited past its lock
# limit. Recorded apart from other failures so a limit that is too tight can be
# told from a broken count.
COUNT_TIMED_OUT = "CountTimedOut"
# A count at least this slow is logged with its duration, so the read limit can
# be set from real latencies.
_SLOW_COUNT_MS = 5_000


def _eligible():
    mode = settings.ERROR_FEED_ESCALATION_MODE
    qs = (
        TraceErrorGroup.no_workspace_objects.filter(
            target_type="error_feed",
            status_origin__in=AUTOMATIC_ORIGINS,
            source__in=settings.ERROR_FEED_ESCALATION_SOURCES,
            status__in=["for_review", "reopened", "escalating"],
            project__workspace__isnull=False,
            project__deleted=False,
            project__workspace__deleted=False,
            project__workspace__is_active=True,
        )
        .exclude(issue_state__dirty=True)
        .exclude(issue_state__retired=True)
    )
    workspaces = settings.ERROR_FEED_ESCALATION_WORKSPACE_IDS
    if mode not in {"shadow", "enabled"}:
        return qs.none()
    if "*" not in workspaces and (mode == "enabled" or workspaces):
        qs = qs.filter(project__workspace_id__in=workspaces)
    return qs


@contextmanager
def _bounded_transaction(*, read: bool = False):
    """A transaction whose statements and lock waits are bounded, so a slow
    query or a held row lock fails this issue with a DatabaseError instead of
    holding a worker thread. Reads get a longer statement budget."""
    statement_ms = (
        getattr(settings, "ERROR_FEED_ESCALATION_READ_TIMEOUT_MS", 60_000)
        if read
        else getattr(settings, "ERROR_FEED_ESCALATION_STATEMENT_TIMEOUT_MS", 10_000)
    )
    lock_ms = getattr(settings, "ERROR_FEED_ESCALATION_LOCK_TIMEOUT_MS", 3_000)
    with transaction.atomic(), local_limits(statement_ms=statement_ms, lock_ms=lock_ms):
        yield


def _limit_reached(exc: BaseException | None) -> bool:
    """A statement cancelled by ``statement_timeout`` or a lock wait ended by
    ``lock_timeout``, under the DatabaseError Django raises for it."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(
            exc, psycopg.errors.QueryCanceled | psycopg.errors.LockNotAvailable
        ):
            return True
        exc = exc.__cause__
    return False


def _input_revision(cluster):
    return cluster.escalation_state.get("pending_input_revision", 0)


def request_evaluation(cluster_id, *, structural=False, now=None):
    """Persist pending work inside the publication transaction, wake after commit."""
    now = now or timezone.now()
    with transaction.atomic():
        cluster = (
            TraceErrorGroup.no_workspace_objects.select_for_update()
            .filter(
                pk=cluster_id,
                target_type="error_feed",
                status_origin__in=AUTOMATIC_ORIGINS,
            )
            .first()
        )
        if cluster is None:
            return
        state = dict(cluster.escalation_state)
        already_pending = state.get("pending_input_revision", 0) != state.get(
            "evaluated_input_revision", 0
        )
        state["pending_input_revision"] = state.get("pending_input_revision", 0) + 1
        if structural:
            state["membership_reset_revision"] = (
                state.get("membership_reset_revision", 0) + 1
            )
        cluster.escalation_state = state
        cluster.escalation_next_evaluation_at = now
        cluster.save(
            update_fields=[
                "escalation_state",
                "escalation_next_evaluation_at",
                "updated_at",
            ]
        )
        if not already_pending:
            transaction.on_commit(lambda: _wake_issue(str(cluster_id)))


def _wake_issue(cluster_id):
    try:
        evaluate_feed_issue.delay(cluster_id)
    except Exception:
        logger.exception("feed_escalation_wake_failed", cluster_id=cluster_id)


def _locked_issue(cluster_id, workspace_id):
    """Policy is already locked; follow scope → grouping state → issue order."""
    reference = (
        TraceGroupingIssueState.no_workspace_objects.filter(cluster_id=cluster_id)
        .values("scope_id")
        .first()
    )
    grouping = None
    if reference:
        scope = TraceGroupingScope.no_workspace_objects.select_for_update().get(
            pk=reference["scope_id"]
        )
        grouping = TraceGroupingIssueState.no_workspace_objects.select_for_update().get(
            cluster_id=cluster_id,
            scope=scope,
        )
        if grouping.dirty or grouping.retired:
            return None, grouping
    cluster = (
        _eligible()
        .select_for_update(of=("self",))
        .select_related("project")
        .filter(
            pk=cluster_id,
            project__workspace_id=workspace_id,
        )
        .first()
    )
    return cluster, grouping


def evaluate_issue(cluster_id, *, now=None):
    now = now or timezone.now()
    boundary = settled_boundary(now)
    snapshot = _eligible().select_related("project").filter(pk=cluster_id).first()
    if snapshot is None:
        return "skipped"
    workspace_id = snapshot.project.workspace_id
    policy, policy_saved_at = get_policy_snapshot(workspace_id)
    if (
        policy.revision > 0
        and policy_saved_at is not None
        and snapshot.escalation_state.get("evaluated_policy_revision")
        != policy.revision
        and boundary <= settled_boundary(policy_saved_at)
    ):
        with _bounded_transaction():
            locked_policy = lock_policy(workspace_id)
            cluster, _grouping = _locked_issue(cluster_id, workspace_id)
            if (
                cluster is None
                or locked_policy.revision != policy.revision
                or cluster.status_revision != snapshot.status_revision
                or cluster.escalation_state != snapshot.escalation_state
            ):
                return "stale"
            cluster.escalation_state = {
                **cluster.escalation_state,
                "attempted_policy_revision": policy.revision,
            }
            cluster.escalation_next_evaluation_at = (
                settled_boundary(policy_saved_at) + CADENCE + timedelta(minutes=10)
            )
            cluster.save(
                update_fields=[
                    "escalation_state",
                    "escalation_next_evaluation_at",
                    "updated_at",
                ]
            )
        return "skipped"
    if snapshot.escalation_state.get("evaluation_error") == "CountUnavailable":
        from tracer.services.feed_escalation_evidence import prepare_issue_evidence

        repaired = prepare_issue_evidence(
            snapshot.pk, now=now, since=evidence_since(boundary)
        )
        if repaired["prepared"]:
            # Preparation bumped the durable input revision; read a new snapshot.
            return "stale"
    input_revision = _input_revision(snapshot)
    grouping_revision = (
        TraceGroupingIssueState.no_workspace_objects.filter(cluster_id=cluster_id)
        .values_list("membership_revision", flat=True)
        .first()
    )
    saved = copy.deepcopy(snapshot.escalation_state)
    mode = settings.ERROR_FEED_ESCALATION_MODE
    structural = saved.get("membership_reset_revision", 0) != saved.get(
        "evaluated_membership_reset_revision", 0
    )
    progress = dict(saved.get("progress", {}))
    status = (
        saved.get("shadow_status", snapshot.status)
        if mode == "shadow"
        else snapshot.status
    )
    live_baseline = saved.get("live_frozen_baseline")
    if snapshot.status == "escalating" and live_baseline is None:
        live_baseline = progress.get("frozen_baseline")
    if saved.get("evaluation_mode") and saved["evaluation_mode"] != mode:
        status = snapshot.status
        progress.update(
            entry_checks=0,
            recovery_checks=0,
            frozen_baseline=live_baseline if status == "escalating" else None,
        )
    if structural:
        # Membership invalidation ends only system-owned episodes. It never
        # changes F6 protection, and new volume requires fresh confirmation.
        status, progress = ("reopened" if status == "reopened" else "for_review"), {}
    error = None
    count_started = monotonic()
    try:
        # Mostly PostgreSQL aggregates; a session-target eval issue also reads
        # ClickHouse once, with this read transaction open.
        with _bounded_transaction(read=True):
            counts = count_occurrences(snapshot, boundary, now=now)
        count_ms = int((monotonic() - count_started) * 1000)
        if count_ms >= _SLOW_COUNT_MS:
            logger.info(
                "feed_escalation_count_slow",
                cluster_id=str(cluster_id),
                count_ms=count_ms,
            )
        decision = evaluate(
            status=status,
            origin="system",  # _eligible() admits only automatic ownership.
            state=progress,
            counts=counts,
            policy=policy,
            boundary=boundary,
            input_revision=input_revision,
        )
    except (CountUnavailable, ValueError, DatabaseError) as exc:
        error = COUNT_TIMED_OUT if _limit_reached(exc) else type(exc).__name__
        logger.warning(
            "feed_escalation_calculation_failed",
            cluster_id=str(cluster_id),
            error=error,
            elapsed_ms=int((monotonic() - count_started) * 1000),
        )

    with _bounded_transaction():
        locked_policy = lock_policy(workspace_id)
        cluster, grouping = _locked_issue(cluster_id, workspace_id)
        if cluster is None:
            return "skipped"
        if (
            locked_policy.revision != policy.revision
            or cluster.status_revision != snapshot.status_revision
            or _input_revision(cluster) != input_revision
            or cluster.escalation_state != saved
            or (grouping.membership_revision if grouping else None) != grouping_revision
        ):
            # The original pending request remains durable. Never apply stale evidence.
            return "stale"
        from tracer.services.feed_alerts.events import (
            issue_snapshot,
            record_issue_event,
        )

        alert_before = issue_snapshot(cluster)
        state = dict(cluster.escalation_state)
        if error:
            old_progress = dict(state.get("progress", {}))
            old_progress["entry_checks"] = old_progress["recovery_checks"] = 0
            if status in {"for_review", "reopened"}:
                old_progress["frozen_baseline"] = None
            state["progress"] = old_progress
            state["evaluation_error"] = error
            state["attempted_policy_revision"] = policy.revision
            # Last successful reason/timestamp remains visible.
            cluster.escalation_next_evaluation_at = now + CADENCE
        else:
            last = progress.get("last_boundary")
            if last and boundary.isoformat() < last:
                return "stale"
            state.update(
                {
                    "progress": decision.state,
                    "algorithm_version": ALGORITHM_VERSION,
                    "evaluation_mode": mode,
                    "evaluated_policy_revision": policy.revision,
                    "evaluated_input_revision": input_revision,
                    "evaluated_membership_reset_revision": state.get(
                        "membership_reset_revision", 0
                    ),
                    "evaluation_error": None,
                    "attempted_policy_revision": policy.revision,
                    "reason": {
                        "current_count": counts.current,
                        "affected_trace_count": counts.affected_traces,
                        "historical_count": counts.historical,
                        "baseline": float(decision.baseline),
                        "baseline_exact": str(decision.baseline),
                        "entry_threshold": float(decision.entry_threshold),
                        "recovery_threshold": float(decision.recovery_threshold),
                        "unit": counts.unit,
                        "window_start": (boundary - timedelta(hours=1)).isoformat(),
                        "window_end": boundary.isoformat(),
                        "evaluated_at": now.isoformat(),
                        "algorithm_version": ALGORITHM_VERSION,
                        "policy_revision": policy.revision,
                        "input_revision": input_revision,
                        "effective_settings": policy.values(),
                        "entry_checks": decision.state.get("entry_checks", 0),
                        "recovery_checks": decision.state.get("recovery_checks", 0),
                        "transition_reason": "membership_changed"
                        if structural
                        else (
                            "confirmed_growth"
                            if decision.status == "escalating" and decision.transitioned
                            else "confirmed_recovery"
                            if decision.transitioned
                            else "evaluated"
                        ),
                    },
                }
            )
            if mode == "shadow":
                state["shadow_status"] = decision.status
                state["live_frozen_baseline"] = live_baseline
            else:
                state.pop("shadow_status", None)
                state["live_frozen_baseline"] = (
                    decision.state.get("frozen_baseline")
                    if decision.status == "escalating"
                    else None
                )
            if mode == "enabled":
                cluster.status_origin = "system"
            if mode == "enabled" and decision.status != cluster.status:
                cluster.status = decision.status
                cluster.status_revision += 1
                cluster.status_changed_at = now
                cluster.status_changed_by = None
            pending_candidate = decision.state.get("entry_checks", 0) > 0
            next_boundary = boundary + CADENCE + timedelta(minutes=10)
            cluster.escalation_next_evaluation_at = (
                next_boundary
                if (decision.status == "escalating" or pending_candidate)
                else None
            )
            if counts.next_occurrence_at is not None:
                eligible_at = (
                    settled_boundary(counts.next_occurrence_at + timedelta(minutes=10))
                    + CADENCE
                    + timedelta(minutes=10)
                )
                cluster.escalation_next_evaluation_at = min(
                    cluster.escalation_next_evaluation_at or eligible_at,
                    eligible_at,
                )
        cluster.escalation_state = state
        cluster.save(
            update_fields=[
                "status",
                "status_origin",
                "status_revision",
                "status_changed_at",
                "status_changed_by",
                "escalation_state",
                "escalation_next_evaluation_at",
                "updated_at",
            ]
        )
        if cluster.status != alert_before["status"]:
            record_issue_event(
                cluster=cluster,
                before=alert_before,
                source_key=f"escalation:{cluster.pk}:{cluster.status_revision}",
            )
        if not error and (decision.transitioned or structural):
            logger.info(
                "feed_escalation_decision",
                cluster_id=str(cluster.pk),
                workspace_id=str(workspace_id),
                mode=mode,
                previous_status=status,
                decision_status=decision.status,
                boundary=boundary.isoformat(),
                policy_revision=policy.revision,
                current_count=counts.current,
                baseline_exact=str(decision.baseline),
                transition_reason=state["reason"]["transition_reason"],
            )
    return "error" if error else "evaluated"


def _due_issues(now, workspace_id=None):
    qs = _eligible().annotate(
        current_policy_revision=Coalesce(
            F("project__workspace__feed_escalation_policy__revision"),
            Value(0),
            output_field=BigIntegerField(),
        ),
        evaluated_policy_revision=Cast(
            KeyTextTransform("evaluated_policy_revision", "escalation_state"),
            BigIntegerField(),
        ),
        attempted_policy_revision=Cast(
            KeyTextTransform("attempted_policy_revision", "escalation_state"),
            BigIntegerField(),
        ),
    )
    # Failed inputs wait for their retry time. A newly saved policy still wakes
    # them immediately; unchanged policy mismatch must not create a tight loop.
    policy_request = (
        Q(evaluated_policy_revision__isnull=True)
        | ~Q(evaluated_policy_revision=F("current_policy_revision"))
    ) & (
        Q(attempted_policy_revision__isnull=True)
        | ~Q(attempted_policy_revision=F("current_policy_revision"))
    )
    qs = qs.filter(
        Q(escalation_next_evaluation_at__lte=now)
        | Q(status="escalating", escalation_next_evaluation_at__isnull=True)
        | policy_request
    )
    if workspace_id:
        qs = qs.filter(project__workspace_id=workspace_id)
    return qs


def sweep_issues(*, now=None, workspace_id=None, limit=100, exclude_ids=()):
    """Bounded, oldest-due selection; policy mismatch survives a lost wake."""
    now = now or timezone.now()
    if not 1 <= limit <= 500:
        raise ValueError("Sweep limit must be between 1 and 500")
    qs = _due_issues(now, workspace_id).exclude(pk__in=exclude_ids)
    ids = list(
        qs.order_by("escalation_next_evaluation_at", "id").values_list("id", flat=True)[
            :limit
        ]
    )
    result = {"evaluated": 0, "error": 0, "stale": 0, "skipped": 0}
    for cluster_id in ids:
        outcome = evaluate_issue(cluster_id, now=now)
        result[outcome] += 1
    return result


@temporal_activity(time_limit=300, queue="tasks_s")
def evaluate_feed_issue(cluster_id: str):
    return evaluate_issue(cluster_id)


SWEEP_BUDGET_SECONDS = 240
# Room left before start-to-close to finish the issue in hand and report.
SWEEP_TIMEOUT_MARGIN_SECONDS = 45


def _activity_seconds_left(default: float) -> float:
    """Seconds left of this attempt's start-to-close, counted from when the
    activity started, not from when its thread did; ``default`` outside one.

    Temporal enforces the timeout on the wall clock, so elapsed time is read
    from the system clock, not from ``timezone.now``, which callers may pin
    to a fixed evaluation boundary."""
    if not activity.in_activity():
        return default
    info = activity.info()
    if info.start_to_close_timeout is None:
        return default
    elapsed = (datetime.now(UTC) - info.started_time).total_seconds()
    return info.start_to_close_timeout.total_seconds() - elapsed


def _activity_cancelled() -> bool:
    return activity.in_activity() and activity.is_cancelled()


# A periodic sweep: never retried, and it never re-enqueues itself. Retries and
# random-id continuations multiplied into a chain that filled the worker's
# threads; the five-minute schedule resumes whatever is still due.
@temporal_activity(time_limit=300, queue="tasks_s", max_retries=0)
def sweep_feed_escalations(workspace_id: str | None = None):
    now, started = timezone.now(), monotonic()
    attempted: set[UUID] = set()
    result = {"evaluated": 0, "error": 0, "stale": 0, "skipped": 0}
    # An attempt that waited for a thread has less than its full time left.
    budget = min(
        SWEEP_BUDGET_SECONDS,
        _activity_seconds_left(300) - SWEEP_TIMEOUT_MARGIN_SECONDS,
    )
    if budget <= 0:
        return result
    while monotonic() - started < budget:
        with _bounded_transaction(read=True):
            ids = list(
                _due_issues(now, workspace_id)
                .exclude(pk__in=attempted)
                .order_by("escalation_next_evaluation_at", "id")
                .values_list("id", flat=True)[:500]
            )
        if not ids:
            return result
        for cluster_id in ids:
            if _activity_cancelled():
                return result
            try:
                outcome = evaluate_issue(cluster_id, now=now)
            except DatabaseError:
                # A lock or statement failure ends this issue, not the sweep.
                logger.exception(
                    "feed_escalation_sweep_issue_failed", cluster_id=str(cluster_id)
                )
                outcome = "error"
            result[outcome] += 1
            attempted.add(cluster_id)
            if monotonic() - started >= budget:
                break
    return result
