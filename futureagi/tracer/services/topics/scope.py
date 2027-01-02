"""What the Insights hub filters keep, in Topics.

The hub's Filter pill sends Observe filters (the Sessions and Trace lists'
wire format) with every Topics request. They are resolved here and only
here, through the same list builders the Observe grids use
(``tracer.services.instant_eval_rows``), so a filter keeps on Topics exactly
the units it keeps on Sessions or Trace. A session matches when any trace or
call in it matches.

- ``matching_unit_ids`` gives the unit ids a set of filters keeps in a
  window, or None when nothing narrows.
- ``describe_filters`` and ``pinned_values`` give the words and the pinned
  values the Topics cards quote.
- ``org_filter_fields`` gives the System fields an organization's projects
  share, for the All projects filter panel (E22).

A view binds the filters first (``bound_filters``) and answers
``unavailable_response`` when they can't be read (``ScopeUnavailable``).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
import zlib
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import structlog
from django.core.cache import cache
from rest_framework import status

from tracer.services.topics import freshness, night

logger = structlog.get_logger(__name__)

Window = tuple[datetime, datetime]

UNITS = ("sessions", "traces")
DATE_COLUMNS = ("created_at", "start_time")
# Matches are kept for a few minutes: one page asks the same question of
# several Topics endpoints at once. Up to CACHE_MAX_IDS ids are kept as a
# list; more are kept compressed, while that stays under CACHE_MAX_BYTES.
CACHE_MAX_IDS = 20000
CACHE_MAX_BYTES = 16 * 1024 * 1024
CACHE_SECONDS = 300
# One read at a time per question: a request asking what another is reading
# right now (All projects' counts and its full read, sent together) waits
# up to READ_WAIT_S for that answer instead of reading ClickHouse again. The
# mark that a read is under way is held for READ_LOCK_S at most, and lapses in
# seconds when its reader's process is killed (``analytics._held``); a refusal
# is told to the requests waiting on it for READ_REFUSED_S.
READ_WAIT_S = 30.0
READ_POLL_S = 0.05
READ_LOCK_S = 120
READ_REFUSED_S = 30
# A filter keeping more than MAX_MATCHED units keeps that many for as long as
# an answer is kept: its refusal is kept CACHE_SECONDS too, so a page asking
# again is refused at once, not after another full read.
TOO_MANY_REFUSED_S = CACHE_SECONDS
# Every matching unit is read, so a filtered count is exact. A filter
# keeping more than this many is refused (TOO_MANY), never sampled.
MAX_MATCHED = 1_000_000
NIL_UUID = "00000000-0000-0000-0000-000000000000"
FILTERS_UNREADABLE = "filters_unreadable"
TOO_SLOW = "These filters took too long to read. Narrow them and try again."
TOO_MANY = "These filters keep too many units to count. Narrow them or the dates."
BAD_UNIT = "Topics reads sessions or traces."
CANT_READ = "These filters can't be read on the server."

# The All projects panel: System fields in the trace panel's order, without
# the per-row ids (trace id, session). Each is (column_id, label, type, values),
# where ``values`` says whether the read below lists its values.
ORG_FIELDS = (
    ("name", "Trace Name", "string", True),
    ("status", "Status", "string", True),
    ("model", "Model", "string", True),
    ("node_type", "Node Type", "string", True),
    ("service_name", "Service Name", "string", True),
    ("provider", "Provider", "string", True),
    ("tag", "Tag", "string", False),
    ("latency", "Latency", "number", False),
    ("error_rate", "Error Rate", "number", False),
    ("tokens", "Tokens", "number", False),
    ("input_tokens", "Input Tokens", "number", False),
    ("output_tokens", "Output Tokens", "number", False),
    ("time_to_first_token", "Time to First Token", "number", False),
    ("cost", "Cost", "number", False),
    ("user", "User", "string", False),
    ("user_id_type", "User ID Type", "string", False),
    ("prompt_name", "Prompt Name", "string", True),
    ("prompt_version", "Prompt version", "string", True),
    ("prompt_label", "Prompt Label", "string", True),
)
ORG_VALUE_FIELDS = frozenset(column for column, _, _, listed in ORG_FIELDS if listed)
ORG_VALUES_PER_FIELD = 100
# The time E22's read may take in all, on the server: its statements (the row
# count, the projects read whole, the sampled ones) share it, each capped at
# what the ones before it left. Under ORG_READ_FLOOR_MS left, the next is not
# sent.
ORG_READ_CAP_MS = 8000
ORG_READ_FLOOR_MS = 100
# E22 reads at most this many of the caller's Observe projects (by name).
ORG_FIELDS_MAX_PROJECTS = 100
# How long E22's fields are kept: its window moves by the hour, so a copy
# serves the hour's reads and the next hour's, read ahead in the hour's last
# minutes (``org_overview.warm_filter_fields``).
ORG_FIELDS_CACHE_S = 4200
# Up to this many span rows in the window, E22 reads every one (the counts
# are those of every trace). Past it, the largest projects are read over a
# sample of their traces (``_org_sample_plan``) and their counts are scaled
# up and marked "about": a week of 180,000 sessions (about 1.8M rows) is
# read whole. A sample of traces costs less to group, not to read
# (``_ORG_SAMPLED_VALUES_SQL``): past ORG_SCAN_ROWS rows, the largest
# projects are also read over some of the window's hours only, those that hold
# about that many rows (``_org_hours``). 18.1M rows take 2.5 s of
# ORG_READ_CAP_MS.
ORG_EXACT_ROWS = 4_000_000
ORG_SCAN_ROWS = 20_000_000
# What ClickHouse reads for those hours is more than their rows: whole blocks
# of rows, for each kind of span of each service in each run of hours. It is
# asked first (``_org_fitting_hours``), and fewer hours are read when it is
# over this many times ORG_SCAN_ROWS.
ORG_SCAN_SLACK = 1.5
# Hours are taken in runs of this many next to each other (counted from
# midnight UTC): a run costs those extra blocks once, not once an hour.
ORG_RUN_HOURS = 4
# The window's newest hours, always read: a model or a prompt version released
# since the last hour read would else be missing from the panel.
ORG_NEWEST_HOURS = 2
# An hour holding this share of a project's rows, and over twice its mean
# hour, is always read: what was sent only then (an import, a load test) is in
# the panel, and the other hours don't stand for it.
ORG_BIG_HOUR = 0.05
# The rows of one of the spans' blocks (``index_granularity``), and more blocks
# than one part of the table holds (two thousand million rows).
ORG_BLOCK_ROWS = 8192
ORG_PART_BLOCKS = 262_144
# A read that runs out of time or memory leaves the next ones of its projects
# half the rows, down to one in ORG_LEAST_ROWS of them, for this long: a server
# too slow for the whole read, or spans too spread out for the count above,
# would else fail every one.
ORG_LEAST_ROWS = 16
ORG_FEWER_ROWS_S = 24 * 3600
# Callers asking for fields another is reading wait up to this long for its
# answer: longer than that read may take (ORG_READ_CAP_MS), so a caller that
# gives up never reads beside it. The mark that a read is under way lapses
# just after, so a reader that died holds the others no longer than that.
ORG_FIELDS_WAIT_S = 12.0
ORG_FIELDS_LOCK_S = 15
# A read that failed is not tried again for this long: a panel opened in the
# meantime is answered as the failed one was, at once, not after another read
# of ORG_READ_CAP_MS. The panel's Retry reads again whenever it is pressed.
ORG_FIELDS_FAILED_S = 60
# The last fields read for a set of projects over nearly the same window,
# answered (marked stale) when a read fails rather than no panel at all: a
# window as long, that ended at most ORG_FIELDS_DRIFT, and a quarter of its
# length, before or after this one. They are kept that long from when they were
# read, whatever the window's end (``_org_drift``).
ORG_FIELDS_DRIFT = timedelta(hours=24)

# One statement for every project: each field's values per project, counted
# in traces (top 50 per field). It reads the span rows as stored, without
# first folding each span to its latest version: the count is of distinct
# traces, so a span's repeated versions count once, and the fold (a GROUP BY
# over every span of every project in the week) took ~8 s on 180,000
# sessions a week, past ORG_READ_CAP_MS, where this takes ~2 s with the same
# rows. The cost: until ClickHouse merges them, a span whose value changed
# between versions lists both values, and a deleted span's earlier row
# still lists its values (the demo week has neither: 1,786,855 rows, as
# many spans). The panel lists values to pick; the counts are a guide, so
# traces are counted with uniq, not uniqExact: on the demo week (5.4M rows
# read, 2 threads) the same 25 values, counts within 0.4%, in 0.85 s and
# 44 MiB where uniqExact took 1.3 s and 194 MiB. The spans are read in a
# subquery: in one statement, ``project_id`` in PREWHERE named the outer
# ``toString(project_id)`` alias, the primary key could not narrow the read
# to the projects' rows, and every project's spans in the window were read
# (26.9M rows for three projects holding 3.2M).
_ORG_VALUES_SQL = """
SELECT
    toString(project_id) AS project_id,
    kv.1 AS field,
    kv.2 AS v,
    uniq(trace_id) AS n
