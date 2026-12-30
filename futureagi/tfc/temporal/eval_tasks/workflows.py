"""Per-task eval workflows.

One workflow per task replaces the old global 60s cron: ``HistoricalEvalTask``
reconciles once then drains every pending entry to completion;
``ContinuousEvalTask`` loops — reconcile-forward, drain, durable-sleep — forever
via continue-as-new. Both bound in-flight work with a per-task semaphore and
honour a pause flipped on the task row between batches.

Observability: each workflow upserts Search Attributes (org/project/
run_type/status) + memo at the start of every run (so labels survive
continue-as-new), exposes a ``phase`` query, and accepts a ``request_recheck``
signal that nudges the loop to re-check sooner (the DB stays the source of
truth).

IMPORTANT: no Django imports and no ``workflow.logger`` here — workflows run in
the Temporal sandbox; all DB work and logging live in the activities.
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutType
from temporalio.exceptions import TimeoutError as ActivityTimeoutError

from tfc.temporal.eval_tasks.search_attributes import (
    ORG_ID,
    PHASE_DONE,
    PHASE_DRAINING,
    PHASE_MATERIALIZING,
    PHASE_SLEEPING,
    PHASE_STARTING,
    PROJECT_ID,
    RUN_TYPE,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    TASK_STATUS,
)
from tfc.temporal.eval_tasks.types import (
    WF_STATUS_COMPLETED,
    WF_STATUS_PAUSED,
    CheckedReapInput,
    CheckedReconcileInput,
    ClaimBatchInput,
    ContinuousDrainState,
    EvalTaskWorkflowInput,
    EvalTaskWorkflowOutput,
    FinalizeInput,
    ReapInput,
    ReconcileActivityInput,
    RequeueEntriesInput,
    RunEntryInput,
    SetStatusInput,
    TaskStateInput,
    WorkflowLabelsInput,
)
from tracer.services.eval_tasks.selection_failure import SelectionFailure

# Control activities are quick PG reads/writes. One exhausted control activity
# fails the whole workflow, so their retries (~7 min of backoff) outlast a
# connection-pooler restart or a database failover. Changing retry options is
# replay-safe: Temporal matches activity commands by type and id.
#
# How these policies combine with the outage classification in
# ``db_errors.database_control_errors`` (one rule set for every control step):
# * A transient PostgreSQL error (refused or dropped connection, read-only
#   writer, start-up or shutdown refusal, PgBouncer outage) is first retried
#   in place by the activity's own policy below. Only once that window is
#   spent does a continuous workflow see ``EvalTaskDatabaseUnavailable``; it
#   then waits durably (``waiting_for_database``) and retries from its
#   unchanged cursor instead of failing. A historical workflow has no poll
#   boundary to wait at, so for it this window is the whole tolerance.
# * Any other error (bad credentials, configuration, a deterministic statement
#   error) is never deferred: it uses the same bounded retries and then takes
#   the terminal fail path.
# * A claim whose reply was lost after its SQL was submitted is raised as
#   non-retryable ``EvalTaskClaimOutcomeUnknown``, which Temporal never retries
#   whatever ``maximum_attempts`` says, so the claim is never re-run in place
#   and no entry is evaluated or billed twice. Neither workflow type fails on it
#   (the historical drain within the cap of
#   ``_MAX_CLAIM_OUTCOME_UNKNOWN_WAITS`` lost replies in a row; histories
#   recorded before ``_HISTORICAL_CLAIM_OUTCOME_UNKNOWN_PATCH`` keep failing
#   on replay, see its comment), and neither dispatches an evaluation for the
#   lost batch, whose IDs it never learned:
#   - the continuous workflow parks (``waiting_for_database``) for one poll,
#     reaps before its next claim and goes on from its unchanged cursor;
#   - the historical workflow treats it as an empty claim: it asks finalize,
#     waits ``_FINALIZE_WAIT``, reaps and claims again (see
#     ``_HISTORICAL_CLAIM_OUTCOME_UNKNOWN_PATCH``).
#   In both, a batch that did commit stays RUNNING until the stale-claim
#   reaper requeues it, and only then is it claimed again and evaluated once;
#   a batch that rolled back is still pending and the next claim takes it.
#   While a committed batch waits for the reaper, other pending work may be
#   claimed and evaluated.
CONTROL_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=12,
    backoff_coefficient=2.0,
)
# Reconcile is a TrajectDB read; retrying it longer adds read pressure, and a
# continuous task already defers exhausted read-budget failures to its next poll.
# Its PostgreSQL writes use the same classification as the control steps: once
# this shorter window is spent, a continuous task waits for the database at its
# poll boundary, exactly as for an exhausted control step.
RECONCILE_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=5,
    backoff_coefficient=2.0,
)
RUN_ENTRY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=3,
    backoff_coefficient=2.0,
)

_CONTROL_TIMEOUT = timedelta(minutes=30)
_RECONCILE_TIMEOUT = timedelta(hours=3)
# One entry is one eval config against one row, and this start-to-close
# timeout is the ONLY bound on it. It was twelve hours, so one wedged
# evaluation held its task's whole batch for half a day with nothing reporting
# it: the drain gathers a claimed batch before claiming the next, and the
# five-minute heartbeat cannot help because the Heartbeater is a timer rather
# than a progress signal and keeps beating for an evaluation that has wedged.
#
# Be honest about what half an hour buys. A start-to-close timeout does not
# kill the Python thread underneath: Temporal stops waiting for the attempt,
# the workflow moves on, and the wedged evaluation keeps running inside the
# worker's executor until it returns on its own or the process recycles. So
# this bounds the *task* -- the batch is released, the entry is retried twice
# more by RUN_ENTRY_RETRY_POLICY and then stamped ERRORED -- and it does not
# bound the worker's thread pool. That leak is the follow-up; nothing in this
# change closes it.
#
# The ceiling is mirrored, and pinned against this value, as
# ``tfc.settings.runtime_setting_specs.RUN_ENTRY_CEILING_SECONDS``, which is
# what the sweep's stale-threshold floor is derived from.
_RUN_ENTRY_TIMEOUT = timedelta(minutes=30)
_HEARTBEAT = timedelta(minutes=5)
# Quick, idempotent control activities (labels, state reads, status writes,
# requeues, failing one entry) heartbeat, so a worker that dies under one is
# noticed in a minute rather than at their thirty-minute ceiling. Claim and
# finalize keep the ceiling alone: a retry of an attempt that is still
# running would claim (or finalize) a second time.
_CONTROL_HEARTBEAT = timedelta(minutes=1)
# An eval whose attempts all ended because their worker stopped heartbeating
# (it died: an OOM kill, a deploy) goes back to pending once per execution,
# its continue-as-new hops included, instead of being stamped errored: a lost
# worker is not a failed answer.
_LOST_WORKER_REQUEUE_PATCH = "eval-entry-lost-worker-requeue-v1"
_DURABLE_LOST_WORKER_REQUEUE_PATCH = "eval-entry-durable-lost-worker-requeue-v1"
_CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH = (
    "continuous-eval-reconcile-budget-deferral-v1"
)
# A historical drain that cannot finalize because entries are still RUNNING
# waits for them to become reclaimable and reaps again, instead of failing the
# task. The entries it finds there were claimed by an execution that stopped
# (a restart shortly after a crash — the sweep's, Resume's or Edit's) or by
# this one's run and fail activities that both exhausted their retries. Every
# activity this execution launched has returned or timed out by then, so no
# dispatch of its own is waiting on them; a timed-out evaluation's thread can
# still be running, and its write is refused by the claim-epoch fence — the
# same duplicate-spend residual ``effective_stale_seconds`` describes. One
# wait is ``ReapInput``'s threshold, so a restart confirmed stopped reclaims
# after one; without that evidence the reap applies the blind floor
# (``MIN_STALE_RUNNING_SECONDS``, 5,401 s), which ten waits pass. Twelve
# consecutive waits that reclaim nothing mean the rows cannot be reclaimed at
# all, and the drain fails as it always did. The cap is a literal rather than
# derived from ``_RUN_ENTRY_TIMEOUT``: it decides between sleeping and raising,
# so a new value needs its own patch marker, and a timeout change must not
# become a workflow change. The guard is a test that fails if the floor ever
# outgrows the waits, in ``tracer/tests/test_eval_task_sweeper.py``:
# ``test_thresholds_are_derived_and_the_wait_cap_clears_the_blind_floor``.
_FINALIZE_WAIT = timedelta(seconds=ReapInput.older_than_seconds)
_MAX_IDLE_FINALIZE_WAITS = 12
_HISTORICAL_FINALIZE_WAIT_PATCH = "historical-eval-finalize-wait-v1"
# A continuous run reaps once before its first claim. Claims a stopped
# execution took shortly before are too young for that reap, and the loop
# never reaped again until its next continue-as-new — while the sweep, seeing
# a live workflow, left it alone. An idle poll that still finds undrained work
# now reaps again before its next claim.
_CONTINUOUS_IDLE_REAP_PATCH = "continuous-eval-idle-reap-v1"
# A continuous run reaped only at its start and after an idle poll, both at
# the blind floor unless the start was confirmed. A busy task never polls
# idle, so entries stranded RUNNING mid-run (a claim whose worker was lost
# after it committed, a fail activity that exhausted its retries) waited for
# a continue-as-new and then ninety more minutes. The run now also reaps every
# ``_PERIODIC_REAP_INTERVAL`` of workflow time, before a claim and so after the
# previous batch has returned: nothing it dispatched is in flight, which is
# what ``no_dispatch_in_flight`` tells the reaper. That holds only for rows
# this run stamped, so the reap also sends the run's start
# (``own_claims_since``): older rows, which a previous execution may have left
# with an activity still queued, keep the floor. Rows still younger than
# ``ReapInput.older_than_seconds`` are left alone, and a late write from a
# timed-out thread is refused by the claim-epoch fence.
#
# Never revert this branch. Once an execution has recorded the marker and the
# extra reap it gates, code without the branch schedules a claim where its
# history holds the reap: a non-determinism error on every replay, which
# stalls the task again. Roll forward instead; to switch the periodic reap off
# for new runs, add a second patch id (``... and not workflow.patched(<off id>)``)
# rather than deleting this one.
#
# An execution already open when this ships keeps the old behaviour until it
# continues as new: ``workflow.patched`` returns False while replaying a
# history without the marker and memoizes that answer for the run.
_CONTINUOUS_PERIODIC_REAP_PATCH = "continuous-eval-periodic-reap-v1"
_PERIODIC_REAP_INTERVAL = timedelta(seconds=ReapInput.older_than_seconds)


def _periodic_reap_due(now: datetime, last_reap: datetime) -> bool:
    return now - last_reap >= _PERIODIC_REAP_INTERVAL


def _reap_step(
    *,
    reaped: bool,
    now: datetime,
    last_reap: datetime,
    periodic_patched: Callable[[], bool],
) -> tuple[bool, bool, datetime]:
    """Decide the reap before a claim in the database-backoff loop.

    Returns ``(do_reap, periodic, last_reap)``: whether to reap, whether that
    reap is the periodic one (``no_dispatch_in_flight``), and the interval
    start to keep once the reap has returned. ``periodic_patched`` is called
    only when the interval is due, so the marker is recorded with the reap it
    gates. Only the periodic reap restarts the interval: the floor reap an idle
    poll asks for on every poll must not keep pushing it back.
    """
    periodic = _periodic_reap_due(now, last_reap) and periodic_patched()
    return (not reaped or periodic), periodic, (now if periodic else last_reap)


_CONTINUOUS_DATABASE_BACKOFF_PATCH = "continuous-eval-database-backoff-v1"
_CONTINUOUS_DATABASE_ADOPTION_PATCH = "continuous-eval-live-database-backoff-v1"
# A historical claim whose reply was lost after its SQL was submitted
# (``EvalTaskClaimOutcomeUnknown``) used to fail the task, and FAILED is
# outside the sweep's default scope, so the task sat there until someone
# pressed Resume. The drain now treats that claim as an empty one: finalize
# (which only succeeds if nothing is pending or running), else wait
# ``_FINALIZE_WAIT``, reap, and claim again. The claim is never retried in
# place, and no entry is evaluated or billed twice: if the lost claim
# committed, its entries stay RUNNING with no activity dispatched for them
# until the reaper requeues them, and they are then claimed again and
# evaluated once; if it rolled back, the next claim takes them as ordinary
# pending work.
# While a committed batch is still too young for the reaper, the drain goes on
# claiming and evaluating the task's other pending entries.
#
# These waits are counted apart from ``idle_waits``, so a lost reply never
# eats into the budget that lets a blind-floor reap reclaim stranded rows
# before the drain gives up. They have their own cap: after
# ``_MAX_CLAIM_OUTCOME_UNKNOWN_WAITS`` lost replies in a row (no claim reply
# seen in between, two hours of waits) the drain fails as it did before.
# Histories recorded before this marker keep failing on replay. A literal for
# the same reason as ``_MAX_IDLE_FINALIZE_WAITS``.
_HISTORICAL_CLAIM_OUTCOME_UNKNOWN_PATCH = "historical-eval-claim-outcome-unknown-v1"
_MAX_CLAIM_OUTCOME_UNKNOWN_WAITS = 12
# Row selection that could not read span content for now (replica lag, the
# read kill switch, a failed items query or schema probe) ends the reconcile
# activity with this retryable type once its own retries are spent. No activity
# raises it any more, since TrajectDB keeps span content whole; the type and the
# markers below stay for the histories that hold them. A continuous task defers it to its next poll
# like exhausted read pressure, behind its own marker
# (``_CONTINUOUS_SELECTION_DEFERRAL_PATCH``): a history that recorded the
# read-budget marker before this type existed failed the task on it, and
# replays that way. A historical task waits and selects again, for as long as
# the task stays active, instead of failing: the first wait is
# ``_SELECTION_DEFER_INITIAL_SECONDS``, each later one twice the last, up to
# ``_SELECTION_DEFER_MAX_SECONDS``. Histories without the marker keep failing.
#
# A selection that can never be read exactly pauses the task with its reason
# and returns an ``inactive_status`` from an unchecked reconcile, which no
# reconcile did before. Each workflow then stops without claiming, behind its
# own marker, so a history recorded by a worker that went on to claim replays
# unchanged. The historical marker covers both the wait and the stop.
_SELECTION_DEFERRED_TYPE = "EvalTaskSelectionDeferred"
_HISTORICAL_UNREADABLE_SELECTION_PATCH = "historical-eval-unreadable-selection-v1"
_CONTINUOUS_SELECTION_DEFERRAL_PATCH = "continuous-eval-selection-deferral-v1"
_CONTINUOUS_SELECTION_PAUSE_PATCH = "continuous-eval-unreadable-selection-pause-v1"
_SELECTION_DEFER_INITIAL_SECONDS = 30
_SELECTION_DEFER_MAX_SECONDS = 300
# Explicit bound even when no batch can finish and the server has not suggested
# CAN yet. All deferred paths, including pause cleanup, pass this checkpoint.
_MAX_CONTINUOUS_POLLS = 100


def _is_database_deferred_error(exc: Exception) -> bool:
    if not isinstance(exc, ActivityError) or not isinstance(
        exc.cause, ApplicationError
    ):
        return False
    cause = exc.cause
    return (
        cause.type == "EvalTaskDatabaseUnavailable" and not cause.non_retryable
    ) or (
        # This attempt must NOT be retried: its transaction may have committed.
        # Park the workflow, leaving unknown IDs to the stale-claim reaper.
        _is_claim_outcome_unknown(exc)
    )


def _is_claim_outcome_unknown(exc: BaseException) -> bool:
    """The claim's SQL was submitted and its reply lost (it may have committed)."""
    if not isinstance(exc, ActivityError) or not isinstance(
        exc.cause, ApplicationError
    ):
        return False
    return exc.cause.type == "EvalTaskClaimOutcomeUnknown" and exc.cause.non_retryable


