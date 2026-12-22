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
import uuid
import zlib
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

import structlog
from django.core.cache import cache
from rest_framework import status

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
# mark that a read is under way lapses after READ_LOCK_S; a refusal is told
# to the requests waiting on it for READ_REFUSED_S.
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
# The server's cap on the one statement E22 runs.
ORG_READ_CAP_MS = 8000
# E22 reads at most this many of the caller's Observe projects (by name).
ORG_FIELDS_MAX_PROJECTS = 100
# How long E22's fields are kept: its window moves by the hour, so a copy
# serves the hour's reads and the next hour's, read ahead in the hour's last
# minutes (``org_overview.warm_filter_fields``).
ORG_FIELDS_CACHE_S = 4200
# Up to this many span rows in the window, E22 reads every one (the counts
# are those of every trace). Past it, the largest projects are read over an
# even sample of the window's hours (``_org_sample_plan``) and their counts
# are scaled up and marked "about": a week of 180,000 sessions (about 1.8M
# rows) is read whole, and ten times that is read in about the same time.
ORG_EXACT_ROWS = 4_000_000
# Callers asking for fields another is reading wait up to this long for its
# answer before reading them themselves.
ORG_FIELDS_WAIT_S = 12.0
# The last fields read for a set of projects, whatever the window: answered
# when a read fails rather than no panel at all.
ORG_FIELDS_LAST_S = 2 * 24 * 3600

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
# The same statement over some of the window's hours only. The hour is in
# the spans' primary key, so only those hours' rows are read.
_ORG_SAMPLED_VALUES_SQL = _ORG_VALUES_SQL.replace(
    _ORG_WINDOW_END,
    _ORG_WINDOW_END + "      AND toStartOfHour(start_time) IN %(hours)s\n",
)
# How many span rows each project holds in the window: the columns the
# statement above reads first, counted (0.25 s on 20M rows). Grouped in a
# subquery, so ``project_id`` in PREWHERE is the column, not the outer
# ``toString(project_id)``: through that alias the key could not narrow the
# read, and every project's spans in the window were counted (26.9M rows
# read for three projects holding 3.2M).
_ORG_ROWS_SQL = """
SELECT toString(project_id) AS project_id, n
FROM (
    SELECT project_id, count() AS n
    FROM spans
    PREWHERE project_id IN %(project_ids)s
      AND start_time >= %(window_start)s
      AND start_time < %(window_end)s
    GROUP BY project_id
)
"""


class ScopeUnavailable(ValueError):
    """Filters the server can't resolve. The view answers 400
    (``unavailable_response``) with this message."""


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
    """The ids as the cache keeps them: a sorted list up to CACHE_MAX_IDS,
    else ``{"z": zlib of the newline-joined ids}`` (with ``"all"``, the
    window, for AllUnits, and ``"t"`` for ids that tile, ``UnitIds.tiles``,
    kept so at any size); None when even that is over CACHE_MAX_BYTES."""
    ordered = sorted(ids)
    text = "\n".join(ordered)
    tiles = bool(getattr(ids, "tiles", False))
    if isinstance(ids, UnitIds):
        # Sorted and joined here anyway: the set's name, for its reads.
        ids.digest = (len(ids), _digest_of(text))
    if len(ordered) <= CACHE_MAX_IDS and not isinstance(ids, AllUnits) and not tiles:
        return ordered
    blob = zlib.compress(text.encode("utf-8"), 1)
    if len(blob) > CACHE_MAX_BYTES:
        return None
    packed: dict = {"z": blob}
    if isinstance(ids, AllUnits) and ids.window is not None:
        packed["all"] = [ids.window[0].isoformat(), ids.window[1].isoformat()]
    if tiles:
        packed["t"] = True
    return packed


