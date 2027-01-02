"""Tombstones for the ClickHouse rows of a deleted project.

``spans`` and ``traces`` are ReplacingMergeTree tables: of the rows that share
a storage key, a merge keeps the one with the highest ``_version``. A row is
deleted by inserting its copy with ``is_deleted=1``, as for a deleted trace
(``collector_tombstones``). Nothing is removed or rewritten.

Writers stamp ``_version`` with the time they write at, and every tombstone
here carries the time of the deletion (``version_at``). So a tombstone beats
each row it was made from, and a row that was on its way when the project was
deleted, but never one written later, whenever that one arrives and whether or
not the parts have been merged. Writing the same tombstone again changes
nothing.

The storage key of a span holds the hour of its ``start_time`` and no
organization. Rows that start at different times in one hour, or that name
different organizations, can therefore be versions of one span to a merge while
a reader still tells them apart. A key is judged as a whole: if any of its rows
names another organization, or its newest row is live and not older than the
deletion, none of its rows gets a tombstone. Otherwise each older start time
that is live does, also when others of the key have theirs already: until the
parts merge, each start time needs its own.

The functions read and write one page each. Who owns the project, and how long
to go on, is the caller's to check (``project_retirement``).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, NamedTuple

from django.conf import settings

from tracer.services.clickhouse.query_builders.base import NIL_UUID
from tracer.services.clickhouse.v2 import trace_writer
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS
from tracer.services.clickhouse.v2.collector_tombstones import (
    _JSON_COLUMNS,
    _TRACE_CONTENT_COLUMNS,
    SPAN_COLUMNS,
    clickhouse_reads_enabled,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

# Rows read in full, and written, at a time.
PAGE_ROWS = 500
# Span keys of one read: ids, times and versions, no content.
KEY_ROWS = 5_000
# The start times of one key that one read lists. The next read goes on behind
# the last of them.
_KEY_STARTS = 1_000
# The server cap of a read, and of one that only looks something up.
_READ_CAP_MS = 60_000
_LOOKUP_CAP_MS = 10_000
# The keys or ids of a page are written into the statement. Long ones can take
# it past the server's default of 256 KiB.
_LONG_STATEMENT: dict[str, object] = {"max_query_size": 16 * 1024 * 1024}

_IS_DELETED_AT = SPAN_COLUMNS.index("is_deleted")
_UPDATED_AT_AT = SPAN_COLUMNS.index("updated_at")
_TRACE_COLUMNS = tuple(
    name for name in trace_writer._TRACE_COLUMNS if name not in _TRACE_CONTENT_COLUMNS
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# ``(observation_type, service_name, start hour, trace_id, id)``: the storage
# key within one project, in the table's own order.
SpanKey = tuple[str, str, int, str, str]
# A storage key and a start in microseconds: how far a listing has come.
SpanPlace = tuple[str, str, int, str, str, int]
# Behind every start of a key.
_LAST_START = 2**63 - 1


class SpanHours(NamedTuple):
    """Some hours of one UTC day, by ``start_time``. ``spans`` has a partition
    a day, and no storage key reaches over an hour."""

    day: date
    first: int
    length: int

    def params(self) -> dict[str, object]:
        start = datetime(self.day.year, self.day.month, self.day.day)
        return {
            "span_day": self.day.isoformat(),
            "first_start": str(start + timedelta(hours=self.first)),
            "end_start": str(start + timedelta(hours=self.first + self.length)),
        }


class LiveSpan(NamedTuple):
    """A live row to replace: its key, its start in microseconds, its version."""

    key: SpanKey
    start: int
    version: int

    @property
    def place(self) -> SpanPlace:
        return (*self.key, self.start)

    @classmethod
    def stored(cls, row: Sequence[Any]) -> LiveSpan:
        """The span that became ``row`` in JSON."""
        (kind, service, hour, trace_id, span_id), start, version = row
        return cls((kind, service, hour, trace_id, span_id), start, version)


class SpanKeys(NamedTuple):
    spans: list[LiveSpan]
    # How far the read came, and whether there may be more behind it.
    after: SpanPlace | None
    more: bool
    # Some key holds rows that name another organization. They are left live.
    contested: bool


class SpanTombstones(NamedTuple):
    rows: list[list[Any]]
    # As in ``SpanKeys``, of a key that was not contested when it was listed.
    contested: bool


class TracePage(NamedTuple):
    rows: list[list[Any]]
    after: str | None
    more: bool


def clickhouse_configured() -> bool:
    """Whether this install keeps traces in ClickHouse. One that names a server
    does, also while its reads are turned off."""
    if clickhouse_reads_enabled():
        return True
    current = getattr(settings, "CLICKHOUSE_V2", None) or {}
    legacy = getattr(settings, "CLICKHOUSE", None) or {}
    return bool(current.get("CH25_HOST") or legacy.get("CH_HOST"))


def version_at(moment: datetime) -> int:
    """``moment`` as a ``_version``: nanoseconds, from whole microseconds."""
    return (moment - _EPOCH) // timedelta(microseconds=1) * 1000


def next_span_day(project_id: object, first: date, last: date) -> date | None:
    """The first day from ``first`` to ``last`` on which the project has a
    span row that is not a tombstone."""
    [found] = _read(
        """
        SELECT count() AS n_rows, toString(min(toDate(start_time))) AS span_day
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE toDate(start_time) >= toDate(%(first_day)s)
          AND toDate(start_time) <= toDate(%(last_day)s)
          AND is_deleted = 0
        """,
        {
            "project_id": str(project_id),
            "first_day": first.isoformat(),
            "last_day": last.isoformat(),
        },
        cap_ms=_LOOKUP_CAP_MS,
    )
    return date.fromisoformat(found["span_day"]) if int(found["n_rows"]) else None


def live_span_keys(
    project_id: object,
    organization_id: object,
    hours: SpanHours,
    *,
    before: int,
    after: Sequence[Any] | None = None,
) -> SpanKeys:
    """The live spans of these hours to replace, up to ``KEY_ROWS`` keys from
    behind ``after`` on, in the order of ``LiveSpan.place``. ``before`` is the
    version of the deletion.

    A key is judged by all of its rows, also those at or ahead of ``after``. A
    tombstone does not make it newer than the deletion, whoever wrote it: what
    is live beside it still has to go.

    The caller has checked that the project is the organization's, which is
    what makes a row that names no organization the organization's too.
    """
    params: dict[str, object] = {
        "project_id": str(project_id),
        "organization_id": str(organization_id),
        "before": before,
        "key_limit": KEY_ROWS,
        **hours.params(),
    }
    behind = ""
    to_replace = "start_deleted = 0 AND start_version < %(before)s"
    if after is not None:
        # The type is repeated on its own: the index can use that one.
        behind = """
              AND observation_type >= %(after_type)s
              AND (observation_type, service_name, toStartOfHour(start_time),
                   trace_id, id)
                >= (%(after_type)s, %(after_service)s,
                    toDateTime(%(after_hour)s, 'UTC'), %(after_trace)s, %(after_id)s)"""
        to_replace += """
                       AND NOT (observation_type = %(after_type)s
                                AND service_name = %(after_service)s
                                AND start_hour = toDateTime(%(after_hour)s, 'UTC')
                                AND trace_id = %(after_trace)s
                                AND id = %(after_id)s
                                AND start_us <= %(after_start)s)"""
        kind, service, hour, trace_id, span_id, start_us = after
        params.update(
            after_type=kind,
            after_service=service,
            after_hour=int(hour),
            after_trace=trace_id,
            after_id=span_id,
            after_start=int(start_us),
        )
    rows = _read(
        f"""
        SELECT observation_type, service_name,
               toUnixTimestamp(start_hour) AS hour_seconds, trace_id, id,
               arraySlice(
                   arraySort(groupArrayIf((start_us, start_version), {to_replace})),
                   1, {_KEY_STARTS}
               ) AS first_starts,
               countIf({to_replace}) AS n_starts,
               sum(foreign_rows) AS n_foreign_rows
        FROM (
            SELECT observation_type, service_name,
                   toStartOfHour(start_time) AS start_hour, trace_id, id,
                   toUnixTimestamp64Micro(start_time) AS start_us,
                   max(_version) AS start_version,
                   argMax(is_deleted, _version) AS start_deleted,
                   maxIf(_version, is_deleted = 0) AS live_version,
                   maxIf(_version, is_deleted != 0) AS gone_version,
                   countIf(org_id != toUUID(%(organization_id)s)) AS foreign_rows
            FROM spans
            PREWHERE project_id = %(project_id)s
            WHERE toDate(start_time) = toDate(%(span_day)s)
              AND start_time >= toDateTime64(%(first_start)s, 6, 'UTC')
              AND start_time < toDateTime64(%(end_start)s, 6, 'UTC'){behind}
            GROUP BY observation_type, service_name, start_hour, trace_id, id,
                     start_time
        )
        GROUP BY observation_type, service_name, start_hour, trace_id, id
        HAVING n_starts > 0
           AND (max(live_version) < %(before)s
                OR max(live_version) < max(gone_version))
        ORDER BY observation_type, service_name, start_hour, trace_id, id
        LIMIT %(key_limit)s
        """,
        params,
    )
    spans: list[LiveSpan] = []
    place: SpanPlace | None = None
    contested = False
    for row in rows:
        key = _span_key(row)
        if int(row["n_foreign_rows"]):
            contested = True
            place = (*key, _LAST_START)
            continue
        spans.extend(
            LiveSpan(key, int(start), int(version))
            for start, version in row["first_starts"]
        )
        place = spans[-1].place
        if int(row["n_starts"]) > len(row["first_starts"]):
            # The rest of this key comes first, then the keys behind it.
            return SpanKeys(spans, place, True, contested)
    return SpanKeys(spans, place, len(rows) >= KEY_ROWS, contested)


def _span_key(row: dict[str, Any]) -> SpanKey:
    return (
        str(row["observation_type"]),
        str(row["service_name"]),
        int(row["hour_seconds"]),
        str(row["trace_id"]),
        str(row["id"]),
    )


def span_pages(spans: Sequence[LiveSpan]) -> Iterator[list[LiveSpan]]:
    """``spans`` cut by rows, not by keys: a key with many start times is
    spread over as many pages as it takes."""
    for start in range(0, len(spans), PAGE_ROWS):
        yield list(spans[start : start + PAGE_ROWS])


def span_tombstones(
    project_id: object,
    organization_id: object,
    hours: SpanHours,
    spans: Sequence[LiveSpan],
    *,
    before: int,
) -> SpanTombstones:
    """The tombstones of these spans, one page at most.

    Each is the copy of exactly the row that was listed: same key, same start,
    same version. The keys are judged again after the copies are read. One that
    got a row of another organization or a newer live one since it was listed
    has no tombstone, and neither has a row that is gone.
    """
    if len(spans) > PAGE_ROWS:
        raise ValueError("more spans than one page holds")
    wanted = {(*span.place, span.version) for span in spans}
    trace_ids = tuple(dict.fromkeys(span.key[3] for span in spans))
    columns = ", ".join(
        f"toJSONString({name})" if name in _JSON_COLUMNS else name
        for name in CH_INSERT_COLUMNS
    )
    rows = _read(
        f"""
        SELECT observation_type, service_name,
               toUnixTimestamp(toStartOfHour(start_time)) AS hour_seconds,
               trace_id, id,
               toUnixTimestamp64Micro(start_time) AS start_us,
               _version AS row_version,
               tuple({columns}) AS span_row
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE toDate(start_time) = toDate(%(span_day)s)
          AND start_time >= toDateTime64(%(first_start)s, 6, 'UTC')
          AND start_time < toDateTime64(%(end_start)s, 6, 'UTC')
          AND trace_id IN %(trace_ids)s
          AND (observation_type, service_name, trace_id, id,
               toUnixTimestamp64Micro(start_time), _version) IN %(versions)s
          AND (org_id IS NULL OR org_id = toUUID(%(organization_id)s))
        LIMIT 1 BY observation_type, service_name, start_time, trace_id, id
        LIMIT %(row_limit)s
        """,
        {
            "project_id": str(project_id),
            "organization_id": str(organization_id),
            **hours.params(),
            "trace_ids": trace_ids,
            # Without the hour, which the start holds too.
            "versions": tuple(
                (kind, service, trace_id, span_id, start, version)
                for kind, service, _hour, trace_id, span_id, start, version in wanted
            ),
            "row_limit": len(wanted),
        },
        settings=_LONG_STATEMENT,
    )
    ours, contested = _replaceable_keys(
        project_id,
        organization_id,
        hours,
        {span.key for span in spans},
        before=before,
    )
    now = datetime.now(UTC)
    tombstones = []
    for row in rows:
        key = _span_key(row)
        if (*key, int(row["start_us"]), int(row["row_version"])) not in wanted:
            raise RuntimeError("ClickHouse returned a span that was not asked for")
        if key not in ours:
            continue
        values = [*row["span_row"], before]
        values[_IS_DELETED_AT] = 1
        values[_UPDATED_AT_AT] = now
        tombstones.append(values)
    return SpanTombstones(tombstones, contested)


def _replaceable_keys(
    project_id: object,
    organization_id: object,
    hours: SpanHours,
    keys: Collection[SpanKey],
    *,
    before: int,
) -> tuple[set[SpanKey], bool]:
    """Those of ``keys`` whose rows may still get a tombstone, by the rule of
    ``live_span_keys``, and whether another organization has a row in one."""
    rows = _read(
        """
        SELECT observation_type, service_name,
               toUnixTimestamp(toStartOfHour(start_time)) AS hour_seconds,
               trace_id, id,
               maxIf(_version, is_deleted = 0) AS live_version,
               maxIf(_version, is_deleted != 0) AS gone_version,
               countIf(org_id != toUUID(%(organization_id)s)) AS n_foreign_rows
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE toDate(start_time) = toDate(%(span_day)s)
          AND start_time >= toDateTime64(%(first_start)s, 6, 'UTC')
          AND start_time < toDateTime64(%(end_start)s, 6, 'UTC')
          AND trace_id IN %(trace_ids)s
          AND (observation_type, service_name, trace_id, id) IN %(span_ids)s
        GROUP BY observation_type, service_name, hour_seconds, trace_id, id
        """,
        {
            "project_id": str(project_id),
            "organization_id": str(organization_id),
            **hours.params(),
            "trace_ids": tuple({key[3] for key in keys}),
            "span_ids": tuple(
                {
                    (kind, service, trace_id, span_id)
                    for kind, service, _hour, trace_id, span_id in keys
                }
            ),
        },
        settings=_LONG_STATEMENT,
    )
    ours: set[SpanKey] = set()
    contested = False
    for row in rows:
        key = _span_key(row)
        if key not in keys:
            # The same span in another hour.
            continue
        live, gone = int(row["live_version"]), int(row["gone_version"])
        if int(row["n_foreign_rows"]):
            contested = True
        elif live < before or live < gone:
            ours.add(key)
    return ours, contested


def write_spans(tombstones: list[list[Any]]) -> None:
    # Several start times of one key are several rows with one storage key. The
    # insert must keep them all: until the parts merge, each is read alone.
    _insert(
        "spans", tombstones, SPAN_COLUMNS, settings=dict(trace_writer.NO_INSERT_DEDUP)
    )


def live_trace_page(
    project_id: object, *, before: int, after: str | None = None
) -> TracePage:
    """The tombstones of the project's next ``PAGE_ROWS`` live ``traces`` rows
    older than the deletion, in id order. They leave out the trace's content,
    as in ``collector_tombstones.tombstone_trace_rows``."""
    rows = _read(
        f"""
        SELECT toString(id) AS trace_key,
               argMax(tuple({", ".join(_TRACE_COLUMNS)}), _version) AS trace_row
        FROM traces
        PREWHERE project_id = %(project_id)s
        WHERE id > toUUID(%(after)s)
        GROUP BY project_id, id
        HAVING argMax(is_deleted, _version) = 0 AND max(_version) < %(before)s
        ORDER BY id
        LIMIT %(row_limit)s
        """,
        {
            "project_id": str(project_id),
            "after": after or NIL_UUID,
            "before": before,
            "row_limit": PAGE_ROWS,
        },
        # The sort key is the grouping, so the limit is reached without reading
        # the rest of the project.
        settings={"optimize_aggregation_in_order": 1},
    )
    now = datetime.now(UTC)
    tombstones = []
    for row in rows:
        values = list(row["trace_row"])
        values[_TRACE_COLUMNS.index("is_deleted")] = 1
        values[_TRACE_COLUMNS.index("updated_at")] = now
        values[_TRACE_COLUMNS.index("_version")] = before
        tombstones.append(values)
    return TracePage(
        tombstones,
        str(rows[-1]["trace_key"]) if rows else None,
        len(rows) >= PAGE_ROWS,
    )


def write_traces(tombstones: list[list[Any]]) -> None:
    _insert("traces", tombstones, _TRACE_COLUMNS)


class SourceRead(NamedTuple):
    """One place that tells whose a trace, span or session id is."""

    kind: str
    table: str
    column: str


# Everywhere the id of a source that a score can name is kept with a project.
# ``traces`` and ``trace_sessions`` are written on their own and do not age out
# as spans do, so either can know an id that no span row has, or has any more.
SOURCE_READS = (
    SourceRead("trace", "spans", "trace_id"),
    SourceRead("trace", "traces", "id"),
    SourceRead("span", "spans", "id"),
    SourceRead("session", "spans", "trace_session_id"),
    SourceRead("session", "traces", "session_id"),
    SourceRead("session", "trace_sessions", "trace_session_id"),
)


def projects_of_sources(
    project_ids: Iterable[object],
    organization_id: object,
    read: SourceRead,
    source_ids: Iterable[object],
) -> set[tuple[str, str, bool]]:
    """``(source id, project id, disputed)`` for each of these projects that
    ever had a row under each of these ids in the table of ``read``. Deleted
    rows count: they tell whose the id was. ``disputed`` says that one of the
    rows names another organization. Only spans name one."""
    ids = tuple(dict.fromkeys(str(value) for value in source_ids))
    projects = tuple(dict.fromkeys(str(value) for value in project_ids))
    if not ids or not projects:
        return set()
    params: dict[str, object] = {"project_ids": projects, "source_ids": ids}
    if read.table == "spans":
        params["organization_id"] = str(organization_id)
        query = f"""
        SELECT toString({read.column}) AS source_id,
               toString(project_id) AS owner_id,
               countIf(org_id != toUUID(%(organization_id)s)) AS n_foreign_rows
        FROM spans
        PREWHERE project_id IN %(project_ids)s
        WHERE {read.column} IN %(source_ids)s
        GROUP BY source_id, owner_id
        """
    elif read.table == "traces":
        query = f"""
        SELECT DISTINCT toString({read.column}) AS source_id,
                        toString(project_id) AS owner_id,
                        0 AS n_foreign_rows
        FROM traces
        PREWHERE project_id IN %(project_ids)s
        WHERE {read.column} IN %(source_ids)s
        """
    else:
        query = f"""
        SELECT DISTINCT toString({read.column}) AS source_id,
                        toString(project_id) AS owner_id,
                        0 AS n_foreign_rows
        FROM trace_sessions
        PREWHERE project_id IN %(project_ids)s
        WHERE {read.column} IN %(source_ids)s
        """
    rows = _read(query, params, cap_ms=_LOOKUP_CAP_MS, settings=_LONG_STATEMENT)
    return {
        (
            str(row["source_id"]),
            str(row["owner_id"]),
            int(row["n_foreign_rows"]) > 0,
        )
        for row in rows
    }


def _read(
    query: str,
    params: dict[str, object],
    *,
    cap_ms: int = _READ_CAP_MS,
    settings: dict[str, object] | None = None,
) -> list[dict[str, Any]]:
    return list(
        V2AnalyticsQueryService()
        .execute_ch_query(
            query,
            params,
            settings={"max_threads": 1, **(settings or {})},
            server_execution_cap_ms=cap_ms,
        )
        .data
        or []
    )


def _insert(
    table: str,
    rows: list[list[Any]],
    columns: Sequence[str],
    *,
    settings: dict[str, Any] | None = None,
) -> None:
    try:
        trace_writer.insert_rows(table, rows, list(columns), settings=settings)
    except Exception:
        trace_writer._reset_client()
        raise