async def _apply_labels(task_id: str) -> None:
    """Upsert the workflow's Search Attributes + memo from the task's DB row.

    Called at the start of every run so labels are re-applied after each
    continue-as-new (SA/memo values are run-scoped).
    """
    labels = await workflow.execute_activity(
        "get_workflow_labels_activity",
        WorkflowLabelsInput(task_id=task_id),
        start_to_close_timeout=_CONTROL_TIMEOUT,
        heartbeat_timeout=_CONTROL_HEARTBEAT,
        retry_policy=CONTROL_RETRY_POLICY,
    )
    workflow.upsert_search_attributes(
        [
            ORG_ID.value_set(labels["org_id"]),
            PROJECT_ID.value_set(labels["project_id"]),
            RUN_TYPE.value_set(labels["run_type"]),
        ]
    )
    workflow.upsert_memo(
        {
            "task_name": labels["task_name"],
            "project_name": labels["project_name"],
            "org_name": labels["org_name"],
            "config_summary": labels["config_summary"],
        }
    )


def _set_status(status: str) -> None:
    workflow.upsert_search_attributes([TASK_STATUS.value_set(status)])


async def _set_db_status(
    task_id: str,
    status: str,
    expected_status: str | None = None,
    *,
    failure_reason: str | None = None,
) -> dict:
    """Persist ``status`` on the task's DB row (the UI's source of truth).

    The Search Attribute set by ``_set_status`` is for Temporal queries only;
    the DB row is what the UI reads. ``expected_status`` makes it a guarded
    transition (e.g. only flip ``pending`` → ``running``).
    """
    ack: dict = await workflow.execute_activity(
        "set_eval_task_status_activity",
        SetStatusInput(
            task_id=task_id,
            status=status,
            expected_status=expected_status,
            failure_reason=failure_reason,
        ),
        start_to_close_timeout=_CONTROL_TIMEOUT,
        heartbeat_timeout=_CONTROL_HEARTBEAT,
        retry_policy=CONTROL_RETRY_POLICY,
    )
    return ack