def _unpacked(hit) -> set[str] | None:
    """The ids a cache entry holds (``_packed``), or None when it holds
    none it can read."""
    if isinstance(hit, list | tuple):
        return UnitIds(hit)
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
    memory."""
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
    return list(
        V2AnalyticsQueryService()
        .execute_ch_query(
            sql, params, timeout_ms=None, settings={"max_threads": LEAN_RETRY_THREADS}
        )
        .data
        or []
    )


def _every_match(rows_service, project_id: str, unit: str, pinned: list[dict]):
    """Every unit ``pinned`` keeps, as (row id, 0), up to MAX_MATCHED + 1,
    and whether they were read with the count statement (they tile:
    ``UnitIds.tiles``). Sessions are read with the grid's count statement
    (``_session_ids_sql``, bounded by ``_bounded_ids_sql``) where it
    applies, and refused (TOO_MANY) there when they are too many; anything
    else through ``pick_rows``, as is a filter the count statement can't
    read (a Prompt version filter names a column its roots don't carry:
    ClickHouse refuses it)."""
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
            except TimeoutError:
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
) -> set[str] | None:
    """The ids of the units ``filters`` keep in ``window``, or None when no
    filter narrows (a date range among them doesn't: the window decides
    time). Read with the Observe list builders, so a session matches when
    any trace or call in it matches. Every match is read, so the counts
    drawn from them are exact; a caller that only draws a sample (the map's
    dots) passes ``limit`` and gets the builders' fixed hash sample of that
    many ids.

    The window is widened to whole minutes, so a page's requests share one
    read, and a request asking while another reads the same waits for its
    answer (``_wait_for``) rather than reading it again. Raises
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
    cached = _kept(key)
    if cached is not None:
        return cached
    # Keeping too many units is kept as an answer is (TOO_MANY_REFUSED_S):
    # refused again at once, without reading.
    if _cache_call("get", f"{key}:refused") == TOO_MANY:
        raise ScopeUnavailable(TOO_MANY)
    # False: another request reads it now. None (the cache is down): nobody
    # can be waited for, so read at once.
    owner = _cache_call("add", f"{key}:running", 1, READ_LOCK_S) is not False
    if owner:
        # An earlier read's refusal (it took too long) is not this read's.
        _cache_call("delete", f"{key}:refused")
    else:
        waited = _wait_for(key)
        if waited is not None:
            return waited
    try:
        return _read_unit_ids(project_id, unit, narrowing, (start, end), limit, key)
    except ScopeUnavailable as exc:
        if owner:
            reason = str(exc)
            _cache_call(
                "set",
                f"{key}:refused",
                reason,
                TOO_MANY_REFUSED_S if reason == TOO_MANY else READ_REFUSED_S,
            )
        raise
    finally:
        if owner:
            _cache_call("delete", f"{key}:running")


def _cache_call(method: str, *args):
    """``cache.<method>(*args)``, or None when the cache is down: an outage
    only costs a read."""
    try:
        return getattr(cache, method)(*args)
    except Exception:  # noqa: BLE001
        logger.warning("topics_scope_cache_unavailable", method=method, exc_info=True)
        return None


def _kept(key: str) -> set[str] | None:
    """The ids kept under ``key``, or None."""
    hit = _cache_call("get", key)
    return _unpacked(hit) if hit is not None else None


def _wait_for(key: str) -> set[str] | None:
    """The ids another request is reading under ``key``, once it keeps
    them, waited for up to READ_WAIT_S. Raises its ScopeUnavailable when it
    was refused. None when it ended without keeping any (ids too many to
    keep, a failure) or took too long: the caller reads them itself."""
    import time

    deadline = time.monotonic() + READ_WAIT_S
    while time.monotonic() < deadline:
        time.sleep(READ_POLL_S)
        found = _kept(key)
        if found is not None:
            return found
        if _cache_call("get", f"{key}:running") is None:
            # Done: kept just now, refused, or neither.
            found = _kept(key)
            if found is not None:
                return found
            refused = _cache_call("get", f"{key}:refused")
            if isinstance(refused, str) and refused:
                raise ScopeUnavailable(refused)
            return None
    return None


def _read_unit_ids(
    project_id: str,
    unit: str,
    narrowing: list[dict],
    window: Window,
    limit: int | None,
    key: str,
) -> set[str]:
    """``matching_unit_ids``' read of ClickHouse over ``window`` (whole
    minutes), kept under ``key``."""
    start, end = window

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
            picked, tiles = _every_match(rows_service, project_id, unit, pinned)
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
        raise ScopeUnavailable(TOO_MANY)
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
    _keep(key, ids)
    return ids