FROM (
    SELECT project_id, trace_id, parent_span_id, name, status, model,
        observation_type, service_name, provider, prompt_version_id,
        prompt_label_id
    FROM spans
    PREWHERE project_id IN %(project_ids)s
      AND start_time >= %(window_start)s
      AND start_time < %(window_end)s
    WHERE is_deleted = 0
)
ARRAY JOIN [
    ('name', if(parent_span_id IS NULL OR parent_span_id = '',
        toString(name), '')),
    ('status', toString(status)),
    ('model', toString(model)),
    ('node_type', toString(observation_type)),
    ('service_name', toString(service_name)),
    ('provider', toString(provider)),
    ('prompt_name', toString(dictGetOrDefault('prompt_dict', 'prompt_name',
        ifNull(prompt_version_id, toUUID(%(nil)s)), ''))),
    ('prompt_version', toString(dictGetOrDefault('prompt_dict', 'template_version',
        ifNull(prompt_version_id, toUUID(%(nil)s)), ''))),
    ('prompt_label', toString(dictGetOrDefault('prompt_label_dict', 'name',
        ifNull(prompt_label_id, toUUID(%(nil)s)), '')))
] AS kv
WHERE kv.2 NOT IN ('', %(nil)s)
GROUP BY project_id, field, v
ORDER BY n DESC
LIMIT 50 BY project_id, field
"""
_ORG_WINDOW_END = "      AND start_time < %(window_end)s\n"
# The same statement over one in ``one_in`` of the window's traces, each
# trace in or out whole by a hash of its id: every hour and every kind of
# trace is in the sample as it is in the window, however the traffic moves.
# Every span row of the window is still read (which traces are in the sample
# is not in the primary key); only the sample's are grouped. On a week of
# 18.1M rows, one trace in 10 took 2.5 s where all of them took 10.4 s, each
# value's count within 1.5% of the count of them all.
_ORG_SAMPLED_VALUES_SQL = _ORG_VALUES_SQL.replace(
    _ORG_WINDOW_END,
    _ORG_WINDOW_END + "      AND modulo(cityHash64(trace_id), %(one_in)s) = 0\n",
)


# Each span's values, as the statements above list them.
_ORG_SPAN_VALUES = _ORG_VALUES_SQL.partition("ARRAY JOIN [\n")[2].partition(
    "\n] AS kv\n"
)[0]


def _org_hours_spans(hours: str, reading: str, more: str = "") -> str:
    """The spans of ``_ORG_HOURS_VALUES_SQL`` in the hours of one parameter,
    with what their traces stand for (``reading``)."""
    return f"""
    SELECT project_id, parent_span_id, name, status, model, observation_type,
        service_name, provider, prompt_version_id, prompt_label_id,
        cityHash64(trace_id) AS trace,
        cityHash64(trace_id, observation_type, service_name) AS in_kind,
        cityHash64(trace_id, intDiv(toUnixTimestamp(start_time),
            {ORG_RUN_HOURS * 3600})) AS in_run,
        {reading} AS reading
    FROM spans
    PREWHERE project_id IN %(project_ids)s
      AND start_time >= %(window_start)s
      AND start_time < %(window_end)s
      AND toStartOfHour(start_time) IN %({hours})s{more}
      AND modulo(cityHash64(trace_id), %(one_in)s) = 0
    WHERE is_deleted = 0"""


# That sample over some of the window's hours only (``_org_hours``): the hour
# is in the primary key, so most of the others' rows are skipped.
#
# - Hours too full to read whole (``in_blocks``) are read over one block of
#   rows in ``one_block_in``. The primary key can't narrow an hour, but a row's
#   place in its part can: ClickHouse drops the other blocks before it reads
#   them (an hour of 60M rows, one block in three: 20M). Apart from the others,
#   as an OR of the two conditions drops nothing. A part has fewer blocks than
#   ORG_PART_BLOCKS.
# - ``reading`` says what an hour's traces stand for: 0, themselves; 1, the
#   other blocks' too; 2, the hours not read too (3: the first such hour of a
#   run). A value's traces are counted apart for each, a trace in several once,
#   in the first: ``alone``, then ``known`` less that, then ``n`` less that.
# - ``spread`` counts them in the hours that stand for others, ``in_kinds`` for
#   each kind of span and service there that carries the value, ``in_runs`` in
#   each run of those hours they are in, and ``at_start`` those the run's first
#   hour holds: the rest start in it (``_org_traces``).
# - The field ``trace`` is not one of the panel's: every trace, and those that
#   start in the hours read in blocks.
_ORG_TRACES = "trace"
_ORG_WHOLE_HOURS = _org_hours_spans(
    "hours",
    "multiIf(toStartOfHour(start_time) IN %(alone)s, 0,\n"
    "            toStartOfHour(start_time) IN %(starts)s, 3, 2)",
)
_ORG_HOURS_IN_BLOCKS = _org_hours_spans(
    "in_blocks",
    "1",
    f"\n      AND intDiv(_part_offset, {ORG_BLOCK_ROWS}) IN (\n"
    f"        SELECT arrayJoin(range(0, {ORG_PART_BLOCKS}, %(one_block_in)s)))",
)
_ORG_HOURS_VALUES_SQL = f"""
SELECT
    toString(project_id) AS project_id,
    kv.1 AS field,
    kv.2 AS v,
    uniqIf(trace, reading = 0) AS alone,
    uniqIf(trace, reading <= 1) AS known,
    uniq(trace) AS n,
    uniqIf(trace, reading >= 2) AS spread,
    uniqIf(in_kind, reading >= 2) AS in_kinds,
    uniqIf(in_run, reading >= 2) AS in_runs,
    uniqIf(in_run, reading = 3) AS at_start
FROM ({_ORG_WHOLE_HOURS}
    UNION ALL{_ORG_HOURS_IN_BLOCKS}
)
ARRAY JOIN [
{_ORG_SPAN_VALUES},
    ('trace', 'any'),
    ('trace', if(reading = 1 AND (parent_span_id IS NULL OR parent_span_id = ''),
        'root', ''))
] AS kv
WHERE kv.2 NOT IN ('', %(nil)s)
GROUP BY project_id, field, v
ORDER BY alone + (known - alone) * %(one_block_in)s + (n - known) * %(stand_for)s DESC
LIMIT 50 BY project_id, field
"""
# How many span rows each project holds in each hour of the window. Asked for
# as the spans' hourly projection keeps it (``countState()`` by project and
# ``toStartOfHour(start_time)``, bounds on that expression: see
# ``query_builders/hourly_aggregate_states.py``), so it reads some rows an
# hour, however many spans there are: 8,000 rows in 25 ms for a week of 18.1M
# spans, where counting the spans took 0.6 s and grew with them. A window
# that starts or ends inside an hour counts all of it.
_ORG_ROWS_SQL = """
SELECT toString(project_id) AS project_id, hour, countMerge(n) AS n
FROM (
    SELECT project_id, toStartOfHour(start_time) AS hour, countState() AS n
    FROM spans
    WHERE project_id IN %(project_ids)s
      AND toStartOfHour(start_time) >= %(first_hour)s
      AND toStartOfHour(start_time) < %(window_end)s
    GROUP BY project_id, toStartOfHour(start_time)
)
GROUP BY project_id, hour
"""


class ScopeUnavailable(ValueError):
    """Filters the server can't resolve. The view answers 400
    (``unavailable_response``) with this message."""

    # The read that couldn't: the filters' ids over one window (their key).
    read = "filters"

    @property
    def passing(self) -> str | None:
        """The read, when another of it may resolve them (this one ran out of
        time): filters that keep too many units, or that can't be read, are
        refused again however often it is asked (``freshness.note_unread``)."""
        return self.read if str(self) == TOO_SLOW else None


class UnitIds(set):
    """The ids of the units filters keep (``matching_unit_ids``): a set like
    any other, which also keeps the short name its reads key their copies
    on (``analytics.ids_digest``) once named, with how many ids it named.
    A broad filter's tens of thousands of ids are then sorted for it once,
    not on every read, and the name goes with the set.

    ``tiles`` says the ids were read with the Sessions grid's count
    statement (``_session_ids_sql``): a session matches through a root span
    that started in the window and whose trace matches, each span on its
    own. The ids of windows that tile a longer one are then exactly that
    one's (``joined_unit_ids``)."""

    digest: tuple[int, str] | None = None
    tiles: bool = False
    # When they were read, the oldest of them when joined (``time.time()``):
    # an answer that is not kept under the ids is no newer
    # (``freshness.note_units``).
    read_at: float | None = None
    # While a nightly run holds the ids as they are (``night``), when they were
    # read: ``read_at`` is then when they were asked for, as what is built from
    # them is to be as new as the pages the run holds. A copy says this one.
    held_from: float | None = None
    # The ids as the reads narrowed to them bind them (``store._bound_ids``).
    bound: tuple[int, list[str] | str] | None = None


class AllUnits(UnitIds):
    """The ids of every unit in ``window``: what filters that keep them all
    (Status is one of OK, ERROR) match. A set like any other, so a caller
    may read it as one; a read over that window may skip narrowing to it
    (``store.facts``), as it narrows nothing there."""

    def __init__(self, ids=(), window: Window | None = None):
        super().__init__(ids)
        self.window = window

    def __reduce__(self):
        return (AllUnits, (sorted(self), self.window))


class TooManyUnits(ScopeUnavailable):
    """Filters that keep more than MAX_MATCHED units."""


# ─── Units a set of filters keeps ────────────────────────────────────────────
def _is_date_item(item: dict) -> bool:
    """A date range among the filters: the Topics window decides time."""
    return item.get("column_id") in DATE_COLUMNS


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _floor_minute(value: datetime) -> datetime:
    return _utc(value).replace(second=0, microsecond=0)


def _ceil_minute(value: datetime) -> datetime:
    exact = _utc(value)
    floored = exact.replace(second=0, microsecond=0)
    return floored if floored == exact else floored + timedelta(minutes=1)


