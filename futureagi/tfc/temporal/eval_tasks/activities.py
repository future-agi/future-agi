"""Temporal activities for per-task eval execution.

Each activity is a thin async wrapper over a sync helper that reloads its
target by id and delegates to the eval-task services (reconciler, entry store,
run_entry, reaper) and the progress selectors. The sync helpers hold all the
logic and are unit-tested directly; the wrappers add heartbeating and OTel
context propagation, mirroring ``tfc/temporal/evaluations/activities.py``.
"""

import asyncio
import time
from contextlib import nullcontext
from typing import Any

import structlog
from django.db import close_old_connections, connection, transaction
from temporalio import activity
from temporalio.exceptions import ApplicationError

from tfc.telemetry import otel_sync_to_async
from tfc.temporal.common.heartbeat import Heartbeater
from tfc.temporal.eval_tasks.db_errors import (
    database_control_activity,
    database_control_errors,
)
from tfc.temporal.eval_tasks.types import (
    CheckedReapInput,
    CheckedReconcileInput,
    ClaimBatchInput,
    ClaimBatchOutput,
    FinalizeInput,
    FinalizeOutput,
    ReapOutput,
    ReconcileActivityOutput,
    RequeueEntriesInput,
    RequeueEntriesOutput,
    RunEntryInput,
    RunEntryOutput,
    SetStatusInput,
    SetStatusOutput,
    TaskStateInput,
    TaskStateOutput,
    WorkflowLabelsInput,
    WorkflowLabelsOutput,
)
from tracer.services.eval_tasks.ch_guardrails import eval_ch_guardrails
from tracer.services.eval_tasks.failure_alert import notify_eval_task_failed

# One structured line per control step, so a task that stops draining is
# visible on a dashboard instead of only in the entry table. Every field is a
# count or task-level state: an eval entry's payload is customer data and never
# goes in a log line.
logger = structlog.get_logger(__name__)

# =============================================================================
# Synchronous helpers (the testable core)
# =============================================================================


INSTANT_EVAL_DENIED_MESSAGE = "Instant eval isn't available to this organization."


def _require_instant_eval_license(task) -> None:
    """Refuse a task started by Instant eval when its organization may not
    use Instant eval, with a non-retryable error the workflow fails on.

    Instant eval is Enterprise-only. Its views check the license on every
    request; this covers a run on an install without it (the license lapsed,
    or the run predates the gate). Other eval tasks are not affected.
    """
    from tfc.capabilities.service import refusal_message
    from tracer.services.instant_eval_rows import RUN_MARKER

    filters = getattr(task, "filters", None)
    if not isinstance(filters, dict) or not filters.get(RUN_MARKER):
        return
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )
    from tracer.models.instant_eval import InstantEvalRun

    org_id = (
        InstantEvalRun.objects.filter(eval_task_id=task.id)
        .values_list("organization_id", flat=True)
        .first()
    )
    if org_id is None:
        # An Instant eval task with no run row has no organization to check:
        # refused, never run unchecked.
        raise ApplicationError(
            INSTANT_EVAL_DENIED_MESSAGE, type="CapabilityDenied", non_retryable=True
        )
    try:
        check_ee_feature(EEFeature.INSTANT_EVAL, org_id=str(org_id))
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            # The entitlement service could not answer: retry the stage,
            # don't end the run on a denial it never made.
            raise ApplicationError(
                ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
                type="CapabilityUnavailable",
            ) from None
        raise ApplicationError(
            refusal_message(exc, INSTANT_EVAL_DENIED_MESSAGE),
            type="CapabilityDenied",
            non_retryable=True,
        ) from None


def _reconcile_sync(task_id: str, *, require_running: bool = False) -> dict:
    """Make the task's live entries match its desired (sampled rows × evals) set.

    Creates the missing pending entries, re-queues stale/errored ones, and drops
    out-of-scope pending ones — idempotent, so re-running it is a no-op. Returns
    the create/requeue/drop counts. The historical run calls it once up front;
    the continuous loop calls it repeatedly to pull in newly-arrived rows.
    """
    close_old_connections()
    try:
        from tracer.models.eval_task import EvalTask
        from tracer.services.eval_tasks.reconciler import reconcile
        from tracer.services.eval_tasks.running_task import (
            InactiveTask,
            locked_running_task,
        )

        try:
            with eval_ch_guardrails():
                if require_running:
                    with transaction.atomic():
                        task = locked_running_task(task_id)
                    _require_instant_eval_license(task)
                    # The CH stream stays outside the lock. Each write rechecks
                    # the primary row in its own bounded transaction.
                    result = reconcile(task, require_running=True)
                else:
                    task = EvalTask.objects.get(id=task_id)
                    _require_instant_eval_license(task)
                    result = reconcile(task)
        except InactiveTask as exc:
            return {
                "task_id": task_id,
                "created": 0,
                "requeued": 0,
                "dropped": 0,
                "inactive_status": exc.status,
            }
        return {
            "task_id": str(task_id),
            "created": result.created,
            "requeued": result.requeued,
            "dropped": result.dropped,
        }
    finally:
        close_old_connections()


