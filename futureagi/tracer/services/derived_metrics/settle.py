"""Durable settle queue, published with the fields and buckets of one attempt.

DCM2: a stored open or overdue row is a nomination only. The committed state of
an immutable (level, unit_id) is collapsed first and tested afterwards, and the
unit's last arrival is read again from the source before deciding. An excluded
attempt, a stale open row or a settled tombstone must never resurrect work.
There is no lower time bound: overdue units survive arbitrarily long outages.

The committed queue arrival is a floor. The live spans can show an earlier one
(the newest span was deleted); due_at never moves earlier than committed
knowledge.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import chain, islice
from typing import Any

from tracer.services.derived_metrics.bounded_reads import committed_pages, read_keys
from tracer.services.derived_metrics.changes import (
    MAX_KEYS,
    MetricChangeReadError,
    UnitKey,
)
from tracer.services.derived_metrics.storage import UNIT_STATE, from_ns, utc


@dataclass(frozen=True)
class UnitSnapshot:
    key: UnitKey
    last_arrival_ns: int
    first_seen: datetime
    exists: bool = True
    root_ended: bool = False
    span_ended: bool = False


@dataclass(frozen=True)
class UnitState:
    key: UnitKey
    last_arrival_ns: int
    first_seen: datetime
    due_at: datetime
    reopened: bool = False
    is_deleted: bool = False

    def payload(self) -> dict[str, Any]:
        """The lifecycle row without its publication stamp."""
        return {
            "level": self.key.level,
            "unit_id": self.key.unit_id,
            "last_arrival_ns": self.last_arrival_ns,
            "first_seen": self.first_seen,
            "due_at": self.due_at,
            "reopened": int(self.reopened),
            "row_deleted": int(self.is_deleted),
        }


@dataclass(frozen=True)
class LifecycleUpdate:
    state: UnitState
    status: (
        str  # open, settled, deleted (queue tombstone is distinct from value deletion)
    )
    settled_at: datetime | None = None


def evaluate_settle(
    snapshot: UnitSnapshot,
    *,
    previous: UnitState | None,
    now: datetime,
    settle_minutes: int,
) -> LifecycleUpdate | None:
    """Evaluate a fresh arrival or a due candidate, without mutating either store.

    A settled queue row is a tombstone, not an instruction to forget the unit.
    The arrival path calls this too: a newer span reopens a tombstoned unit and
    moves due_at forward. Repeated ticks on an unchanged tombstone are no-ops.
    """
    if not 1 <= settle_minutes <= 1440:
        raise ValueError("settle_minutes must be between 1 and 1440")
    if snapshot.last_arrival_ns < 0:
        raise ValueError("last arrival cannot be negative")
    if previous is not None and previous.key != snapshot.key:
        raise ValueError("settle state and source keys differ")
    now = utc(now)
    # Never settle earlier than, or forget, an arrival already committed. A
    # lower live-span arrival is expected after the newest span is deleted;
    # raising here would stall every later pass on that one unit.
    last = max(snapshot.last_arrival_ns, previous.last_arrival_ns if previous else 0)
    if not snapshot.exists:
        if previous and previous.is_deleted:
            return None
        return LifecycleUpdate(
            UnitState(
                snapshot.key,
                last,
                utc(snapshot.first_seen),
                now,
                is_deleted=True,
            ),
            "deleted",
        )
    if previous and previous.is_deleted and last == previous.last_arrival_ns:
        return None
    reopened = bool(previous and (previous.reopened or previous.is_deleted))
    due_at = from_ns(last) + timedelta(minutes=settle_minutes)
    if snapshot.key.level == "span":
        ready = snapshot.span_ended
    else:
        ready = now >= due_at and (snapshot.key.level != "trace" or snapshot.root_ended)
    state = UnitState(
        snapshot.key, last, utc(snapshot.first_seen), due_at, reopened, ready
    )
    if not ready and state == previous:
        return None
    return LifecycleUpdate(
        state, "settled" if ready else "open", now if ready else None
    )


@dataclass(frozen=True)
class DuePage:
    updates: tuple[LifecycleUpdate, ...]
    nominated: int
    after: UnitKey | None
    exhausted: bool


def _state(row: Mapping[str, Any]) -> UnitState:
    return UnitState(
        UnitKey(row["level"], row["unit_id"]),
        row["last_arrival_ns"],
        row["first_seen"],
        row["due_at"],
        bool(row["reopened"]),
        bool(row["row_deleted"]),
    )


def due_states(
    store,
    manifest,
    *,
    org_id,
    project_id,
    now: datetime,
    after: UnitKey | None = None,
    limit: int = 1000,
) -> list[UnitState]:
    """Committed open units whose settle time has come, in key order."""
    if not 1 <= limit <= MAX_KEYS:
        raise ValueError("invalid metric settle page size")
    pages = committed_pages(
        store,
        UNIT_STATE,
        manifest,
        org_id=org_id,
        project_id=project_id,
        where="row_deleted = 0 AND due_at <= %(due_now)s",
        params={"due_now": utc(now)},
        key_after={"level": after.level, "unit_id": after.unit_id} if after else None,
        page_rows=limit,
    )
    # A page holds one level: a short one says nothing about the next level.
    return [_state(row) for row in islice(chain.from_iterable(pages), limit)]


def settle_due_page(
    store,
    manifest,
    *,
    org_id,
    project_id,
    now: datetime,
    settle_minutes: int,
    load_latest: Callable[[tuple[UnitKey, ...]], Mapping[UnitKey, UnitSnapshot]],
    after: UnitKey | None = None,
    page_size: int = 1000,
) -> DuePage:
    """Evaluate one finite keyset page of the unbounded-age durable backlog.

    Continue with ``after`` until exhausted, under the same pinned manifest and
    frozen now, or commit a bounded chunk and restart from the beginning on the
    new head. Never retain an after cursor across changing manifests: new work
    may sort behind it. load_latest must return an explicit exists=False
    snapshot for absent units; missing keys fail closed, never silently discard
    overdue work.
    """
    states = due_states(
        store,
        manifest,
        org_id=org_id,
        project_id=project_id,
        now=now,
        after=after,
        limit=page_size,
    )
    keys = tuple(state.key for state in states)
    latest = load_latest(keys) if keys else {}
    if set(latest) != set(keys):
        raise MetricChangeReadError("latest settle source coverage is incomplete")
    updates = []
    for state in states:
        if latest[state.key].key != state.key:
            raise MetricChangeReadError("latest settle source key mismatch")
        update = evaluate_settle(
            latest[state.key], previous=state, now=now, settle_minutes=settle_minutes
        )
        if update:
            updates.append(update)
    return DuePage(
        tuple(updates), len(keys), keys[-1] if keys else after, len(keys) < page_size
    )


def committed_unit_states(
    store, manifest, *, org_id, project_id, keys: Sequence[UnitKey]
) -> dict[UnitKey, UnitState]:
    """Latest committed queue state per immutable (level, unit_id).

    Units absent from the result have no committed state.
    """
    rows = read_keys(
        store,
        UNIT_STATE,
        manifest,
        org_id=org_id,
        project_id=project_id,
        columns=("level", "unit_id"),
        values=[(key.level, key.unit_id) for key in keys],
    )
    return {state.key: state for state in map(_state, rows)}
