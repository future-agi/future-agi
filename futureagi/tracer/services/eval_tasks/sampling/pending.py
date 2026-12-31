"""Prove current pending eligibility independently of incremental discovery."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from copy import deepcopy
from datetime import datetime
from typing import TYPE_CHECKING, TypedDict
from uuid import UUID

from django.db import transaction

from tracer.models.eval_sampling import EvalSamplingMember
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.services.eval_tasks.recalculate import drop_pending_entries
from tracer.services.eval_tasks.sampling.query import (
    BATCH_SIZE,
    SamplingQuery,
    stream_query,
)

if TYPE_CHECKING:
    from tracer.models.eval_sampling import EvalSamplingCohort
    from tracer.models.eval_task import EvalTask


class _PageState(TypedDict):
    last_id: UUID | None
    dropped: int


class _RequeueState(TypedDict):
    last_id: UUID | None
    requeued: int


# Marks a skipped entry proved out of scope (see requeue_unevaluated).
SPEND_SCOPE_OUT = "spend_scope_out"

IDENTITY_FIELDS = {
    "spans": "observation_span_id",
    "traces": "trace_id",
    "sessions": "trace_session_id",
}


def read_current_rows(
    task: EvalTask, policy: dict, version: str, ids: list[str], now: datetime
) -> dict[str, str]:
    current = {}
    requested = set(ids)
    for block in stream_query(
        *SamplingQuery(task, policy, version, now).current_rows(ids)
    ):
        for identity, unit in block:
            identity = str(identity)
            if identity not in requested or identity in current:
                raise ValueError(
                    "Pending sampling proof escaped or duplicated its candidate scope."
                )
            current[identity] = str(unit)
    return current


def revalidate_pending(
    task: EvalTask,
    policy: dict,
    version: str,
    cohort: EvalSamplingCohort,
    now: datetime,
    *,
    page_write: Callable[[], AbstractContextManager] = transaction.atomic,
) -> int:
    """Lock and revalidate one bounded pending page per short transaction.

    This also visits older backlog, but each visited ID gets a full-state point
    proof. Thus an unchanged old row stays pending even outside the delta, while
    filter exits, deletions and moves to unselected units cannot reach the drain.
    Completed/errored/running rows and their original provenance are untouched.
    A page's entry locks span its bounded current-state and trace-witness reads,
    so the drain cannot claim a row while its negative proof is in flight.
    Reconcile's page_write fence also holds task/evaluator and cohort locks
    across those reads: configuration edits can wait until page commit/rollback.
    """
    from tracer.services.eval_tasks.sampling.witnesses import TraceWitnessReader

    witnesses = TraceWitnessReader(task)
    identity_field = IDENTITY_FIELDS[task.row_type]
    state: _PageState = {"last_id": None, "dropped": 0}
    while True:
        with page_write():
            if not _revalidate_page(
                task, policy, version, cohort, now, witnesses, identity_field, state
            ):
                return state["dropped"]


def selected_current(
    task: EvalTask,
    policy: dict,
    version: str,
    cohort: EvalSamplingCohort,
    ids: list[str],
    now: datetime,
) -> tuple[dict[str, str], dict[str, EvalSamplingMember]]:
    """Point-prove ``ids``: their current unit, and the selected cohort members
    among those units. An identity is in scope when its unit is a key of the
    members map."""
    from tracer.services.eval_tasks.sampling.service import unit_key

    current = read_current_rows(task, policy, version, ids, now)
    members = {
        member.unit_id: member
        for member in EvalSamplingMember.objects.filter(
            cohort=cohort,
            selected=True,
            unit_key__in=[unit_key(unit) for unit in set(current.values())],
        )
    }
    return current, members


def _proved_out(entry: EvalLogger, version: str) -> bool:
    mark = ((entry.output_metadata or {}).get("_task_selection") or {}).get(
        SPEND_SCOPE_OUT
    )
    return mark == {"version": version, "at": entry.updated_at.isoformat()}


def requeue_unevaluated(
    task: EvalTask,
    policy: dict,
    version: str,
    cohort: EvalSamplingCohort,
    now: datetime,
    *,
    reasons: tuple[str, ...],
    page_write: Callable[[], AbstractContextManager] = transaction.atomic,
) -> int:
    """Put the entries skipped for one of ``reasons`` back to pending when their
    row is still selected, one bounded locked page per transaction. The caller
    decides the reasons (``skip_reasons_to_ask_again``). An entry proved out of
    scope stays skipped and is marked with the policy version and its terminal
    stamp, so it is not read again until either changes."""
    identity_field = IDENTITY_FIELDS[task.row_type]
    state: _RequeueState = {"last_id": None, "requeued": 0}
    while True:
        with page_write():
            if not _requeue_page(
                task, policy, version, cohort, now, reasons, identity_field, state
            ):
                return state["requeued"]


def _requeue_page(
    task, policy, version, cohort, now, reasons, identity_field, state
) -> bool:
    from tracer.selectors.eval_tasks.progress import rows_skipped_for
    from tracer.services.eval_tasks.reconciler import requeue_skipped_ids

    query = rows_skipped_for(task, reasons)
    if state["last_id"] is not None:
        query = query.filter(pk__gt=state["last_id"])
    page = list(
        query.select_for_update(of=("self",))
        .order_by("pk")
        .only("id", identity_field, "output_metadata", "updated_at")[:BATCH_SIZE]
    )
    if not page:
        return False
    state["last_id"] = page[-1].pk
    unchecked = [entry for entry in page if not _proved_out(entry, version)]
    if not unchecked:
        return True
    ids = list(
        dict.fromkeys(str(getattr(entry, identity_field)) for entry in unchecked)
    )
    current, members = selected_current(task, policy, version, cohort, ids, now)
    proven = {identity for identity, unit in current.items() if unit in members}
    flip: list[EvalLogger] = []
    out: list[EvalLogger] = []
    for entry in unchecked:
        in_scope = str(getattr(entry, identity_field)) in proven
        (flip if in_scope else out).append(entry)
    state["requeued"] += requeue_skipped_ids([entry.pk for entry in flip], reasons)
    for entry in out:
        metadata = deepcopy(entry.output_metadata or {})
        metadata.setdefault("_task_selection", {})[SPEND_SCOPE_OUT] = {
            "version": version,
            "at": entry.updated_at.isoformat(),
        }
        entry.output_metadata = metadata
    if out:
        # bulk_update leaves updated_at (the terminal stamp) unchanged.
        EvalLogger.objects.bulk_update(out, ["output_metadata"], batch_size=BATCH_SIZE)
    return True


def _revalidate_page(
    task, policy, version, cohort, now, witnesses, identity_field, state
) -> bool:
    from tracer.services.eval_tasks.entries import serialize_trace_witnesses
    from tracer.services.eval_tasks.sampling.service import member_metadata

    last_id = state["last_id"]
    query = EvalLogger.objects.filter(
        eval_task_id=str(task.id), status=EvalEntryStatus.PENDING
    )
    if last_id is not None:
        query = query.filter(pk__gt=last_id)
    entries = list(
        query.select_for_update(of=("self",))
        .order_by("pk")
        .only(
            "id",
            identity_field,
            "output_metadata",
        )[:BATCH_SIZE]
    )
    if not entries:
        return False
    state["last_id"] = entries[-1].pk
    ids = list(dict.fromkeys(str(getattr(entry, identity_field)) for entry in entries))
    current, members = selected_current(task, policy, version, cohort, ids, now)
    positive_ids = [identity for identity, unit in current.items() if unit in members]
    by_trace = serialize_trace_witnesses(witnesses.read(positive_ids))
    excluded = []
    changed = []
    for entry in entries:
        unit = current.get(str(getattr(entry, identity_field)))
        member = members.get(unit) if unit is not None else None
        if member is None:
            excluded.append(entry.pk)
            continue
        sampling = member_metadata(member, policy, version, frozen_at=cohort.frozen_at)
        metadata = deepcopy(entry.output_metadata or {})
        selection = metadata.setdefault("_task_selection", {})
        selection["sampling"] = sampling
        if str(getattr(entry, identity_field)) in by_trace:
            selection["filter_witnesses"] = by_trace[
                str(getattr(entry, identity_field))
            ]
        if metadata != entry.output_metadata:
            entry.output_metadata = metadata
            changed.append(entry)
    if excluded:
        state["dropped"] += drop_pending_entries(
            EvalLogger.objects.filter(pk__in=excluded, status=EvalEntryStatus.PENDING)
        )
    if changed:
        EvalLogger.objects.bulk_update(
            changed, ["output_metadata"], batch_size=BATCH_SIZE
        )
    return True