# Row selection that cannot read span content for now (replica lag, the read
# kill switch, a failed items query or schema probe) ends the reconcile with
# this retryable error type. Both workflows wait and select again on it
# (``workflows._SELECTION_DEFERRED_TYPE`` names the same type); neither fails
# the task.
SELECTION_DEFERRED_TYPE = "EvalTaskSelectionDeferred"
_SELECTION_DEFERRED_MESSAGE = (
    "Evaluation task row selection is waiting for span content to become "
    "readable ({code}). It is retried automatically."
)
_SELECTION_PAUSED_MESSAGE = (
    "Row selection paused: the task's filters or sampling settings need span "
    "content that cannot be read exactly ({code}). Change the filters or the "
    "sampling settings, then resume the task."
)
# The code recorded for content that is gone (a missing item, a checksum
# mismatch), which carries no code of its own.
_CONTENT_UNAVAILABLE_CODE = "content_unavailable"


def _selection_refusal(exc: BaseException) -> Exception | None:
    """The trajectory refusal that ended a row selection, or None.

    The two typed trajectory errors are returned as they are. A ClickHouse
    statement failed by a logical-content marker that reached here untyped is
    typed here, with the code the marker names."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        TrajectoryHydrationUnavailable,
    )
    from tracer.services.clickhouse.v2.trajectory_sql import logical_content_error

    if isinstance(exc, (TrajectoryHydrationUnavailable, TrajectoryContentUnavailable)):
        return exc
    return logical_content_error(exc)


def _selection_refusal_retryable(refusal: Exception, read_state=None) -> bool:
    """Whether selecting again later can succeed.

    A ``TrajectoryHydrationUnavailable`` says so itself (``retryable``: lag,
    the read kill switch, a failed items query or schema probe). Content
    reported gone while the kill switch is on comes back when the switch is
    lifted, so it is retryable then; otherwise it is not.

    ``read_state`` is the state the refused selection read its content
    under. It decides, so a switch lifted after the refusal still defers
    (the next selection reads the content). Only a selection that read no
    state (None) is decided by the state read now."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
        TrajectoryReadState,
        trajectory_read_state,
    )

    if isinstance(refusal, TrajectoryHydrationUnavailable):
        return refusal.retryable
    if read_state is not None:
        return read_state is TrajectoryReadState.KILLED
    try:
        return trajectory_read_state() is TrajectoryReadState.KILLED
    except TrajectoryHydrationUnavailable:
        # The read state cannot be resolved right now: wait, never pause.
        return True


def _pause_unreadable_selection_sync(task_id: str, code: str) -> dict:
    """Pause a task whose row selection cannot be answered exactly, and say why.

    Called when selection refuses for good: the task's filters or sampling
    settings need span content that cannot be read exactly (a deterministic
    trajectory refusal, or content that is gone). Selecting again returns the
    same refusal, so the task is paused rather than failed. The transition is
    taken under the task's row lock and only from an active status: a task
    that is already paused, removed, completed or failed keeps its status.
    One task-level ``failed_spans`` entry names the reason, recorded once
    however many times the selection is refused. Resume selects again.

    Returns the reconcile activity's result with no work done and
    ``inactive_status`` set to the task's status, so the workflow stops
    without claiming anything.
    """
    close_old_connections()
    try:
        from tracer.models.eval_task import EvalTaskStatus
        from tracer.services.eval_tasks.running_task import (
            InactiveTask,
            locked_running_task,
        )

        reason = {
            "observation_span_id": None,
            "custom_eval_config_id": None,
            "error": _SELECTION_PAUSED_MESSAGE.format(code=code),
        }
        with transaction.atomic():
            try:
                task = locked_running_task(task_id)
            except InactiveTask as exc:
                status = exc.status
            else:
                failed = list(task.failed_spans or [])
                if reason not in failed:
                    failed.append(reason)
                task.status = EvalTaskStatus.PAUSED
                task.failed_spans = failed
                task.save(update_fields=["status", "failed_spans", "updated_at"])
                status = str(EvalTaskStatus.PAUSED)
        logger.warning(
            "eval_task_selection_paused",
            task_id=str(task_id),
            code=code,
            status=status,
        )
        return {
            "task_id": str(task_id),
            "created": 0,
            "requeued": 0,
            "dropped": 0,
            "inactive_status": status,
        }
    finally:
        close_old_connections()


def _unreadable_selection_sync(
    task_id: str, refusal: Exception, read_state=None
) -> dict:
    """Answer a row selection that span content refused.

    A refusal that can clear raises the retryable ``EvalTaskSelectionDeferred``
    (the message names the refusal's code, never any content): the activity's
    retry policy selects again with backoff, then the workflow waits and
    selects again, and the task is never failed for it. A refusal that cannot
    clear pauses the task with its reason (``_pause_unreadable_selection_sync``)
    and returns that result. ``read_state`` is the trajectory read state the
    refused selection used (None when it read none), see
    ``_selection_refusal_retryable``.
    """
    code = str(getattr(refusal, "code", "") or _CONTENT_UNAVAILABLE_CODE)
    if _selection_refusal_retryable(refusal, read_state):
        logger.warning("eval_task_selection_deferred", task_id=str(task_id), code=code)
        raise ApplicationError(
            _SELECTION_DEFERRED_MESSAGE.format(code=code),
            type=SELECTION_DEFERRED_TYPE,
            non_retryable=False,
        ) from None
    return _pause_unreadable_selection_sync(task_id, code)


