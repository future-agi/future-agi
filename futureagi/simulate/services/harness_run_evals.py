"""Grading a finished run's calls with an eval that was just added to it.

The environment-level add binds an eval to the run test, which decides how
*future* calls are graded and deliberately touches nothing that already ran.
This module is the other half of the run-level add: it looks at the calls one
finished run already produced and queues one grading job per call that is
eligible for the newly bound eval.

A finished call is passed over when it already holds a verdict for this
eval's config (re-grading it would rewrite history nobody asked to rewrite),
when its own evaluations have not finished (``call_metadata.eval_completed``
is not true), or when it was stamped as queued for this eval inside the last
ten minutes, so a second click or a retried request queues nothing new.

The pending case is the subtle one. A call's own receipt decides for itself
whether to start the platform evaluator -- it starts one when the run has a
runnable eval selected or its tool-call switch is on, skips the start only
when neither holds, and a result that carries no harness evaluations of
its own always starts one -- and ``eval_started`` is the latch that keeps a
started evaluation from being started twice. A grading job queued from here
sets that same flag when it runs, so queueing before a call's own
evaluations finish would close the latch ahead of the receipt and leave its
dispatch with nothing to do.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import CallExecution, SimulateEvalConfig, TestExecution
from simulate.services.harness_evals import regrade_mapping
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    merge_grading_snapshot,
)

# The one predicate for "this call already holds a sealed verdict for this
# config" (``simulate/utils/verdicts.py::has_stored_verdict``).
from simulate.utils.verdicts import has_stored_verdict, pending_placeholder

logger = structlog.get_logger(__name__)

# A call stamped for this config inside this window counts as already
# queued, so a second click minutes later queues nothing new for it. Written
# once, here; tests import this constant rather than repeating the literal.
EVAL_QUEUE_STAMP_WINDOW = timedelta(minutes=10)

# A stamp up to this far AHEAD of `now` still counts as queued -- ordinary
# clock skew between two web workers, not corruption; the failure this
# guards against is a double click dispatching a second job for the same
# call. A stamp further ahead than this reads as *not* queued instead,
# costing at most one ten-minute wait rather than locking the call out
# indefinitely.
EVAL_QUEUE_STAMP_SKEW = timedelta(seconds=60)

# Where the stamp lives: `call_metadata[EVAL_QUEUED_KEY][<config id>]` is an
# ISO-8601 timestamp, keyed by config id so queueing a second eval on the
# same call does not erase the first one's stamp.
EVAL_QUEUED_KEY = "eval_queued"

# Set by the eval pipeline once a call's evaluations have finished (see
# `TestExecutor._check_and_update_eval_completion` in
# `simulate/services/test_executor.py`, and the voice equivalents in
# `temporal/activities/xl.py` and `small.py`). Read as whoever set it: an
# absent, `False`, or otherwise non-`True` value all mean "not finished."
EVAL_COMPLETED_KEY = "eval_completed"

# Bound each bulk_update statement so large runs (e.g. 5,000 calls) do not
# build a single oversized SQL UPDATE while keeping small runs in one query.
EVAL_STAMP_BATCH_SIZE = 500

# Above this many stamped calls, hand off per-call broker fan-out to bounded
# background tasks instead of blocking the HTTP request thread.
INLINE_DISPATCH_LIMIT = 50

# Maximum calls and serialized JSON byte budget per background fan-out task so
# every Temporal activity payload stays well below the 2 MiB gRPC limit and
# finishes comfortably inside the activity timeout.
DISPATCH_HANDOFF_CHUNK_SIZE = 200
DISPATCH_HANDOFF_MAX_BYTES = 512 * 1024

# JSON-safe marker representing ``_ABSENT`` across Temporal task payloads.
_ABSENT_SENTINEL = {"__harness_run_eval_absent__": True}


def _metadata(call_execution: CallExecution) -> dict[str, Any]:
    """This call's metadata as a dict, whatever the column actually holds.

    ``call_metadata`` defaults to ``{}`` but is a JSONB column several
    ingestion paths write, so a null or non-dict value is possible in old
    rows and must not raise here. The ``EVAL_QUEUED_KEY`` sub-dict is copied
    too -- and coerced to ``{}`` if it is not already a dict -- so a caller
    that writes ``result.setdefault(EVAL_QUEUED_KEY, {})[config_id] = ...``
    always finds a dict to write into, mutating only its own copy.
    """
    metadata = call_execution.call_metadata
    if not isinstance(metadata, dict):
        return {}
    result = dict(metadata)
    stamps = result.get(EVAL_QUEUED_KEY)
    result[EVAL_QUEUED_KEY] = dict(stamps) if isinstance(stamps, dict) else {}
    return result


def parse_stamp(value: Any) -> datetime | None:
    """A stored ISO stamp as an aware datetime, or ``None`` when it is unusable.

    An absent, unparseable, or invalid stamp reads as ``None`` rather than
    raising -- including a well-formed but impossible date like
    ``"2026-02-30T00:00:00"``, where ``parse_datetime`` raises ``ValueError``
    instead of returning ``None``. A naive stamp is read in the default time
    zone, as the add-eval window has always read it.
    """
    try:
        stamped = parse_datetime(str(value or ""))
    except ValueError:
        return None
    if stamped is None:
        return None
    if timezone.is_naive(stamped):
        stamped = timezone.make_aware(stamped, timezone.get_default_timezone())
    return stamped


def stamp_eval_queued(
    metadata: dict[str, Any], eval_config_ids: Iterable[Any], *, now: datetime
) -> dict[str, Any]:
    """Stamp each config in ``eval_config_ids`` as dispatched at ``now``.

    Every other config's stamp is kept, and the stamps dict is copied rather
    than changed in place, so a caller still holding the old dict never sees
    the write. Changes and returns ``metadata``; no ids changes nothing.
    """
    ids = [str(eval_config_id) for eval_config_id in eval_config_ids]
    if not ids:
        return metadata
    stamps = metadata.get(EVAL_QUEUED_KEY)
    stamps = dict(stamps) if isinstance(stamps, dict) else {}
    for eval_config_id in ids:
        stamps[eval_config_id] = now.isoformat()
    metadata[EVAL_QUEUED_KEY] = stamps
    return metadata


def _queued_within_window(
    metadata: dict[str, Any], eval_config_id: str, *, now: datetime
) -> bool:
    """Whether this call was stamped for this config inside the window.

    An absent, non-dict, unparseable, or invalid stamp reads as "not queued"
    (see ``parse_stamp``). The config id is looked up as
    ``str(eval_config_id)``, matching how the stamp is written and cleared,
    so a raw ``UUID`` still hits it.

    The window is bounded on both sides:
    ``-EVAL_QUEUE_STAMP_SKEW <= now - stamped < window`` -- a stamp up to a
    minute ahead of ``now`` still reads as queued (clock skew), while a
    stamp further ahead than that reads as *not* queued rather than locking
    the call out for however far ahead it claims to be.
    """
    eval_config_id = str(eval_config_id)
    stamps = metadata.get(EVAL_QUEUED_KEY)
    if not isinstance(stamps, dict):
        return False
    stamped = parse_stamp(stamps.get(eval_config_id))
    if stamped is None:
        return False
    elapsed = now - stamped
    return -EVAL_QUEUE_STAMP_SKEW <= elapsed < EVAL_QUEUE_STAMP_WINDOW


def _dispatch_one(call_execution_id: str, eval_config_ids: list[str]) -> None:
    """One grading job for one call, carrying every config queued for it, in the
    exact argument shape callers rely on::

        _run_simulate_evaluations_task.apply_async(
            args=(str(call_id),),
            kwargs={"eval_config_ids": [str(config_id), ...], "skip_existing": True},
        )

    One job per call, never one per config: the task grades a call's configs one
    after another on one row, and two jobs grading the same call at once would
    each save the call's whole ``eval_outputs`` and drop the other's verdict.

    Not the bulk task (``test_executor.py::run_new_evals_on_call_executions_task``),
    which hard-codes ``skip_existing: False``. ``skip_existing=True`` is what
    makes a second grading of the same call harmless -- the eval task skips a
    config that already holds a verdict.

    The import is local to avoid a cycle: ``test_executor`` is a large module
    that pulls in Temporal and most of ``simulate``.
    """
    from simulate.services.test_executor import _run_simulate_evaluations_task

    _run_simulate_evaluations_task.apply_async(
        args=(str(call_execution_id),),
        kwargs={
            "eval_config_ids": [str(config_id) for config_id in eval_config_ids],
            "skip_existing": True,
        },
    )


# Stands for "the call did not have this key" in the record a failed dispatch
# restores a call from. Never stored.
_ABSENT: Any = object()


def _is_placeholder(entry: Any) -> bool:
    """Whether a stored eval entry is the pending placeholder, not a result."""
    return (
        isinstance(entry, dict)
        and str(entry.get("status") or "").strip().lower() == "pending"
    )


def _clear_queued_stamps(
    call_execution_ids: list[str],
    eval_config_id: str,
    previous: dict[str, dict[str, Any]] | None = None,
    *,
    reopened_run_id: str | None = None,
    test_execution_id: str | None = None,
) -> None:
    """Undo the queueing of every call in ``call_execution_ids``, in one transaction.

    Called once per failed dispatch batch, for every call whose job the batch
    did not confirm reached the broker -- one transaction and one row lock
    for the whole batch, not one per call.

    The stamp is always undone. ``previous`` maps a call id to what the call
    held before it was queued (its ``entry`` for this config, ``eval_completed``,
    ``eval_started`` and ``stamp``, each ``_ABSENT`` when it had none). With
    it the call goes back to that state, so no scoring clock is left running
    for a job that never started. The entry and the two flags go back only
    while the entry is still the placeholder: a job the broker took after all
    may have written its verdict already. ``reopened_run_id`` is the run this
    add moved from ``completed`` to ``evaluating``, given only when not one of
    its jobs was dispatched: it goes back to ``completed`` in the same
    transaction, its ``completed_at`` untouched, unless one of its calls is
    not terminal, a completed call of it is still being graded, or the run
    has left ``evaluating`` since.

    Best effort: a failure here is logged and swallowed rather than turned
    into a 500, since the request's bind and stamps are already committed.
    Nothing of the undo is kept then, the run's way back to ``completed``
    included, so the log line names the run (``test_execution_id``, which is
    read for that line only) and says whether a restore of it was part of
    what was lost.

    The two run ids are keyword-only because they are the same kind of value
    with different effects: one moves a run's status, the other is only
    printed. Passed by position they could be swapped unnoticed, and a run
    this add did not reopen would be completed.
    """
    eval_config_id = str(eval_config_id)
    if not call_execution_ids:
        return
    previous = previous or {}
    try:
        with transaction.atomic():
            run_id = reopened_run_id or test_execution_id
            if run_id is not None:
                # The run row before its calls, as on the batch and rerun
                # paths. It may be gone, so no `get`.
                (
                    TestExecution.objects.select_for_update()
                    .filter(id=run_id)
                    .values_list("id", flat=True)
                    .first()
                )
            # No `of=` needed: CallExecution has no workspace or organization
            # FK, so the manager adds no join to lock.
            calls = list(
                CallExecution.objects.select_for_update()
                .filter(id__in=call_execution_ids)
                .only("id", "call_metadata", "eval_outputs")
                .order_by("id")
            )
            now = timezone.now()
            to_update: list[CallExecution] = []
            for call_execution in calls:
                metadata = _metadata(call_execution)
                stamps = metadata.get(EVAL_QUEUED_KEY)
                if not isinstance(stamps, dict) or eval_config_id not in stamps:
                    continue
                stamps = {
                    key: value for key, value in stamps.items() if key != eval_config_id
                }
                before = previous.get(str(call_execution.id))
                if before is not None and before["stamp"] is not _ABSENT:
                    stamps[eval_config_id] = before["stamp"]
                metadata[EVAL_QUEUED_KEY] = stamps
                outputs = call_execution.eval_outputs
                outputs = dict(outputs) if isinstance(outputs, dict) else {}
                entry = outputs.get(eval_config_id)
                if before is not None and _is_placeholder(entry):
                    for key in (EVAL_COMPLETED_KEY, "eval_started"):
                        if before[key] is _ABSENT:
                            metadata.pop(key, None)
                        else:
                            metadata[key] = before[key]
                    if before["entry"] is _ABSENT:
                        outputs.pop(eval_config_id, None)
                    else:
                        outputs[eval_config_id] = before["entry"]
                    call_execution.eval_outputs = outputs
                call_execution.call_metadata = metadata
                call_execution.updated_at = now
                to_update.append(call_execution)
            if to_update:
                CallExecution.objects.bulk_update(
                    to_update,
                    ["call_metadata", "eval_outputs", "updated_at"],
                    batch_size=EVAL_STAMP_BATCH_SIZE,
                )
            if reopened_run_id is not None:
                # Local import: `scoring_status` imports this module.
                from simulate.services.scoring_status import (
                    CALL_SCORING_OPEN_Q,
                    CALL_TERMINAL_STATUSES,
                )

                # Back to completed only in a state the settle would also
                # call finished: every call terminal, and no completed call
                # still being graded. Since this add reopened the run another
                # request may have queued its own jobs on it, a rerun may be
                # grading one of its calls (which is then not terminal), and
                # a job the broker took after all leaves its call open: such
                # a run stays evaluating for the settle. A run that has left
                # evaluating since (a stop, a new page) is not touched either.
                run_calls = CallExecution.objects.filter(
                    test_execution_id=OuterRef("pk"), deleted=False
                )
                still_scoring = run_calls.filter(
                    CALL_SCORING_OPEN_Q, status=CallExecution.CallStatus.COMPLETED
                )
                not_terminal = run_calls.exclude(status__in=CALL_TERMINAL_STATUSES)
                TestExecution.objects.filter(
                    ~Exists(still_scoring),
                    ~Exists(not_terminal),
                    id=reopened_run_id,
                    status=TestExecution.ExecutionStatus.EVALUATING,
                ).update(status=TestExecution.ExecutionStatus.COMPLETED)
    except Exception:  # noqa: BLE001 - the count already excluded these calls
        logger.exception(
            "harness_run_eval_unstamp_batch_failed",
            call_execution_count=len(call_execution_ids),
            first_call_execution_id=str(call_execution_ids[0]),
            eval_config_id=eval_config_id,
            test_execution_id=(
                str(test_execution_id) if test_execution_id is not None else None
            ),
            run_restore_attempted=reopened_run_id is not None,
        )


def _serialize_previous(
    previous: dict[str, dict[str, dict[str, Any]]] | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Encode ``previous`` for JSON transport, preserving ``_ABSENT`` markers."""
    if not previous:
        return {}
    return {
        config_id: {
            call_id: {
                key: (_ABSENT_SENTINEL if value is _ABSENT else value)
                for key, value in record.items()
            }
            for call_id, record in calls_map.items()
        }
        for config_id, calls_map in previous.items()
    }