async def _mark_running(task_id: str) -> dict:
    """Flip the task's DB row ``pending`` → ``running`` at drain start, so the UI
    shows the running state (and the pause endpoint, which requires ``running``,
    becomes reachable)."""
    return await _set_db_status(task_id, STATUS_RUNNING, expected_status=STATUS_PENDING)


async def _fail_task(task_id: str, exc: Exception | None = None) -> None:
    """Mark the run failed without publishing arbitrary activity error text."""
    reason = None
    if (
        isinstance(exc, ActivityError)
        and exc.activity_type == "reconcile_eval_task_activity"
    ):
        # Only fixed selector messages may reach task Logs. Other reconcile
        # failures can contain filter values, query text or internal details.
        cause = exc.cause
        if isinstance(cause, ApplicationError):
            try:
                selection = SelectionFailure(cause.message)
            except ValueError:
                selection = None
            if cause.type == "EvalTaskSelectionRejected":
                # A rejected selection always gets a reason; text outside the
                # catalog becomes the generic filters message.
                reason = (selection or SelectionFailure.SELECTOR_ERROR).name
            elif cause.type == "EvalTaskReadBudgetExceeded" and selection is not None:
                # The same type also carries a busy or lost sampling lease and
                # read pressure (their exceptions subclass the budget error).
                # Only a catalog message names the cause; anything else has no
                # reason rather than a wrong "check the filters".
                reason = selection.name
    _set_status(STATUS_FAILED)
    await _set_db_status(task_id, STATUS_FAILED, failure_reason=reason)