def _claim_batch_sync(task_id: str, n: int) -> dict:
    """Atomically claim up to ``n`` pending entries and flip them to running.

    Uses ``SELECT ... FOR UPDATE SKIP LOCKED`` so concurrent claims never grab
    the same row, then returns the claimed entry ids for the workflow to fan out
    one ``run_eval_entry`` activity per id. Returns ``{"entry_ids": []}`` when no
    pending work remains, which the drain loop treats as "batch is drained".

    With nothing to claim, ``retry_in`` is added when a running historical task
    still has entries waiting for the task its run condition reads: the seconds
    until the first of them may be claimed. A continuous task polls anyway.
    """
    close_old_connections()
    try:
        from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
        from tracer.services.eval_tasks.entries import (
            claim_pending_batch,
            seconds_until_due,
        )

        task = EvalTask.objects.get(id=task_id)
        _require_instant_eval_license(task)
        # claim_pending_batch uses transaction.atomic() on the default writer.
        # A failure opening that connection cannot have claimed any entries.
        # Once SQL is submitted, conservatively treat a lost reply as uncertain,
        # including a disconnect while committing after the UPDATE succeeds.
        submitted = False

        def track_submission(execute, sql, params, many, context):
            nonlocal submitted
            submitted = True
            return execute(sql, params, many, context)

        with (
            database_control_errors(
                task_id=str(task_id),
                control_activity="claim_eval_batch_activity",
                claim=True,
                claim_submitted=lambda: submitted,
            ),
            connection.execute_wrapper(track_submission),
        ):
            entries = claim_pending_batch(task, n)
        claimed: dict[str, Any] = {"entry_ids": [str(e.id) for e in entries]}
        if (
            not entries
            and task.run_condition
            and task.run_type != RunType.CONTINUOUS
            and task.status == EvalTaskStatus.RUNNING
        ):
            retry_in = seconds_until_due(task)
            if retry_in is not None:
                claimed["retry_in"] = retry_in
        return claimed
    finally:
        close_old_connections()


def _task_paused(task_id) -> bool:
    from tracer.models.eval_task import EvalTask, EvalTaskStatus

    return EvalTask.objects.filter(id=task_id, status=EvalTaskStatus.PAUSED).exists()


def _run_entry_sync(entry_id: str) -> dict:
    """Run one claimed entry's eval and record its terminal status.

    Delegates to the ``run_entry`` service, which executes the eval, writes the
    result, and stamps the entry ``completed`` / ``errored`` / ``skipped`` plus
    its config hash. Returns ``"deleted"`` if the entry was soft-deleted mid-run
    (a Delete & rerun landing while it ran) or ``"reclaimed"`` if the row is no
    longer under the claim the run took -- refused before the eval, or written
    and fenced out after it -- so the workflow just moves on.
    """
    close_old_connections()
    try:
        from tracer.models.observation_span import EvalEntryStatus, EvalLogger
        from tracer.services.eval_tasks.run_entry import run_entry

        with eval_ch_guardrails():
            # Primary: the workflow claimed this entry moments ago.
            entry = EvalLogger.objects.using("default").filter(id=entry_id).first()
            if entry is None:
                return {"entry_id": str(entry_id), "task_id": "", "status": "deleted"}
            if _task_paused(entry.eval_task_id):
                # Paused after this entry was claimed: a retry (or a launch the
                # workflow had already queued) gives the entry back instead of
                # paying for an answer nobody asked to wait for.
                EvalLogger.objects.filter(
                    id=entry.id, status=EvalEntryStatus.RUNNING
                ).update(status=EvalEntryStatus.PENDING)
                return {
                    "entry_id": str(entry_id),
                    "task_id": str(entry.eval_task_id or ""),
                    "status": "paused",
                }
            return {
                "entry_id": str(entry_id),
                # Carried so the activity wrapper can log which task this run
                # belonged to without ever naming the entry.
                "task_id": str(entry.eval_task_id or ""),
                "status": str(run_entry(entry)),
            }
    finally:
        close_old_connections()


