"""Bounded metric invalidation, not an ingestion change log.

The arrival readers are only the fast path: a deleted span leaves nothing in the
store and arrivals can become visible outside the overlap. Committed dependency
preimages plus a COMPLETE retained-history sweep provide the repair path. An
initial sweep must publish dependencies before a definition can be activated.

Every API returns a proposal. The writer must freeze it in the attempt ledger and
publish dependencies, values, lifecycle and cursor_updates in the SAME fenced
manifest transaction. Neither a successful SELECT nor a returned page advances
persistent progress. No PG writes, independent dependency inserts, sampling or
sliding repair window belong here.

An arrival is dated by ``spans.ingested_at_ns``: a span that is written again
arrives again, whatever its start time.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog

from tracer.services.derived_metrics.bounded_reads import committed_pages, read_keys
from tracer.services.derived_metrics.key_slices import too_large
from tracer.services.derived_metrics.queries import Scope
from tracer.services.derived_metrics.sources import (
    ARRIVED,
    SESSION_REMAP,
    SPAN_KEYS,
    USER_REMAP,
    aliases,
    canonical_ids,
    changed_evaluations,
    chunks,
    known_id,
    ordered_spans,
    spans_by_key,
)
from tracer.services.derived_metrics.storage import (
    SOURCE_DEPENDENCIES,
    UNIT_STATE,
    from_ns,
    timestamp_text,
    to_ns,
    utc,
)
from tracer.services.trajectdb.errors import TrajectDbError, TrajectDbQueryError

if TYPE_CHECKING:
    from tracer.models.derived_metric import MetricReadManifest
    from tracer.services.derived_metrics.publication import MetricStore

logger = structlog.get_logger(__name__)

OVERLAP = timedelta(minutes=5)
PROPOSED_REPAIR_BOUND = timedelta(hours=24)
EPOCH = from_ns(0)
MAX_KEYS = 10_000
# Empty start_time days are skipped inside one page, up to this many probes.
MAX_DAYS_PER_PAGE = 31
SOURCE_ORDER = SPAN_KEYS
ns = to_ns


class MetricChangeReadError(RuntimeError):
    """A complete metric discovery proposal could not be proved."""


class MetricChangeOverflow(MetricChangeReadError):
    """The window holds more changed keys than one pass may buffer."""


def memory_limit_exceeded(exc: BaseException) -> bool:
    """Whether a wrapped read needs more than the server allows.

    Timeouts, a request rate limit and every other read failure stay failures:
    only the memory limit is evidence that the window holds more keys than one
    pass can buffer.
    """
    return too_large(exc)


class MetricReadBudget:
    """One deadline and buffered-result envelope per proposal."""

    def __init__(
        self,
        *,
        deadline_seconds: float = 60,
        max_queries: int = 256,
        max_rows: int = 100_000,
    ) -> None:
        if min(deadline_seconds, max_queries, max_rows) <= 0:
            raise ValueError("metric read budgets must be positive")
        self.deadline = time.monotonic() + deadline_seconds
        self.max_queries, self.max_rows = max_queries, max_rows
        self.queries = self.rows = 0

    def admit(self) -> None:
        if self.queries >= self.max_queries:
            raise MetricChangeReadError("metric query budget exceeded")
        if time.monotonic() >= self.deadline:
            raise MetricChangeReadError("metric read deadline exceeded")
        self.queries += 1

    def record(self, rows: int) -> None:
        self.rows += rows
        if self.rows > self.max_rows:
            raise MetricChangeReadError("metric result budget exceeded")


class BudgetedStore:
    """The store's readers under a proposal's budget and error type."""

    def __init__(self, store: MetricStore, budget: MetricReadBudget) -> None:
        self.store, self.budget = store, budget

    def execute(self, sql, params=None):
        self.budget.admit()
        try:
            rows = self.store.execute(sql, params)
        except TrajectDbQueryError:
            raise  # a wrong statement is a bug, never a reason to fall back
        except TrajectDbError as exc:
            raise MetricChangeReadError("metric source read failed") from exc
        self.budget.record(len(rows))
        return rows

    def rows(self, table, sql, params=None, *, columns=None):
        names = table.physical_for(table.columns if columns is None else columns)
        return [
            table.decode(dict(zip(names, row, strict=True)))
            for row in self.execute(sql, params)
        ]


@dataclass(frozen=True, order=True)
class UnitKey:
    level: str
    unit_id: str

    def __post_init__(self):
        if self.level not in {"conversation", "trace", "span"} or not self.unit_id:
            raise ValueError("invalid metric unit key")


@dataclass(frozen=True, order=True)
class SourceKey:
    trace_id: str
    span_id: str


@dataclass(frozen=True)
class Dependency:
    """Last known membership of one span.

    ``unit_start`` is the span's own start_time. The conversation's start is
    min(start_time) over its live spans; the writer decides which one it stores.
    """

    trace_id: str
    span_id: str
    raw_session_id: str
    canonical_session_id: str
    raw_user_id: str
    canonical_user_id: str
    unit_start: datetime
    is_deleted: bool = False

    @property
    def key(self) -> SourceKey:
        return SourceKey(self.trace_id, self.span_id)

    def membership(self) -> tuple[str, str, str, str]:
        return (
            self.raw_session_id,
            self.canonical_session_id,
            self.raw_user_id,
            self.canonical_user_id,
        )

    def payload(self) -> dict[str, Any]:
        """The dependency row without its publication stamp."""
        return {
            **{k: v for k, v in asdict(self).items() if k != "is_deleted"},
            "row_deleted": int(self.is_deleted),
        }


@dataclass(frozen=True)
class ChangeBatch:
    source_keys: tuple[SourceKey, ...]
    units: tuple[UnitKey, ...]
    user_ids: tuple[str, ...]
    dependencies: tuple[Dependency, ...]
    prior_dependencies: tuple[Dependency, ...]
    cursor_updates: Mapping[str, Any]


def _limit(keys):
    result = tuple(sorted(set(keys)))
    if len(result) > MAX_KEYS:
        raise MetricChangeOverflow("metric candidate cap exceeded")
    return result


def _scope(org_id, project_id) -> Scope:
    # Reads of spans and committed rows are project scoped; the workspace only
    # matters to the rows a writer stamps.
    return Scope(UUID(str(org_id)), UUID(int=0), UUID(str(project_id)))


def dependency_of(row: Mapping[str, Any]) -> Dependency:
    return Dependency(
        row["trace_id"],
        row["span_id"],
        known_id(row["raw_session_id"]),
        known_id(row["canonical_session_id"]),
        known_id(row["raw_user_id"]),
        known_id(row["canonical_user_id"]),
        utc(row["unit_start"]),
        bool(row["row_deleted"]),
    )


def committed_dependencies(store, manifest, scope: Scope, keys: Iterable[SourceKey]):
    """The committed membership of source keys, deleted ones included."""
    rows = read_keys(
        store,
        SOURCE_DEPENDENCIES,
        manifest,
        org_id=scope.organization,
        project_id=scope.project,
        columns=("trace_id", "span_id"),
        values=[(key.trace_id, key.span_id) for key in keys],
    )
    return {item.key: item for item in map(dependency_of, rows)}


def latest_membership(store, scope: Scope, keys: Iterable[SourceKey]):
    """The membership of keys that still have a live span."""
    spans = spans_by_key(store, scope, [(key.trace_id, key.span_id) for key in keys])
    return {
        SourceKey(*key): Dependency(
            span.trace_id,
            span.span_id,
            span.raw_session_id,
            span.session_id,
            span.raw_user_id,
            span.user_id,
            span.start,
        )
        for key, span in spans.items()
    }


def _batch(
    store,
    keys: Iterable[SourceKey],
    manifest,
    scope: Scope,
    cursor_updates,
    *,
    extra_units: Iterable[UnitKey] = (),
    divergent_only: bool = False,
) -> ChangeBatch:
    keys = _limit(keys)
    before = committed_dependencies(store, manifest, scope, keys)
    after = latest_membership(store, scope, keys)
    if divergent_only:
        # The source phase visited every live span and nominated its latest and
        # committed owners. Keep only keys it could not see (no source row) or
        # whose committed state diverges.
        def state(item):
            return (item.membership(), item.is_deleted)

        keys = tuple(
            key
            for key in keys
            if key not in after
            or key not in before
            or state(after[key]) != state(before[key])
        )
    units, users = set(extra_units), set()
    for key in keys:
        for item in (before.get(key), after.get(key)):
            # Include even deleted memberships: the old, now empty unit still
            # needs a value/bucket tombstone.
            if item is None:
                continue
            if item.canonical_session_id:
                units.add(UnitKey("conversation", item.canonical_session_id))
            if item.canonical_user_id:
                users.add(item.canonical_user_id)
    dependencies = []
    for key in keys:
        if key in after:
            dependencies.append(after[key])
        elif key in before:
            dependencies.append(replace(before[key], is_deleted=True))
    return ChangeBatch(
        keys,
        _limit(units),
        _limit(users),
        tuple(dependencies),
        tuple(before[key] for key in keys if key in before),
        cursor_updates,
    )


def _arrival_floor(cursor):
    return max(EPOCH, from_ns(cursor) - OVERLAP)


def _check_cursors(ceiling, *cursors) -> int:
    end = ns(ceiling)
    if min(cursors) < 0 or end < max(cursors):
        raise ValueError("metric change cursors cannot move backwards")
    return end


def _capped(rows, message):
    if len(rows) > MAX_KEYS:
        raise MetricChangeOverflow(message)
    return rows


def _relation_keys(
    store,
    manifest,
    scope: Scope,
    *,
    watermark_ns: int,
    eval_watermark_ns: int,
    remap_cursor_ns: int,
    ceiling: datetime,
    eval_config_ids: Sequence[str],
) -> tuple[set[SourceKey], set[str]]:
    """Keys and sessions touched by anything other than a span arrival.

    Deleted traces, evaluations and id remaps change units whose spans were not
    written in this window. A deleted trace has no span left, so its keys come
    from the committed dependencies.
    """
    keys: set[SourceKey] = set()
    sessions: set[str] = set()
    deleted = _capped(
        store.execute(
            "SELECT DISTINCT trace_id FROM deleted_traces "
            "WHERE project_id = %(deleted_project)s AND deleted_at >= %(deleted_from)s "
            "AND deleted_at < %(deleted_until)s LIMIT %(deleted_cap)s",
            {
                "deleted_project": str(scope.project),
                "deleted_from": timestamp_text(_arrival_floor(watermark_ns)),
                "deleted_until": timestamp_text(ceiling),
                "deleted_cap": MAX_KEYS + 1,
            },
        ),
        "deleted trace cap exceeded",
    )
    keys.update(
        _dependency_keys(store, manifest, scope, "trace_id", [row[0] for row in deleted])
    )
    targets = _capped(
        changed_evaluations(
            scope.project,
            eval_config_ids,
            since=_arrival_floor(eval_watermark_ns),
            until=ceiling,
            limit=MAX_KEYS,
        ),
        "changed evaluation cap exceeded",
    )
    for trace_id, span_id, session_id in targets:
        if trace_id and span_id:
            keys.add(SourceKey(trace_id, span_id))
        if session_id:
            sessions.add(session_id)
    for table, column in (
        (SESSION_REMAP, "session"),
        (USER_REMAP, "user"),
    ):
        changed = _capped(
            store.execute(
                f"SELECT old_id, new_id FROM {table} WHERE version >= %(remap_from)s "
                "AND version < %(remap_until)s LIMIT %(remap_cap)s",
                {
                    "remap_from": ns(_arrival_floor(remap_cursor_ns)),
                    "remap_until": ns(ceiling),
                    "remap_cap": MAX_KEYS + 1,
                },
            ),
            "changed remap cap exceeded",
        )
        if not changed:
            continue
        ids = {str(value) for row in changed for value in row}
        names = ids.union(*aliases(store, table, ids).values())
        raw = "trace_session_id" if column == "session" else "end_user_id"
        for part in chunks(sorted(names)):
            keys.update(
                SourceKey(str(trace), str(span))
                for trace, span in store.execute(
                    f"SELECT trace_id, span_id FROM spans "
                    f"WHERE project_id = %(alias_project)s AND {raw} IN %(alias_ids)s "
                    "LIMIT %(alias_cap)s",
                    {
                        "alias_project": str(scope.project),
                        "alias_ids": part,
                        "alias_cap": MAX_KEYS + 1,
                    },
                )
            )
            _limit(keys)
        for prefix in ("raw", "canonical"):
            keys.update(
                _dependency_keys(
                    store, manifest, scope, f"{prefix}_{column}_id", sorted(names)
                )
            )
    _limit(keys)
    return keys, sessions


def _dependency_keys(store, manifest, scope, column, values) -> set[SourceKey]:
    """Committed keys with ANY revision whose ``column`` is one of ``values``.

    Historical memberships are a safe nomination superset; ``_batch`` reads the
    latest allowed payload of every key.
    """
    from tracer.services.derived_metrics.bounded_reads import committed_branches

    keys: set[SourceKey] = set()
    branches, params = committed_branches(
        SOURCE_DEPENDENCIES,
        manifest,
        org_id=scope.organization,
        project_id=scope.project,
        columns=("trace_id", "span_id", column),
        param_prefix="alias",
    )
    if not branches:
        return keys
    for part in chunks(values):
        keys.update(
            SourceKey(str(trace), str(span))
            for trace, span in store.execute(
                f"SELECT DISTINCT trace_id, span_id FROM ({' UNION ALL '.join(branches)}) "
                f"WHERE {column} IN %(dependency_values)s LIMIT %(dependency_cap)s",
                {
                    **params,
                    "dependency_values": part,
                    "dependency_cap": MAX_KEYS + 1,
                },
            )
        )
        _limit(keys)
    return keys


def discover_changes(
    store: MetricStore,
    *,
    org_id,
    project_id,
    manifest: MetricReadManifest | None,
    watermark_ns: int,
    eval_watermark_ns: int,
    remap_cursor_ns: int,
    ceiling: datetime,
    eval_config_ids: Sequence[str] = (),
    budget: MetricReadBudget | None = None,
) -> ChangeBatch:
    """Prove a half-open arrival window with five-minute overlap, or raise.

    The caller supplies the pinned manifest. Without one nothing is committed.
    """
    reader = BudgetedStore(store, budget or MetricReadBudget())
    scope = _scope(org_id, project_id)
    ceiling = utc(ceiling)
    end = _check_cursors(ceiling, watermark_ns, eval_watermark_ns, remap_cursor_ns)
    arrived = _capped(
        reader.execute(
            "SELECT trace_id, span_id FROM spans WHERE project_id = %(arrival_project)s "
            f"AND {ARRIVED} >= %(arrival_from)s AND {ARRIVED} < %(arrival_until)s "
            "LIMIT %(arrival_cap)s",
            {
                "arrival_project": str(scope.project),
                "arrival_from": ns(_arrival_floor(watermark_ns)),
                "arrival_until": end,
                "arrival_cap": MAX_KEYS + 1,
            },
        ),
        "span arrival cap exceeded",
    )
    keys = {SourceKey(str(trace), str(span)) for trace, span in arrived}
    more, sessions = _relation_keys(
        reader,
        manifest,
        scope,
        watermark_ns=watermark_ns,
        eval_watermark_ns=eval_watermark_ns,
        remap_cursor_ns=remap_cursor_ns,
        ceiling=ceiling,
        eval_config_ids=eval_config_ids,
    )
    canonical = canonical_ids(reader, SESSION_REMAP, sessions)
    return _batch(
        reader,
        keys | more,
        manifest,
        scope,
        {"watermark_ns": end, "eval_watermark_ns": end, "remap_cursor_ns": end},
        extra_units=[UnitKey("conversation", unit) for unit in canonical.values()],
    )


@dataclass(frozen=True)
class ArrivalWindow:
    start_floor: datetime | None
    # None when eval/remap changes need spans that arrived before the window.
    source_floor_ns: int | None


def arrival_window(
    store: MetricStore,
    *,
    org_id,
    project_id,
    manifest: MetricReadManifest | None,
    watermark_ns: int,
    eval_watermark_ns: int,
    remap_cursor_ns: int,
    ceiling: datetime,
    eval_config_ids: Sequence[str] = (),
    budget: MetricReadBudget | None = None,
) -> ArrivalWindow:
    """Event-time floor and optional arrival floor of an arrival window.

    The same windows discover_changes proves. Span arrivals are reduced to
    min(start) in one aggregate, so a burst too large for discovery to buffer is
    still dated cheaply. Other changes are resolved to keys and dated by their
    latest and committed start. A source sweep visiting every span from the
    returned instant onward therefore nominates every key discovery would have,
    so it can consume the same windows. A None start_floor means no dated
    arrivals. MetricChangeOverflow requests a full sweep when those keys exceed
    discovery's cap, or when one has no live span: only the committed phases of
    a full sweep visit a deleted source.
    """
    reader = BudgetedStore(store, budget or MetricReadBudget())
    scope = _scope(org_id, project_id)
    ceiling = utc(ceiling)
    end = _check_cursors(ceiling, watermark_ns, eval_watermark_ns, remap_cursor_ns)
    floor = ns(_arrival_floor(watermark_ns))
    count, first = reader.execute(
        "SELECT count(), min(start_ns) FROM spans WHERE project_id = %(arrival_project)s "
        f"AND {ARRIVED} >= %(arrival_from)s AND {ARRIVED} < %(arrival_until)s",
        {
            "arrival_project": str(scope.project),
            "arrival_from": floor,
            "arrival_until": end,
        },
    )[0]
    starts = [from_ns(first)] if count else []
    keys, sessions = _relation_keys(
        reader,
        manifest,
        scope,
        watermark_ns=watermark_ns,
        eval_watermark_ns=eval_watermark_ns,
        remap_cursor_ns=remap_cursor_ns,
        ceiling=ceiling,
        eval_config_ids=eval_config_ids,
    )
    if keys:
        physical = latest_membership(reader, scope, keys)
        if set(keys) - physical.keys():
            raise MetricChangeOverflow("a changed metric key has no live span")
        committed = committed_dependencies(reader, manifest, scope, keys)
        starts.extend(d.unit_start for d in (*physical.values(), *committed.values()))
    if sessions:
        names = sessions.union(*aliases(reader, SESSION_REMAP, sessions).values())
        for part in chunks(sorted(names)):
            count, first = reader.execute(
                "SELECT count(), min(start_ns) FROM spans "
                "WHERE project_id = %(session_project)s "
                "AND trace_session_id IN %(session_ids)s",
                {"session_project": str(scope.project), "session_ids": part},
            )[0]
            if count:
                starts.append(from_ns(first))
    # A span-only overflow can read just the frozen arrival interval. Relation
    # changes keep the broader event-time sweep: their spans did not arrive.
    return ArrivalWindow(
        min(starts) if starts else None,
        floor if not keys and not sessions else None,
    )


PHASES = ("sources", "dependencies", "units", "complete")


@dataclass(frozen=True)
class ReconciliationCheckpoint:
    """JSON-safe persistent progress of one complete retained-history pass.

    Phases, each a keyset aligned with its own table's sorting key:
    ``sources`` sweeps every live span one start_time day at a time; ``dependencies`` adds committed keys with no
    source row, or whose latest membership or deletion state differs from the
    committed one; ``units`` adds every committed
    lifecycle unit (missing or orphaned dependencies). ``covered_through`` is
    the start of the last complete pass: any write visible before it was
    visited, except a key whose sort position changed mid-pass, which the fast
    path or the next complete pass visits (so the bound is two passes).

    ``floor`` marks a burst sweep of a forward-only project: it replaces one
    overflowing arrival window, not a full pass. Its source phase starts at the
    earliest span start that window's arrivals touch (arrival_start_floor), it
    has no committed phases, and completing it consumes the window without
    counting as a complete pass (completed_at, completed_passes and
    covered_through stay those of the last full pass).
    """

    started_at: datetime
    completed_at: datetime | None = None
    phase: str = "sources"
    after: tuple[str, ...] | None = None
    scanned: int = 0
    completed_passes: int = 0
    day: date | None = None
    last_day: date | None = None
    covered_through: datetime | None = None
    floor: datetime | None = None
    arrival_floor_ns: int | None = None

    def __post_init__(self):
        if self.phase not in PHASES or self.scanned < 0:
            raise ValueError("invalid metric reconciliation checkpoint")
        if self.floor is not None and self.phase != "sources":
            raise ValueError("a burst sweep has only a source phase")
        if self.arrival_floor_ns is not None and (
            self.floor is None or not 0 <= self.arrival_floor_ns <= ns(self.started_at)
        ):
            raise ValueError("invalid burst arrival window")
        width = {"sources": len(SOURCE_ORDER), "dependencies": 2, "units": 2}.get(self.phase)
        if self.after is not None and len(self.after) != width:
            raise ValueError("invalid reconciliation keyset")
        if (self.day is None) != (self.last_day is None) or (
            self.day is not None and self.phase != "sources"
        ):
            raise ValueError("invalid reconciliation day range")
        if self.after is not None and self.phase == "sources" and self.day is None:
            raise ValueError("invalid reconciliation keyset")

    def to_dict(self):
        def iso(value):
            return None if value is None else value.isoformat()

        return {
            "started_at": utc(self.started_at).isoformat(),
            "completed_at": iso(self.completed_at and utc(self.completed_at)),
            "phase": self.phase,
            "after": list(self.after) if self.after is not None else None,
            "scanned": self.scanned,
            "completed_passes": self.completed_passes,
            "day": iso(self.day),
            "last_day": iso(self.last_day),
            "covered_through": iso(self.covered_through and utc(self.covered_through)),
            # Only a burst sweep has the key: every other cursor is unchanged.
            **({"floor": iso(utc(self.floor))} if self.floor is not None else {}),
            **(
                {"arrival_floor_ns": self.arrival_floor_ns}
                if self.arrival_floor_ns is not None
                else {}
            ),
        }

    @classmethod
    def from_dict(cls, value):
        def moment(name):
            raw = value.get(name)
            return datetime.fromisoformat(raw) if raw else None

        def day(name):
            raw = value.get(name)
            return date.fromisoformat(raw) if raw else None

        after = tuple(value["after"]) if value.get("after") else None
        if value["phase"] == "sources" and after and len(after) != len(SOURCE_ORDER):
            # A keyset of an older sort order: read that one day again.
            after = None
        return cls(
            started_at=datetime.fromisoformat(value["started_at"]),
            completed_at=moment("completed_at"),
            phase=value["phase"],
            after=after,
            scanned=value.get("scanned", 0),
            completed_passes=value.get("completed_passes", 0),
            day=day("day"),
            last_day=day("last_day"),
            covered_through=moment("covered_through"),
            floor=moment("floor"),
            arrival_floor_ns=value.get("arrival_floor_ns"),
        )

    def coverage_status(self, now: datetime):
        now = utc(now)
        covered = utc(self.covered_through) if self.covered_through else None
        age = (now - covered).total_seconds() if covered else None
        return {
            "complete_passes": self.completed_passes,
            "incomplete": self.phase != "complete",
            "last_complete_at": self.completed_at,
            "covered_through": covered,
            "coverage_age_seconds": age,
            "stale": age is None or age > PROPOSED_REPAIR_BOUND.total_seconds(),
            "moved_key_bound_passes": 2,
            "proposed_bound_seconds": PROPOSED_REPAIR_BOUND.total_seconds(),
            "throughput_bound_proven": False,
        }


@dataclass(frozen=True)
class ReconciliationPage:
    changes: ChangeBatch
    checkpoint: ReconciliationCheckpoint


def _arrival_bounds(ceiling, floor_ns) -> tuple[str, dict[str, int]]:
    """A burst freezes its ARRIVAL window, not its event-time window.

    A start_time ceiling would miss late-arriving old spans; without any ceiling
    sustained arrivals ahead of the keyset prevent completion.
    """
    sql, params = "", {}
    if ceiling is not None:
        sql += f" AND {ARRIVED} < %(source_arrival_ceiling)s"
        params["source_arrival_ceiling"] = ns(ceiling)
    if floor_ns is not None:
        sql += f" AND {ARRIVED} >= %(source_arrival_floor)s"
        params["source_arrival_floor"] = floor_ns
    return sql, params


def _source_days(store, scope, floor, *, arrival_ceiling=None, arrival_floor_ns=None):
    bound, params = _arrival_bounds(arrival_ceiling, arrival_floor_ns)
    if floor is not None:
        bound += " AND start_ns >= %(source_floor)s"
        params["source_floor"] = ns(floor)
    count, first, last = store.execute(
        "SELECT count(), min(start_ns), max(start_ns) FROM spans "
        f"WHERE project_id = %(source_project)s{bound}",
        {**params, "source_project": str(scope.project)},
    )[0]
    return (from_ns(first).date(), from_ns(last).date()) if count else None


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=EPOCH.tzinfo)
    return start, start + timedelta(days=1)


def source_keys_page(
    store,
    scope: Scope,
    start: datetime,
    end: datetime,
    *,
    after: Sequence[Any] | None,
    limit: int,
    arrival_bound: tuple[str, dict[str, int]] = ("", {}),
) -> tuple[list[SourceKey], tuple | None]:
    """``(keys, next after)`` of live spans that start in ``[start, end)``.

    The next cursor is ``None`` once the window is exhausted.
    """
    extra, params = arrival_bound
    rows = ordered_spans(
        store,
        ", ".join(SOURCE_ORDER),
        "project_id = %(source_project)s AND start_ns >= %(source_from)s "
        f"AND start_ns < %(source_until)s{extra}",
        {
            **params,
            "source_project": str(scope.project),
            "source_from": ns(start),
            "source_until": ns(end),
        },
        after=(int(after[0]), *after[1:]) if after is not None else None,
        limit=limit,
    )
    keys = [SourceKey(str(trace), str(span)) for _, trace, span in rows]
    if len(rows) < limit:
        return keys, None
    following = (int(rows[-1][0]), str(rows[-1][1]), str(rows[-1][2]))
    if after is not None and following <= (int(after[0]), *after[1:]):
        raise MetricChangeReadError("metric reconciliation keyset did not advance")
    return keys, following


def _source_page(store, scope, cp, page_size, floor=None):
    """One page of span keys, day by day.

    Returns (keys, rows read, next day, next after, phase finished). A floor
    also bounds the first day: nothing before it is nominated.
    """
    day, last_day, after = cp.day, cp.last_day, cp.after
    bound = _arrival_bounds(
        cp.started_at if cp.floor is not None else None, cp.arrival_floor_ns
    )
    keys: list[SourceKey] = []
    for _ in range(MAX_DAYS_PER_PAGE):
        start, end = day_bounds(day)
        page, after = source_keys_page(
            store,
            scope,
            max(start, utc(floor)) if floor is not None else start,
            end,
            after=after,
            limit=page_size - len(keys),
            arrival_bound=bound,
        )
        keys.extend(page)
        if after is not None:
            return keys, len(keys), day, after, False
        if day >= last_day:
            return keys, len(keys), None, None, True
        day += timedelta(days=1)
    return keys, len(keys), day, None, False


def _committed_page(store, table, manifest, scope, columns, after, page_size):
    """Keyset page over a committed metric table, tombstones included."""
    pages = committed_pages(
        store,
        table,
        manifest,
        org_id=scope.organization,
        project_id=scope.project,
        columns=columns,
        key_after=dict(zip(columns, after, strict=True)) if after else None,
        page_rows=page_size,
    )
    values = [tuple(row[c] for c in columns) for row in next(pages, [])]
    finished = len(values) < page_size
    next_after = None if finished else values[-1]
    if next_after is not None and after is not None and next_after <= tuple(after):
        raise MetricChangeReadError("metric reconciliation keyset did not advance")
    return values, next_after, finished


def reconcile_page(
    store: MetricStore,
    *,
    org_id,
    project_id,
    manifest: MetricReadManifest | None,
    now: datetime,
    checkpoint: ReconciliationCheckpoint | None = None,
    page_size: int = 1000,
    budget: MetricReadBudget | None = None,
    floor: datetime | None = None,
) -> ReconciliationPage:
    """Repair ALL retained keys, also used for initial dependency backfill.

    Recompute every nominated unit even if its membership is unchanged: this is
    what repairs evaluations delayed beyond the overlap. New keys appearing
    behind a keyset are visited on the next complete pass. ``floor`` bounds the
    source sweep to a coverage/history start; committed phases are unchanged.
    Bursts sweep only sources below their frozen arrival ceiling. Span-only
    bursts also use an arrival minimum and their own event-time floor, even
    before coverage, to nominate backdated corrections. Eligibility remains a
    publication decision. Relation bursts keep the later of both event floors.
    """
    if not 1 <= page_size <= MAX_KEYS:
        raise ValueError("invalid metric reconciliation page size")
    reader = BudgetedStore(store, budget or MetricReadBudget())
    scope = _scope(org_id, project_id)
    now = utc(now)
    cp = checkpoint or ReconciliationCheckpoint(now)
    if cp.phase == "complete":
        cp = ReconciliationCheckpoint(
            now,
            cp.completed_at,
            completed_passes=cp.completed_passes,
            covered_through=cp.covered_through,
        )
    burst = cp.floor is not None
    if cp.floor is not None:  # i.e. burst, written so mypy narrows cp.floor
        # Arrival-bounded spans may move an existing key before coverage.
        # Nominate that key too; the writer, not discovery, owns eligibility.
        floor = (
            cp.floor
            if floor is None or cp.arrival_floor_ns is not None
            else max(utc(floor), utc(cp.floor))
        )
    phase, after, day, last_day = cp.phase, cp.after, cp.day, cp.last_day
    source_keys: Sequence[SourceKey] = ()
    extra_units: tuple[UnitKey, ...] = ()
    scanned = 0
    divergent_only = False
    if phase == "sources" and day is None:
        days = _source_days(
            reader,
            scope,
            floor,
            arrival_ceiling=cp.started_at if burst else None,
            arrival_floor_ns=cp.arrival_floor_ns,
        )
        if days is None:
            phase = "dependencies"
        else:
            day, last_day = days
    if phase == "sources":
        progress = replace(cp, day=day, last_day=last_day)
        source_keys, scanned, day, after, finished = _source_page(
            reader, scope, progress, page_size, floor
        )
        if finished:
            phase, day, last_day = "dependencies", None, None
    elif phase in {"dependencies", "units"} and manifest is not None and not burst:
        table, columns = (
            (SOURCE_DEPENDENCIES, ("trace_id", "span_id"))
            if phase == "dependencies"
            else (UNIT_STATE, ("level", "unit_id"))
        )
        values, after, finished = _committed_page(
            reader, table, manifest, scope, columns, after, page_size
        )
        scanned = len(values)
        if phase == "dependencies":
            source_keys = tuple(SourceKey(*v) for v in values)
            divergent_only = True
        else:
            extra_units = tuple(UnitKey(*v) for v in values)
        if finished:
            phase = "units" if phase == "dependencies" else "complete"
    elif phase in {"dependencies", "units"}:
        # Without a manifest there are no committed dependency or lifecycle rows.
        phase, after = "complete", None
    if burst and phase in {"dependencies", "units"}:
        # A burst sweep's source phase is its whole proof: every arrival of
        # its window is a span starting at or after its floor.
        phase, after = "complete", None
    complete = phase == "complete"
    full = complete and not burst
    proposed = ReconciliationCheckpoint(
        started_at=cp.started_at,
        completed_at=now if full else cp.completed_at,
        phase=phase,
        after=None if complete else after,
        scanned=cp.scanned + scanned,
        completed_passes=cp.completed_passes + int(full),
        day=day if phase == "sources" else None,
        last_day=last_day if phase == "sources" else None,
        covered_through=cp.started_at if full else cp.covered_through,
        floor=None if complete else cp.floor,
        arrival_floor_ns=None if complete else cp.arrival_floor_ns,
    )
    changes = _batch(
        reader,
        source_keys,
        manifest,
        scope,
        {
            "reconciliation_cursor": proposed.to_dict(),
            "reconciliation_started_at": proposed.started_at,
            "reconciliation_completed_at": proposed.completed_at,
            "pending_repair": not complete,
        },
        extra_units=extra_units,
        divergent_only=divergent_only,
    )
    return ReconciliationPage(changes, proposed)


def require_initial_dependencies(checkpoint: ReconciliationCheckpoint) -> None:
    """Activation guard; the checkpoint must itself have been published."""
    if not checkpoint.completed_passes or checkpoint.completed_at is None:
        raise MetricChangeReadError("initial metric dependency backfill is incomplete")
