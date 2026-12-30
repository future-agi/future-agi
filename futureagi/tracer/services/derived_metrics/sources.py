"""Telemetry the metrics are computed from, read in bounded pages.

Spans come from TrajectDB's built-in ``spans``. It holds ONE state per
``(trace_id, span_id)``: a span sent again replaces the stored one and a deleted
span is gone from every read. There is therefore no revision to collapse, and no
older state to read "as of" an instant; what a capture reads is the state when
it reads. ``ingested_at_ns`` is when a span was last written and dates its
arrival. A deleted trace is known only from ``deleted_traces``.

Two facts of the stored form need care:

* TrajectDB stores an absent end time as the start time. ``Span.ended`` treats a
  span of zero length without a duration or a final status as still running.
* ``total_tokens`` is always input + output. A reported total that differs is
  kept in the attribute ``gen_ai.usage.total_tokens`` and wins here.

Every statement keeps to what TrajectDB answers from its columns. Naming
``ingested_at_ns`` or ``_version``, any function of an attribute, an ``OR`` and a
sort by three keys make it decode whole spans instead, a hundred times slower.
The first two are therefore read through ``attributes``, which holds them too.

Evaluations come from Postgres (``EvalLogger``), where they are written. The
TrajectDB tables ``scores`` and ``tracer_eval_logger_v2`` hold neither the
typed outputs with their config hash nor the sampling lineage.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from tracer.services.derived_metrics.storage import NIL_ID, from_ns, to_ns

if TYPE_CHECKING:
    from tracer.services.derived_metrics.publication import MetricStore

SPAN_PAGE_ROWS = 5_000
# Ids of one IN list. Two lists and the statement stay far below 16 MiB.
KEY_CHUNK = 1_000
SESSION_REMAP = "trace_session_id_remap"
USER_REMAP = "end_user_id_remap"
TOTAL_TOKENS_ATTRIBUTE = "gen_ai.usage.total_tokens"


def span_identity(trace_id: str, span_id: str) -> str:
    """The unit id of a span: span ids can repeat across traces."""
    return json.dumps(
        [str(trace_id), str(span_id)], ensure_ascii=False, separators=(",", ":")
    )


def parse_span_identity(unit_id: str) -> tuple[str, str]:
    value = json.loads(unit_id)
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("span candidates require [trace_id, span_id]")
    return str(value[0]), str(value[1])


def known_id(value: Any) -> str:
    """An id as text; an absent one and the nil UUID are ``""``."""
    text = "" if value is None else str(value)
    return "" if text == NIL_ID else text


def chunks(values: Iterable[Any], size: int = KEY_CHUNK) -> Iterator[tuple]:
    values = tuple(values)
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


# -- spans -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Span:
    trace_id: str
    span_id: str
    start_ns: int
    end_ns: int
    duration_ms: float
    cost: float
    prompt_tokens: int
    completion_tokens: int
    total_tokens: float
    raw_session_id: str
    raw_user_id: str
    model: str
    provider: str
    status: str
    name: str
    service_name: str
    arrival_ns: int
    version_ns: int
    attributes: Mapping[str, Any] = field(default_factory=dict)
    # The survivor of each id after its remap (``resolve_spans``).
    session_id: str = ""
    user_id: str = ""

    @property
    def start(self) -> datetime:
        return from_ns(self.start_ns)

    @property
    def key(self) -> tuple[str, str]:
        return (self.trace_id, self.span_id)

    @property
    def identity(self) -> str:
        return span_identity(self.trace_id, self.span_id)

    @property
    def ended(self) -> bool:
        return (
            self.end_ns > self.start_ns
            or self.duration_ms > 0
            or self.status.upper() in {"OK", "ERROR"}
        )


# When a span was last written, in the form that stays on the column path.
ARRIVED = "attributes['ingested_at_ns']"
_VERSION = "attributes['_version']"
SPAN_KEYS = ("start_ns", "trace_id", "span_id")
_SPAN_COLUMNS = (
    *SPAN_KEYS,
    "end_ns",
    "duration_ms",
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "trace_session_id",
    "end_user_id",
    "model",
    "provider",
    "status",
    "name",
    "service_name",
    ARRIVED,
    _VERSION,
)
# Rows a page reads beyond its size, for spans that tie with its cursor.
_TIES = 256


def _span(row: Sequence[Any], keys: Sequence[str]) -> Span:
    values = dict(zip(_SPAN_COLUMNS, row, strict=False))
    # An attribute's type differs from span to span. TrajectDB calls such a mixed
    # column ``String`` and still returns each value with its own type.
    attributes = dict(zip(keys, row[len(_SPAN_COLUMNS) :], strict=True))
    total = attributes.get(TOTAL_TOKENS_ATTRIBUTE)
    if isinstance(total, bool) or not isinstance(total, int | float):
        total = values["total_tokens"] or 0
    if values[ARRIVED] is None and values[_VERSION] is None:
        # Without a date a conversation would settle at once.
        raise ValueError("the store does not date its spans")
    version = int(values[_VERSION] or 0)
    return Span(
        trace_id=str(values["trace_id"]),
        span_id=str(values["span_id"]),
        start_ns=int(values["start_ns"] or 0),
        end_ns=int(values["end_ns"] or 0),
        duration_ms=float(values["duration_ms"] or 0),
        cost=float(values["cost_usd"] or 0),
        prompt_tokens=int(values["input_tokens"] or 0),
        completion_tokens=int(values["output_tokens"] or 0),
        total_tokens=float(total),
        raw_session_id=known_id(values["trace_session_id"]),
        raw_user_id=known_id(values["end_user_id"]),
        model=values["model"] or "",
        provider=values["provider"] or "",
        status=values["status"] or "",
        name=values["name"] or "",
        service_name=values["service_name"] or "",
        arrival_ns=int(values[ARRIVED] or 0) or version,
        version_ns=version,
        attributes=attributes,
    )


def ordered_spans(
    store: MetricStore,
    select: str,
    where: str,
    params: Mapping[str, Any],
    *,
    after: Sequence[Any] | None,
    limit: int,
) -> list[tuple]:
    """The first ``limit`` spans after a ``SPAN_KEYS`` cursor, in that order.

    ``select`` starts with ``SPAN_KEYS``. The server sorts by the first two only
    and starts at the cursor's instant; a pair cut off at the end is left out and
    spans before the cursor are dropped here.
    """
    cursor = tuple(after) if after is not None else None
    head = f"SELECT {select} FROM spans WHERE {where}"
    bound = {**params, "span_limit": limit + _TIES}
    if cursor is not None:
        head += " AND start_ns >= %(after_start)s"
        bound["after_start"] = int(cursor[0])
    rows = store.execute(
        f"{head} ORDER BY start_ns, trace_id LIMIT %(span_limit)s", bound
    )
    full = len(rows) == limit + _TIES
    if full:
        last = tuple(rows[-1][:2])
        rows = [row for row in rows if tuple(row[:2]) != last]
    rows = [row for row in rows if cursor is None or tuple(row[:3]) > cursor]
    if full and len(rows) < limit:
        # Many spans share the cursor's instant. This form is slow and exact.
        order = ", ".join(SPAN_KEYS)
        if cursor is not None:
            head += (
                " AND (start_ns > %(after_start)s OR trace_id > %(after_trace)s OR "
                "(trace_id = %(after_trace)s AND span_id > %(after_span)s))"
            )
            bound.update(after_trace=cursor[1], after_span=cursor[2])
        rows = store.execute(
            f"{head} ORDER BY {order} LIMIT %(span_limit)s", {**bound, "span_limit": limit}
        )
    return sorted(rows, key=lambda row: tuple(row[:3]))[:limit]


def read_spans(
    store: MetricStore,
    scope,
    where: str,
    params: Mapping[str, Any],
    *,
    attributes: Iterable[str] = (),
    page_rows: int = SPAN_PAGE_ROWS,
) -> Iterator[list[Span]]:
    """The project's spans matching ``where``, oldest first, in complete pages.

    ``where`` is owned by this package. A span without an organization is the
    project's too: older writers did not stamp one.
    """
    keys = tuple(dict.fromkeys((TOTAL_TOKENS_ATTRIBUTE, *attributes)))
    bound = {
        **params,
        "span_project": str(scope.project),
        "span_orgs": (str(scope.organization), ""),
        **{f"span_attribute_{i}": key for i, key in enumerate(keys)},
    }
    select = ", ".join(
        (
            *_SPAN_COLUMNS,
            *(f"attributes[%(span_attribute_{i})s]" for i in range(len(keys))),
        )
    )
    after = None
    while True:
        rows = ordered_spans(
            store,
            select,
            "project_id = %(span_project)s AND org_id IN %(span_orgs)s "
            f"AND ({where})",
            bound,
            after=after,
            limit=page_rows,
        )
        if rows:
            yield [_span(row, keys) for row in rows]
        if len(rows) < page_rows:
            return
        after = rows[-1][:3]


def resolve_spans(store: MetricStore, spans: Sequence[Span]) -> list[Span]:
    """The same spans with their canonical session and user ids."""
    sessions = survivors(
        store, SESSION_REMAP, (span.raw_session_id for span in spans)
    )
    users = survivors(store, USER_REMAP, (span.raw_user_id for span in spans))
    return [
        replace(
            span,
            session_id=sessions.get(span.raw_session_id, span.raw_session_id),
            user_id=users.get(span.raw_user_id, span.raw_user_id),
        )
        for span in spans
    ]


def spans_of_sessions(
    store, scope, session_ids: Iterable[str], *, attributes=()
) -> Iterator[list[Span]]:
    """Every live span of canonical conversations, whatever alias it carries."""
    ids = sorted(set(session_ids) - {""})
    names = sorted(
        {alias for group in aliases(store, SESSION_REMAP, ids).values() for alias in group}
        | set(ids)
    )
    for part in chunks(names):
        for page in read_spans(
            store,
            scope,
            "trace_session_id IN %(span_sessions)s",
            {"span_sessions": part},
            attributes=attributes,
        ):
            yield resolve_spans(store, page)


def spans_by_key(
    store, scope, keys: Iterable[tuple[str, str]], *, attributes=()
) -> dict[tuple[str, str], Span]:
    result: dict[tuple[str, str], Span] = {}
    for part in chunks(sorted(set(keys))):
        wanted = set(part)
        for page in read_spans(
            store,
            scope,
            # One list per column: TrajectDB compares a pair with a list one by
            # one. A pair mixed from two keys is dropped below.
            "trace_id IN %(span_traces)s AND span_id IN %(span_ids)s",
            {
                "span_traces": tuple(dict.fromkeys(trace for trace, _ in part)),
                "span_ids": tuple(dict.fromkeys(span for _, span in part)),
            },
            attributes=attributes,
        ):
            page = [span for span in page if span.key in wanted]
            result.update((span.key, span) for span in resolve_spans(store, page))
    return result


def spans_in_window(
    store, scope, start: datetime, end: datetime, *, attributes=(), where="", params=None
) -> Iterator[list[Span]]:
    """Live spans that start in the half-open window ``[start, end)``."""
    for page in read_spans(
        store,
        scope,
        "start_ns >= %(span_from)s AND start_ns < %(span_until)s"
        + (f" AND ({where})" if where else ""),
        {"span_from": to_ns(start), "span_until": to_ns(end), **(params or {})},
        attributes=attributes,
    ):
        yield resolve_spans(store, page)


def count_spans(store, scope, start: datetime, end: datetime, *, limit: int) -> int:
    """Live spans of a window, counted only up to ``limit``."""
    return int(
        store.execute(
            "SELECT count() FROM (SELECT 1 AS one FROM spans "
            "WHERE project_id = %(span_project)s AND start_ns >= %(span_from)s "
            "AND start_ns < %(span_until)s LIMIT %(span_limit)s)",
            {
                "span_project": str(scope.project),
                "span_from": to_ns(start),
                "span_until": to_ns(end),
                "span_limit": limit,
            },
        )[0][0]
    )


# -- id remaps ---------------------------------------------------------------


def _groups(store, table: str, ids: Iterable[str]) -> dict[str, set[str]]:
    """``{new id: old ids}`` of every remap group one of ``ids`` belongs to."""
    if table not in {SESSION_REMAP, USER_REMAP}:
        raise ValueError("unknown id remap")
    groups: dict[str, set[str]] = {}
    for part in chunks(sorted({known_id(value) for value in ids} - {""})):
        for old, new in store.execute(
            f"SELECT old_id, new_id FROM {table} WHERE new_id IN ("
            f"SELECT new_id FROM {table} WHERE old_id IN %(remap_ids)s "
            "OR new_id IN %(remap_ids)s)",
            {"remap_ids": part},
        ):
            groups.setdefault(str(new), set()).add(str(old))
    return groups


def survivors(store, table: str, ids: Iterable[str]) -> dict[str, str]:
    """The canonical id of each remapped id; others are absent.

    A group of ids that were merged into one new id reads as ONE entity, named
    by its smallest old id: the curated tables stay keyed by the old one.
    """
    result: dict[str, str] = {}
    for new, olds in _groups(store, table, ids).items():
        survivor = min(olds)
        for member in (*olds, new):
            result[member] = min(result.get(member, survivor), survivor)
    return result


def aliases(store, table: str, ids: Iterable[str]) -> dict[str, set[str]]:
    """``{canonical id: every id of its group}`` for the groups ``ids`` touch."""
    result: dict[str, set[str]] = {}
    for new, olds in _groups(store, table, ids).items():
        result.setdefault(min(olds), set()).update(olds, {new})
    return result


def canonical_ids(store, table: str, ids: Iterable[str]) -> dict[str, str]:
    """``{id: canonical id}`` for every given id."""
    ids = {known_id(value) for value in ids} - {""}
    found = survivors(store, table, ids)
    return {value: found.get(value, value) for value in ids}


# -- evaluations -------------------------------------------------------------

_HIDDEN_STATUSES = frozenset({"pending", "running", "skipped", "errored"})


@dataclass(frozen=True, slots=True)
class Evaluation:
    id: str
    config_id: str
    config_hash: str
    trace_id: str
    span_id: str
    raw_session_id: str
    target_type: str
    created_at: datetime
    updated_at: datetime
    error: bool
    status: str
    output_float: float | None
    output_bool: bool | None
    output_str: str | None
    output_metadata: Any
    session_id: str = ""

    @property
    def for_session(self) -> bool:
        return self.target_type == "session"

    @property
    def completed(self) -> bool:
        return (
            not self.error
            and self.output_str != "ERROR"
            and self.status not in _HIDDEN_STATUSES
        )

    @property
    def score(self) -> float | None:
        if self.output_float is not None:
            return float(self.output_float)
        if self.output_bool is not None:
            return float(self.output_bool)
        try:
            return None if self.output_str is None else float(self.output_str)
        except ValueError:
            return None


_EVALUATION_FIELDS = (
    "id",
    "custom_eval_config_id",
    "config_hash",
    "trace_id",
    "observation_span_id",
    "trace_session_id",
    "target_type",
    "created_at",
    "updated_at",
    "error",
    "status",
    "output_float",
    "output_bool",
    "output_str",
    "output_metadata",
)


def _metadata(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return None


def _evaluations(queryset) -> Iterator[Evaluation]:
    for row in queryset.values_list(*_EVALUATION_FIELDS).iterator(chunk_size=2000):
        values = dict(zip(_EVALUATION_FIELDS, row, strict=True))
        yield Evaluation(
            id=str(values["id"]),
            config_id=str(values["custom_eval_config_id"]),
            config_hash=values["config_hash"] or "",
            trace_id=str(values["trace_id"]) if values["trace_id"] else "",
            span_id=str(values["observation_span_id"] or ""),
            raw_session_id=known_id(values["trace_session_id"]),
            target_type=values["target_type"] or "",
            created_at=values["created_at"],
            updated_at=values["updated_at"],
            error=bool(values["error"]),
            status=values["status"] or "",
            output_float=values["output_float"],
            output_bool=values["output_bool"],
            output_str=values["output_str"],
            output_metadata=_metadata(values["output_metadata"]),
        )


def _evaluation_rows(config_ids: Iterable[Any], **filters):
    from tracer.models.observation_span import EvalLogger

    # The base manager: a background pass has no request workspace to scope by.
    return EvalLogger._base_manager.filter(
        deleted=False, custom_eval_config_id__in=list(config_ids), **filters
    )


class EvaluationSource:
    """Current evaluations of given spans and conversations.

    Of the live rows of one target and config version the newest counts, and it
    counts only when it is completed: a pending re-run hides the score it
    replaces instead of leaving a stale one.
    """

    def __init__(self, store, *, config_ids, as_of: datetime, source_run_id: str = ""):
        self.store = store
        self.config_ids = sorted({str(UUID(str(value))) for value in config_ids})
        self.as_of = as_of
        self.source_run_id = source_run_id

    def _rows(self, **filters) -> list[Evaluation]:
        # No bound on updated_at: Postgres holds one state per row, so it would
        # drop an evaluation that changed since, not read its earlier state.
        rows = _evaluation_rows(self.config_ids, created_at__lte=self.as_of, **filters)
        if self.source_run_id:
            rows = rows.filter(eval_task_id=self.source_run_id)
        return list(_evaluations(rows))

    def of(
        self, spans: Iterable[tuple[str, str]], sessions: Iterable[str]
    ) -> list[Evaluation]:
        spans, sessions = set(spans), {value for value in sessions if value}
        found: dict[str, Evaluation] = {}
        for part in chunks(sorted({span_id for _, span_id in spans})):
            for row in self._rows(observation_span_id__in=part):
                if not row.for_session and (row.trace_id, row.span_id) in spans:
                    found[row.id] = row
        names = {
            alias: canonical
            for canonical, group in aliases(
                self.store, SESSION_REMAP, sessions
            ).items()
            for alias in group
        }
        names.update((value, names.get(value, value)) for value in sessions)
        for part in chunks(sorted(name for name in names if _is_uuid(name))):
            for row in self._rows(trace_session_id__in=part, target_type="session"):
                found[row.id] = replace(row, session_id=names[row.raw_session_id])
        return current_evaluations(found.values())


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def current_evaluations(rows: Iterable[Evaluation]) -> list[Evaluation]:
    latest: dict[tuple, Evaluation] = {}
    for row in sorted(rows, key=lambda row: (row.created_at, row.id), reverse=True):
        target = row.session_id if row.for_session else (row.trace_id, row.span_id)
        latest.setdefault(
            (row.config_id, row.config_hash, row.target_type, target), row
        )
    return [row for row in latest.values() if row.completed]


def changed_evaluations(
    project_id, config_ids: Iterable[Any], *, since: datetime, until: datetime, limit: int
) -> list[tuple[str, str, str]]:
    """``(trace, span, session)`` targets written in ``[since, until)``.

    Deleted rows are included: a deleted score changes its unit too. At most
    ``limit + 1`` targets are returned, so the caller sees an overflow.
    """
    from django.db.models import Q

    from tracer.models.observation_span import EvalLogger

    config_ids = list(config_ids)
    if not config_ids:
        return []
    rows = (
        EvalLogger._base_manager.filter(
            custom_eval_config_id__in=config_ids,
            updated_at__gte=since,
            updated_at__lt=until,
        )
        .filter(
            Q(trace__project_id=project_id)
            | Q(observation_span__project_id=project_id)
            | Q(trace_session__project_id=project_id)
        )
        .values_list("trace_id", "observation_span_id", "trace_session_id")
        .distinct()[: limit + 1]
    )
    return [
        (known_id(trace), known_id(span), known_id(session))
        for trace, span, session in rows
    ]