def _fail_entry_sync(entry_id: str) -> dict:
    """Mark an entry errored after its ``run_entry`` activity exhausted its
    retries on an infrastructure fault (worker/DB).

    ``run_entry`` self-converges for eval failures, so an activity reaching this
    path failed at the infra level, not the eval level. Only a still-running
    entry is touched, and only under the claim this read saw, so a late failure
    can't clobber a result that completed or a Delete & rerun that soft-deleted
    the entry, and cannot race a claim taken between this read and its write.

    The failed run's own claim is not available here -- the activity is handed
    an entry id, the same reason ``run_entry``'s fence cannot see a claim
    superseded before it began -- so this is a fence on the current claim, not
    a check that the row is still the one that failed. What keeps those apart
    from each other is upstream: the scheduled sweep asks Temporal before it
    reaps, so no reaper retires the claim of a task whose workflow is still
    progressing (``tracer.services.eval_tasks.recovery.recover_task``).

    Returns ``"noop"`` when it wrote nothing, so the caller never records a
    terminal outcome the entry table did not take.
    """
    close_old_connections()
    try:
        from tracer.models.custom_eval_config import CustomEvalConfig
        from tracer.models.observation_span import EvalEntryStatus, EvalLogger
        from tracer.services.eval_tasks.config_hash import resolved_config_hash
        from tracer.services.eval_tasks.entries import mark_terminal

        # Primary: the claim this fences on was written moments ago.
        entry = (
            EvalLogger.objects.using("default")
            .filter(id=entry_id, status=EvalEntryStatus.RUNNING)
            .first()
        )
        if entry is None:
            return {"entry_id": str(entry_id), "status": "noop"}
        # Primary, as run_entry reads it: stamp the hash of the config the
        # failed run used, not an older one a lagging replica still holds.
        config = CustomEvalConfig.objects.using("default").get(
            id=entry.custom_eval_config_id
        )
        landed = mark_terminal(
            entry,
            EvalEntryStatus.ERRORED,
            config_hash=resolved_config_hash(config),
            error=True,
            error_message="run_entry activity failed after retries",
            # This caller reads the row itself rather than running under a
            # ``running_entry_epoch`` scope, so it fences on its own read.
            epoch=entry.updated_at,
        )
        if not landed:
            return {"entry_id": str(entry_id), "status": "noop"}
        return {"entry_id": str(entry_id), "status": str(EvalEntryStatus.ERRORED)}
    finally:
        close_old_connections()


def _requeue_lost_entry_sync(entry_id: str) -> dict:
    """Give a lost worker's entry back once, durably across workflow hops.

    ``attempts`` already bounds infrastructure recovery in the reaper. Pause
    requeues do not increment it, so pausing cannot spend this recovery retry.
    Lock the row so an activity retry cannot increment it twice or clobber a
    completed answer.
    """
    close_old_connections()
    try:
        from django.db import transaction
        from django.utils import timezone

        from tracer.models.custom_eval_config import CustomEvalConfig
        from tracer.models.observation_span import EvalEntryStatus, EvalLogger
        from tracer.services.eval_tasks.config_hash import resolved_config_hash
        from tracer.services.eval_tasks.entries import mark_terminal

        with transaction.atomic():
            entry = EvalLogger.objects.select_for_update().filter(id=entry_id).first()
            if entry is None:
                return {"entry_id": str(entry_id), "status": "deleted"}
            if entry.status != EvalEntryStatus.RUNNING:
                return {"entry_id": str(entry_id), "status": str(entry.status)}
            if entry.attempts < 1:
                EvalLogger.objects.filter(id=entry.id).update(
                    status=EvalEntryStatus.PENDING,
                    attempts=entry.attempts + 1,
                    updated_at=timezone.now(),
                )
                return {
                    "entry_id": str(entry_id),
                    "status": str(EvalEntryStatus.PENDING),
                }
            # Primary, as run_entry reads it, for the hash stamped below.
            config = CustomEvalConfig.objects.using("default").get(
                id=entry.custom_eval_config_id
            )
            mark_terminal(
                entry,
                EvalEntryStatus.ERRORED,
                config_hash=resolved_config_hash(config),
                error=True,
                error_message="Evaluation worker was lost after its recovery retry.",
                epoch=entry.updated_at,
            )
            return {"entry_id": str(entry_id), "status": str(EvalEntryStatus.ERRORED)}
    finally:
        close_old_connections()


def _reap_sync(
    task_id: str,
    older_than_seconds: int,
    max_attempts: int,
    workflow_confirmed_stopped: bool = False,
    *,
    require_running: bool = False,
    no_dispatch_in_flight: bool = False,
    own_claims_since: str | None = None,
) -> dict:
    """Reclaim entries stuck running past ``older_than_seconds`` (e.g. a worker
    crashed mid-eval).

    Stale running entries go back to pending with ``attempts`` incremented;
    those already at ``max_attempts`` are marked errored so one poison row can't
    loop forever. Called at workflow start to clear leftovers from a
    previous, crashed execution, and again while a drain waits for claims
    too young to reclaim before it can finalize.

    The requested threshold is raised to ``MIN_STALE_RUNNING_SECONDS`` unless
    the starter's describe established that nothing was draining the task,
    which ``workflow_confirmed_stopped`` carries. Blind, ``ReapInput``'s 600 s
    default is inside the window an activity of a since-closed execution can
    still be running in, and reaping there requeues a live run and pays for it
    twice; with the describe behind it, 600 s is what Resume and Edit → Save
    need in order to reclaim anything at all. The decision itself lives in
    ``effective_stale_seconds``, and applying it here rather than in the
    workflow keeps the threshold out of the replayed command stream.

    A continuous run's periodic reap sends ``no_dispatch_in_flight`` with
    ``own_claims_since``, its start. Rows last stamped at or after that start
    get the requested threshold (``effective_stale_seconds``); older rows keep
    the floor, and so does every row when ``own_claims_since`` is missing.

    Returns ``{"requeued", "failed", "older_than_seconds"}``, the last being the
    threshold actually applied so the activity logs what it did, not what it
    was asked for. A periodic reap adds ``own_claims_older_than_seconds``, the
    threshold applied to the run's own rows.
    """
    close_old_connections()
    try:
        from datetime import datetime

        from tracer.models.eval_task import EvalTask
        from tracer.services.eval_tasks.reaper import (
            effective_stale_seconds,
            reap_stale_running,
        )

        stale_seconds = effective_stale_seconds(
            older_than_seconds,
            workflow_confirmed_stopped=workflow_confirmed_stopped,
        )
        own_since = own_seconds = None
        if (
            no_dispatch_in_flight
            and own_claims_since
            and not workflow_confirmed_stopped
        ):
            own_since = datetime.fromisoformat(own_claims_since)
            own_seconds = effective_stale_seconds(
                older_than_seconds, no_dispatch_in_flight=True
            )
        with transaction.atomic() if require_running else nullcontext():
            if require_running:
                from tracer.services.eval_tasks.running_task import (
                    InactiveTask,
                    locked_running_task,
                )

                try:
                    task = locked_running_task(task_id)
                except InactiveTask as exc:
                    return {
                        "requeued": 0,
                        "failed": 0,
                        "older_than_seconds": stale_seconds,
                        "inactive_status": exc.status,
                    }
            else:
                task = EvalTask.objects.get(id=task_id)
            requeued, failed = reap_stale_running(
                task,
                older_than_seconds=stale_seconds,
                max_attempts=max_attempts,
                own_claims_since=own_since,
                own_older_than_seconds=own_seconds,
            )
        result = {
            "requeued": requeued,
            "failed": failed,
            "older_than_seconds": stale_seconds,
        }
        if own_seconds is not None:
            result["own_claims_older_than_seconds"] = own_seconds
        return result
    finally:
        close_old_connections()