async def _reconcile(task_id: str, *, first_closed: bool = False) -> dict:
    args = (
        CheckedReconcileInput(task_id=task_id, require_running=True)
        if first_closed
        else ReconcileActivityInput(task_id=task_id)
    )
    reconciled: dict = await workflow.execute_activity(
        "reconcile_eval_task_activity",
        args,
        # Exact 100k historical selection is intentionally off the HTTP path.
        # It remains heartbeating and each TrajectDB statement is bounded, but
        # the fully buffered multi-query proof may legitimately outlive the
        # ordinary 30-minute control activity ceiling.
        start_to_close_timeout=_RECONCILE_TIMEOUT,
        heartbeat_timeout=_HEARTBEAT,
        retry_policy=RECONCILE_RETRY_POLICY,
    )
    return reconciled


def _is_retryable_reconcile_budget_error(exc: Exception) -> bool:
    """Return whether an exhausted reconcile was transient: CH read pressure,
    or a row selection deferred because span content is not readable yet."""

    if not isinstance(exc, ActivityError):
        return False
    cause = exc.cause
    return bool(
        isinstance(cause, ApplicationError)
        and cause.type in ("EvalTaskReadBudgetExceeded", _SELECTION_DEFERRED_TYPE)
        and not cause.non_retryable
    )


def _is_selection_deferred_error(exc: BaseException) -> bool:
    """Return whether an exhausted reconcile was a deferred row selection."""

    if not isinstance(exc, ActivityError):
        return False
    cause = exc.cause
    return bool(
        isinstance(cause, ApplicationError)
        and cause.type == _SELECTION_DEFERRED_TYPE
        and not cause.non_retryable
    )


async def _reconcile_continuous(task_id: str) -> bool:
    """Reconcile once, deferring only exhausted transient CH read failures.

    The activity already used the bounded five-attempt reconcile policy.  A
    continuous task has a durable cursor and another poll boundary, so killing
    it after momentary TrajectDB pressure, or while span content is not
    readable yet, loses future work. Returning False parks before any
    claim/drain, then retries from the unchanged cursor. Every other exception
    propagates: ``_run_with_database_backoff`` still defers an exhausted
    ``EvalTaskDatabaseUnavailable``, and anything else reaches the workflow's
    terminal fail path.

    A deferred row selection consults its own marker, never the read-budget
    one: a history that recorded the read-budget marker and later failed the
    task on a deferred selection (an older workflow worker) replays that
    failure unchanged.

    A reconcile that paused the task (its row selection can never be read
    exactly) returns an ``inactive_status`` and proves no row set, so it also
    returns False: nothing is claimed, and the next state check ends the run.
    The marker is consulted only on such a result, which no continuous
    reconcile returned before, so recorded histories replay unchanged.
    """

    try:
        reconciled = await _reconcile(task_id)
    except Exception as exc:
        if _is_selection_deferred_error(exc):
            marker = _CONTINUOUS_SELECTION_DEFERRAL_PATCH
        elif _is_retryable_reconcile_budget_error(exc):
            marker = _CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH
        else:
            raise
        # Old histories that already observed the terminal activity failure
        # must retain the pre-fix fail-task command sequence during replay.
        # New/open executions record this marker at the first divergent failure
        # and may safely enter the durable defer/retry loop.
        if not workflow.patched(marker):
            raise
        return False
    if reconciled.get("inactive_status") is not None and workflow.patched(
        _CONTINUOUS_SELECTION_PAUSE_PATCH
    ):
        return False
    return True


async def _reap(
    task_id: str,
    *,
    workflow_confirmed_stopped: bool = False,
    first_closed: bool = False,
    no_dispatch_in_flight: bool = False,
    own_claims_since: str | None = None,
) -> dict:
    """Reclaim entries a previous execution abandoned in ``running``.

    ``workflow_confirmed_stopped`` is passed through from this execution's own
    input: the starter described the task's workflow id in the moment before
    this run began and the server said nothing owned it. Without it the reap
    applies a ninety-minute floor, which is what made Resume and Edit → Save
    no-ops inside ninety minutes of a crash. See
    ``tracer.services.eval_tasks.reaper.effective_stale_seconds``.
    """
    args = (
        CheckedReapInput(
            task_id=task_id,
            workflow_confirmed_stopped=workflow_confirmed_stopped,
            require_running=True,
        )
        if first_closed
        else ReapInput(
            task_id=task_id,
            workflow_confirmed_stopped=workflow_confirmed_stopped,
            no_dispatch_in_flight=no_dispatch_in_flight,
            own_claims_since=own_claims_since,
        )
    )
    reaped: dict = await workflow.execute_activity(
        "reap_stale_running_activity",
        args,
        start_to_close_timeout=_CONTROL_TIMEOUT,
        heartbeat_timeout=_HEARTBEAT,
        retry_policy=CONTROL_RETRY_POLICY,
    )
    return reaped


async def _task_state(task_id: str) -> dict:
    state: dict = await workflow.execute_activity(
        "get_eval_task_state_activity",
        TaskStateInput(task_id=task_id),
        start_to_close_timeout=_CONTROL_TIMEOUT,
        heartbeat_timeout=_CONTROL_HEARTBEAT,
        retry_policy=CONTROL_RETRY_POLICY,
    )
    return state


async def _claim(task_id: str, n: int) -> dict:
    claimed: dict = await workflow.execute_activity(
        "claim_eval_batch_activity",
        ClaimBatchInput(task_id=task_id, n=n),
        start_to_close_timeout=_CONTROL_TIMEOUT,
        retry_policy=CONTROL_RETRY_POLICY,
    )
    return claimed


async def _finalize(task_id: str) -> bool:
    result = await workflow.execute_activity(
        "finalize_eval_task_activity",
        FinalizeInput(task_id=task_id),
        start_to_close_timeout=_CONTROL_TIMEOUT,
        retry_policy=CONTROL_RETRY_POLICY,
    )
    return result["finalized"]