def _keep(key: str, ids: UnitIds) -> None:
    """Keeps ``ids`` under ``key`` for CACHE_SECONDS (when they pack)."""
    packed = _packed(ids)
    if packed is not None:
        try:
            cache.set(key, packed, CACHE_SECONDS)
        except Exception:  # noqa: BLE001
            logger.warning("topics_scope_cache_unwritable", exc_info=True)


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
    _keep(_cache_key(project_id, unit, narrowing, start, end, None), ids)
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


def _org_statement(sql: str, params: dict) -> list[dict]:
    """One E22 statement, on the filter value reads' settings and capped at
    ORG_READ_CAP_MS; raises ScopeUnavailable when it runs out of time or
    memory."""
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
            params,
            timeout_ms=None,
            settings=settings,
            server_execution_cap_ms=ORG_READ_CAP_MS,
        )
    except TimeoutError as exc:
        raise ScopeUnavailable(ORG_TOO_SLOW) from exc
    except Exception as exc:
        if is_read_budget_error(exc):
            raise ScopeUnavailable(ORG_TOO_SLOW) from exc
        raise
    return list(result.data or [])


def _coprime_to_day(k: int) -> int:
    """The least whole number from ``k`` up sharing no factor with 24: an
    hour grid of that step walks through every hour of the day over the
    days, rather than reading the same hours every day."""
    k = max(int(k), 1)
    while math.gcd(k, 24) != 1:
        k += 1
    return k