def _get_task_state_sync(task_id: str) -> dict:
    """Read the control state the drain loop checks between batches.

    Returns ``active`` (False once the task is paused/deleted/failed — the
    workflow then exits cleanly) and ``has_undrained_work`` (any entry still
    pending/running). Keeping the status-enum comparison here means the workflow
    stays free of Django imports.
    """
    close_old_connections()
    try:
        from tracer.models.eval_task import EvalTask, EvalTaskStatus
        from tracer.selectors.eval_tasks.progress import has_undrained_work

        task = EvalTask.objects.get(id=task_id)
        inactive = {
            EvalTaskStatus.PAUSED,
            EvalTaskStatus.DELETED,
            EvalTaskStatus.FAILED,
        }
        return {
            "task_id": str(task_id),
            "status": task.status or "",
            "active": task.status not in inactive,
            "has_undrained_work": has_undrained_work(task),
        }
    finally:
        close_old_connections()


def _get_workflow_labels_sync(task_id: str) -> dict:
    """Fetch the task's Search-Attribute values (org/project/run_type) and memo
    context (names + a config summary) for the workflow to upsert.

    The workflow calls this at the start of every run, so the labels are
    re-applied after each continue-as-new (the values are run-scoped).
    """
    close_old_connections()
    try:
        from tracer.models.eval_task import EvalTask

        task = EvalTask.objects.select_related("project", "project__organization").get(
            id=task_id
        )
        project = task.project
        org = getattr(project, "organization", None)
        # Primary: the workflow reads its labels as it starts, right after the
        # request that set the task's evals.
        eval_count = task.evals.using("default").count()
        config_summary = (
            f"row_type={task.row_type}, sampling={task.sampling_rate}, "
            f"limit={task.spans_limit}, evals={eval_count}"
        )
        return {
            "org_id": str(org.id) if org else "",
            "project_id": str(project.id) if project else "",
            "run_type": task.run_type or "",
            "task_name": task.name or "",
            "project_name": (project.name or "") if project else "",
            "org_name": (org.name or "") if org else "",
            "config_summary": config_summary,
        }
    finally:
        close_old_connections()


def _requeue_entries_sync(task_id: str, entry_ids: list[str]) -> dict:
    """Reset claimed-but-unrun entries (skipped when a pause landed mid-drain)
    from ``running`` back to ``pending`` so a resume re-drains them. Filtered on
    ``running`` so an entry that actually completed in the meantime is untouched.
    """
    close_old_connections()
    try:
        from tracer.models.observation_span import EvalEntryStatus, EvalLogger

        requeued = EvalLogger.objects.filter(
            id__in=entry_ids,
            eval_task_id=task_id,
            status=EvalEntryStatus.RUNNING,
        ).update(status=EvalEntryStatus.PENDING)
        return {"requeued": int(requeued)}
    finally:
        close_old_connections()