def _cache_key(project_id, unit, narrowing, start, end, limit) -> str:
    items = sorted(json.dumps(item, sort_keys=True, default=str) for item in narrowing)
    raw = json.dumps(
        [
            str(project_id),
            unit,
            items,
            start.isoformat(),
            end.isoformat(),
            int(limit or 0),
        ]
    )
    return "topics:scope:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _packed(ids: set[str]):
    """The ids as the cache keeps them: ``{"ids": a sorted list}`` up to
    CACHE_MAX_IDS, else ``{"z": zlib of the newline-joined ids}`` (with
    ``"all"``, the window, for AllUnits, and ``"t"`` for ids that tile,
    ``UnitIds.tiles``, kept so at any size), each with ``"at"``, when they
    were read; None when even that is over CACHE_MAX_BYTES."""
    read_at = _first_read(ids)
    dated = {} if read_at is None else {"at": read_at}
    ordered = sorted(ids)
    text = "\n".join(ordered)
    tiles = bool(getattr(ids, "tiles", False))
    if isinstance(ids, UnitIds):
        # Sorted and joined here anyway: the set's name, for its reads.
        ids.digest = (len(ids), _digest_of(text))
    if len(ordered) <= CACHE_MAX_IDS and not isinstance(ids, AllUnits) and not tiles:
        return {"ids": ordered, **dated}
    blob = zlib.compress(text.encode("utf-8"), 1)
    if len(blob) > CACHE_MAX_BYTES:
        return None
    packed: dict = {"z": blob, **dated}
    if isinstance(ids, AllUnits) and ids.window is not None:
        packed["all"] = [ids.window[0].isoformat(), ids.window[1].isoformat()]
    if tiles:
        packed["t"] = True
    return packed


def _first_read(ids) -> float | None:
    """When the ids were read, however long a nightly run has held them."""
    held_from: float | None = getattr(ids, "held_from", None)
    read_at: float | None = getattr(ids, "read_at", None)
    return read_at if held_from is None else held_from


def _unpacked(hit) -> UnitIds | None:
    """The ids a cache entry holds (``_packed``), or None when it holds
    none it can read."""
    if isinstance(hit, list | tuple):
        # As they were kept before they said when they were read.
        return UnitIds(hit)
    if isinstance(hit, dict) and isinstance(hit.get("ids"), list):
        few = UnitIds(hit["ids"])
        few.read_at = hit.get("at")
        return few
    if isinstance(hit, dict) and isinstance(hit.get("z"), bytes):
        try:
            text = zlib.decompress(hit["z"]).decode("utf-8")
            ids = UnitIds(text.split("\n")) if text else UnitIds()
            held = hit.get("all")
            if held:
                start, end = (datetime.fromisoformat(value) for value in held)
                ids = AllUnits(ids, (start, end))
        except (zlib.error, UnicodeDecodeError, TypeError, ValueError):
            return None
        ids.tiles = hit.get("t") is True
        ids.read_at = hit.get("at")
        # The text is the sorted ids, one a line: what the digest names.
        ids.digest = (len(ids), _digest_of(text))
        return ids
    return None


def _digest_of(text: str) -> str:
    """``analytics.ids_digest`` of the ids ``text`` holds sorted, one a line."""
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()


_CANONICAL_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _canonical(unit: str, row_id: str) -> str:
    """A session id as the facts key it (a dashed lower-case UUID when it
    parses); any other id as it is."""
    if unit != "sessions":
        return row_id
    if type(row_id) is str and _CANONICAL_UUID.fullmatch(row_id):
        # Already as uuid.UUID writes it back: a broad filter's 100,000 ids
        # are not parsed one by one.
        return row_id
    try:
        return str(uuid.UUID(str(row_id)))
    except (ValueError, AttributeError, TypeError):
        return row_id


def _window_item(start: datetime, end: datetime) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


_SESSION_COUNT_HEAD = re.compile(
    r"\A\s*SELECT\s+count\(\s*DISTINCT\s+trace_session_id\s*\)\s+AS\s+total\b",
    re.IGNORECASE,
)


def _session_ids_sql(builder) -> tuple[str, dict] | None:
    """The statement listing every session the Sessions grid counts, ids
    only: its own count statement (``build_count_query``) with the count
    replaced by the distinct session ids. That reads the sessions' root
    spans and the id remap alone, a few times faster than the list's id
    statement, which also rolls up each session's usage. None when the
    filters need the sessions' totals (duration, cost, tokens: the count
    then reads the full roll-up) or the count isn't the shape expected; the
    caller reads the list's id statement then."""
    try:
        if builder.has_having_filters():
            return None
        # The grid builds its page first; that binds the window its count
        # statement reads.
        builder.build()
        sql, params = builder.build_count_query()
    except Exception:  # noqa: BLE001 - the list's id statement reads it then
        return None
    head = _SESSION_COUNT_HEAD.match(sql or "")
    if head is None:
        return None
    return (
        "SELECT DISTINCT toString(trace_session_id) AS rid" + sql[head.end() :],
        dict(params),
    )


_PLACEHOLDER = re.compile(r"%\((\w+)\)s")
# The count statement's window: its root spans' start, once each.
_ROOT_WINDOW = (
    "start_time >= fromUnixTimestamp64Micro(%(start_date_us)s",
    "start_time < fromUnixTimestamp64Micro(%(end_date_us)s",
)
_WINDOW_KEYS = {"start_date_us": 1, "end_date_us": 1}


def _tiles(sql: str) -> bool:
    """Whether the count statement ``sql`` reads its window only through
    its root spans' start, once each (``_ROOT_WINDOW``), and no other time
    at all: each root span is then kept or not on its own, and the ids of
    windows that tile a longer one are that one's (``UnitIds.tiles``). A
    statement bounding anything else by time (a part of a filter read over
    the window too) does not tile."""
    if not all(part in sql for part in _ROOT_WINDOW):
        return False
    timed = Counter(
        key
        for key in _PLACEHOLDER.findall(sql)
        if "date" in key or "time" in key or key.endswith("_us")
    )
    return dict(timed) == _WINDOW_KEYS


def _bounded_ids_sql(sql: str) -> str:
    """The session ids statement ``sql`` (``_session_ids_sql``) as one
    bounded row: how many ids it keeps, counted only to one past
    MAX_MATCHED (``scope_matched``), and the ids themselves only when there
    are no more than MAX_MATCHED (``scope_ids``). A filter keeping too many
    is then refused from that count, without the million ids crossing to
    the server (receiving and reading them took 0.6-1 s more). Wrapped, as
    the count ends in its SETTINGS clause."""
    return (
        "SELECT length(scope_all) AS scope_matched, "
        "if(length(scope_all) > %(scope_max)s, [], scope_all) AS scope_ids "
        "FROM (SELECT groupArray(rid) AS scope_all "
        f"FROM (SELECT rid FROM ({sql}) LIMIT %(scope_cap)s))"
    )


# Threads the ids statement is read on again after ClickHouse refused it for
# memory: at ten times the demo week it peaked near 390 MiB on the default 4
# and 290 MiB on 2 (the trace filter's match set and the root scan, not the
# ids). Its own cap is far above that, so a refusal is likely the server's
# limit for every statement at once; a second, smaller read may then fit.
LEAN_RETRY_THREADS = 2


def _lean_read(rows_service, sql: str, params: dict) -> list[dict]:
    """``sql`` read as the Topics reads are (``rows_service._ch``), and read
    once more on LEAN_RETRY_THREADS threads when ClickHouse refuses it for
    memory. When that fails too, whatever the reason, the filters are refused
    (TOO_SLOW): the list's id statement, which the caller reads filters this
    one can't, sorts every match and needs more memory than this one."""
    from clickhouse_driver.errors import ErrorCodes

    from tracer.services.clickhouse.read_budget import clickhouse_error_code
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    try:
        rows: list[dict] = rows_service._ch(sql, params)
        return rows
    except Exception as exc:
        if clickhouse_error_code(exc) != ErrorCodes.MEMORY_LIMIT_EXCEEDED:
            raise
        logger.warning("topics_scope_lean_read_memory_retry")
    try:
        return list(
            V2AnalyticsQueryService()
            .execute_ch_query(
                sql,
                params,
                timeout_ms=None,
                settings={"max_threads": LEAN_RETRY_THREADS},
            )
            .data
            or []
        )
    except Exception as exc:
        logger.warning("topics_scope_lean_read_memory_refused", exc_info=True)
        raise ScopeUnavailable(TOO_SLOW) from exc


class _NoCountRead(Exception):
    """The count statement can't read these filters (``_every_match``)."""


def _every_match(
    rows_service,
    project_id: str,
    unit: str,
    pinned: list[dict],
    *,
    counted_only: bool = False,
):
    """Every unit ``pinned`` keeps, as (row id, 0), up to MAX_MATCHED + 1,
    and whether they were read with the count statement (they tile:
    ``UnitIds.tiles``). Sessions are read with the grid's count statement
    (``_session_ids_sql``, bounded by ``_bounded_ids_sql``) where it
    applies, and refused (TOO_MANY) there when they are too many; anything
    else through ``pick_rows``, as is a filter the count statement can't
    read (a Prompt version filter names a column its roots don't carry:
    ClickHouse refuses it). With ``counted_only`` those raise _NoCountRead
    instead."""
    from tracer.services.clickhouse.read_budget import is_read_budget_error

    row_type = rows_service.ROW_TYPE[unit]
    if row_type == "sessions":
        builder, _ = rows_service._builder(str(project_id), row_type, pinned)
        lean = _session_ids_sql(builder)
        if lean is not None:
            sql, params = lean
            params["scope_cap"] = MAX_MATCHED + 1
            params["scope_max"] = MAX_MATCHED
            try:
                rows = _lean_read(rows_service, _bounded_ids_sql(sql), params)
            except (TimeoutError, ScopeUnavailable):
                raise
            except Exception as exc:  # noqa: BLE001 - pick_rows reads it then
                if is_read_budget_error(exc):
                    raise
                logger.warning("topics_scope_lean_read_refused", exc_info=True)
            else:
                row = rows[0] if rows else {}
                if int(row.get("scope_matched") or 0) > MAX_MATCHED:
                    raise ScopeUnavailable(TOO_MANY)
                found = [(str(rid), 0) for rid in row.get("scope_ids") or () if rid]
                return found, _tiles(sql)
    if counted_only:
        raise _NoCountRead
    picked = rows_service.pick_rows(
        str(project_id), unit, pinned, n=MAX_MATCHED + 1, after=None
    )
    return picked, False