def _deserialize_previous(
    encoded: dict[str, dict[str, dict[str, Any]]] | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Restore ``_ABSENT`` markers decoded from JSON transport."""
    if not encoded:
        return {}
    return {
        config_id: {
            call_id: {
                key: (_ABSENT if value == _ABSENT_SENTINEL else value)
                for key, value in record.items()
            }
            for call_id, record in calls_map.items()
        }
        for config_id, calls_map in encoded.items()
    }


def _undo_remaining_batch(
    remaining: list[tuple[str, list[str]]],
    test_execution_id: str,
    previous: dict[str, dict[str, dict[str, Any]]] | None,
    run_reopened: bool,
    previous_grading_snapshot: Any,
    *,
    nothing_dispatched: bool,
) -> None:
    """Undo stamps, placeholders, reopened status, and snapshot for unreached calls."""
    remaining_by_config: dict[str, list[str]] = {}
    for rem_call_id, rem_config_ids in remaining:
        for rem_config_id in rem_config_ids:
            remaining_by_config.setdefault(rem_config_id, []).append(rem_call_id)
    prev_by_config = previous or {}
    config_list = list(remaining_by_config.items())
    for pos, (rem_config_id, rem_call_ids) in enumerate(config_list):
        is_last = pos == len(config_list) - 1
        _clear_queued_stamps(
            rem_call_ids,
            rem_config_id,
            prev_by_config.get(rem_config_id),
            reopened_run_id=(
                test_execution_id
                if run_reopened and nothing_dispatched and is_last
                else None
            ),
            test_execution_id=test_execution_id,
        )
    if nothing_dispatched and previous_grading_snapshot is not _ABSENT:
        try:
            with transaction.atomic():
                locked_exec = (
                    TestExecution.objects.select_for_update()
                    .only("id", "execution_metadata")
                    .get(id=test_execution_id)
                )
                exec_meta = (
                    dict(locked_exec.execution_metadata)
                    if isinstance(locked_exec.execution_metadata, dict)
                    else {}
                )
                exec_meta[GRADING_SNAPSHOT_KEY] = previous_grading_snapshot
                locked_exec.execution_metadata = exec_meta
                locked_exec.save(update_fields=["execution_metadata"])
        except Exception:  # noqa: BLE001 - best-effort snapshot restore
            logger.exception(
                "harness_run_eval_snapshot_restore_failed",
                test_execution_id=test_execution_id,
            )


def _dispatch_batch_after_commit(
    batch: list[tuple[str, list[str]]],
    test_execution_id: str,
    previous: dict[str, dict[str, dict[str, Any]]] | None = None,
    run_reopened: bool = False,
    previous_grading_snapshot: Any = _ABSENT,
) -> None:
    """The ``transaction.on_commit`` callback: dispatch the whole batch in
    order, stopping at the first hand-off failure.

    ``batch`` holds each stamped call with the config ids stamped on it, and
    each call gets one job for all of them (``_dispatch_one``). ``previous``
    maps a config id to its calls' records from before the stamp.

    Runs only once the transaction that stamped every call in ``batch`` has
    committed -- never before, and never while any row lock from that
    transaction is still held.

    One callback for the whole batch, not one per call, and the loop stops at
    the first failure instead of trying every remaining call: a broker that
    is down fails the same way for call two as for call one, so attempting
    the rest is just more blocking timeouts for an answer this function
    already knows. The calls this dispatch never reaches are unstamped
    together in one transaction (``_clear_queued_stamps``) instead of one
    per call, and exactly one exception is logged, with the count of calls it
    left unstamped.

    The caller's ``queued`` count was already fixed by the time this runs,
    and cannot be corrected here: this callback fires at the caller's
    commit, on the request's own thread, before the view builds its
    response -- but ``queued`` means "stamped and scheduled for dispatch",
    not "reached the broker", so every call in this batch stays counted in
    ``queued`` regardless of where dispatch stops -- the calls past the
    failure are logged and put back as they were before this add
    (``previous``, see ``_clear_queued_stamps``), so they read as they did
    and the next click queues them again. When the first hand-off is the one
    that fails, nothing was dispatched, and a run this add reopened
    (``run_reopened``) goes back to ``completed`` with them. When some jobs
    were dispatched the run stays ``evaluating`` until they finish.

    A dispatch that fails *after* the broker already accepted the message is
    indistinguishable here from one that never reached the broker at all --
    either way this clears the stamp, which can let a second click start a
    second grading job for a call that is already being graded. Accepted:
    the task's own ``skip_existing=True`` guard is what keeps two jobs that
    start together from producing two stored verdicts, so this function does
    not try to tell the two failure modes apart.
    """
    for index, (call_execution_id, eval_config_ids) in enumerate(batch):
        try:
            _dispatch_one(call_execution_id, eval_config_ids)
        except Exception as exc:  # noqa: BLE001 - stop the batch, not the request
            remaining = batch[index:]
            logger.exception(
                "harness_run_eval_dispatch_failed",
                call_execution_id=call_execution_id,
                eval_config_ids=eval_config_ids,
                test_execution_id=test_execution_id,
                remaining_count=len(remaining),
                error=str(exc),
            )
            # Every config stamped on a call not reached is undone, config by
            # config. The run goes back to `completed` (when nothing was
            # dispatched) only with the last of them, once no stamp is left.
            unreached: dict[str, list[str]] = {}
            for call_id, config_ids in remaining:
                for config_id in config_ids:
                    unreached.setdefault(config_id, []).append(call_id)
            for position, (config_id, call_ids) in enumerate(unreached.items()):
                last = position == len(unreached) - 1
                _clear_queued_stamps(
                    call_ids,
                    config_id,
                    (previous or {}).get(config_id),
                    reopened_run_id=(
                        test_execution_id
                        if run_reopened and index == 0 and last
                        else None
                    ),
                    test_execution_id=test_execution_id,
                )
            if index == 0 and previous_grading_snapshot is not _ABSENT:
                try:
                    with transaction.atomic():
                        locked_exec = (
                            TestExecution.objects.select_for_update()
                            .only("id", "execution_metadata")
                            .get(id=test_execution_id)
                        )
                        exec_meta = (
                            dict(locked_exec.execution_metadata)
                            if isinstance(locked_exec.execution_metadata, dict)
                            else {}
                        )
                        exec_meta[GRADING_SNAPSHOT_KEY] = previous_grading_snapshot
                        locked_exec.execution_metadata = exec_meta
                        locked_exec.save(update_fields=["execution_metadata"])
                except Exception:  # noqa: BLE001 - best-effort snapshot restore
                    logger.exception(
                        "harness_run_eval_snapshot_restore_failed",
                        test_execution_id=test_execution_id,
                    )
            return


def _build_dispatch_batch_activity():
    from tfc.temporal.drop_in import temporal_activity

    @temporal_activity(
        time_limit=600,
        max_retries=0,
        retry_delay=60,
        queue="tasks_xl",
    )
    def _dispatch_harness_run_eval_batch_task(
        batch: list[list[Any]],
        test_execution_id: str,
        previous: dict[str, dict[str, dict[str, Any]]] | None = None,
        run_reopened: bool = False,
        has_previous_grading_snapshot: bool = False,
        previous_grading_snapshot: Any = None,
    ) -> None:
        """Fan out a large stamped eval batch on a worker off the request thread."""
        normalized_batch = [(str(cid), list(cids)) for cid, cids in batch]
        _dispatch_batch_after_commit(
            normalized_batch,
            test_execution_id,
            previous=_deserialize_previous(previous),
            run_reopened=run_reopened,
            previous_grading_snapshot=(
                previous_grading_snapshot if has_previous_grading_snapshot else _ABSENT
            ),
        )

    return _dispatch_harness_run_eval_batch_task


_dispatch_harness_run_eval_batch_task = _build_dispatch_batch_activity()


def _slice_previous_for_chunk(
    previous: dict[str, dict[str, dict[str, Any]]] | None,
    chunk: list[tuple[str, list[str]]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Scope ``previous`` to only the call ids carried by ``chunk``."""
    if not previous:
        return {}
    chunk_call_ids = {cid for cid, _ in chunk}
    sliced: dict[str, dict[str, dict[str, Any]]] = {}
    for config_id, calls_map in previous.items():
        subset = {cid: rec for cid, rec in calls_map.items() if cid in chunk_call_ids}
        if subset:
            sliced[config_id] = subset
    return sliced


def _iter_handoff_chunks(
    batch: list[tuple[str, list[str]]],
    previous: dict[str, dict[str, dict[str, Any]]] | None,
) -> list[
    tuple[int, list[tuple[str, list[str]]], dict[str, dict[str, dict[str, Any]]]]
]:
    """Partition ``batch`` into chunks bounded by both call count and JSON bytes."""
    chunks: list[
        tuple[int, list[tuple[str, list[str]]], dict[str, dict[str, dict[str, Any]]]]
    ] = []
    idx = 0
    total = len(batch)
    while idx < total:
        start = idx
        chunk: list[tuple[str, list[str]]] = []
        chunk_prev: dict[str, dict[str, dict[str, Any]]] = {}
        chunk_bytes = 256  # fixed envelope overhead
        while idx < total and len(chunk) < DISPATCH_HANDOFF_CHUNK_SIZE:
            entry = batch[idx]
            cid, cids = entry
            entry_prev: dict[str, dict[str, Any]] = {}
            if previous:
                for config_id in cids:
                    rec = (previous.get(config_id) or {}).get(cid)
                    if rec is not None:
                        entry_prev[config_id] = {
                            k: (_ABSENT_SENTINEL if v is _ABSENT else v)
                            for k, v in rec.items()
                        }
            entry_bytes = len(
                json.dumps(
                    [[cid, list(cids)], entry_prev], separators=(",", ":")
                ).encode("utf-8")
            )
            if chunk and chunk_bytes + entry_bytes > DISPATCH_HANDOFF_MAX_BYTES:
                break
            chunk.append(entry)
            for config_id, rec in entry_prev.items():
                chunk_prev.setdefault(config_id, {})[cid] = rec
            chunk_bytes += entry_bytes
            idx += 1
        chunks.append((start, chunk, chunk_prev))
    return chunks


def _handoff_batch_after_commit(
    batch: list[tuple[str, list[str]]],
    test_execution_id: str,
    previous: dict[str, dict[str, dict[str, Any]]] | None = None,
    run_reopened: bool = False,
    previous_grading_snapshot: Any = _ABSENT,
) -> None:
    """Dispatch small batches inline and hand off large batches in bounded chunks."""
    if len(batch) <= INLINE_DISPATCH_LIMIT:
        _dispatch_batch_after_commit(
            batch,
            test_execution_id,
            previous=previous,
            run_reopened=run_reopened,
            previous_grading_snapshot=previous_grading_snapshot,
        )
        return

    has_snapshot = previous_grading_snapshot is not _ABSENT
    chunks = _iter_handoff_chunks(batch, previous)
    for chunk_idx, (offset, chunk, encoded_chunk_prev) in enumerate(chunks):
        is_first = chunk_idx == 0
        try:
            _dispatch_harness_run_eval_batch_task.apply_async(
                kwargs={
                    "batch": [[cid, list(cids)] for cid, cids in chunk],
                    "test_execution_id": test_execution_id,
                    "previous": encoded_chunk_prev,
                    "run_reopened": run_reopened if is_first else False,
                    "has_previous_grading_snapshot": has_snapshot
                    if is_first
                    else False,
                    "previous_grading_snapshot": (
                        previous_grading_snapshot
                        if (has_snapshot and is_first)
                        else None
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001 - undo unreached stamps, never crash request
            remaining = batch[offset:]
            logger.exception(
                "harness_run_eval_dispatch_handoff_failed",
                test_execution_id=test_execution_id,
                batch_size=len(batch),
                remaining_count=len(remaining),
                chunk_index=chunk_idx,
                error=str(exc),
            )
            _undo_remaining_batch(
                remaining,
                test_execution_id,
                previous,
                run_reopened,
                previous_grading_snapshot,
                nothing_dispatched=is_first,
            )
            return


def queue_eval_for_finished_calls(
    test_execution: TestExecution,
    eval_config: SimulateEvalConfig,
    *,
    keep_replaced: bool,
    replaced_by=None,
) -> dict[str, int]:
    """Queue one grading job per finished call of this run that is eligible.

    Returns ``{queued, skipped_existing, skipped_in_flight, skipped_pending,
    completed_calls}``; the four skip/queue counts partition ``completed_calls``.
    One config of ``queue_evals_for_finished_calls``, which holds the rules.
    """
    return queue_evals_for_finished_calls(
        test_execution,
        [eval_config],
        keep_replaced=keep_replaced,
        replaced_by=replaced_by,
    )[str(eval_config.id)]


def queue_evals_for_finished_calls(
    test_execution: TestExecution,
    eval_configs: list[SimulateEvalConfig],
    *,
    keep_replaced: bool,
    replaced_by=None,
    bill_to=None,
) -> dict[str, dict[str, int]]:
    """Queue the eligible finished calls of this run for each of ``eval_configs``
    in one pass, one grading job per call carrying every config queued for it,
    and return each config's counts by its id.

    Several configs go through one pass because queueing one reopens a call's
    eval side: a second call of this function for another config would read the
    call as still being graded and skip it as pending. The pass decides every
    config against the call as it stood when the lock was taken. Each config's
    counts are ``{queued, skipped_existing, skipped_in_flight, skipped_pending,
    completed_calls}``; the four skip/queue counts partition ``completed_calls``.

    Three things to know before editing this:

    - the run's completed calls are locked in ``id`` order and stamped in one
      ``bulk_update``, so two concurrent clicks queue behind each other rather
      than double-queueing;
    - dispatch is scheduled with ``transaction.on_commit``, which waits for the
      OUTERMOST transaction -- the caller must wrap this call in its own
      ``atomic()`` together with whatever else must succeed or fail with it;
    - ``queued`` means stamped and scheduled, not delivered to the broker; a
      dispatch that fails afterwards puts its call (and the rest of the
      batch) back as it was, but the returned count is not corrected.

    It never replaces an answer: a stored verdict is never queued. It does
    set a failed, denied, skipped or timed-out slot pending. With
    ``keep_replaced`` that slot is kept first as the run's own score,
    replaced (``replaced_by`` names the user, when there is one). Every
    caller states the choice; if this function ever replaces an answer, the
    callers that pass ``False`` must be looked at again.

    ``bill_to`` is the fix that pays for the evals this pass queues when it is
    not the run's own (a later winner's top-up). Each pending row it writes
    names that fix, and the eval task bills it from there (``top_up_payer``).

    Backstops for any other caller: each ``eval_config`` must be this run's own
    and have something to grade (``regrade_mapping``), and the run must not be
    cancelled or cancelling (the worker never grades those); the endpoint
    refuses each of these itself with its own status.
    """
    for eval_config in eval_configs:
        if eval_config.run_test_id != test_execution.run_test_id:
            raise ValueError(
                f"eval_config {eval_config.id} is bound to run test "
                f"{eval_config.run_test_id!r}, not test_execution "
                f"{test_execution.id}'s run test {test_execution.run_test_id!r}"
            )
        if regrade_mapping(eval_config) is None:
            raise ValueError(
                f"eval_config {eval_config.id} has an empty mapping and is not a "
                "harness suite eval -- it is a result column only the harness "
                "fills, and cannot be queued for grading"
            )
    if test_execution.status in (
        TestExecution.ExecutionStatus.CANCELLED,
        TestExecution.ExecutionStatus.CANCELLING,
    ):
        raise ValueError(
            f"test_execution {test_execution.id} is {test_execution.status}; "
            "the eval worker does not grade a cancelled run, so nothing can "
            "be queued for it"
        )
    config_ids = [str(eval_config.id) for eval_config in eval_configs]
    counts = {
        config_id: {
            "queued": 0,
            "skipped_existing": 0,
            "skipped_in_flight": 0,
            "skipped_pending": 0,
            "completed_calls": 0,
        }
        for config_id in config_ids
    }

    # Local imports: `scoring_status` imports this module.
    from simulate.services.harness_evals import (
        live_eval_config_ids,
        runnable_eval_config_ids,
    )
    from simulate.services.scoring_status import scoring_due, scoring_input_from_call

    runnable_ids = runnable_eval_config_ids(test_execution.run_test_id)
    live_ids = live_eval_config_ids(test_execution.run_test_id)
    stamped: dict[str, list[str]] = {config_id: [] for config_id in config_ids}
    # Each stamped call, in lock order, with the configs stamped on it: one job each.
    per_call: dict[str, list[str]] = {}
    previous: dict[str, dict[str, dict[str, Any]]] = {
        config_id: {} for config_id in config_ids
    }
    run_reopened = False
    # Local import: the store imports `scoring_status`, which imports this module.
    from simulate.services.eval_result_store import (
        keep_replaced_verdicts,
        replaced_verdict_rows,
    )

    replacement_id = uuid.uuid4()
    replaced_at = timezone.now()
    configs_by_key = {str(eval_config.id): eval_config for eval_config in eval_configs}
    replaced_rows = []
    with transaction.atomic():
        # The run row first, then its calls: the batch and rerun paths lock
        # execution -> call, so taking them the other way round can deadlock.
        locked_exec = (
            TestExecution.objects.select_for_update()
            .only("id", "execution_metadata")
            .get(id=test_execution.id)
        )
        finished_calls = list(
            CallExecution.objects.select_for_update(of=("self",))
            .filter(
                test_execution_id=test_execution.id,
                status=CallExecution.CallStatus.COMPLETED,
            )
            # The anchor and CSAT columns are what the scoring clock reads.
            .only(
                "id",
                "call_metadata",
                "eval_outputs",
                "status",
                "completed_at",
                "ended_at",
                "created_at",
                "conversation_metrics_data",
                "overall_score",
            )
            .order_by("id")
        )
        # Captured only once the lock above is held -- the SELECT `list()`
        # triggers is what takes it -- so a request that waited on the lock
        # stamps with a `now` that reflects how much of the window is
        # actually left.
        now = timezone.now()
        to_stamp: list[CallExecution] = []
        for call_execution in finished_calls:
            metadata = _metadata(call_execution)
            outputs = call_execution.eval_outputs
            outputs = dict(outputs) if isinstance(outputs, dict) else {}
            # What the call held before this pass, read once: queueing one config
            # changes it, and every config is decided against the call as it was.
            before = {
                EVAL_COMPLETED_KEY: metadata.get(EVAL_COMPLETED_KEY, _ABSENT),
                "eval_started": metadata.get("eval_started", _ABSENT),
            }
            # 2 (below), decided once per call: the call's own evaluations have
            # not finished, so no grading starts for it. The receipt path starts
            # the platform evaluator when the run has a runnable eval selected or
            # its tool-call switch is on (and always for a result that carries no
            # harness evaluations of its own), and `eval_started` is the latch
            # that keeps that start from happening twice.
            # `_run_simulate_evaluations` sets the same flag unconditionally when
            # it runs, so queueing here before the call's own evaluations finish
            # would close the latch ahead of the receipt and leave its dispatch
            # with nothing to do. A call the scoring clock already counts as
            # stuck (no progress for 10 minutes, or no start within 30) is not
            # waited on: its job is lost, and in a run the sweeper never visits
            # nothing else would ever close it.
            pending = (
                not metadata.get(EVAL_COMPLETED_KEY)
                and not scoring_due(
                    scoring_input_from_call(call_execution),
                    runnable_ids=runnable_ids,
                    live_ids=live_ids,
                    cancelled=False,
                    now=now,
                ).eval_side
            )
            queued_here = False
            for eval_config, config_id in zip(eval_configs, config_ids, strict=True):
                counts[config_id]["completed_calls"] += 1
                # 1. A stored verdict is never re-graded from here. The task
                #    would skip it again at run time, but counting it here is
                #    what lets the user see why nothing was queued. Uses the
                #    shared predicate, never a bare truthy read: a
                #    `{"status": "pending"}` placeholder, a `"skipped"` payload,
                #    and a `"Failed"` errored row are NOT verdicts, the eval task
                #    will re-grade them, and counting them as `skipped_existing`
                #    here would misstate what the pipeline actually does.
                if has_stored_verdict(call_execution, eval_config.id):
                    counts[config_id]["skipped_existing"] += 1
                    continue
                # 2. See `pending` above.
                if pending:
                    counts[config_id]["skipped_pending"] += 1
                    continue
                # 3. Already queued minutes ago -- a double click, or a retry.
                if _queued_within_window(metadata, config_id, now=now):
                    counts[config_id]["skipped_in_flight"] += 1
                    continue
                # What the call holds now, so a dispatch that fails can put it
                # back instead of leaving a placeholder nothing will ever fill.
                entry = outputs.get(config_id, _ABSENT)
                kept = (
                    replaced_verdict_rows(
                        call_execution=call_execution,
                        slots={config_id: entry},
                        eval_configs=configs_by_key,
                        organization_id=test_execution.run_test.organization_id,
                        workspace_id=test_execution.run_test.workspace_id,
                        replacement_id=replacement_id,
                        replaced_at=replaced_at,
                        replaced_by=replaced_by,
                    )
                    if keep_replaced and entry is not _ABSENT
                    else []
                )
                replaced_rows.extend(kept)
                previous[config_id][str(call_execution.id)] = {
                    "entry": entry,
                    **before,
                    "stamp": (metadata.get(EVAL_QUEUED_KEY) or {}).get(
                        config_id, _ABSENT
                    ),
                }
                stamp_eval_queued(metadata, [config_id], now=now)
                # The call is being graded again: its placeholder and open eval
                # side hold it, and its run, as scoring until this job's verdict
                # lands, the way the native rerun views mark theirs.
                metadata["eval_started"] = True
                metadata[EVAL_COMPLETED_KEY] = False
                outputs[config_id] = pending_placeholder(
                    outputs.get(config_id), bill_to=str(bill_to) if bill_to else None
                )
                stamped[config_id].append(str(call_execution.id))
                per_call.setdefault(str(call_execution.id), []).append(config_id)
                queued_here = True
            if queued_here:
                call_execution.eval_outputs = outputs
                call_execution.call_metadata = metadata
                # `bulk_update` does not run `auto_now`'s pre-save logic, so
                # `updated_at` is set by hand here, the same `now` every stamped
                # call in this batch shares. `_clear_queued_stamps` bumps it the
                # same way, so both sides of the stamp/unstamp pair stay
                # consistent about touching this column.
                call_execution.updated_at = now
                to_stamp.append(call_execution)

        # One UPDATE for every eligible call, not one per row: the lock above
        # is held for this single statement, not N of them.
        if to_stamp:
            CallExecution.objects.bulk_update(
                to_stamp,
                ["call_metadata", "eval_outputs", "updated_at"],
                batch_size=EVAL_STAMP_BATCH_SIZE,
            )
            keep_replaced_verdicts(replaced_rows)

        for config_id in config_ids:
            counts[config_id]["queued"] = len(stamped[config_id])

        # A finished run goes back to scoring while these calls are graded;
        # the settle completes it again, with a new `completed_at`, once the
        # last one closes. A failed run keeps its status.
        run_reopened = bool(to_stamp) and bool(
            TestExecution.objects.filter(
                id=test_execution.id,
                status=TestExecution.ExecutionStatus.COMPLETED,
            ).update(status=TestExecution.ExecutionStatus.EVALUATING)
        )
        # If this run already carries a grading snapshot, record the newly
        # queued configs' hashes so later edits to them surface as drift.
        previous_grading_snapshot: Any = _ABSENT
        if to_stamp:
            exec_meta = (
                dict(locked_exec.execution_metadata)
                if isinstance(locked_exec.execution_metadata, dict)
                else None
            )
            if exec_meta is not None and GRADING_SNAPSHOT_KEY in exec_meta:
                queued_configs = [
                    cfg
                    for cfg, cid in zip(eval_configs, config_ids, strict=True)
                    if stamped[cid]
                ]
                if queued_configs:
                    previous_grading_snapshot = exec_meta[GRADING_SNAPSHOT_KEY]
                    exec_meta[GRADING_SNAPSHOT_KEY] = merge_grading_snapshot(
                        previous_grading_snapshot, queued_configs
                    )
                    locked_exec.execution_metadata = exec_meta
                    locked_exec.save(update_fields=["execution_metadata"])

        # Scheduled here, while the stamp is still inside this transaction,
        # but not RUN here: `transaction.on_commit` defers this until the
        # outermost transaction actually commits, so no grading job can
        # start against a stamp that transaction could still roll back. One
        # callback for the whole batch, and one job per call carrying every
        # config stamped on it: jobs for one call's configs running side by
        # side each save the call's whole `eval_outputs` and drop each other's
        # verdicts (4 configs, 12 Nov: 177 of 576 verdicts lost).
        if per_call:
            execution_id = str(test_execution.id)
            batch = list(per_call.items())

            # `robust=True` so a raise here cannot drop other callbacks
            # queued behind it in the same commit. A closure, not
            # `functools.partial`: Django's robust handler formats its log
            # line with `func.__qualname__`, which a partial does not have.
            def _dispatch_this_batch():
                _handoff_batch_after_commit(
                    batch,
                    execution_id,
                    previous,
                    run_reopened,
                    previous_grading_snapshot,
                )

            transaction.on_commit(_dispatch_this_batch, robust=True)

    for config_id in config_ids:
        logger.info(
            "harness_run_eval_queued",
            test_execution_id=str(test_execution.id),
            eval_config_id=config_id,
            run_reopened=run_reopened,
            **counts[config_id],
        )
    return counts