def _set_task_status_sync(
    task_id: str,
    status: str,
    expected_status: str | None = None,
    failure_reason: str | None = None,
) -> dict:
    """Set the task's DB ``status`` (the UI's source of truth), optionally only
    when it is currently ``expected_status``.

    The workflow advertises status via a Temporal Search Attribute, but the UI
    reads ``EvalTask.status`` from the DB — so the row must be written here too.
    ``expected_status`` makes the change a guarded, atomic transition: the
    filtered ``update`` touches the row only if it still holds that status, so a
    concurrent pause/delete is never clobbered. The lifecycle timestamp that goes
    with a status is stamped alongside it (``running`` → ``start_time``, terminal
    ``completed``/``failed`` → ``end_time``).
    """
    close_old_connections()
    try:
        from django.db.models import Case, Value, When
        from django.db.models.functions import Coalesce, Greatest, Least
        from django.utils import timezone

        from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType

        now = timezone.now()
        fields: dict = {
            "status": status,
            "failure_reason": failure_reason
            if status == EvalTaskStatus.FAILED
            else None,
        }
        if status == EvalTaskStatus.RUNNING:
            # Continuous start_time is its acceptance/activation floor, not
            # worker startup time. Creation falls back to created_at; a
            # conversion, or an explicit rerun that resets the cursor, persists
            # a new start_time in its edit transaction. Preserve it (and any
            # partial cursor) through outages, restarts and resumes. Without a
            # cursor, a row saved before that floor was persisted starts no
            # earlier than its last acceptance: ``continuous_coverage_floor``,
            # in SQL so the guarded transition stays a single UPDATE.
            fields["start_time"] = Case(
                When(
                    run_type=RunType.CONTINUOUS,
                    continuous_cursor__isnull=True,
                    last_run__isnull=False,
                    then=Greatest(
                        Coalesce("start_time", "created_at"),
                        Least("last_run", Value(now)),
                    ),
                ),
                When(
                    run_type=RunType.CONTINUOUS,
                    then=Coalesce("start_time", "created_at"),
                ),
                default=Value(now),
            )
        elif status in (EvalTaskStatus.COMPLETED, EvalTaskStatus.FAILED):
            fields["end_time"] = now

        qs = EvalTask.objects.filter(id=task_id)
        if expected_status is not None:
            qs = qs.filter(status=expected_status)
        elif status == EvalTaskStatus.FAILED:
            # The fail path is unguarded so it can overwrite any running
            # state, but a user's pause or delete is a decision, not a run
            # state: a failure that lands after it (for example a FAILED write
            # still retrying through a database outage) must not replace it.
            qs = qs.exclude(status__in=(EvalTaskStatus.PAUSED, EvalTaskStatus.DELETED))
        changed = qs.update(**fields)

        starting = (
            status == EvalTaskStatus.RUNNING
            and expected_status == EvalTaskStatus.PENDING
        )
        if starting:
            # The filtered UPDATE above cannot revive a soft-deleted task.
            task = EvalTask.all_objects.using("default").get(id=task_id)
        else:
            task = EvalTask.objects.get(id=task_id)
        deadline = None
        if (
            starting
            and task.run_type == RunType.HISTORICAL
            and task.sampling_policy
            and isinstance(task.sampling_policy, dict)
            and task.sampling_policy.get("mode", "closed") == "closed"
        ):
            from tfc.routers import force_primary
            from tracer.services.eval_tasks.sampling.service import closed_settle_margin
            from tracer.services.instant_eval_rows import is_instant_task

            with force_primary():
                if not is_instant_task(task):
                    deadline = (task.created_at + closed_settle_margin()).isoformat()
        return {
            "task_id": str(task_id),
            "changed": bool(changed),
            "status": EvalTaskStatus.DELETED if task.deleted else task.status or "",
            "first_reconcile_at": deadline,
            # Read off the row already reloaded above; retries are deduped by
            # the alert itself (failure_alert._dedupe_key).
            "failed_continuous": bool(changed)
            and status == EvalTaskStatus.FAILED
            and task.run_type == RunType.CONTINUOUS,
        }
    finally:
        close_old_connections()


def _finalize_task_sync(task_id: str) -> dict:
    """Mark the task completed once the drain is fully done.

    Sets ``status=completed`` + ``end_time`` only when no entry is still
    pending/running; otherwise it's a no-op returning ``finalized=False`` (the
    loop keeps draining). Only the historical workflow calls this at end-of-drain
    — continuous tasks never finalize.

    A task whose weekly spend limit held rows back is not completed: it is
    paused, so Resume takes those rows up again once the limit allows it.
    """
    close_old_connections()
    try:
        from django.utils import timezone

        from tracer.models.eval_task import EvalTask, EvalTaskStatus
        from tracer.selectors.eval_tasks.progress import (
            has_undrained_work,
            held_by_spend_limit,
        )

        task = EvalTask.objects.get(id=task_id)
        if has_undrained_work(task):
            return {
                "task_id": str(task_id),
                "finalized": False,
                "status": task.status or "",
            }
        if held_by_spend_limit(task):
            task.status = EvalTaskStatus.PAUSED
            task.failure_reason = None
            task.save(update_fields=["status", "failure_reason", "updated_at"])
        else:
            task.status = EvalTaskStatus.COMPLETED
            task.failure_reason = None
            task.end_time = timezone.now()
            task.save(update_fields=["status", "failure_reason", "end_time"])
        _prewarm_instant_summary(task_id)
        return {
            "task_id": str(task_id),
            "finalized": True,
            "status": str(task.status),
        }
    finally:
        close_old_connections()