def _org_sample_plan(
    rows: dict[str, int], window: Window
) -> tuple[list[str], list[str], tuple[datetime, ...], float]:
    """How E22 reads the projects, given each one's span rows in the window
    (``rows``): (projects read whole, projects read over a sample of hours,
    those hours, what the sample's counts are multiplied by).

    Up to ORG_EXACT_ROWS in all, every project is read whole. Past it, the
    largest projects are sampled until those left hold at most half of it,
    over every k-th hour (UTC, counted from the epoch, so a window moving by
    the hour keeps its sample), k the least step sharing no factor with 24
    that brings them under the other half. A value only some of the sampled
    projects' hours carry can be missed; the panel then takes it typed."""
    total = sum(rows.values())
    ids = sorted(rows, key=lambda pid: (-rows[pid], pid))
    if total <= ORG_EXACT_ROWS:
        return ids, [], (), 1.0
    half = ORG_EXACT_ROWS // 2
    sampled: list[str] = []
    left = total
    for pid in ids:
        if left <= half:
            break
        sampled.append(pid)
        left -= rows[pid]
    whole = [pid for pid in ids if pid not in sampled]
    big = sum(rows[pid] for pid in sampled)
    step = _coprime_to_day(math.ceil(big / half))
    start, end = (_utc(value) for value in window)
    first = start.replace(minute=0, second=0, microsecond=0)
    hours = []
    hour = first
    while hour < end:
        hours.append(hour)
        hour += timedelta(hours=1)
    picked = tuple(
        hour for hour in hours if (int(hour.timestamp()) // 3600) % step == 0
    ) or (hours[-1],)
    return whole, sampled, picked, len(hours) / len(picked)


def _about(n: float) -> int:
    """A sampled count as the panel shows it: two significant figures."""
    n = int(round(n))
    if n < 100:
        return max(n, 1)
    scale = 10 ** (len(str(n)) - 2)
    return int(round(n / scale) * scale)


def _read_org_system_values(project_ids: list[str], window: Window) -> list[dict]:
    """Each value field's values per project in the window, counted in
    traces: [{"project_id", "field", "v", "n"}], a sampled project's rows
    also with ``"about": True`` and its count scaled up
    (``_org_sample_plan``). Bounded statements; raises ScopeUnavailable when
    one runs out of time or memory."""
    start, end = (_utc(value) for value in window)
    params = {
        "project_ids": tuple(str(pid) for pid in project_ids),
        "window_start": start,
        "window_end": end,
        "nil": NIL_UUID,
    }
    counted = {
        str(row["project_id"]): int(row.get("n") or 0)
        for row in _org_statement(_ORG_ROWS_SQL, params)
        if row.get("project_id")
    }
    whole, sampled, hours, scale = _org_sample_plan(counted, window)
    if not sampled:
        # Every project read whole, in one statement.
        return _org_statement(_ORG_VALUES_SQL, params)
    found: list[dict] = []
    if whole:
        found += _org_statement(
            _ORG_VALUES_SQL, {**params, "project_ids": tuple(whole)}
        )
    for row in _org_statement(
        _ORG_SAMPLED_VALUES_SQL,
        {**params, "project_ids": tuple(sampled), "hours": hours},
    ):
        found.append(
            {**row, "n": int(round(int(row.get("n") or 0) * scale)), "about": True}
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
    every project that sent anything. A field whose counts include a
    project read over a sample of its hours (``_read_org_system_values``)
    also says ``"approximate": True``, its counts rounded to two figures."""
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
    sampled_fields: set[str] = set()
    for row in rows:
        field, value = row.get("field"), row.get("v")
        if field not in ORG_VALUE_FIELDS or value in (None, ""):
            continue
        projects_by_field[field].add(str(row.get("project_id")))
        counts_by_field[field][str(value)] += int(row.get("n") or 0)
        if row.get("about"):
            sampled_fields.add(str(field))
    fields = []
    for column_id, label, kind, listed in ORG_FIELDS:
        approximate = listed and column_id in sampled_fields
        if listed:
            projects = len(projects_by_field.get(column_id, ()))
            counts = counts_by_field.get(column_id, Counter())
            if approximate:
                counts = Counter(
                    {value: _about(count) for value, count in counts.items()}
                )
            ranked = sorted(
                counts.items(),
                key=lambda pair: (-pair[1], pair[0]),
            )[:ORG_VALUES_PER_FIELD]
            values = [{"v": value, "count": count} for value, count in ranked]
        else:
            projects, values = len(active), []
        if projects >= needed:
            field_row = {
                "column_id": column_id,
                "label": label,
                "type": kind,
                "projects": projects,
                "values": values,
            }
            if approximate:
                field_row["approximate"] = True
            fields.append(field_row)
    return fields


def org_filter_fields_last_key(organization_id, project_ids) -> str:
    """Where the last fields read for these projects are kept, whatever
    their window (``org_filter_fields_read``)."""
    raw = json.dumps(
        [str(organization_id or ""), sorted(str(pid) for pid in project_ids)]
    )
    digest = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()
    return "topics:org-filter-fields-last:" + digest


def org_filter_fields_read(organization_id, project_ids: list[str], window: Window):
    """E22's fields for these projects over ``window``, as the view answers
    them: the copy kept under ``org_filter_fields_key``, else read and kept.
    One read at a time: a caller asking while another reads the same waits
    up to ORG_FIELDS_WAIT_S for its answer (76 callers at once each ran the
    same read). A read that fails answers the last fields read for these
    projects, from an earlier window, when there are any; else it raises
    ScopeUnavailable."""
    import time

    start, end = window
    key = org_filter_fields_key(organization_id, project_ids, start, end)
    last_key = org_filter_fields_last_key(organization_id, project_ids)

    def failed() -> list[dict]:
        last = _cache_call("get", last_key)
        if last is not None:
            logger.warning("topics_org_filter_fields_last_served")
            return list(last)
        raise ScopeUnavailable(ORG_TOO_SLOW)

    hit = _cache_call("get", key)
    if hit is not None:
        return list(hit)
    owner = _cache_call("add", f"{key}:running", 1, READ_LOCK_S) is not False
    if not owner:
        deadline = time.monotonic() + ORG_FIELDS_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(READ_POLL_S * 4)
            hit = _cache_call("get", key)
            if hit is not None:
                return list(hit)
            if _cache_call("get", f"{key}:running") is None:
                # Done: kept just now, failed, or neither.
                hit = _cache_call("get", key)
                if hit is not None:
                    return list(hit)
                if _cache_call("get", f"{key}:failed") is not None:
                    # The read just failed: not read again by every caller.
                    return failed()
                break
    else:
        # An earlier read's failure is not this read's.
        _cache_call("delete", f"{key}:failed")
    try:
        fields = org_filter_fields(project_ids, (start, end))
        # Kept before the mark is lifted, so a caller waiting finds it.
        _cache_call("set", key, fields, ORG_FIELDS_CACHE_S)
        _cache_call("set", last_key, fields, ORG_FIELDS_LAST_S)
    except ScopeUnavailable:
        if owner:
            _cache_call("set", f"{key}:failed", 1, READ_REFUSED_S)
        return failed()
    finally:
        if owner:
            _cache_call("delete", f"{key}:running")
    return fields