def _keeps_every_session(rows_service, project_id: str, window, matched: int) -> bool:
    """Whether ``matched`` sessions are all the window's: the grid's count
    of the window's sessions, with no filter, is no more. A check that
    can't be read answers False (the ids are then read as any others)."""
    try:
        pinned, _, _ = rows_service._frozen_filters([_window_item(*window)], "sessions")
        builder, _ = rows_service._builder(str(project_id), "sessions", pinned)
        lean = _session_ids_sql(builder)
        if lean is None:
            return False
        sql, params = lean
        rows = rows_service._ch(f"SELECT count() AS n FROM ({sql})", params)
    except Exception:  # noqa: BLE001 - only a shortcut is lost
        logger.warning("topics_scope_every_unit_unreadable", exc_info=True)
        return False
    total = int((rows[0].get("n") if rows else 0) or 0)
    return 0 < total <= matched


def _read_more_than(project_id: str, unit: str, window, matched: int) -> bool:
    """Whether Topics read more of the window's units than ``matched``: the
    filters then can't keep every session, and the grid's count of them all
    (``_keeps_every_session``, a second ClickHouse read of the window) is
    not needed. One count on the facts' window index. A count that can't
    be read answers False (the check is read then)."""
    try:
        from tracer.services.topics import store

        # Counted only as far as one past ``matched``: the answer is the
        # same, and a filter keeping 60,000 of 160,000 sessions stops there.
        facts = store.facts(project_id, unit=unit, window=window)
        read = facts[: int(matched) + 1].count()
    except Exception:  # noqa: BLE001 - only a shortcut is lost
        logger.warning("topics_scope_read_count_unreadable", exc_info=True)
        return False
    return int(read) > matched


def matching_unit_ids(
    project_id: str,
    unit: str,
    filters: list[dict],
    window: Window,
    limit: int | None = None,
    *,
    _counted_only: bool = False,
) -> set[str] | None:
    """The ids of the units ``filters`` keep in ``window``, or None when no
    filter narrows (a date range among them doesn't: the window decides
    time). Read with the Observe list builders, so a session matches when
    any trace or call in it matches. Every match is read, so the counts
    drawn from them are exact; a caller that refuses more than some number
    of units passes ``limit``, one more than that, and gets no more than the
    builders' fixed hash sample of that many ids: never a population.

    The window is widened to whole minutes, so a page's requests share one
    read, and a request asking while another reads the same waits for its
    answer (``_wait_for``) rather than reading it again. Two weeks are read
    as their weeks, at once, where that gives the same ids
    (``_read_in_weeks``; ``_counted_only`` is how it reads each). Raises
    ScopeUnavailable when the filters can't be read, take too long, or keep
    more than MAX_MATCHED units."""
    narrowing = [
        item
        for item in (filters or [])
        if isinstance(item, dict) and item and not _is_date_item(item)
    ]
    if not narrowing:
        return None
    if unit not in UNITS:
        raise ScopeUnavailable(BAD_UNIT)
    start, end = _floor_minute(window[0]), _ceil_minute(window[1])
    key = _cache_key(project_id, unit, narrowing, start, end, limit)
    stands = night.standing(project_id)
    cached = _kept(key, stands)
    if cached is not None:
        return cached
    # Keeping too many units is kept as an answer is (TOO_MANY_REFUSED_S):
    # refused again at once, without reading.
    if _refused_again(key):
        raise ScopeUnavailable(TOO_MANY)
    from tracer.services.topics import analytics

    mark = f"{key}:running"
    deadline = time.monotonic() + READ_WAIT_S
    waited = False
    while True:
        # False: another request reads it now. None (the cache is down):
        # nobody can be waited for, so read at once.
        token, marked = analytics._take(mark, analytics.LOCK_LIFE_S)
        if marked is not False or time.monotonic() >= deadline:
            break
        found = _wait_for(key, deadline, stands)
        if found is not None:
            return found
        # That read kept nothing, or its process was killed: those waiting for
        # it take turns, one reading while the others wait for it.
        waited = True
    with analytics._held(mark, token, READ_LOCK_S) if marked else nullcontext():
        found = _kept(key, stands) if waited else None
        if found is not None:
            return found
        owner = marked is not False
        if owner:
            # An earlier read's refusal (it took too long) is not this read's.
            _cache_call("delete", f"{key}:refused")
        try:
            if not limit and not _counted_only:
                joined = _read_in_weeks(project_id, unit, narrowing, (start, end))
                if joined is not None:
                    return joined
            return _read_unit_ids(
                project_id,
                unit,
                narrowing,
                (start, end),
                limit,
                key,
                counted_only=_counted_only,
            )
        except ScopeUnavailable as exc:
            exc.read = key
            if owner:
                reason = str(exc)
                _cache_call(
                    "set",
                    f"{key}:refused",
                    reason,
                    TOO_MANY_REFUSED_S if reason == TOO_MANY else READ_REFUSED_S,
                )
            raise


def _cache_call(method: str, *args):
    """``cache.<method>(*args)``, or None when the cache is down: an outage
    only costs a read."""
    try:
        return getattr(cache, method)(*args)
    except Exception:  # noqa: BLE001
        logger.warning("topics_scope_cache_unavailable", method=method, exc_info=True)
        return None


def _kept(key: str, stands: night.Standing) -> set[str] | None:
    """The ids kept under ``key``, or None. Those a nightly run holds (as the
    project ``stands`` to it, ``night``) are kept until it ends and are the ids
    as they are: read again they would be others, and name another page. Those
    none does are kept no longer than any others (``night.left_over``)."""
    ids = _unpacked(_cache_call("get", key))
    if ids is None:
        return None
    said = ids.read_at
    if said is None:
        # One kept before entries said when they were read: as long ago as it
        # can be.
        ids.read_at = time.time() - CACHE_SECONDS
    if night.keep_on(key, stands, ids.read_at):
        ids.held_from, ids.read_at = ids.read_at, time.time()
        return ids
    if night.left_over(key, said, CACHE_SECONDS):
        return None
    freshness.note_units(ids)
    return ids


def _wait_for(key: str, deadline: float, stands: night.Standing) -> set[str] | None:
    """The ids another request is reading under ``key``, once it keeps
    them (``_kept``), waited for until ``deadline``. Raises its
    ScopeUnavailable when it was refused. None when it ended without keeping
    any (ids too many to keep, a failure, a process killed) or took too
    long."""
    while time.monotonic() < deadline:
        time.sleep(READ_POLL_S)
        found = _kept(key, stands)
        if found is not None:
            return found
        if _cache_call("get", f"{key}:running") is None:
            # Done: kept just now, refused, or neither.
            found = _kept(key, stands)
            if found is not None:
                return found
            refused = _cache_call("get", f"{key}:refused")
            if isinstance(refused, str) and refused:
                unavailable = ScopeUnavailable(refused)
                unavailable.read = key
                raise unavailable
            return None
    return None


def is_kept(project_id: str, unit: str, filters: list[dict], window: Window) -> bool:
    """Whether ``matching_unit_ids`` would answer these filters over
    ``window`` without reading ClickHouse: from the ids kept, or by refusing
    them again (``is_refused``), or as no filter narrows. A page starts
    nothing beside such an answer."""
    key = _window_key(project_id, unit, filters, window)
    if key is None:
        return True
    return bool(_cache_call("has_key", key)) or _refused_again(key)


def is_refused(project_id: str, unit: str, filters: list[dict], window: Window) -> bool:
    """Whether these filters were found to keep too many units of ``window``
    lately: ``matching_unit_ids`` refuses them again without reading."""
    key = _window_key(project_id, unit, filters, window)
    return key is not None and _refused_again(key)


def _refused_again(key: str) -> bool:
    return bool(_cache_call("get", f"{key}:refused") == TOO_MANY)


def _window_key(
    project_id: str, unit: str, filters: list[dict], window: Window
) -> str | None:
    """Where ``matching_unit_ids`` keeps the filters' every match in
    ``window``; None when no filter narrows."""
    narrowing = [
        item
        for item in (filters or [])
        if isinstance(item, dict) and item and not _is_date_item(item)
    ]
    if not narrowing:
        return None
    start, end = _floor_minute(window[0]), _ceil_minute(window[1])
    return _cache_key(project_id, unit, narrowing, start, end, None)


# A window over a week and up to two is read as its last WEEK and the days
# before it (``_read_in_weeks``).
WEEK = timedelta(days=7)
# What rounding a window to whole minutes adds to it at most.
WEEKS_SLACK = timedelta(minutes=2)


def _read_in_weeks(
    project_id: str, unit: str, narrowing: list[dict], window: Window
) -> set[str] | None:
    """The ids of a window of over a week and up to two (whole minutes),
    read as its last week and the days before it, at once
    (``analytics.prefetch``), and joined (``joined_unit_ids``, which keeps
    them). The two are what a page reads for its week and the week before,
    so its 14 days cost no read of their own: each is read once, whoever
    asks first. None where the window is another length or the reads don't
    tile (``reads_tile``): it is then read whole. Raises as the window's own
    read would."""
    start, end = window
    middle = end - WEEK
    if unit != "sessions" or not WEEK < end - start <= 2 * WEEK + WEEKS_SLACK:
        return None
    # A sliver before the week (its bounds' rounding) is no read to split.
    if middle - start < timedelta(days=1):
        return None
    if not reads_tile(project_id, unit, narrowing, window):
        return None
    from tracer.services.topics import analytics

    parts: list[Window] = [(middle, end), (start, middle)]
    found: dict[Window, set[str] | None] = {}
    failed: dict[Window, Exception] = {}

    def read(part: Window) -> None:
        if failed:
            # The other week was refused, so the window is: not read for it.
            return
        try:
            found[part] = matching_unit_ids(
                project_id, unit, narrowing, part, _counted_only=True
            )
        except Exception as exc:  # noqa: BLE001 - raised below
            failed[part] = exc

    analytics.prefetch([lambda part=part: read(part) for part in parts])
    for part in parts:
        if part not in found and part not in failed:
            # Its reader is late: read it here (it waits for that answer).
            read(part)
    if any(isinstance(exc, _NoCountRead) for exc in failed.values()):
        return None
    for exc in failed.values():
        raise exc
    joined = joined_unit_ids(
        project_id, unit, narrowing, window, [(part, found[part]) for part in parts]
    )
    if joined is None and _too_many([found[part] for part in parts]):
        raise ScopeUnavailable(TOO_MANY)
    return joined