def _prewarm_instant_summary(task_id: str) -> None:
    """An Instant eval run that just finished is counted once now, so whoever
    opens it next reads the count instead of waiting for it. Best effort."""
    try:
        from tracer.models.instant_eval import InstantEvalRun

        if not InstantEvalRun.objects.filter(eval_task_id=task_id).exists():
            return
        from tracer.services.instant_eval_run import prewarm_summary

        prewarm_summary(task_id)
    except Exception:
        logger.warning(
            "instant_eval_prewarm_failed", task_id=str(task_id), exc_info=True
        )


# =============================================================================
# Activities
# =============================================================================


# Poll a busy sampling cohort lease until it can have expired.
_BUSY_LEASE_POLL_SECONDS = 10
_BUSY_LEASE_MARGIN_SECONDS = 30
# How long a claim waits for entries that wait for an upstream task: past the
# longest pause between two looks at one (``gates.UPSTREAM_BACKOFF_CAP``).
_WAITING_CLAIM_SECONDS = 330
_busy_clock = time.monotonic


async def _busy_wait(seconds: float) -> None:
    await asyncio.sleep(seconds)


@activity.defn
@database_control_activity()
async def reconcile_eval_task_activity(
    input: CheckedReconcileInput,
) -> ReconcileActivityOutput:
    from tracer.selectors.eval_tasks.row_resolver import (
        EvalTaskReadBudgetExceeded,
        EvalTaskSelectionRejected,
    )
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        ReadStateSnapshot,
        lazy_read_state_snapshot,
    )
    from tracer.services.eval_tasks.sampling.errors import SamplingReconcileBusy
    from tracer.services.eval_tasks.sampling.service import reconcile_lease_duration

    # The trajectory read state the last selection used: its first read is
    # kept for the rest of that selection, so a refusal is classified by the
    # state it was read under (``_unreadable_selection_sync``).
    selection_read_state = ReadStateSnapshot()
    try:
        async with Heartbeater():
            # A reconcile that was killed or cancelled (deploy, pause + rerun)
            # keeps its cohort lease until the lease expires. Wait that lease
            # out here, heartbeating, instead of spending the activity's short
            # retry budget inside the lease window and failing the task. A lease
            # that is still held after a full lease period belongs to a live,
            # renewing reconcile: report busy as before.
            busy_deadline = (
                _busy_clock()
                + reconcile_lease_duration().total_seconds()
                + _BUSY_LEASE_MARGIN_SECONDS
            )
            guard = (
                {"require_running": True}
                if getattr(input, "require_running", False)
                else {}
            )
            while True:
                selection_read_state = ReadStateSnapshot()
                try:
                    with lazy_read_state_snapshot(selection_read_state):
                        result = await otel_sync_to_async(
                            _reconcile_sync, thread_sensitive=False
                        )(input.task_id, **guard)
                    break
                except SamplingReconcileBusy:
                    if _busy_clock() >= busy_deadline:
                        raise
                    await _busy_wait(_BUSY_LEASE_POLL_SECONDS)
            logger.info(
                "eval_task_reconciled",
                task_id=result["task_id"],
                created=result["created"],
                requeued=result["requeued"],
                dropped=result["dropped"],
            )
    except EvalTaskSelectionRejected as exc:
        # Unsupported filters, row-count overflow, and ambiguous public span
        # identities are deterministic task-contract failures. Retrying cannot
        # change them, so preserve the historical fail-fast behavior.
        raise ApplicationError(
            str(exc),
            type="EvalTaskSelectionRejected",
            non_retryable=True,
        ) from None
    except EvalTaskReadBudgetExceeded as exc:
        # Query timeout/resource pressure is transient. Let the activity's
        # bounded Temporal policy retry it; continuous workflows then defer a
        # still-exhausted reconcile without terminally failing the task.
        raise ApplicationError(
            str(exc),
            type="EvalTaskReadBudgetExceeded",
            non_retryable=False,
        ) from None
    except Exception as exc:  # noqa: BLE001 - only trajectory refusals are kept
        # Span content that row selection could not read exactly: a temporary
        # refusal is deferred, one that cannot clear pauses the task with its
        # reason (``_unreadable_selection_sync``). Anything else is re-raised
        # unchanged.
        refusal = _selection_refusal(exc)
        if refusal is None:
            raise
        result = await otel_sync_to_async(
            _unreadable_selection_sync, thread_sensitive=False
        )(input.task_id, refusal, selection_read_state.state)
    return ReconcileActivityOutput(
        task_id=result["task_id"],
        created=result["created"],
        requeued=result["requeued"],
        dropped=result["dropped"],
        inactive_status=result.get("inactive_status"),
    )


@activity.defn
@database_control_activity()
async def claim_eval_batch_activity(input: ClaimBatchInput) -> ClaimBatchOutput:
    claim = otel_sync_to_async(_claim_batch_sync, thread_sensitive=False)
    async with Heartbeater():
        result = await claim(input.task_id, input.n)
        # Every pending entry waits for the upstream task: wait here for the
        # first one due. An empty claim would send the drain into its ten-minute
        # idle waits, whose number is capped for entries a dead worker left.
        # Each round reads the task again, so a pause ends the wait.
        deadline = _busy_clock() + _WAITING_CLAIM_SECONDS
        while result.get("retry_in") is not None and _busy_clock() < deadline:
            await _busy_wait(
                min(max(result["retry_in"], 1.0), _BUSY_LEASE_POLL_SECONDS)
            )
            result = await claim(input.task_id, input.n)
    logger.info(
        "eval_task_batch_claimed",
        task_id=str(input.task_id),
        claimed=len(result["entry_ids"]),
        requested=input.n,
    )
    return ClaimBatchOutput(entry_ids=result["entry_ids"])


