"""Scoring state of simulate calls: the stamps, the one clock and the one derivation.

A call's scoring is open while its eval side (``eval_completed``) or its CSAT
(``csat_status``) has not reached a terminal state. The run gate, the sweeper,
add-eval and the v3 calls API all read that state through this module, so they
apply one rule for whether a call is still being scored.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal

import structlog
from django.db import transaction
from django.db.models import (
    Case,
    CharField,
    Exists,
    JSONField,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.expressions import RawSQL
from django.utils import timezone

from simulate.models import CallExecution, SimulateEvalConfig, TestExecution
from simulate.models.test_execution import EvalExplanationSummaryStatus
from simulate.services.harness_run_evals import (
    EVAL_COMPLETED_KEY,
    EVAL_QUEUE_STAMP_SKEW,
    EVAL_QUEUED_KEY,
    parse_stamp,
)
from simulate.services.run_results_v3_scoring import HARNESS_ERROR
from simulate.utils.processing_outcomes import build_skipped_eval_output_payload
from simulate.utils.verdicts import is_harness_result, store_eval_row

logger = structlog.get_logger(__name__)


# A summary job's longest life. Its own limit is 1800 s, but the Fix My Agent
# job also makes the summary inline, bounded only by that job's limit
# (OPTIMISER_RUN_TIME_LIMIT_SECONDS, 5400 s), with room for a wait in the
# queue. A summary still running this long after its stamp lost its job.
SUMMARY_JOB_GIVE_UP = timedelta(hours=2)


def summary_job_alive(now: datetime | None = None) -> Q:
    """A summary running with a job still alive: stamped within the give-up."""
    cutoff = (now or timezone.now()) - SUMMARY_JOB_GIVE_UP
    return Q(
        eval_explanation_summary_status=EvalExplanationSummaryStatus.RUNNING,
        eval_explanation_summary_last_updated__gte=cutoff,
    )


def summary_status_as_read(execution: TestExecution) -> str:
    """The summary status to show: failed for a summary left running by a
    job that is gone (killed with its worker; no stamp, or one older than the
    give-up), else the stored status. Reading changes nothing stored."""
    status = execution.eval_explanation_summary_status
    if status != EvalExplanationSummaryStatus.RUNNING:
        return status
    stamp = execution.eval_explanation_summary_last_updated
    if stamp is None or stamp < timezone.now() - SUMMARY_JOB_GIVE_UP:
        return EvalExplanationSummaryStatus.FAILED
    return status


def summary_status_once_graded():
    """The summary status a run gets when its grading ends: pending (nobody
    has asked since the verdicts last changed), except a summary a person is
    waiting for, which stays running so the page keeps polling. That job
    sees for itself whether the grading changed while it ran. A summary left
    running by a job that is gone is pending: nobody is making it."""
    running = EvalExplanationSummaryStatus.RUNNING
    return Case(
        When(summary_job_alive(), then=Value(running)),
        default=Value(EvalExplanationSummaryStatus.PENDING),
        output_field=CharField(),
    )


# A started job that makes no progress for this long is stuck.
SCORING_JOB_TIMEOUT = timedelta(minutes=10)
# A dispatched job that has not started after this long is stuck: long enough
# that a big run's queue wait is not mistaken for a dead worker.
SCORING_START_TIMEOUT = timedelta(minutes=30)
# Safety ceiling for calls deferred by per-org grading fairness before admission
# into tasks_xl: prevents premature 30-minute start_timeout while still closing
# orphaned calls eventually.
SCORING_FAIRNESS_WAIT_TIMEOUT = timedelta(hours=6)
# The sweeper visits only runs still scoring or being stopped, of any age.
SWEEP_RUN_STATUSES = ("evaluating", "cancelling")
TRANSPORT_RUN_STATUSES = ("pending", "running")
CALL_TERMINAL_STATUSES = ("completed", "failed", "cancelled")
SETTLE_FROM_STATUSES = ("pending", "running", "evaluating")
CSAT_OPEN_STATUSES = ("pending", "running")
SCORING_SWEEP_BATCH_SIZE = 200
SCORING_SWEEP_TIME_LIMIT_SECONDS = 300

EVAL_PROGRESS_KEY = "eval_progress_at"
CSAT_STAMP_KEY = "csat_stamped_at"
EVAL_DISPATCH_FAILED_KEY = "eval_dispatch_failed"
EVAL_FAIRNESS_WAITING_KEY = "eval_fairness_waiting_at"

ScoringStatus = Literal["not_applicable", "pending", "succeeded", "failed", "timed_out"]
EvalStatus = Literal["pending", "succeeded", "failed", "timed_out", "skipped"]
CsatStatus = Literal[
    "not_applicable", "pending", "succeeded", "failed", "timed_out", "skipped"
]
SCORING_STATUSES = ("not_applicable", "pending", "succeeded", "failed", "timed_out")
EVAL_STATUSES = ("pending", "succeeded", "failed", "timed_out", "skipped")
CSAT_STATUSES = (
    "not_applicable",
    "pending",
    "succeeded",
    "failed",
    "timed_out",
    "skipped",
)

# Shown to people verbatim, so they are fixed strings and never interpolated.
REASON_EVAL_TIMED_OUT_RUNNING = "Scoring timed out: no progress for 10 minutes."
REASON_EVAL_TIMED_OUT_NOT_STARTED = (
    "Scoring timed out: no progress within 30 minutes of dispatch."
)
REASON_EVAL_EXPIRED = "Scoring did not finish."
REASON_EVAL_RUN_CANCELLED = "Not scored: the run was cancelled."
REASON_EVAL_NO_RESULT = "The evaluator returned no result."
REASON_EVAL_CALL_ERRORED = "Not run: the call errored."
REASON_EVAL_GRADING_FAILED = "Not scored: grading failed before this evaluator ran."
REASON_EVAL_RESULT_NOT_SAVED = (
    "Not scored: this evaluator failed before its result could be saved."
)
REASON_CSAT_TIMED_OUT_RUNNING = "CSAT timed out: no result within 10 minutes."
REASON_CSAT_TIMED_OUT_NOT_STARTED = (
    "CSAT timed out: scoring did not start within 30 minutes."
)
REASON_CSAT_EXPIRED = "CSAT did not finish."
REASON_CSAT_NO_EVIDENCE = "Nothing to score: the call has no transcript or recording."
REASON_CSAT_NOT_CONNECTED = "Nothing to score: the call did not connect."
REASON_CSAT_RUN_CANCELLED = "Not scored: the run was cancelled."
REASON_CSAT_CALL_ERRORED = "Not scored: the call errored."
# The evaluator refuses a transcript over its first-message limit before any
# model call; every retry would be refused the same way.
REASON_CSAT_INPUT_TOO_LARGE = (
    "Not scored: the transcript is too large to grade, so nothing was sent "
    "to the model."
)
REASON_CSAT_FAILED = "CSAT could not be scored."
REASON_CSAT_SKIPPED = "CSAT was not scored."
CSAT_SKIPPED_REASONS = frozenset(
    {
        REASON_CSAT_NO_EVIDENCE,
        REASON_CSAT_NOT_CONNECTED,
        REASON_CSAT_RUN_CANCELLED,
        REASON_CSAT_CALL_ERRORED,
        REASON_CSAT_INPUT_TOO_LARGE,
    }
)
CSAT_TIMED_OUT_REASONS = frozenset(
    {
        REASON_CSAT_TIMED_OUT_RUNNING,
        REASON_CSAT_TIMED_OUT_NOT_STARTED,
        REASON_CSAT_EXPIRED,
    }
)

# "Still scoring" for a completed call: its eval side is open or its CSAT is
# still pending or running. The run gate and the sweeper both read this.
CALL_SCORING_OPEN_Q = (
    Q(call_metadata__isnull=True)
    | Q(call_metadata__eval_completed__isnull=True)
    | Q(call_metadata__eval_completed=False)
    | Q(call_metadata__csat_status__in=CSAT_OPEN_STATUSES)
)


def call_errored(call: CallExecution) -> bool:
    metadata = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    outcome = str(metadata.get("harness_outcome_status") or "").strip().lower()
    return outcome in HARNESS_ERROR


def _attempt_matches_locked(call_execution_id: Any, expected_reset: str | None) -> bool:
    """Verify under an existing CallExecution row lock that no rerun reset occurred."""
    if expected_reset is None:
        return True
    from simulate.services.harness_workers import current_reset_token

    return current_reset_token(call_execution_id) == expected_reset


def locked_call_metadata_update(
    call_execution_id: Any,
    mutate: Callable[[dict[str, Any]], bool | None],
    *,
    expected_reset: str | None = None,
) -> dict[str, Any] | None:
    """Apply ``mutate`` to the call's stored metadata under a row lock.

    A caller's in-memory copy can be stale, and saving it whole would drop a
    stamp or CSAT state another worker wrote meanwhile. ``mutate`` returning
    ``False`` declines the write (a latch already closed). When
    ``expected_reset`` is supplied, the write is also declined if a call rerun
    has advanced the call's reset token. Returns the metadata as written, or
    ``None`` when declined.
    """
    with transaction.atomic():
        locked = (
            CallExecution.objects.select_for_update()
            .only("id", "call_metadata")
            .get(id=call_execution_id)
        )
        if not _attempt_matches_locked(call_execution_id, expected_reset):
            return None
        metadata = (
            dict(locked.call_metadata) if isinstance(locked.call_metadata, dict) else {}
        )
        if mutate(metadata) is False:
            return None
        locked.call_metadata = metadata
        locked.save(update_fields=["call_metadata"])
    return metadata


def locked_call_fields_update(
    call_execution_id: Any,
    mutate: Callable[[CallExecution], bool | None],
    *,
    update_fields: Iterable[str],
    expected_reset: str | None = None,
) -> CallExecution | None:
    """Apply ``mutate`` to a locked ``CallExecution`` row when its reset token still matches."""
    fields = list(update_fields)
    with transaction.atomic():
        locked = CallExecution.objects.select_for_update().get(id=call_execution_id)
        if not _attempt_matches_locked(call_execution_id, expected_reset):
            return None
        if mutate(locked) is False:
            return None
        locked.save(update_fields=fields)
    return locked


def locked_store_eval_row(
    call_execution: Any,
    eval_config_id: str,
    row: dict[str, Any],
    *,
    expected_reset: str | None = None,
    child_rerun_id: str | None = None,
    cancel_event: Any = None,
    owner_lost: Any = None,
) -> bool:
    """Merge one eval row into ``call_execution.eval_outputs`` under a row lock."""
    key = str(eval_config_id)
    if (
        isinstance(call_execution, CallExecution)
        and call_execution.pk is not None
        and not call_execution._state.adding
    ):
        with transaction.atomic():
            fields = ["id", "eval_outputs"]
            if child_rerun_id is not None:
                fields.extend(["status", "call_metadata", "test_execution_id"])
            locked = (
                CallExecution.objects.select_for_update()
                .only(*fields)
                .get(id=call_execution.pk)
            )
            if cancel_event is not None and cancel_event.is_set():
                return False
            if child_rerun_id is not None:
                from simulate.services.call_rerun import is_eval_only_child_owner

                te_row = (
                    TestExecution.no_workspace_objects.filter(
                        id=locked.test_execution_id
                    )
                    .values("status", "execution_metadata")
                    .first()
                )
                if te_row is None or not is_eval_only_child_owner(
                    call_status=locked.status,
                    call_metadata=locked.call_metadata,
                    test_execution_status=te_row["status"],
                    test_execution_metadata=te_row["execution_metadata"],
                    child_rerun_id=child_rerun_id,
                ):
                    if owner_lost is not None:
                        owner_lost.set()
                    return False
            if not _attempt_matches_locked(call_execution.pk, expected_reset):
                return False
            outputs = (
                dict(locked.eval_outputs)
                if isinstance(locked.eval_outputs, dict)
                else {}
            )
            written = bool(store_eval_row(outputs, key, row))
            if written:
                locked.eval_outputs = outputs
                locked.save(update_fields=["eval_outputs"])
        call_execution.eval_outputs = outputs
        return written

    if cancel_event is not None and cancel_event.is_set():
        return False
    if not isinstance(call_execution.eval_outputs, dict):
        call_execution.eval_outputs = {}
    written = bool(store_eval_row(call_execution.eval_outputs, key, row))
    if written and not isinstance(call_execution, CallExecution):
        call_execution.save(update_fields=["eval_outputs"])
    return written


def pending_eval_ids(
    metadata: Mapping[str, Any] | None,
    eval_outputs: Mapping[str, Any] | None,
    fallback_ids: Iterable[Any] = (),
    live_ids: Iterable[Any] | None = None,
) -> set[str]:
    """The configs this call still expects a verdict for.

    A ``{"status": "pending"}`` placeholder, or a stamped config with no
    stored entry. A call with no stamps that started grading, or whose
    dispatch failed, and is not closed expects every ``fallback_ids`` config
    with no entry, so a failed unstamped dispatch reads as pending rather
    than as nothing to score. ``live_ids`` drops configs removed since they
    were stamped.
    """
    metadata = metadata if isinstance(metadata, Mapping) else {}
    outputs = eval_outputs if isinstance(eval_outputs, Mapping) else {}
    ids = {
        str(key)
        for key, entry in outputs.items()
        if isinstance(entry, Mapping)
        and str(entry.get("status") or "").strip().lower() == "pending"
    }
    stamps = metadata.get(EVAL_QUEUED_KEY)
    if isinstance(stamps, Mapping) and stamps:
        ids |= {
            str(key) for key in stamps if not isinstance(outputs.get(str(key)), Mapping)
        }
    elif (
        metadata.get("eval_started") is True or EVAL_DISPATCH_FAILED_KEY in metadata
    ) and metadata.get(EVAL_COMPLETED_KEY) is not True:
        ids |= {
            str(key)
            for key in fallback_ids
            if not isinstance(outputs.get(str(key)), Mapping)
        }
    if live_ids is None:
        return ids
    return ids & {str(key) for key in live_ids}


@dataclass(frozen=True)
class ScoringInput:
    """The scoring columns of one call, however they were read."""

    call_status: str
    metadata: Mapping[str, Any]  # SCORING_META_KEYS only
    eval_entries: Mapping[str, Mapping[str, Any]]
    csat_scored: bool
    has_csat_value: bool
    anchor: datetime  # completed_at, else ended_at, else created_at


@dataclass(frozen=True)
class Due:
    """What the clocks say about one call at one moment."""

    pending: frozenset[str]
    evals: Mapping[str, tuple[str, str, str]]  # id -> (status, reason, code)
    eval_side: bool  # the eval side may be closed
    csat: tuple[str, str | None, str] | None  # (stored status, error, code)


SCORING_META_KEYS = (
    "eval_started",
    EVAL_COMPLETED_KEY,
    EVAL_QUEUED_KEY,
    EVAL_PROGRESS_KEY,
    "csat_status",
    "csat_error",
    CSAT_STAMP_KEY,
    EVAL_DISPATCH_FAILED_KEY,
    EVAL_FAIRNESS_WAITING_KEY,
)


def normalize_eval_entry(entry: Mapping[str, Any]) -> EvalStatus:
    """One stored ``eval_outputs`` entry as an API eval status."""
    status = str(entry.get("status") or "").strip().lower()
    if status == "pending":
        return "pending"
    if status == "timed_out":
        return "timed_out"
    if status == "skipped" or entry.get("skipped") is True:
        return "skipped"
    if status in {"failed", "error"} or entry.get("error") in (True, "error"):
        return "failed"
    # "Completed", the harness's "completed", and xl rows that carry no status.
    return "succeeded"


def _eval_clock(
    queued: datetime, progress: datetime | None, now: datetime
) -> tuple[bool, str, str]:
    if progress is not None and progress >= queued:
        return (
            now >= progress + SCORING_JOB_TIMEOUT,
            REASON_EVAL_TIMED_OUT_RUNNING,
            "job_timeout",
        )
    return (
        now >= queued + SCORING_START_TIMEOUT,
        REASON_EVAL_TIMED_OUT_NOT_STARTED,
        "start_timeout",
    )


def _bounded(stamp: datetime | None, now: datetime) -> datetime | None:
    # A stamp far in the future would hold a call open for however far ahead
    # it claims to be, so it reads as absent.
    if stamp is None or stamp > now + EVAL_QUEUE_STAMP_SKEW:
        return None
    return stamp


def scoring_due(
    inp: ScoringInput,
    *,
    runnable_ids: Iterable[Any],
    cancelled: bool,
    now: datetime,
    live_ids: Iterable[Any] | None = None,
) -> Due:
    """What the 10- and 30-minute clocks say about one finished call at ``now``.

    The only place those clocks live: the sweeper uses it to choose and write
    calls, the read side to show what the sweeper would write in runs it
    never visits, and add-eval to stop waiting on a job the clocks count as
    lost. Callers pass only calls that have left transport and ``analyzing``:
    for any other call the answer still carries clocks, and they mean nothing.

    ``runnable_ids`` are the configs a receipt grades, which is what a call
    with no stamps is expected to hold. ``live_ids`` are every config still on
    the run test (the runnable ones when not given). A placeholder or a stamp
    counts for any live config, so one with no mapping of its own that was
    graded again times out like the rest; one removed since does not count.
    """
    meta, outputs = inp.metadata, inp.eval_entries
    runnable_ids = {str(key) for key in runnable_ids}
    live = runnable_ids
    if live_ids is not None:
        live = runnable_ids | {str(key) for key in live_ids}
    if inp.call_status == "completed":
        pending = pending_eval_ids(meta, outputs, runnable_ids, live_ids=live)
    elif inp.call_status in ("failed", "cancelled"):
        # A call that never completed only expects the placeholders a rerun wrote.
        pending = {
            key
            for key, entry in outputs.items()
            if normalize_eval_entry(entry) == "pending"
        }
    else:
        pending = set()
    stamps = meta.get(EVAL_QUEUED_KEY)
    stamps = stamps if isinstance(stamps, Mapping) else {}
    progress = _bounded(parse_stamp(meta.get(EVAL_PROGRESS_KEY)), now)
    fairness_waiting = _bounded(parse_stamp(meta.get(EVAL_FAIRNESS_WAITING_KEY)), now)
    waiting_for_admission = (
        fairness_waiting is not None
        and now < fairness_waiting + SCORING_FAIRNESS_WAIT_TIMEOUT
    )
    evals: dict[str, tuple[str, str, str]] = {}
    eval_side = True
    for key in sorted(pending):
        if cancelled:
            evals[key] = ("skipped", REASON_EVAL_RUN_CANCELLED, "run_cancelled")
            continue
        if waiting_for_admission:
            eval_side = False
            continue
        queued = _bounded(parse_stamp(stamps.get(key)), now) or inp.anchor
        due, reason, code = _eval_clock(queued, progress, now)
        if due:
            evals[key] = ("timed_out", reason, code)
        else:
            eval_side = False
    if not pending and not cancelled:
        if waiting_for_admission:
            eval_side = False
        else:
            # Open with nothing pending (a legacy call whose job never wrote):
            # close it once its newest dispatch is past the clock.
            newest = max(
                filter(None, (_bounded(parse_stamp(v), now) for v in stamps.values())),
                default=inp.anchor,
            )
            eval_side = _eval_clock(newest, progress, now)[0]
    csat: tuple[str, str | None, str] | None = None
    if meta.get("csat_status") in CSAT_OPEN_STATUSES:
        running = meta.get("csat_status") == "running"
        stamped = _bounded(parse_stamp(meta.get(CSAT_STAMP_KEY)), now) or inp.anchor
        limit = SCORING_JOB_TIMEOUT if running else SCORING_START_TIMEOUT
        if inp.csat_scored:
            # A stale whole-column save reopened a CSAT that already scored.
            csat = ("completed", None, "csat_scored")
        elif cancelled:
            csat = ("skipped", REASON_CSAT_RUN_CANCELLED, "run_cancelled")
        elif now >= stamped + limit:
            csat = (
                ("timed_out", REASON_CSAT_TIMED_OUT_RUNNING, "job_timeout")
                if running
                else ("timed_out", REASON_CSAT_TIMED_OUT_NOT_STARTED, "start_timeout")
            )
    return Due(frozenset(pending), evals, eval_side, csat)


def _scoring_meta(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    meta = {key: raw[key] for key in SCORING_META_KEYS if raw.get(key) is not None}
    if EVAL_DISPATCH_FAILED_KEY in raw:
        # Only its presence matters; its text is an exception message.
        meta[EVAL_DISPATCH_FAILED_KEY] = True
    return meta


def _eval_entries(raw: Any) -> dict[str, Mapping[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    return {str(key): entry for key, entry in raw.items() if isinstance(entry, dict)}


_UNSET: Any = object()


def scoring_input_from_call(
    call: CallExecution, metadata: Any = _UNSET
) -> ScoringInput:
    """The scoring input of a loaded call.

    ``metadata`` stands in for ``call.call_metadata`` when the caller loaded
    only a subset of it that holds ``SCORING_META_KEYS``.
    """
    metrics = call.conversation_metrics_data
    metrics = metrics if isinstance(metrics, dict) else {}
    csat_scored = metrics.get("csat_score") is not None
    return ScoringInput(
        call_status=str(call.status),
        metadata=_scoring_meta(call.call_metadata if metadata is _UNSET else metadata),
        eval_entries=_eval_entries(call.eval_outputs),
        csat_scored=csat_scored,
        has_csat_value=csat_scored or call.overall_score is not None,
        anchor=call.completed_at or call.ended_at or call.created_at,
    )


def mark_eval_progress(
    call_execution: CallExecution, *, expected_reset: str | None = None
) -> None:
    """Record that the eval job on this call just started a step.

    The job clock times a call out 10 minutes after its last progress, so a
    job that is still working must refresh this before every long step. The
    task's in-memory copy is rebound so its later whole-column saves keep the
    stamp. Never raises: a missed stamp costs at most an early timeout that
    the job's own verdict then replaces.
    """
    try:
        stamped_at = timezone.now().isoformat()

        def _stamp(metadata: dict[str, Any]) -> None:
            metadata[EVAL_PROGRESS_KEY] = stamped_at

        written = locked_call_metadata_update(
            call_execution.id, _stamp, expected_reset=expected_reset
        )
        if written is not None:
            call_execution.call_metadata = written
    except Exception:  # noqa: BLE001 - a lost stamp must never stop grading
        logger.warning(
            "simulate_eval_progress_stamp_failed",
            call_execution_id=str(call_execution.id),
            exc_info=True,
        )


def mark_eval_started(
    call_execution: Any, *, expected_reset: str | None = None
) -> bool:
    """Record ``eval_started=True`` under a row lock without aborting grading.

    Returns ``False`` when ``expected_reset`` no longer matches the locked call
    row (indicating a call rerun replaced this attempt), and ``True`` otherwise.
    """
    if (
        expected_reset is None
        and isinstance(call_execution.call_metadata, dict)
        and call_execution.call_metadata.get("eval_started") is True
    ):
        return True
    if (
        isinstance(call_execution, CallExecution)
        and call_execution.pk is not None
        and not call_execution._state.adding
    ):
        try:
            attempt_matched = False

            def _mark_started(metadata: dict[str, Any]) -> bool | None:
                nonlocal attempt_matched
                attempt_matched = True
                if metadata.get("eval_started") is True:
                    return False
                metadata["eval_started"] = True
                return None

            written = (
                locked_call_metadata_update(
                    call_execution.id,
                    _mark_started,
                    expected_reset=expected_reset,
                )
                if expected_reset is not None
                else locked_call_metadata_update(call_execution.id, _mark_started)
            )
            if written is not None:
                call_execution.call_metadata = written
                return True
            return attempt_matched
        except Exception:  # noqa: BLE001 - a missed start stamp must never stop grading
            logger.warning(
                "simulate_eval_started_stamp_failed",
                call_execution_id=str(call_execution.id),
                exc_info=True,
            )
            return True

    if not isinstance(call_execution.call_metadata, dict):
        call_execution.call_metadata = {}
    call_execution.call_metadata["eval_started"] = True
    if not isinstance(call_execution, CallExecution) and hasattr(
        call_execution, "save"
    ):
        call_execution.save(update_fields=["call_metadata"])
    return True


def settle_run(test_execution_id: Any, *, strict: bool = False) -> bool:
    """Run the native settle for this run now; it alone decides the run is done.

    Returns whether this call moved the run. An error inside the settle is
    logged there and reads as not moved, unless ``strict``: the sweeper counts
    what it settled and what failed, so it asks for the error itself.
    """
    from simulate.services.test_executor import TestExecutor

    return TestExecutor(
        initialize_voice_service=False
    )._check_and_update_test_execution_completion(test_execution_id, strict=strict)


def settle_run_after_commit(test_execution_id: Any) -> None:
    """Run the native settle for this run once the caller's transaction commits.

    Transport writers only move a run into ``evaluating``; the settle alone
    decides it is done, and it must see the writer's own commit to do so.
    """
    transaction.on_commit(lambda: settle_run(test_execution_id), robust=True)


SWEEP_COUNT_KEYS = (
    "scanned",
    "due",
    "timed_out",
    "skipped_cancelled",
    "closed",
    "restored",
    "settled",
    "errors",
)


def needs_write(inp: ScoringInput, due: Due) -> bool:
    """Whether the sweeper has anything to write for this call now."""
    return bool(
        due.evals
        or due.csat
        or (inp.metadata.get(EVAL_COMPLETED_KEY) is not True and due.eval_side)
    )


def close_due_scoring(
    call: CallExecution,
    runnable_names: Mapping[str, str],
    now: datetime,
    live_names: Mapping[str, str] | None = None,
) -> str | None:
    """Write what the clocks say for one locked, completed call.

    ``runnable_names`` and ``live_names`` are ``{config_id: name}`` for the
    two sets ``scoring_due`` takes. Returns the sweep count key for what was
    written, or ``None`` when the locked copy turned out to have nothing due.
    """
    names = {**runnable_names, **(live_names or {})}
    due = scoring_due(
        scoring_input_from_call(call),
        runnable_ids=runnable_names.keys(),
        live_ids=names.keys(),
        cancelled=call.test_execution.status == "cancelling",
        now=now,
    )
    meta = dict(call.call_metadata) if isinstance(call.call_metadata, dict) else {}
    outputs = dict(call.eval_outputs) if isinstance(call.eval_outputs, dict) else {}
    restored: set[str] = set()
    for eval_id, (status, reason, _code) in due.evals.items():
        stored = outputs.get(eval_id)
        name = (
            names.get(eval_id)
            or (stored.get("name") if isinstance(stored, dict) else None)
            or eval_id
        )
        if status == "skipped":
            entry = build_skipped_eval_output_payload(eval_name=name, reason=reason)
        else:
            entry = {
                "output": None,
                "reason": reason,
                "output_type": None,
                "name": name,
                "status": "timed_out",
            }
        # A regrade's placeholder may hold a harness result: it comes back instead of the timeout.
        store_eval_row(outputs, eval_id, {**entry, "timestamp": now.isoformat()})
        if is_harness_result(outputs.get(eval_id)):
            restored.add(eval_id)
    closed = meta.get(EVAL_COMPLETED_KEY) is not True and due.eval_side
    if closed:
        meta[EVAL_COMPLETED_KEY] = True
    if due.csat:
        csat_status, csat_error, _code = due.csat
        meta["csat_status"] = csat_status
        if csat_error is None:
            meta.pop("csat_error", None)
        else:
            meta["csat_error"] = csat_error
    if not (due.evals or due.csat or closed):
        return None
    call.call_metadata = meta
    call.eval_outputs = outputs
    # `updated_at` too, as every other scoring write does: the calls list is
    # ordered by it.
    call.save(update_fields=["call_metadata", "eval_outputs", "updated_at"])
    # A harness result put back is neither a timeout nor a skip: it is logged and counted on its own.
    closed_evals = {
        eval_id: due.evals[eval_id] for eval_id in due.evals if eval_id not in restored
    }
    codes = {code for *_rest, code in closed_evals.values()}
    if due.csat:
        codes.add(due.csat[2])
    _log_closed(call, replace(due, evals=closed_evals))
    if restored:
        logger.info(
            "simulate_scoring_harness_result_restored",
            component="evals",
            eval_count=len(restored),
            call_execution_id=str(call.id),
            test_execution_id=str(call.test_execution_id),
        )
    if "run_cancelled" in codes:
        return "skipped_cancelled"
    if codes & {"job_timeout", "start_timeout"}:
        return "timed_out"
    if restored:
        return "restored"
    return "closed"


def _log_closed(call: CallExecution, due: Due) -> None:
    ids = {
        "call_execution_id": str(call.id),
        "test_execution_id": str(call.test_execution_id),
    }
    eval_codes = {code for *_rest, code in due.evals.values()}
    if "run_cancelled" in eval_codes:
        logger.info(
            "simulate_scoring_skipped_cancelled",
            component="evals",
            eval_count=len(due.evals),
            **ids,
        )
    elif eval_codes:
        # One event per component: a started config outranks a queued one.
        reason_code = "job_timeout" if "job_timeout" in eval_codes else "start_timeout"
        logger.warning(
            "simulate_scoring_timed_out",
            component="evals",
            reason_code=reason_code,
            eval_count=len(due.evals),
            **ids,
        )
    csat_code = due.csat[2] if due.csat else None
    if csat_code == "run_cancelled":
        logger.info(
            "simulate_scoring_skipped_cancelled", component="csat", eval_count=0, **ids
        )
    elif csat_code in ("job_timeout", "start_timeout"):
        logger.warning(
            "simulate_scoring_timed_out",
            component="csat",
            reason_code=csat_code,
            eval_count=0,
            **ids,
        )


def settleable_run_ids() -> QuerySet:
    """Runs the native settle would move right now.

    The settle's own conditions as one query, so a settle that was missed
    (two calls closing in parallel, a swallowed error, a sweeper that died
    after its commit) is retried on the next sweep.
    """
    calls = CallExecution.objects.filter(
        test_execution_id=OuterRef("pk"), deleted=False
    )
    return (
        TestExecution.objects.filter(status__in=SWEEP_RUN_STATUSES)
        .exclude(Exists(calls.exclude(status__in=CALL_TERMINAL_STATUSES)))
        .exclude(Exists(calls.filter(CALL_SCORING_OPEN_Q, status="completed")))
        .filter(Q(status="cancelling") | Exists(calls.filter(status="completed")))
        .order_by("id")
        .values_list("id", flat=True)
    )


def live_and_runnable_eval_names(
    run_test_ids: Iterable[Any],
) -> tuple[dict[Any, dict[str, str]], dict[Any, dict[str, str]]]:
    """``(live, runnable)``, each ``{run_test_id: {config_id: name}}``.

    Live is every config still on the run test; runnable is the part of it a
    receipt grades, the non-harness-managed configs with a mapping of their
    own. One query.
    """
    live: dict[Any, dict[str, str]] = defaultdict(dict)
    runnable: dict[Any, dict[str, str]] = defaultdict(dict)
    for (
        run_test_id,
        config_id,
        name,
        mapping,
        harness_managed,
    ) in SimulateEvalConfig.objects.filter(
        run_test_id__in=list(run_test_ids), deleted=False
    ).values_list("run_test_id", "id", "name", "mapping", "harness_managed"):
        label = str(name or config_id)
        live[run_test_id][str(config_id)] = label
        if not harness_managed and isinstance(mapping, dict) and bool(mapping):
            runnable[run_test_id][str(config_id)] = label
    return live, runnable


def scoring_input_from_values(row: Mapping[str, Any]) -> ScoringInput:
    csat_scored = row["scoring_csat"] is not None
    return ScoringInput(
        call_status=str(row["status"]),
        metadata=_scoring_meta(row["scoring_meta"]),
        eval_entries=_eval_entries(row["scoring_outputs"]),
        csat_scored=csat_scored,
        has_csat_value=csat_scored or row["overall_score"] is not None,
        anchor=row["completed_at"] or row["ended_at"] or row["created_at"],
    )


def scoring_sql(alias: str | None = None) -> tuple[str, str, str]:
    """The meta, outputs and CSAT projections, over ``alias`` or the calls table."""
    table = alias or f'"{CallExecution._meta.db_table}"'

    def column(name: str) -> str:
        return f'{table}."{name}"'

    meta_pairs = ", ".join(
        f"'{key}', {column('call_metadata')} -> '{key}'"
        for key in SCORING_META_KEYS
        if key != EVAL_DISPATCH_FAILED_KEY
    )
    # The dispatch failure is projected as a flag so its exception text never
    # leaves the database.
    meta = (
        f"jsonb_strip_nulls(jsonb_build_object({meta_pairs}, "
        f"'{EVAL_DISPATCH_FAILED_KEY}', CASE WHEN {column('call_metadata')} ? "
        f"'{EVAL_DISPATCH_FAILED_KEY}' THEN 'true'::jsonb END))"
    )
    # Each entry reduced to the four keys the derivation reads. A non-object
    # column or entry is skipped here rather than failing every read.
    outputs = (
        f"CASE WHEN jsonb_typeof({column('eval_outputs')}) = 'object' THEN ("
        "SELECT COALESCE(jsonb_object_agg(entry.key, jsonb_strip_nulls("
        "jsonb_build_object('status', entry.value -> 'status', "
        "'source', entry.value -> 'source', 'error', entry.value -> 'error', "
        "'skipped', entry.value -> 'skipped'))), '{}'::jsonb) "
        f"FROM jsonb_each({column('eval_outputs')}) AS entry "
        "WHERE jsonb_typeof(entry.value) = 'object'"
        ") ELSE '{}'::jsonb END"
    )
    csat = f"{column('conversation_metrics_data')} -> 'csat_score'"
    return meta, outputs, csat


_SCORING_META_SQL, _SCORING_OUTPUTS_SQL, _SCORING_CSAT_SQL = scoring_sql()


# What ``scoring_values`` adds to each row besides ``id``: the fields
# ``scoring_input_from_values`` reads.
SCORING_ROW_FIELDS = (
    "status",
    "created_at",
    "completed_at",
    "ended_at",
    "overall_score",
    "scoring_meta",
    "scoring_outputs",
    "scoring_csat",
)


def scoring_values(queryset: QuerySet, *extra_fields: str) -> QuerySet:
    """The reduced projection the counts and the sweeper read, one dict per call.

    Pairs with ``scoring_input_from_values``; ``extra_fields`` are added to
    each row as given.
    """
    return queryset.annotate(
        scoring_meta=RawSQL(_SCORING_META_SQL, (), output_field=JSONField()),
        scoring_outputs=RawSQL(_SCORING_OUTPUTS_SQL, (), output_field=JSONField()),
        scoring_csat=RawSQL(_SCORING_CSAT_SQL, (), output_field=JSONField()),
    ).values("id", *SCORING_ROW_FIELDS, *extra_fields)


@dataclass(frozen=True)
class EvalScoring:
    status: EvalStatus
    reason: str | None  # None keeps the stored reason


@dataclass(frozen=True)
class CallScoring:
    status: ScoringStatus
    evals: Mapping[str, EvalScoring]
    missing: tuple[str, ...]  # expected evals with no stored entry, synthesized
    csat_status: CsatStatus
    csat_reason: str | None


TRANSPORT_OPEN_STATUSES = ("pending", "queued", "ongoing")
GRADING_STATUSES = (*TRANSPORT_OPEN_STATUSES, "analyzing")
TERMINAL_RUN_STATUSES = ("completed", "failed", "cancelled")
CANCELLED_RUN_STATUSES = ("cancelled", "cancelling")
_PRECEDENCE = ("pending", "timed_out", "failed", "succeeded")
_NO_DUE = Due(frozenset(), {}, False, None)


def derive_call_scoring(
    inp: ScoringInput,
    *,
    visible_ids: Iterable[Any],
    runnable_ids: Iterable[Any],
    run_status: str,
    now: datetime,
) -> CallScoring:
    """The one mapping from a call's stored scoring state to its API statuses.

    Never raises on data. A finished call reads ``pending`` only while its
    clock is not yet due, so no row stays pending forever, swept or not.
    """
    visible_ids = {str(key) for key in visible_ids}
    runnable_ids = {str(key) for key in runnable_ids}
    meta, outputs = inp.metadata, inp.eval_entries
    grading = inp.call_status in GRADING_STATUSES
    cancelled = run_status in CANCELLED_RUN_STATUSES
    stale = grading and run_status in TERMINAL_RUN_STATUSES
    closed = inp.call_status == "completed" and meta.get(EVAL_COMPLETED_KEY) is True
    due = (
        _NO_DUE
        if grading
        else scoring_due(
            inp,
            runnable_ids=runnable_ids,
            live_ids=visible_ids,
            cancelled=cancelled,
            now=now,
        )
    )
    pending = set(due.pending)
    if grading:
        pending = pending_eval_ids(meta, outputs, runnable_ids) | {
            key for key in runnable_ids if key not in outputs
        }

    def settle(eval_id: str, status: EvalStatus) -> EvalScoring:
        if status != "pending":
            return EvalScoring(status, None)
        if closed:
            return EvalScoring("timed_out", REASON_EVAL_EXPIRED)
        if eval_id in due.evals:
            status_due, reason, _code = due.evals[eval_id]
            return EvalScoring(status_due, reason)
        if cancelled:
            return EvalScoring("skipped", REASON_EVAL_RUN_CANCELLED)
        if stale:
            return EvalScoring("timed_out", REASON_EVAL_EXPIRED)
        return EvalScoring("pending", None)

    # The same liveness rule the rows use: live configs and harness checks.
    evals = {
        eval_id: settle(eval_id, normalize_eval_entry(entry))
        for eval_id, entry in outputs.items()
        if eval_id in visible_ids or entry.get("source") == "harness"
    }
    missing = tuple(
        sorted(key for key in pending if key not in outputs and key in visible_ids)
    )
    evals.update({eval_id: settle(eval_id, "pending") for eval_id in missing})
    csat_status, csat_reason = _derive_csat(
        inp, due, grading=grading, cancelled=cancelled, stale=stale
    )
    parts = ({entry.status for entry in evals.values()} | {csat_status}) - {
        "skipped",
        "not_applicable",
    }
    status = next((part for part in _PRECEDENCE if part in parts), "not_applicable")
    return CallScoring(status, evals, missing, csat_status, csat_reason)


def scoring_settled(inp: ScoringInput, scoring: CallScoring) -> bool:
    """Whether ``scoring`` holds at any ``now``: none of it read a clock.

    Only a pending eval or an open CSAT reaches the clocks, and a call still in
    transport or ``analyzing`` reads none.
    """
    if inp.call_status in GRADING_STATUSES:
        return True
    return not (
        scoring.missing
        or any(
            normalize_eval_entry(entry) == "pending"
            for entry in inp.eval_entries.values()
        )
        or (
            inp.metadata.get("csat_status") in CSAT_OPEN_STATUSES
            and not inp.csat_scored
        )
    )


def _derive_csat(
    inp: ScoringInput, due: Due, *, grading: bool, cancelled: bool, stale: bool
) -> tuple[str, str | None]:
    raw = inp.metadata.get("csat_status")
    # A non-string error (a list or dict from another writer) is unhashable,
    # and the set lookups below would 500 the whole calls page on it.
    error = str(inp.metadata.get("csat_error"))
    if inp.csat_scored or (raw is None and inp.has_csat_value):
        # A stored score beats a status a stale save reverted, and it is the
        # only signal on the native paths that never track a CSAT status.
        return ("succeeded", None)
    if raw in CSAT_OPEN_STATUSES or (raw is None and grading):
        if due.csat:
            return (due.csat[0], due.csat[1])
        if cancelled:
            return ("skipped", REASON_CSAT_RUN_CANCELLED)
        return ("timed_out", REASON_CSAT_EXPIRED) if stale else ("pending", None)
    if raw == "completed":
        return ("succeeded", None)
    if raw == "failed":
        # The stored error is exception text: it is never shown.
        return ("failed", REASON_CSAT_FAILED)
    if raw == "skipped":
        return (
            "skipped",
            error if error in CSAT_SKIPPED_REASONS else REASON_CSAT_SKIPPED,
        )
    if raw == "timed_out":
        return (
            "timed_out",
            error if error in CSAT_TIMED_OUT_REASONS else REASON_CSAT_EXPIRED,
        )
    return ("not_applicable", None)


def scoring_counts(
    rows: Iterable[Mapping[str, Any]],
    *,
    visible_ids: Iterable[Any],
    runnable_ids: Iterable[Any],
    run_status: str,
    now: datetime,
    derived: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """``summary.scoring``: how many of ``rows`` sit in each status.

    ``rows`` are ``scoring_values`` rows, one per call. ``derived`` maps a
    call id to the status its row in the same response shows; that status is
    counted instead, so a row and the counts never disagree even when ``rows``
    were read earlier.
    """
    visible_ids = {str(key) for key in visible_ids}
    runnable_ids = {str(key) for key in runnable_ids}
    derived = derived or {}
    counts = dict.fromkeys(SCORING_STATUSES, 0)
    for row in rows:
        status = derived.get(str(row["id"]))
        if status is None:
            status = derive_call_scoring(
                scoring_input_from_values(row),
                visible_ids=visible_ids,
                runnable_ids=runnable_ids,
                run_status=run_status,
                now=now,
            ).status
        counts[status] += 1
    return counts


def update_eval_config_status_if_changed(
    eval_config: Any, target_status: str
) -> bool:
    """Persist ``target_status`` on ``eval_config`` only when its status changes.

    Uses a conditional ``WHERE status != target_status`` UPDATE for persisted
    ``SimulateEvalConfig`` rows so concurrent graders that loaded a stale
    in-memory status do not rewrite ``updated_at`` or queue behind a shared
    row lock. Falls back to ``eval_config.save(...)`` for unsaved or
    test-double instances.
    """
    if getattr(eval_config, "status", None) == target_status:
        return False
    eval_config.status = target_status
    pk = getattr(eval_config, "pk", None)
    if isinstance(eval_config, SimulateEvalConfig) and pk is not None:
        updated = (
            SimulateEvalConfig.all_objects.filter(pk=pk)
            .exclude(status=target_status)
            .update(status=target_status, updated_at=timezone.now())
        )
        return bool(updated)
    eval_config.save(update_fields=["status", "updated_at"])
    return True