def _too_many(parts) -> bool:
    """Whether the ids of parts that tile (``UnitIds.tiles``) are more than
    a read keeps, together: their window's own read would refuse them."""
    sets = [ids for ids in parts if isinstance(ids, UnitIds) and ids.tiles]
    return len(sets) == len(parts) and len(set().union(*sets)) > MAX_MATCHED


def _read_unit_ids(
    project_id: str,
    unit: str,
    narrowing: list[dict],
    window: Window,
    limit: int | None,
    key: str,
    *,
    counted_only: bool = False,
) -> set[str]:
    """``matching_unit_ids``' read of ClickHouse over ``window`` (whole
    minutes), kept under ``key``. ``counted_only`` raises _NoCountRead for
    filters the count statement can't read (``_every_match``)."""
    start, end = window
    began = time.time()

    from tracer.services import instant_eval_rows as rows_service
    from tracer.services.clickhouse.read_budget import is_read_budget_error

    wire = [*narrowing, _window_item(start, end)]
    tiles = False
    try:
        pinned, _, _ = rows_service._frozen_filters(wire, rows_service.ROW_TYPE[unit])
        if limit:
            picked = rows_service.pick_rows(
                str(project_id), unit, pinned, n=int(limit), after=None
            )
        else:
            # One more than the most a read keeps tells "too many" from all.
            picked, tiles = _every_match(
                rows_service, project_id, unit, pinned, counted_only=counted_only
            )
    except ScopeUnavailable:
        # Refused already (TOO_MANY): a ValueError, but not one that can't
        # be read.
        raise
    except rows_service.PopulationUnavailable as exc:
        raise ScopeUnavailable(str(exc)) from exc
    except TimeoutError as exc:
        raise ScopeUnavailable(TOO_SLOW) from exc
    except (TypeError, ValueError) as exc:
        raise ScopeUnavailable(CANT_READ) from exc
    except Exception as exc:
        if is_read_budget_error(exc):
            raise ScopeUnavailable(TOO_SLOW) from exc
        raise

    if not limit and len(picked) > MAX_MATCHED:
        raise TooManyUnits(TOO_MANY)
    ids = UnitIds(_canonical(unit, row_id) for row_id, _ in picked if row_id)
    if (
        not limit
        and unit == "sessions"
        and len(ids) > CACHE_MAX_IDS
        and not _read_more_than(project_id, unit, (start, end), len(ids))
        and _keeps_every_session(rows_service, project_id, (start, end), len(ids))
    ):
        # The filters keep every session of the window: reads over it need
        # not narrow to 180,000 ids to give the same exact numbers.
        ids = AllUnits(ids, (start, end))
    ids.tiles = bool(tiles)
    ids.read_at = began
    _keep(key, ids)
    return ids


def _keep(key: str, ids: UnitIds, stands: night.Standing | None = None) -> None:
    """Keeps ``ids`` under ``key`` for CACHE_SECONDS (when they pack), or for
    what is left of the oldest of them (``freshness.left``) when less is. They
    were read just now, whether they pack or not: a read of them that ran out
    of time before was a passing one. Ids joined of some that a nightly run
    holds (``stands``) are held with them."""
    freshness.not_missed(key)
    packed = _packed(ids)
    if packed is None:
        return
    read_at = _first_read(ids)
    life = CACHE_SECONDS
    if read_at is not None:
        life = min(life, freshness.left(read_at))
    if stands is not None and stands.holds(read_at):
        life = max(life, stands.left)
    try:
        cache.set(key, packed, life)
    except Exception:  # noqa: BLE001
        logger.warning("topics_scope_cache_unwritable", exc_info=True)
        return
    if stands is not None:
        night.keep_on(key, stands, read_at)


def reads_tile(project_id: str, unit: str, filters: list[dict], window: Window) -> bool:
    """Whether ``matching_unit_ids`` reads these filters with the Sessions
    grid's count statement in a way that tiles (``_tiles``), told from the
    statement it would send, without sending it. False when it can't be
    told."""
    narrowing = [
        item
        for item in (filters or [])
        if isinstance(item, dict) and item and not _is_date_item(item)
    ]
    if not narrowing or unit != "sessions":
        return False
    from tracer.services import instant_eval_rows as rows_service

    start, end = _floor_minute(window[0]), _ceil_minute(window[1])
    try:
        wire = [*narrowing, _window_item(start, end)]
        row_type = rows_service.ROW_TYPE[unit]
        pinned, _, _ = rows_service._frozen_filters(wire, row_type)
        builder, _ = rows_service._builder(str(project_id), row_type, pinned)
        lean = _session_ids_sql(builder)
    except Exception:  # noqa: BLE001 - read as before
        logger.warning("topics_scope_tiling_unread", exc_info=True)
        return False
    return lean is not None and _tiles(lean[0])


def joined_unit_ids(
    project_id: str,
    unit: str,
    filters: list[dict],
    window: Window,
    parts: list[tuple[Window, set[str] | None]],
) -> set[str] | None:
    """The ids ``filters`` keep in ``window``, joined from the ids they keep
    in ``parts`` ((window, ids) each, as ``matching_unit_ids`` answered),
    without reading ClickHouse again; None when they can't be joined
    exactly, and the caller reads the window itself.

    They join when every part's ids tile (``UnitIds.tiles``: a session
    matches through a root span that started in the part and whose trace
    matches, each span on its own, so a session is kept over the window
    exactly when it is kept in one of its parts) and the parts, rounded to
    whole minutes as the reads round them, cover the window end to end
    without a gap (an overlap is fine). The answer is kept as the window's own
    read would be, so the reads that ask for the window find it. It is
    every unit of the window (``AllUnits``) when every part's is."""
    narrowing = [
        item
        for item in (filters or [])
        if isinstance(item, dict) and item and not _is_date_item(item)
    ]
    if not narrowing or unit not in UNITS or not parts:
        return None
    sets = [ids for _, ids in parts if isinstance(ids, UnitIds) and ids.tiles]
    if len(sets) != len(parts):
        return None
    start, end = _floor_minute(window[0]), _ceil_minute(window[1])
    bounds = sorted(
        (_floor_minute(part[0]), _ceil_minute(part[1])) for part, _ in parts
    )
    # Parts may overlap (a window off the whole minute rounds to one), not
    # leave a gap: a session kept in both is kept once.
    reach = bounds[0][1]
    for part_start, part_end in bounds[1:]:
        if part_start > reach:
            return None
        reach = max(reach, part_end)
    if bounds[0][0] != start or reach != end:
        return None
    joined: set[str] = set()
    for part_ids in sets:
        joined |= part_ids
    if len(joined) > MAX_MATCHED:
        # The window's own read refuses it (TOO_MANY): read it there.
        return None
    ids: UnitIds = (
        AllUnits(joined, (start, end))
        if all(isinstance(part_ids, AllUnits) for part_ids in sets)
        else UnitIds(joined)
    )
    ids.tiles = True
    # Kept anew, but no newer than the oldest of the parts, which may have
    # been kept a while already.
    known = [part_ids.read_at for part_ids in sets if part_ids.read_at is not None]
    ids.read_at = min(known, default=None)
    stands = None
    if any(part_ids.held_from is not None for part_ids in sets):
        first = [at for at in map(_first_read, sets) if at is not None]
        ids.held_from = min(first, default=None)
        stands = night.standing(project_id)
    _keep(_cache_key(project_id, unit, narrowing, start, end, None), ids, stands)
    return ids


def bound_filters(request, filters: list[dict]) -> list[dict]:
    """The filters with any "My annotations" item bound to the requester,
    as the Observe lists bind them. Call before ``matching_unit_ids``."""
    from tracer.services.filter_principal_context import (
        bind_request_my_annotations_principal,
    )

    bound: list[dict] = bind_request_my_annotations_principal(request, filters)
    return bound


def unavailable_response(gm, exc: Exception):
    """The answer to filters the server can't read: 400 with their reason."""
    return gm.custom_error_response(
        status.HTTP_400_BAD_REQUEST, str(exc), code=FILTERS_UNREADABLE
    )


# ─── Words ───────────────────────────────────────────────────────────────────
_FIELD_LABELS = {
    "model": "Model",
    "status": "Status",
    "provider": "Provider",
    "service_name": "Service name",
    "prompt_name": "Prompt name",
    "prompt_version": "Prompt version",
    "prompt_label": "Prompt label",
    "tag": "Tag",
    "latency": "Latency",
    "cost": "Cost",
    "tokens": "Tokens",
    "input_tokens": "Input tokens",
    "output_tokens": "Output tokens",
    "time_to_first_token": "Time to first token",
    "error_rate": "Error rate",
    "node_type": "Node type",
    "name": "Trace name",
    "user": "User",
    "user_id": "User ID",
    "session_id": "Session ID",
    "first_message": "First message",
    "last_message": "Last message",
    "duration": "Duration",
    "total_cost": "Total cost",
    "total_tokens": "Total tokens",
    "total_traces_count": "Total traces",
}
_COMPARE_WORDS = {
    "greater_than": "over",
    "greater_than_or_equal": "at least",
    "less_than": "under",
    "less_than_or_equal": "at most",
}
_TEXT_WORDS = {
    "contains": "contains",
    "not_contains": "does not contain",
    "starts_with": "starts with",
    "ends_with": "ends with",
}
_POSITIVE = ("in", "equals")
_NEGATIVE = ("not_in", "not_equals")