@activity.defn
async def run_eval_entry_activity(input: RunEntryInput) -> RunEntryOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(_run_entry_sync, thread_sensitive=False)(
            input.entry_id
        )
    logger.info(
        "eval_task_entry_run",
        task_id=result["task_id"],
        status=result["status"],
    )
    return RunEntryOutput(entry_id=result["entry_id"], status=result["status"])


@activity.defn
async def fail_eval_entry_activity(input: RunEntryInput) -> RunEntryOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(_fail_entry_sync, thread_sensitive=False)(
            input.entry_id
        )
    return RunEntryOutput(entry_id=result["entry_id"], status=result["status"])


@activity.defn
async def requeue_lost_eval_entry_activity(input: RunEntryInput) -> RunEntryOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(
            _requeue_lost_entry_sync, thread_sensitive=False
        )(input.entry_id)
    return RunEntryOutput(entry_id=result["entry_id"], status=result["status"])


@activity.defn
@database_control_activity()
async def reap_stale_running_activity(input: CheckedReapInput) -> ReapOutput:
    guard: dict[str, Any] = (
        {"require_running": True} if getattr(input, "require_running", False) else {}
    )
    if getattr(input, "no_dispatch_in_flight", False):
        guard["no_dispatch_in_flight"] = True
        if getattr(input, "own_claims_since", None):
            guard["own_claims_since"] = input.own_claims_since
    async with Heartbeater():
        result = await otel_sync_to_async(_reap_sync, thread_sensitive=False)(
            input.task_id,
            input.older_than_seconds,
            input.max_attempts,
            input.workflow_confirmed_stopped,
            **guard,
        )
    logger.info(
        "eval_task_reaped",
        task_id=str(input.task_id),
        requeued=result["requeued"],
        failed=result["failed"],
        older_than_seconds=result["older_than_seconds"],
        own_claims_older_than_seconds=result.get("own_claims_older_than_seconds"),
    )
    return ReapOutput(
        requeued=result["requeued"],
        failed=result["failed"],
        inactive_status=result.get("inactive_status"),
    )


@activity.defn
@database_control_activity()
async def get_eval_task_state_activity(input: TaskStateInput) -> TaskStateOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(_get_task_state_sync, thread_sensitive=False)(
            input.task_id
        )
    return TaskStateOutput(
        task_id=result["task_id"],
        status=result["status"],
        active=result["active"],
        has_undrained_work=result["has_undrained_work"],
    )


@activity.defn
@database_control_activity()
async def get_workflow_labels_activity(
    input: WorkflowLabelsInput,
) -> WorkflowLabelsOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(
            _get_workflow_labels_sync, thread_sensitive=False
        )(input.task_id)
    return WorkflowLabelsOutput(**result)


@activity.defn
@database_control_activity()
async def requeue_eval_entries_activity(
    input: RequeueEntriesInput,
) -> RequeueEntriesOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(
            _requeue_entries_sync, thread_sensitive=False
        )(input.task_id, input.entry_ids)
    return RequeueEntriesOutput(requeued=result["requeued"])


@activity.defn
@database_control_activity()
async def set_eval_task_status_activity(input: SetStatusInput) -> SetStatusOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(
            _set_task_status_sync, thread_sensitive=False
        )(input.task_id, input.status, input.expected_status, input.failure_reason)
    if result["failed_continuous"]:
        info = activity.info()
        # Always set here: this activity only runs inside the eval-task workflow.
        if info.workflow_id is not None and info.workflow_run_id is not None:
            await notify_eval_task_failed(
                result["task_id"], info.workflow_id, info.workflow_run_id
            )
    return SetStatusOutput(
        task_id=result["task_id"],
        changed=result["changed"],
        status=result["status"],
        first_reconcile_at=result.get("first_reconcile_at"),
    )


@activity.defn
async def finalize_eval_task_activity(input: FinalizeInput) -> FinalizeOutput:
    async with Heartbeater():
        result = await otel_sync_to_async(_finalize_task_sync, thread_sensitive=False)(
            input.task_id
        )
    # Logged either way: a drain that ends without finalizing has entries
    # stranded RUNNING, and that is the line an operator needs to see.
    logger.info(
        "eval_task_finalize_attempted",
        task_id=result["task_id"],
        finalized=result["finalized"],
        status=result["status"],
    )
    return FinalizeOutput(
        task_id=result["task_id"],
        finalized=result["finalized"],
        status=result["status"],
    )


__all__ = [
    "reconcile_eval_task_activity",
    "claim_eval_batch_activity",
    "run_eval_entry_activity",
    "fail_eval_entry_activity",
    "requeue_lost_eval_entry_activity",
    "reap_stale_running_activity",
    "get_eval_task_state_activity",
    "get_workflow_labels_activity",
    "requeue_eval_entries_activity",
    "set_eval_task_status_activity",
    "finalize_eval_task_activity",
]