def _worker_lost(exc: BaseException) -> bool:
    """The eval's last attempt ended because its worker stopped heartbeating."""
    cause = getattr(exc, "cause", None)
    return (
        isinstance(exc, ActivityError)
        and isinstance(cause, ActivityTimeoutError)
        and cause.type == TimeoutType.HEARTBEAT
    )


async def _drain_batch(
    entry_ids: list[str],
    max_concurrent: int,
    is_paused=None,
    *,
    heartbeat: timedelta | None = None,
    lost: set | None = None,
    run_entry_timeout: timedelta | None = None,
) -> list[str]:
    """Run a claimed batch, capping concurrent eval activities at the per-task
    bound. run_entry self-converges to a terminal state, so retries
    here only cover worker/DB infra blips.

    Per-item isolation: an activity that exhausts its retries (a persistent infra
    fault) is caught and its entry marked errored, so one bad item neither leaves
    work stranded as ``running`` nor fails the whole drain. ``return_exceptions``
    is the backstop for the rare case the fail activity itself can't run.

    Checks ``is_paused`` before launching each eval so a mid-batch pause lets
    in-flight evals finish but starts no new ones; the unstarted entries are
    returned for the caller to requeue. Lost-worker recovery persists its retry
    before returning an entry here; ``lost`` also caches IDs for legacy hops.

    ``run_entry_timeout`` bounds one attempt (the run's own ceiling, default
    ``_RUN_ENTRY_TIMEOUT``): an attempt that outlives it is retried, and an
    entry whose last attempt does is marked errored like any other exhausted
    one, so a batch whose last rows keep failing or wedging still ends.
    Only the activity's options change, which replays unchanged.
    """
    semaphore = asyncio.Semaphore(max_concurrent)
    skipped: list[str] = []

    async def _run_one(entry_id: str) -> None:
        if is_paused is not None and is_paused():
            skipped.append(entry_id)
            return
        async with semaphore:
            # Re-check after clearing the gate: entries that were queued behind
            # in-flight evals skip as soon as a slot frees once paused.
            if is_paused is not None and is_paused():
                skipped.append(entry_id)
                return
            try:
                await workflow.execute_activity(
                    "run_eval_entry_activity",
                    RunEntryInput(entry_id=entry_id),
                    start_to_close_timeout=run_entry_timeout or _RUN_ENTRY_TIMEOUT,
                    heartbeat_timeout=heartbeat or _HEARTBEAT,
                    retry_policy=RUN_ENTRY_RETRY_POLICY,
                )
            except Exception as exc:
                if (
                    lost is not None
                    and entry_id not in lost
                    and _worker_lost(exc)
                    and workflow.patched(_LOST_WORKER_REQUEUE_PATCH)
                ):
                    if workflow.patched(_DURABLE_LOST_WORKER_REQUEUE_PATCH):
                        result = await workflow.execute_activity(
                            "requeue_lost_eval_entry_activity",
                            RunEntryInput(entry_id=entry_id),
                            start_to_close_timeout=_CONTROL_TIMEOUT,
                            heartbeat_timeout=_CONTROL_HEARTBEAT,
                            retry_policy=CONTROL_RETRY_POLICY,
                        )
                        if result["status"] == STATUS_PENDING:
                            lost.add(entry_id)
                            skipped.append(entry_id)
                        return
                    lost.add(entry_id)
                    skipped.append(entry_id)
                    return
                await workflow.execute_activity(
                    "fail_eval_entry_activity",
                    RunEntryInput(entry_id=entry_id),
                    start_to_close_timeout=_CONTROL_TIMEOUT,
                    heartbeat_timeout=_CONTROL_HEARTBEAT,
                    retry_policy=CONTROL_RETRY_POLICY,
                )

    await asyncio.gather(*[_run_one(eid) for eid in entry_ids], return_exceptions=True)
    return skipped


async def _requeue(task_id: str, entry_ids: list[str]) -> None:
    """Reset entries claimed-but-not-run (skipped on pause) back to pending so a
    resume re-drains them instead of leaving them stranded as ``running``."""
    await workflow.execute_activity(
        "requeue_eval_entries_activity",
        RequeueEntriesInput(task_id=task_id, entry_ids=entry_ids),
        start_to_close_timeout=_CONTROL_TIMEOUT,
        heartbeat_timeout=_CONTROL_HEARTBEAT,
        retry_policy=CONTROL_RETRY_POLICY,
    )


# Bound the CAN cache (about 40 bytes per entry). The activity's persisted
# attempts cap also covers entries omitted here, so omission cannot renew a retry.
_LOST_CARRIED = 5000


def _carried_lost(lost: set[str]) -> list[str]:
    """The lost entries for the next hop's input, in a replayable order."""
    return sorted(lost)[:_LOST_CARRIED]


def _should_continue_as_new(batches: int, threshold) -> bool:
    if workflow.info().is_continue_as_new_suggested():
        return True
    return threshold is not None and batches >= threshold


class _ObservableEvalWorkflow:
    """Shared observability surface for the eval-task workflows: a ``phase``
    query, a ``request_recheck`` pause/edit nudge signal, and a ``pause`` signal
    that stops the in-flight batch from launching new evals."""

    def __init__(self) -> None:
        self._phase = PHASE_STARTING
        self._recheck = False
        self._paused = False
        # Entries given back once because their worker died, in this
        # execution or a hop before it (see ``lost_entry_ids``).
        self._lost: set[str] = set()

    @workflow.query
    def phase(self) -> str:
        return self._phase

    @workflow.signal
    def request_recheck(self) -> None:
        # The DB is the source of truth; this only wakes the loop to
        # re-check pause/edit sooner than its next poll boundary.
        self._recheck = True

    @workflow.signal
    def pause(self) -> None:
        # Stops the current drain from launching new evals at once; the loop's
        # DB status check (the durable fallback) then exits the run. _recheck
        # wakes a continuous task that's sleeping between polls.
        self._paused = True
        self._recheck = True

    async def _sleep_or_recheck(self, seconds: int) -> None:
        try:
            await workflow.wait_condition(
                lambda: self._recheck, timeout=timedelta(seconds=seconds)
            )
        except TimeoutError:
            pass
        self._recheck = False