def _config(item: dict) -> dict:
    config = item.get("filter_config") or item.get("filterConfig") or {}
    return config if isinstance(config, dict) else {}


def _values(op: str, raw) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        return [str(v) for v in raw if v is not None and v != ""]
    if isinstance(raw, str) and op in ("in", "not_in") and "," in raw:
        # The toolbar writes a multi-value pick as one comma-joined string.
        return [part.strip() for part in raw.split(",") if part.strip()]
    return [str(raw)]


def _label(item: dict) -> str:
    column = str(item.get("column_id") or "")
    return str(item.get("display_name") or "") or _FIELD_LABELS.get(column, column)


# Columns the Observe lists keep in milliseconds: their words read in time.
_MS_COLUMNS = frozenset({"latency", "latency_ms", "time_to_first_token"})


def _ms_words(value: str) -> str:
    """A millisecond value as a person reads it: "2 s", "1.5 s", "800 ms"
    (anything not a number as it is)."""
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return value
    if not math.isfinite(ms):
        return value
    if abs(ms) >= 1000:
        seconds = f"{ms / 1000:.2f}".rstrip("0").rstrip(".")
        return f"{seconds} s"
    return f"{ms:g} ms"


def _phrase(item: dict) -> str:
    config = _config(item)
    op = str(config.get("filter_op") or "equals")
    name = _label(item)
    values = _values(op, config.get("filter_value"))
    if str(item.get("column_id") or "") in _MS_COLUMNS:
        values = [_ms_words(value) for value in values]
    if op in _POSITIVE:
        return f"{name} {'is one of' if len(values) > 1 else 'is'} {', '.join(values)}"
    if op in _NEGATIVE:
        return (
            f"{name} {'is not one of' if len(values) > 1 else 'is not'} "
            f"{', '.join(values)}"
        )
    if op in _COMPARE_WORDS:
        return f"{name} {_COMPARE_WORDS[op]} {values[0] if values else ''}".rstrip()
    if op in ("between", "not_between"):
        low, high = (values + ["", ""])[:2]
        word = "between" if op == "between" else "not between"
        return f"{name} {word} {low} and {high}"
    if op == "is_null":
        return f"{name} is not set"
    if op == "is_not_null":
        return f"{name} is set"
    word = _TEXT_WORDS.get(op, op.replace("_", " "))
    return f"{name} {word} {', '.join(values)}".rstrip()


def describe_filters(filters: list[dict]) -> str:
    """The filters in words, one phrase each, joined with " · ":
    "Model is gpt-5.1-mini · Plan tier is business". A date range is left
    out (the window says when)."""
    return " · ".join(
        _phrase(item)
        for item in (filters or [])
        if isinstance(item, dict) and item.get("column_id") and not _is_date_item(item)
    )


def pinned_values(filters: list[dict]) -> dict[str, list[str]]:
    """The values each column is held to by a positive filter (is / is one
    of): {column_id: [values]}. A card comparing a release can then say the
    filters keep only that release, so there is no before."""
    pinned: dict[str, list[str]] = {}
    for item in filters or []:
        if not isinstance(item, dict) or _is_date_item(item):
            continue
        column = item.get("column_id")
        config = _config(item)
        op = config.get("filter_op") or "equals"
        raw = config.get("filter_value")
        if not column or op not in _POSITIVE:
            continue
        if not (isinstance(raw, str) and raw) and not (
            isinstance(raw, (list, tuple)) and raw
        ):
            continue
        values = pinned.setdefault(str(column), [])
        for value in _values(op, raw):
            if value not in values:
                values.append(value)
        if not values:
            pinned.pop(str(column), None)
    return pinned


# ─── All projects: the System fields they share (E22) ───────────────────────
ORG_TOO_SLOW = "Filter fields took too long to read."


def _without_zone(value):
    """A time as an E22 statement sends it, alone or in a tuple: in UTC,
    without its zone. ClickHouse reads the literal in the column's own zone,
    UTC, while the driver writes an aware time in the server's: on a server
    in India a window would move by 5.5 hours, and none of the hours asked
    for would be a whole one."""
    if isinstance(value, datetime):
        return _utc(value).replace(tzinfo=None)
    if isinstance(value, tuple):
        return tuple(_without_zone(item) for item in value)
    return value


def _org_statement(sql: str, params: dict, deadline) -> list[dict]:
    """One E22 statement, on the filter value reads' settings and capped at
    what is left of the read's ``deadline`` (ORG_READ_CAP_MS for all of
    them); raises ScopeUnavailable when it runs out of time or memory."""
    from tracer.services.clickhouse.filter_value_reads import (
        FILTER_VALUE_READ_SETTINGS,
    )
    from tracer.services.clickhouse.read_budget import is_read_budget_error
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    settings = {
        key: value
        for key, value in FILTER_VALUE_READ_SETTINGS.items()
        if key not in ("max_result_bytes", "result_overflow_mode")
    }
    try:
        result = V2AnalyticsQueryService().execute_ch_query(
            sql,
            {key: _without_zone(value) for key, value in params.items()},
            timeout_ms=None,
            settings=settings,
            server_execution_cap_ms=deadline.remaining_ms(floor_ms=ORG_READ_FLOOR_MS),
        )
    except TimeoutError as exc:
        raise ScopeUnavailable(ORG_TOO_SLOW) from exc
    except Exception as exc:
        if is_read_budget_error(exc):
            raise ScopeUnavailable(ORG_TOO_SLOW) from exc
        raise
    return list(result.data or [])


def _org_sample_plan(
    rows: dict[str, int], exact: int = ORG_EXACT_ROWS
) -> tuple[list[str], list[str], int]:
    """How E22 reads the projects, given each one's span rows in the window
    (``rows``): (projects read whole, projects read over one in ``one_in`` of
    their traces, ``one_in``: what the sample's counts are multiplied by).

    Up to ``exact`` rows in all, every project is read whole. Past it, the
    largest projects are sampled until those left hold at most half of it,
    with the least ``one_in`` that brings the rows grouped for them under the
    other half. Which traces are in the sample follows from their ids alone
    (``_ORG_SAMPLED_VALUES_SQL``): a window moving by the hour keeps them. A
    value only a handful of traces carry can be missed; the panel then takes
    it typed."""
    total = sum(rows.values())
    ids = sorted(rows, key=lambda pid: (-rows[pid], pid))
    if total <= exact:
        return ids, [], 1
    half = exact // 2
    sampled: list[str] = []
    left = total
    for pid in ids:
        if left <= half:
            break
        sampled.append(pid)
        left -= rows[pid]
    whole = [pid for pid in ids if pid not in sampled]
    big = sum(rows[pid] for pid in sampled)
    return whole, sampled, math.ceil(big / half)


# The step between one run of hours and the next in ``_org_hours``' order, in
# turns of a circle: the golden ratio's, whose first points, however many are
# taken, are the most evenly spread.
_RUN_STEP = (math.sqrt(5) - 1) / 2


def _run_of(hour: datetime) -> int:
    """The run of ORG_RUN_HOURS an hour is in, as the statement tells them
    apart (``in_run``)."""
    return int(hour.timestamp()) // (ORG_RUN_HOURS * 3600)


class _OrgHours(NamedTuple):
    """The hours of the window the sampled projects are read over
    (``_org_hours``), by what their rows stand for."""

    # Read whole, standing for themselves.
    alone: list[datetime]
    # Too full to read whole: one block of rows in ``one_block_in`` is.
    in_blocks: list[datetime]
    one_block_in: int
    # Read whole, standing for the hours left out too.
    spread: list[datetime]
    # The rows the spread ones may hold.
    room: int

    @property
    def starts(self) -> list[datetime]:
        """The first of the spread hours of each run."""
        first: dict[int, datetime] = {}
        for hour in self.spread:
            first.setdefault(_run_of(hour), hour)
        return list(first.values())

    def read_rows(self, rows: Mapping[datetime, int]) -> int:
        """The rows of these hours a read groups, of each hour's ``rows``."""
        whole = sum(rows.get(hour, 0) for hour in (*self.alone, *self.spread))
        full = sum(rows.get(hour, 0) for hour in self.in_blocks)
        return whole + math.ceil(full / self.one_block_in)

    def params(self) -> dict:
        """What ``_ORG_HOURS_VALUES_SQL`` takes of them."""
        return {
            "hours": tuple(sorted((*self.alone, *self.spread))),
            "alone": tuple(self.alone),
            "in_blocks": tuple(self.in_blocks),
            "starts": tuple(self.starts),
            "one_block_in": self.one_block_in,
        }


def _org_hours(
    held: dict[str, dict[datetime, int]], budget: int, room: int | None = None
) -> _OrgHours | None:
    """The hours of the window the sampled projects are read over, given each
    one's span rows in each hour (``held``); None for all of them, while they
    hold at most ``budget`` rows.

    Past that, some are read whatever the others, for themselves alone: the
    newest (ORG_NEWEST_HOURS), those that hold a large share of a project's
    rows (ORG_BIG_HOUR) and those fuller than half the budget. The last two
    are read whole while they and the rest fit ORG_SCAN_SLACK budgets, else
    each over some of its blocks of rows.

    The others are read in runs of ORG_RUN_HOURS spread evenly over the window
    and over the day, up to ``room`` rows (by default what the budget has
    left, a quarter of it at least), and stand for those left out. The first
    hour that does not fit ends them: taking the quieter ones that still do
    would make those stand for the busy ones. A run's place in the order they
    are taken in follows from its hours alone, so a window moving by the hour
    keeps most of them. Always one hour, and one of each project's (its
    fullest): a project none of the others fall on would drop out."""
    rows: Counter = Counter()
    for by_hour in held.values():
        rows.update(by_hour)
    if sum(rows.values()) <= budget:
        return None
    half, quarter = budget // 2, budget // 4
    big = {hour for hour, n in rows.items() if n > half}
    for by_hour in held.values():
        total = sum(by_hour.values())
        least = max(total * ORG_BIG_HOUR, 2 * total / len(by_hour))
        big.update(hour for hour, n in by_hour.items() if n > least)
    alone = [hour for hour in sorted(rows)[-ORG_NEWEST_HOURS:] if hour not in big]
    in_blocks = sorted(big)
    whole = sum(rows[hour] for hour in alone)
    full = sum(rows[hour] for hour in in_blocks)
    fits = max(budget * ORG_SCAN_SLACK - whole - quarter, half)
    one_block_in = max(1, math.ceil(full / fits))
    if one_block_in == 1:
        alone, in_blocks = [*alone, *in_blocks], []
    if room is None:
        room = max(budget - whole - full // one_block_in, quarter)

    others = {hour: n for hour, n in rows.items() if hour not in {*alone, *in_blocks}}

    def place(hour: datetime) -> tuple[float, datetime]:
        return _run_of(hour) * _RUN_STEP % 1, hour

    spread: list[datetime] = []
    total = 0
    for hour in sorted(others, key=place):
        total += others[hour]
        if spread and total > room:
            break
        spread.append(hour)
    for by_hour in held.values():
        mine = [hour for hour in by_hour if hour in others]
        if mine and not any(hour in by_hour for hour in spread):
            spread.append(max(mine, key=lambda hour: (by_hour[hour], hour)))
    return _OrgHours(sorted(alone), in_blocks, one_block_in, sorted(spread), room)


def _org_fitting_hours(
    held: dict[str, dict[datetime, int]], budget: int, params: dict, deadline
) -> _OrgHours | None:
    """``_org_hours`` for what ClickHouse reads for them, not their rows
    alone: a read takes whole blocks of rows for each kind of span of each
    service in each run of hours, and a hundred services make that several
    times the rows of the hours asked for. ``EXPLAIN ESTIMATE`` of the read's
    own statement counts them from the primary key (40 ms), and fewer hours
    are spread while that is over ORG_SCAN_SLACK budgets: of 100M rows a week
    over 300 kinds and services, 31M are read, in 3 s, not 79M. The newest
    hours and one other are read whatever they take."""
    hours = _org_hours(held, budget)
    if hours is None:
        return None
    rows: Counter = Counter()
    for by_hour in held.values():
        rows.update(by_hour)
    most = budget * ORG_SCAN_SLACK
    for _ in range(4):
        asked = _org_rows_to_read({**params, **hours.params()}, deadline)
        if asked <= most:
            break
        fixed = hours.read_rows(rows) - sum(rows[hour] for hour in hours.spread)
        share = max(most - fixed, 0) / max(asked - fixed, 1)
        fewer = _org_hours(held, budget, int(hours.room * share))
        if fewer is None or len(fewer.spread) >= len(hours.spread):
            break
        hours = fewer
    return hours


def _org_rows_to_read(params: dict, deadline) -> int:
    """How many rows ClickHouse would read for ``_ORG_HOURS_VALUES_SQL``, all
    of the blocks it takes counted; 0 when it does not say."""
    from tracer.services.clickhouse.graph_read_cost import reduce_spans_estimate

    try:
        found = _org_statement(
            "EXPLAIN ESTIMATE" + _ORG_HOURS_VALUES_SQL, params, deadline
        )
    except ScopeUnavailable:
        raise
    except Exception:  # noqa: BLE001 - the read is still held to its time
        logger.warning("topics_org_filter_fields_not_estimated", exc_info=True)
        return 0
    return reduce_spans_estimate(found, found[0] if found else None) or 0


def _org_traces(
    row: Mapping, by_hour: Mapping[datetime, int], hours: _OrgHours, roots: int
) -> float:
    """How many of the project's traces in the window carry a value, from its
    ``row`` of ``_ORG_HOURS_VALUES_SQL`` and the project's span rows in each
    hour of the window.

    Those of the hours that stand for themselves are as counted. An hour read
    in blocks shows one in ``one_block_in`` of them, and more of a value that
    several kinds of a trace's spans carry, as each kind lies in a block of its
    own: how many do is told from the spread hours, which are read whole. No
    value is in more traces than start there (``roots``, when the project
    sends any: a root span is in one block).

    One seen in a spread hour stands for as many as the hours left out hold
    its rows, at most. A trace that carries the value for several hours is
    seen by any one of them: with one hour in five read, nearly every trace of
    an agent working for five hours was counted, then multiplied by five. So
    those that start in a run, not in its first hour already, are scaled by
    its later hours' rows alone, and added to those there at one time, less
    the ones counted above. A value a trace stops carrying for an hour or more
    and carries again is taken to start twice."""
    alone, spread = int(row["alone"]), int(row["spread"])
    n = float(alone)
    in_blocks = max(int(row["known"]) - alone, 0)
    if in_blocks:
        kinds = max(int(row["in_kinds"]) / spread, 1.0) if spread else 1.0
        shown = 1 - (1 - 1 / hours.one_block_in) ** kinds
        n += min(in_blocks / shown, roots * hours.one_block_in or math.inf)
    seen = max(int(row["n"]) - alone - in_blocks, 0)
    if not seen:
        return n
    stand_for = _stand_for(by_hour, hours)
    most = seen * stand_for
    starts = [by_hour.get(hour, 0) for hour in hours.starts]
    rows = sum(by_hour.get(hour, 0) for hour in hours.spread)
    later = rows - sum(starts)
    # Told from few rows, how many start would be a guess.
    if not later or later < rows / 4:
        return n + most
    at_start = int(row["at_start"])
    starting = max(int(row["in_runs"]) - at_start, 0) * stand_for * rows / later
    at_one_time = at_start / max(sum(1 for held in starts if held), 1)
    counted = max(spread - seen, 0)
    return n + min(most, max(starting + at_one_time - counted, seen))


def _stand_for(by_hour: Mapping[datetime, int], hours: _OrgHours) -> float:
    """How many times their rows the spread hours stand for: themselves and
    the hours left out, given the span rows in each hour of the window."""
    spread = sum(by_hour.get(hour, 0) for hour in hours.spread)
    if not spread:
        return 1.0
    apart = {*hours.alone, *hours.in_blocks}
    return sum(n for hour, n in by_hour.items() if hour not in apart) / spread


def _org_slow_key(project_ids) -> str:
    """Where it is kept that a read of these projects ran out of time
    (ORG_FEWER_ROWS_S): how many times fewer rows the next one takes."""
    raw = json.dumps(sorted(str(pid) for pid in project_ids))
    digest = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()
    return "topics:org-filter-fields-slow:" + digest


def _about(n: int) -> int:
    """A count with a sample in it as the panel shows it: two significant
    figures."""
    if n < 100:
        return max(n, 1)
    scale = 10 ** (len(str(n)) - 2)
    return int(round(n / scale) * scale)


def _read_org_system_values(project_ids: list[str], window: Window) -> list[dict]:
    """Each value field's values per project in the window, counted in
    traces: [{"project_id", "field", "v", "n"}], a sampled project's rows
    also with ``"about": True`` and its count scaled up
    (``_org_sample_plan``; past ORG_SCAN_ROWS, over some of the window's hours,
    ``_org_hours``, by what those stand for, ``_org_scales``). ORG_READ_CAP_MS
    for all of its statements; raises ScopeUnavailable when they run out of
    time or memory, and the next read of these projects takes half the rows
    (ORG_FEWER_ROWS_S)."""
    slow = _org_slow_key(project_ids)
    fewer = _cache_call("get", slow)
    fewer = fewer if isinstance(fewer, int) and fewer > 0 else 1
    try:
        return _read_org_values(project_ids, window, fewer)
    except ScopeUnavailable:
        _cache_call("set", slow, min(2 * fewer, ORG_LEAST_ROWS), ORG_FEWER_ROWS_S)
        logger.warning("topics_org_filter_fields_slow", rows_one_in=fewer)
        raise


def _read_org_values(project_ids: list[str], window: Window, fewer: int) -> list[dict]:
    """``_read_org_system_values`` over one in ``fewer`` of the rows a read
    takes (ORG_EXACT_ROWS, ORG_SCAN_ROWS)."""
    from tracer.services.clickhouse.read_budget import ReadDeadline

    deadline = ReadDeadline.start(ORG_READ_CAP_MS)
    exact = ORG_EXACT_ROWS // fewer
    start, end = (_utc(value) for value in window)
    params = {
        "project_ids": tuple(str(pid) for pid in project_ids),
        "window_start": start,
        "window_end": end,
        "nil": NIL_UUID,
    }
    by_hour: dict[str, dict[datetime, int]] = defaultdict(dict)
    first_hour = start.replace(minute=0, second=0, microsecond=0)
    for row in _org_statement(
        _ORG_ROWS_SQL, {**params, "first_hour": first_hour}, deadline
    ):
        if row.get("project_id") and row.get("n"):
            by_hour[str(row["project_id"])][_utc(row["hour"])] = int(row["n"])
    counted = {pid: sum(hours.values()) for pid, hours in by_hour.items()}
    whole, sampled, one_in = _org_sample_plan(counted, exact)
    if not sampled:
        # Every project read whole, in one statement.
        return _org_statement(_ORG_VALUES_SQL, params, deadline)
    found: list[dict] = []
    if whole:
        found += _org_statement(
            _ORG_VALUES_SQL, {**params, "project_ids": tuple(whole)}, deadline
        )
    params = {**params, "project_ids": tuple(sampled), "one_in": one_in}
    held = {pid: by_hour[pid] for pid in sampled}
    # The hours' statement takes ``stand_for`` to pick each field's 50 most
    # common values, not to count them.
    hours = _org_fitting_hours(
        held, ORG_SCAN_ROWS // fewer, {**params, "stand_for": 1.0}, deadline
    )
    if hours is None:
        for row in _org_statement(_ORG_SAMPLED_VALUES_SQL, params, deadline):
            n = int(row.get("n") or 0) * one_in
            found.append({**row, "n": n, "about": True})
        return found
    rows: Counter = Counter()
    for hourly in held.values():
        rows.update(hourly)
    one_in = max(1, math.ceil(hours.read_rows(rows) / (exact // 2)))
    params |= {**hours.params(), "one_in": one_in, "stand_for": _stand_for(rows, hours)}
    read = _org_statement(_ORG_HOURS_VALUES_SQL, params, deadline)
    traces = {
        (str(row["project_id"]), row["v"]): row
        for row in read
        if row["field"] == _ORG_TRACES
    }

    def count(pid: str, row: Mapping) -> float:
        roots = traces.get((pid, "root"))
        return _org_traces(row, held[pid], hours, int(roots["n"]) if roots else 0)

    # No value is in more traces than there are.
    every = {pid: count(pid, row) for (pid, v), row in traces.items() if v == "any"}
    for row in read:
        if row["field"] == _ORG_TRACES:
            continue
        pid = str(row["project_id"])
        carrying = min(count(pid, row), every.get(pid, math.inf))
        found.append(
            {
                "project_id": pid,
                "field": row["field"],
                "v": row["v"],
                "n": max(1, round(carrying * one_in)),
                "about": True,
            }
        )
    return found


def org_filter_fields_key(organization_id, project_ids, start, end) -> str:
    """Where E22's fields for these projects over the window are kept: the
    view and the read ahead share it. Hour precision (UTC), as the page's
    window moves by the hour."""
    raw = json.dumps(
        [
            str(organization_id or ""),
            sorted(str(pid) for pid in project_ids),
            _utc(start).isoformat()[:13],
            _utc(end).isoformat()[:13],
        ]
    )
    digest = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()
    return "topics:org-filter-fields:" + digest


def org_filter_fields(project_ids: list[str], window: Window) -> list[dict]:
    """The System fields at least two of the projects send in the window
    (every field when only one project sent anything), with each listed
    field's values merged across them, most common first:
    [{"column_id", "label", "type", "projects", "values": [{"v", "count"}]}].
    Number fields and those whose values aren't listed (tags, users) count
    every project that sent anything. A value whose count includes a project
    read over a sample of its traces (``_read_org_system_values``) also says
    ``"approximate": True``, its count rounded to two figures; one counted
    in projects read whole keeps its count as read."""
    ids = [str(pid) for pid in project_ids or [] if pid]
    if not ids:
        return []
    rows = _read_org_system_values(ids, window)
    active = {str(row["project_id"]) for row in rows if row.get("project_id")}
    if not active:
        return []
    needed = min(2, len(active))
    projects_by_field: dict[str, set[str]] = defaultdict(set)
    counts_by_field: dict[str, Counter] = defaultdict(Counter)
    sampled: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        field, value = row.get("field"), row.get("v")
        if field not in ORG_VALUE_FIELDS or value in (None, ""):
            continue
        projects_by_field[field].add(str(row.get("project_id")))
        counts_by_field[field][str(value)] += int(row.get("n") or 0)
        if row.get("about"):
            sampled[field].add(str(value))
    fields = []
    for column_id, label, kind, listed in ORG_FIELDS:
        values: list[dict] = []
        if listed:
            projects = len(projects_by_field.get(column_id, ()))
            about = sampled.get(column_id, set())
            counts = {
                value: _about(count) if value in about else count
                for value, count in counts_by_field.get(column_id, Counter()).items()
            }
            ranked = sorted(
                counts.items(),
                key=lambda pair: (-pair[1], pair[0]),
            )[:ORG_VALUES_PER_FIELD]
            for value, count in ranked:
                listed_value: dict = {"v": value, "count": count}
                if value in about:
                    listed_value["approximate"] = True
                values.append(listed_value)
        else:
            projects = len(active)
        if projects >= needed:
            fields.append(
                {
                    "column_id": column_id,
                    "label": label,
                    "type": kind,
                    "projects": projects,
                    "values": values,
                }
            )
    return fields


def org_filter_fields_last_key(organization_id, project_ids, window: Window) -> str:
    """Where the last fields read for these projects are kept, over a window
    as long (in hours) as ``window`` that ended on the same day (UTC)."""
    start, end = (_utc(value) for value in window)
    raw = json.dumps(
        [
            str(organization_id or ""),
            sorted(str(pid) for pid in project_ids),
            round((end - start).total_seconds() / 3600),
            end.date().isoformat(),
        ]
    )
    digest = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()
    return "topics:org-filter-fields-last:v2:" + digest


def _org_filter_fields_last(
    organization_id, project_ids: list[str], window: Window
) -> dict | None:
    """The last fields read for these projects over nearly ``window``: one as
    long, that ended at most ``_org_drift`` away (a window moving by the hour
    finds the hour before's; another range finds nothing). As
    ``org_filter_fields_read`` answers them, or None."""
    start, end = (_utc(value) for value in window)
    for back in (timedelta(0), timedelta(days=1)):
        kept = _cache_call(
            "get",
            org_filter_fields_last_key(
                organization_id, project_ids, (start - back, end - back)
            ),
        )
        if not isinstance(kept, dict) or "read_at" not in kept:
            continue
        if abs(datetime.fromisoformat(kept["end"]) - end) <= _org_drift(window):
            return {
                "fields": list(kept["fields"]),
                "stale": True,
                "as_of": kept["read_at"],
            }
    return None


def _org_drift(window: Window) -> timedelta:
    """How far from ``window``'s end another's may be for its last fields to
    be answered: ORG_FIELDS_DRIFT, and a quarter of its length. It is also how
    long they are kept, from the read and not from the window's end: a caller
    may ask for a window that ends weeks from now, and the fields read then
    are not to outlive others."""
    return min(ORG_FIELDS_DRIFT, (window[1] - window[0]) / 4)


def org_filter_fields_read(
    organization_id, project_ids: list[str], window: Window, *, again: bool = False
) -> dict:
    """E22's answer for these projects over ``window``, as the view gives it:
    ``{"fields"}``, the copy kept under ``org_filter_fields_key``, else read
    and kept.

    One read at a time: a caller asking while another reads the same waits
    for its answer (76 callers at once each ran the same read), and never
    reads beside it. A read takes ORG_READ_CAP_MS at most, less than a
    caller waits (ORG_FIELDS_WAIT_S). Should the one reading end with
    neither an answer nor a failure (its process died), one of those waiting
    reads next.

    A read that fails, or is not in by then, is answered with the last
    fields read over nearly the same window when there are any
    (``_org_filter_fields_last``): ``"stale": True`` and ``"as_of"``, when
    they were read. Else it raises ScopeUnavailable. So is a caller within
    ORG_FIELDS_FAILED_S of the failure, without reading: ``again`` (the
    panel's Retry) reads whatever failed before it."""
    start, end = window
    key = org_filter_fields_key(organization_id, project_ids, start, end)

    def failed() -> dict:
        last = _org_filter_fields_last(organization_id, project_ids, window)
        if last is None:
            raise ScopeUnavailable(ORG_TOO_SLOW)
        logger.warning("topics_org_filter_fields_last_served")
        return last

    # This caller's own mark: a read that outlasts its mark's time must not
    # lift the mark of the one that took over.
    mark = uuid.uuid4().hex

    def lift() -> None:
        if _cache_call("get", f"{key}:running") == mark:
            _cache_call("delete", f"{key}:running")

    hit = _cache_call("get", key)
    if hit is not None:
        return {"fields": list(hit)}
    deadline = time.monotonic() + ORG_FIELDS_WAIT_S
    waited = False
    while True:
        # False: another caller reads it now. None (the cache is down):
        # nobody can be waited for, so read at once.
        marked = _cache_call("add", f"{key}:running", mark, ORG_FIELDS_LOCK_S)
        # What another's read left: its answer, or its failure (not read
        # again by each caller; by a Retry, unless it waited for that read).
        hit = _cache_call("get", key)
        if hit is not None or (
            (waited or not again) and _cache_call("get", f"{key}:failed") is not None
        ):
            if marked:
                lift()
            return {"fields": list(hit)} if hit is not None else failed()
        if marked is not False:
            break
        if time.monotonic() >= deadline:
            return failed()
        time.sleep(READ_POLL_S * 4)
        waited = True
    # An earlier read's failure is not this read's.
    _cache_call("delete", f"{key}:failed")
    read_at = datetime.now(UTC)
    try:
        fields = org_filter_fields(project_ids, (start, end))
        # Kept before the mark is lifted, so a caller waiting finds it.
        _cache_call("set", key, fields, ORG_FIELDS_CACHE_S)
        _cache_call(
            "set",
            org_filter_fields_last_key(organization_id, project_ids, window),
            {
                "fields": fields,
                "end": _utc(end).isoformat(),
                "read_at": read_at.isoformat(),
            },
            math.ceil(_org_drift(window).total_seconds()),
        )
    except ScopeUnavailable:
        _cache_call("set", f"{key}:failed", 1, ORG_FIELDS_FAILED_S)
        return failed()
    finally:
        if marked:
            lift()
    return {"fields": fields}