@workflow.defn
class HistoricalEvalTaskWorkflow(_ObservableEvalWorkflow):
    """Materialize the desired row set once, then drain it to completion."""

    @workflow.run
    async def run(self, input: EvalTaskWorkflowInput) -> EvalTaskWorkflowOutput:
        try:
            return await self._run(input)
        except Exception as exc:
            # Persist FAILED so a failed run doesn't stay stuck ``running``,
            # then re-raise. continue_as_new / cancellation are BaseException,
            # not caught here.
            await _fail_task(input.task_id, exc)
            raise

    def _stopped(
        self, input: EvalTaskWorkflowInput, status: str
    ) -> EvalTaskWorkflowOutput:
        _set_status(status)
        self._phase = PHASE_DONE
        return EvalTaskWorkflowOutput(input.task_id, WF_STATUS_PAUSED, input.processed)

    async def _reconcile_selected(
        self, input: EvalTaskWorkflowInput, *, first_closed: bool
    ) -> dict:
        """Reconcile, waiting out a deferred row selection instead of failing.

        A selection deferred because span content is not readable yet (lag,
        the read kill switch) is tried again with the same input after a wait
        that starts at ``_SELECTION_DEFER_INITIAL_SECONDS`` and doubles up to
        ``_SELECTION_DEFER_MAX_SECONDS``, for as long as the task stays
        active: the task state is read after each wait, and a task that
        stopped meanwhile is returned as ``{"inactive_status": status}``. A
        pause signal ends a wait early. Each wait adds one timer, one state
        read and one reconcile to the history; when the server suggests it,
        the run continues as new and selects again from its first step. The
        marker is consulted only on that failure, so a history that never saw
        one replays unchanged.
        """
        wait_seconds = _SELECTION_DEFER_INITIAL_SECONDS
        while True:
            try:
                return await _reconcile(input.task_id, first_closed=first_closed)
            except ActivityError as exc:
                if not _is_selection_deferred_error(exc) or not workflow.patched(
                    _HISTORICAL_UNREADABLE_SELECTION_PATCH
                ):
                    raise
            self._phase = PHASE_SLEEPING
            await self._sleep_or_recheck(wait_seconds)
            wait_seconds = min(wait_seconds * 2, _SELECTION_DEFER_MAX_SECONDS)
            self._phase = PHASE_MATERIALIZING
            state = await _task_state(input.task_id)
            if not state["active"]:
                return {"inactive_status": state["status"]}
            if workflow.info().is_continue_as_new_suggested():
                # Not reconciled yet, so the next run starts from its first
                # step: marking a running row running changes nothing, it
                # selects again, and its reap applies the blind floor (the
                # describe taken before this execution started is not
                # carried).
                workflow.continue_as_new(
                    EvalTaskWorkflowInput(
                        task_id=input.task_id,
                        task_queue=input.task_queue,
                        batch_size=input.batch_size,
                        max_concurrent=input.max_concurrent,
                        heartbeat_s=input.heartbeat_s,
                        processed=input.processed,
                        continue_as_new_after_batches=input.continue_as_new_after_batches,
                        lost_entry_ids=_carried_lost(self._lost),
                        run_entry_timeout_s=input.run_entry_timeout_s,
                    )
                )

    async def _run(self, input: EvalTaskWorkflowInput) -> EvalTaskWorkflowOutput:
        self._lost.update(input.lost_entry_ids or ())
        self._phase = PHASE_MATERIALIZING
        await _apply_labels(input.task_id)
        _set_status(STATUS_RUNNING)
        if not input.already_reconciled:
            # First run only: flip the DB row pending → running (re-runs after a
            # continue-as-new are already running).
            ack = await _mark_running(input.task_id)
            # A base status activity returns no deadline. Keep its dev command
            # sequence, including on replay; never spend activity retries waiting.
            deadline = ack.get("first_reconcile_at")
            first_closed = deadline is not None and workflow.patched(
                "historical-first-closed-reconcile-delay-v1"
            )
            if first_closed:
                if ack["status"] not in (STATUS_RUNNING, STATUS_PENDING):
                    return self._stopped(input, ack["status"])
                remaining = (
                    datetime.fromisoformat(ack["first_reconcile_at"]) - workflow.now()
                )
                if remaining > timedelta(0):
                    self._phase = PHASE_SLEEPING
                    await workflow.sleep(remaining)
                    self._phase = PHASE_MATERIALIZING
            result = await self._reconcile_selected(input, first_closed=first_closed)
            # A checked first pass that found the task inactive, a selection
            # that paused the task, or a task that stopped while its selection
            # waited. Workflows without the marker only ever stopped on the
            # first, so the others stop behind it (see
            # ``_HISTORICAL_UNREADABLE_SELECTION_PATCH``).
            if result.get("inactive_status") is not None and (
                first_closed or workflow.patched(_HISTORICAL_UNREADABLE_SELECTION_PATCH)
            ):
                return self._stopped(input, result["inactive_status"])
            # Reclaim entries left RUNNING by a crashed prior execution. Only
            # on a genuine first start: a continue-as-new hop takes the
            # ``already_reconciled`` branch, which is also why its input need
            # not carry the describe forward.
            reaped = await _reap(
                input.task_id,
                workflow_confirmed_stopped=input.workflow_confirmed_stopped,
                first_closed=first_closed,
            )
            if first_closed and reaped.get("inactive_status") is not None:
                return self._stopped(input, reaped["inactive_status"])

        self._phase = PHASE_DRAINING
        processed = input.processed
        batches = 0
        idle_waits = 0
        unknown_claims = 0
        reap_before_claim = False
        while True:
            state = await _task_state(input.task_id)
            if not state["active"]:
                # Stamp the real terminal status (paused / failed / deleted),
                # not a blanket "paused" — the fleet is filtered by it.
                _set_status(state["status"])
                self._phase = PHASE_DONE
                return EvalTaskWorkflowOutput(
                    task_id=input.task_id,
                    status=WF_STATUS_PAUSED,
                    processed=processed,
                )

            if reap_before_claim:
                # After the state check, so a pause that woke the wait below
                # exits without reclaiming anything.
                reap_before_claim = False
                reaped = await _reap(
                    input.task_id,
                    workflow_confirmed_stopped=input.workflow_confirmed_stopped,
                )
                if reaped.get("requeued") or reaped.get("failed"):
                    idle_waits = 0

            claim_lost = False
            try:
                batch = await _claim(input.task_id, input.batch_size)
            except ActivityError as exc:
                # A lost claim reply: handle it as an empty claim, never as a
                # retry (see _HISTORICAL_CLAIM_OUTCOME_UNKNOWN_PATCH). The
                # marker is only consulted on this failure, so histories that
                # never lost a reply replay unchanged, and ones recorded
                # before the marker existed keep failing here.
                if (
                    not _is_claim_outcome_unknown(exc)
                    or unknown_claims >= _MAX_CLAIM_OUTCOME_UNKNOWN_WAITS
                    or not workflow.patched(_HISTORICAL_CLAIM_OUTCOME_UNKNOWN_PATCH)
                ):
                    raise
                unknown_claims += 1
                claim_lost = True
                entry_ids = []
            else:
                unknown_claims = 0
                entry_ids = batch["entry_ids"]
            if not entry_ids:
                if await _finalize(input.task_id):
                    break
                # The drain loop only ends on an empty *pending* claim, so a
                # task that still won't finalize has entries RUNNING. Histories
                # recorded before the wait existed failed here, and replay must
                # keep doing so. A lost claim reply has its own cap above and
                # does not count as an idle wait.
                if not claim_lost and (
                    not workflow.patched(_HISTORICAL_FINALIZE_WAIT_PATCH)
                    or idle_waits >= _MAX_IDLE_FINALIZE_WAITS
                ):
                    # Never report COMPLETED over undrained work (the wrapper
                    # persists FAILED).
                    raise ApplicationError(
                        f"eval task {input.task_id} drained but did not finalize",
                        non_retryable=True,
                    )
                # Wait for the claims to become reclaimable rather than fail:
                # FAILED is outside the sweep's scope by default, so failing
                # here strands the rows for good.
                if not claim_lost:
                    idle_waits += 1
                self._phase = PHASE_SLEEPING
                await self._sleep_or_recheck(_FINALIZE_WAIT.total_seconds())
                self._phase = PHASE_DRAINING
                reap_before_claim = True
                continue

            skipped = await _drain_batch(
                entry_ids,
                input.max_concurrent,
                lambda: self._paused,
                heartbeat=(
                    timedelta(seconds=input.heartbeat_s) if input.heartbeat_s else None
                ),
                lost=self._lost,
                run_entry_timeout=(
                    timedelta(seconds=input.run_entry_timeout_s)
                    if input.run_entry_timeout_s
                    else None
                ),
            )
            if skipped:
                # Pause landed mid-batch: return the unstarted entries to pending
                # and loop back so the DB status check exits the run.
                await _requeue(input.task_id, skipped)
            processed += len(entry_ids) - len(skipped)
            batches += 1
            self._recheck = False

            if not self._paused and _should_continue_as_new(
                batches, input.continue_as_new_after_batches
            ):
                workflow.continue_as_new(
                    EvalTaskWorkflowInput(
                        task_id=input.task_id,
                        task_queue=input.task_queue,
                        batch_size=input.batch_size,
                        max_concurrent=input.max_concurrent,
                        heartbeat_s=input.heartbeat_s,
                        already_reconciled=True,
                        processed=processed,
                        continue_as_new_after_batches=input.continue_as_new_after_batches,
                        lost_entry_ids=_carried_lost(self._lost),
                        run_entry_timeout_s=input.run_entry_timeout_s,
                    )
                )

        _set_status(STATUS_COMPLETED)
        self._phase = PHASE_DONE
        return EvalTaskWorkflowOutput(
            task_id=input.task_id, status=WF_STATUS_COMPLETED, processed=processed
        )


@workflow.defn
class ContinuousEvalTaskWorkflow(_ObservableEvalWorkflow):
    """Loop forever: reconcile-forward, drain, durable-sleep — never finalizes."""

    @workflow.run
    async def run(self, state: ContinuousDrainState) -> None:
        try:
            if workflow.patched(_CONTINUOUS_DATABASE_BACKOFF_PATCH):
                await self._run_with_database_backoff(state)
            else:
                # Keep the original command order for pre-patch histories.
                try:
                    await self._run(state)
                except ActivityError as exc:
                    # A patch checked at run start is memoized False during
                    # replay. Existing executions must still adopt backoff at
                    # their first *new* outage, rather than wait for CAN (or
                    # fail before it). Recorded terminal failures keep failing.
                    if not _is_database_deferred_error(exc) or not workflow.patched(
                        _CONTINUOUS_DATABASE_ADOPTION_PATCH
                    ):
                        raise
                    self._phase = "waiting_for_database"
                    await self._sleep_or_recheck(max(1, state.poll_interval_seconds))
                    await self._run_with_database_backoff(state)
        except Exception as exc:
            # Same fail-then-reraise as HistoricalEvalTaskWorkflow.run.
            await _fail_task(state.task_id, exc)
            raise

    async def _run_with_database_backoff(self, state: ContinuousDrainState) -> None:
        """Retry control outages, never restart a provider call or an old claim.

        Cursor/config/results remain in the DB. A failed control pass invalidates
        the in-memory reconcile proof before any further claims. Known skipped
        entries are checkpointed separately, so even a pause cleanup outage can
        roll history over without dropping work or forgetting the pause.
        """
        self._lost.update(state.lost_entry_ids or ())
        self._paused = self._paused or state.pause_requested
        labelled = marked_running = reconciled = reaped = False
        polls = 0
        # When this run started, and when it last reaped periodically. Rows
        # stamped before the start are not this run's own claims, so even its
        # periodic reap leaves them to the floor.
        run_started = last_reap = workflow.now()
        while True:
            wait = False
            try:
                if state.pending_requeue_ids:
                    await _requeue(state.task_id, state.pending_requeue_ids)
                    state.pending_requeue_ids = []
                tstate = await _task_state(state.task_id)
                if not tstate["active"]:
                    _set_status(tstate["status"])
                    self._phase = PHASE_DONE
                    return
                if not labelled:
                    await _apply_labels(state.task_id)
                    labelled = True
                if not marked_running:
                    await _mark_running(state.task_id)
                    _set_status(STATUS_RUNNING)
                    marked_running = True
                if self._paused:
                    # Signal can precede visibility of the durable pause. Never
                    # claim while waiting for the DB to confirm it.
                    wait = True
                else:
                    if not reconciled:
                        self._phase = PHASE_MATERIALIZING
                        reconciled = await _reconcile_continuous(state.task_id)
                    if not reconciled:
                        wait = True
                    else:
                        do_reap, periodic, next_last_reap = _reap_step(
                            reaped=reaped,
                            now=workflow.now(),
                            last_reap=last_reap,
                            periodic_patched=lambda: workflow.patched(
                                _CONTINUOUS_PERIODIC_REAP_PATCH
                            ),
                        )
                        if do_reap:
                            await _reap(
                                state.task_id,
                                workflow_confirmed_stopped=state.workflow_confirmed_stopped,
                                no_dispatch_in_flight=periodic,
                                own_claims_since=(
                                    run_started.isoformat() if periodic else None
                                ),
                            )
                            reaped = True
                            # Moved only once the reap has returned, so a reap
                            # that hit a database outage is tried again.
                            last_reap = next_last_reap
                        batch = await _claim(state.task_id, state.batch_size)
                        entry_ids = batch["entry_ids"]
                        if entry_ids:
                            self._phase = PHASE_DRAINING
                            skipped = await _drain_batch(
                                entry_ids,
                                state.max_concurrent,
                                lambda: self._paused,
                                lost=self._lost,
                            )
                            state.processed += len(entry_ids) - len(skipped)
                            state.batches += 1
                            state.pending_requeue_ids = skipped
                        else:
                            wait = True
                            reconciled = False
                            if tstate["has_undrained_work"]:
                                reaped = False
                if wait:
                    self._phase = PHASE_SLEEPING
            except Exception as exc:
                if not _is_database_deferred_error(exc):
                    raise
                # No _fail_task here (it needs the same unavailable DB).
                # Activity warnings identify the failing step without exposing
                # connection strings; phase exposes the durable wait to ops.
                self._phase = "waiting_for_database"
                reconciled = reaped = False
                wait = True
            if wait:
                # A zero/short poll override must not create a hot outage loop.
                await self._sleep_or_recheck(max(1, state.poll_interval_seconds))
            polls += 1
            if polls >= _MAX_CONTINUOUS_POLLS or _should_continue_as_new(
                state.batches, state.continue_as_new_after_batches
            ):
                state.batches = 0
                state.workflow_confirmed_stopped = False
                state.lost_entry_ids = _carried_lost(self._lost)
                state.pause_requested = self._paused
                workflow.continue_as_new(state)

    async def _run(self, state: ContinuousDrainState) -> None:
        self._lost.update(state.lost_entry_ids or ())
        self._phase = PHASE_MATERIALIZING
        await _apply_labels(state.task_id)
        _set_status(STATUS_RUNNING)
        # Idempotent: only the first run (pending row) actually transitions;
        # continue-as-new hops find it already running and no-op.
        await _mark_running(state.task_id)
        reconciled = await _reconcile_continuous(state.task_id)
        reaped = False
        if reconciled:
            await _reap(
                state.task_id,
                workflow_confirmed_stopped=state.workflow_confirmed_stopped,
            )
            reaped = True

        while True:
            tstate = await _task_state(state.task_id)
            if not tstate["active"]:
                # Stamp the real terminal status (paused / failed / deleted),
                # not a blanket "paused" — the fleet is filtered by it.
                _set_status(tstate["status"])
                self._phase = PHASE_DONE
                return

            # Pending entries are safe to claim only after a successful current
            # row-set proof. A failed reconcile may leave them stale after a
            # task edit or latest eval/annotation change, so park and retry from
            # the unchanged cursor before spending any evaluations.
            if not reconciled:
                self._phase = PHASE_SLEEPING
                await self._sleep_or_recheck(state.poll_interval_seconds)
                self._phase = PHASE_MATERIALIZING
                # A pause/edit signal may have woken the deferred retry. Check
                # the durable task state before issuing another CH proof.
                tstate = await _task_state(state.task_id)
                if not tstate["active"]:
                    _set_status(tstate["status"])
                    self._phase = PHASE_DONE
                    return
                reconciled = await _reconcile_continuous(state.task_id)
                continue

            if not reaped:
                # A restarted workflow may have entries stranded RUNNING. If
                # initial CH pressure delayed the first proof, reap immediately
                # after eventual success and before the first claim.
                await _reap(
                    state.task_id,
                    workflow_confirmed_stopped=state.workflow_confirmed_stopped,
                )
                reaped = True

            batch = await _claim(state.task_id, state.batch_size)
            entry_ids = batch["entry_ids"]
            if entry_ids:
                self._phase = PHASE_DRAINING
                skipped = await _drain_batch(
                    entry_ids,
                    state.max_concurrent,
                    lambda: self._paused,
                    lost=self._lost,
                )
                state.processed += len(entry_ids) - len(skipped)
                state.batches += 1
                if skipped:
                    # In-memory bookkeeping only: preserve the exact legacy
                    # commands, but retain cleanup if a new outage adopts the
                    # patched loop after this activity fails.
                    state.pending_requeue_ids = skipped
                    await _requeue(state.task_id, skipped)
                    state.pending_requeue_ids = []
            else:
                self._phase = PHASE_SLEEPING
                await self._sleep_or_recheck(state.poll_interval_seconds)
                self._phase = PHASE_MATERIALIZING
                reconciled = await _reconcile_continuous(state.task_id)
                # Nothing was claimable, yet work is undrained: it is RUNNING
                # under claims no pending activity of this run is waiting on
                # (the drain has returned every activity it launched). Reap
                # again before the next claim, so they are reclaimed once they
                # are old enough.
                if tstate["has_undrained_work"] and workflow.patched(
                    _CONTINUOUS_IDLE_REAP_PATCH
                ):
                    reaped = False

            if not self._paused and _should_continue_as_new(
                state.batches, state.continue_as_new_after_batches
            ):
                # Reset the per-run batch counter; keep lifetime ``processed``.
                # ``workflow_confirmed_stopped`` is deliberately not carried:
                # the next hop reaps again, and by then the execution draining
                # this task is this one, so the describe taken before the
                # original start no longer says anything about a live claim.
                workflow.continue_as_new(
                    ContinuousDrainState(
                        task_id=state.task_id,
                        task_queue=state.task_queue,
                        batch_size=state.batch_size,
                        max_concurrent=state.max_concurrent,
                        poll_interval_seconds=state.poll_interval_seconds,
                        processed=state.processed,
                        batches=0,
                        continue_as_new_after_batches=state.continue_as_new_after_batches,
                        lost_entry_ids=_carried_lost(self._lost),
                    )
                )


__all__ = [
    "HistoricalEvalTaskWorkflow",
    "ContinuousEvalTaskWorkflow",
]
