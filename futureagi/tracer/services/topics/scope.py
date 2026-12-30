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
from collections.abc import Iterable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

import structlog
from django.core.cache import cache
from rest_framework import status

from tracer.services.topics import freshness, night

if TYPE_CHECKING:
    from tracer.services.read_deadlines import ReadDeadline
    from tracer.services.trajectdb.filter_value_reads import SystemField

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
# up to READ_WAIT_S for that answer instead of reading the spans again. The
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
# Up to this many spans in the window, E22 reads every one for a field (the
# counts are those of every trace). Past it, the largest projects are read over
# a part of the window (``_org_sample_plan``) and their counts are scaled up and
# marked "about". A trace's name is its root span's, and telling which span is a
# root takes some fifty times longer than reading a field of it.
ORG_EXACT_SPANS = 1_000_000
ORG_EXACT_ROOT_FIELD_SPANS = 60_000
# That part is the newest end of each of this many equal slices of the window:
# every time of day is in it, and so are the newest hours, for a model or a
# prompt version released since.
ORG_SLICES = 24
# Values one statement may answer, and those kept per project of a field.
ORG_MOST_VALUES = 20_000
ORG_PROJECT_VALUES = 50
# A read that runs out of time or memory leaves the next ones of its projects
# half the spans, down to one in ORG_LEAST_ROWS of them, for this long: a server
# too slow for the whole read would else fail every one.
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

# The panel's fields that have another name among the value reads'.
_ORG_FIELD_READS = {"node_type": "observation_type"}
_ORG_SCOPE_SQL = (
    "project_id IN {projects:Array(String)} AND is_deleted = 0 "
    "AND start_ns >= {from_ns:Int64} AND start_ns < {to_ns:Int64}"
)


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

    ``tiles`` says a session matches through one of its spans that started in
    the window, each span on its own (``_tiles``). The ids of windows that tile
    a longer one are then exactly that one's (``joined_unit_ids``)."""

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


# What a session is matched by one of its spans alone, for ``_tiles``: a span
# attribute, or a text field of the span, and an operator that some span meets.
_SPAN_COLUMNS = frozenset(
    {"name", "status", "model", "node_type", "service_name", "provider"}
)
_ONE_SPAN_MEETS = frozenset({"equals", "in", "contains", "starts_with", "ends_with"})


def _tiles(narrowing: list[dict]) -> bool:
    """Whether the sessions these filters keep in a window are those they keep
    in the parts that tile it (``UnitIds.tiles``). True for one filter that a
    single span meets: that span starts in one of the parts. Two filters can be
    met by spans of different parts, and a total (cost, duration) or a "no span
    has it" is of the whole window."""
    if len(narrowing) != 1:
        return False
    config = _config(narrowing[0])
    if config.get("filter_op") not in _ONE_SPAN_MEETS:
        return False
    return config.get("col_type") == "SPAN_ATTRIBUTE" or (
        config.get("col_type") in (None, "", "SYSTEM_METRIC", "NORMAL")
        and narrowing[0].get("column_id") in _SPAN_COLUMNS
    )


def _every_match(rows_service, project_id: str, unit: str, pinned: list[dict]) -> set:
    """Every unit ``pinned`` keeps; refused (TOO_MANY) past MAX_MATCHED."""
    view = rows_service.view_rows(str(project_id), rows_service.ROW_TYPE[unit], pinned)
    deadline = rows_service.view_deadline(int(READ_WAIT_S * 1000))
    found: set[str] = set()
    for ids in view.id_batches(deadline=deadline):
        found.update(ids)
        if len(found) > MAX_MATCHED:
            raise ScopeUnavailable(TOO_MANY)
    return found


def _keeps_every_session(rows_service, project_id: str, window, matched: int) -> bool:
    """Whether ``matched`` sessions are all the window's: the grid's count
    of the window's sessions, with no filter, is no more. A check that
    can't be read answers False (the ids are then read as any others)."""
    try:
        counted = rows_service.count_population(
            str(project_id), "sessions", [_window_item(*window)]
        )
    except Exception:  # noqa: BLE001 - only a shortcut is lost
        logger.warning("topics_scope_every_unit_unreadable", exc_info=True)
        return False
    total = int(counted.count)
    return 0 < total <= matched


def _read_more_than(project_id: str, unit: str, window, matched: int) -> bool:
    """Whether Topics read more of the window's units than ``matched``: the
    filters then can't keep every session, and the grid's count of them all
    (``_keeps_every_session``, a second read of the window) is not needed.
    One count on the facts' window index. A count that can't be read answers
    False (the check is read then)."""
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
    drawn from them are exact; a caller that refuses more than some number
    of units passes ``limit``, one more than that, and gets no more than the
    fixed hash sample of that many ids: never a population.

    The window is widened to whole minutes, so a page's requests share one
    read, and a request asking while another reads the same waits for its
    answer (``_wait_for``) rather than reading it again. Two weeks are read
    as their weeks, at once, where that gives the same ids
    (``_read_in_weeks``). Raises ScopeUnavailable when the filters can't be
    read, take too long, or keep more than MAX_MATCHED units."""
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
            if not limit:
                joined = _read_in_weeks(project_id, unit, narrowing, (start, end))
                if joined is not None:
                    return joined
            return _read_unit_ids(
                project_id, unit, narrowing, (start, end), limit, key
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
    ``window`` without reading any span: from the ids kept, or by refusing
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
            found[part] = matching_unit_ids(project_id, unit, narrowing, part)
        except Exception as exc:  # noqa: BLE001 - raised below
            failed[part] = exc

    analytics.prefetch([lambda part=part: read(part) for part in parts])
    for part in parts:
        if part not in found and part not in failed:
            # Its reader is late: read it here (it waits for that answer).
            read(part)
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
) -> set[str]:
    """``matching_unit_ids``' read over ``window`` (whole minutes), kept under
    ``key``."""
    start, end = window
    began = time.time()

    from tracer.services import instant_eval_rows as rows_service
    from tracer.services.trajectdb.errors import is_read_budget_error

    wire = [*narrowing, _window_item(start, end)]
    found: Iterable[str]
    try:
        pinned, _, _ = rows_service._frozen_filters(wire, rows_service.ROW_TYPE[unit])
        if limit:
            picked = rows_service.pick_rows(
                str(project_id), unit, pinned, n=int(limit), after=None
            )
            found = [row_id for row_id, _ in picked]
        else:
            found = _every_match(rows_service, project_id, unit, pinned)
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

    ids = UnitIds(_canonical(unit, row_id) for row_id in found if row_id)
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
    ids.tiles = not limit and unit == "sessions" and _tiles(narrowing)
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
    """Whether what ``matching_unit_ids`` answers for these filters tiles
    (``_tiles``), told without reading."""
    narrowing = [
        item
        for item in (filters or [])
        if isinstance(item, dict) and item and not _is_date_item(item)
    ]
    return unit == "sessions" and _tiles(narrowing)


def joined_unit_ids(
    project_id: str,
    unit: str,
    filters: list[dict],
    window: Window,
    parts: list[tuple[Window, set[str] | None]],
) -> set[str] | None:
    """The ids ``filters`` keep in ``window``, joined from the ids they keep
    in ``parts`` ((window, ids) each, as ``matching_unit_ids`` answered),
    without reading any span again; None when they can't be joined
    exactly, and the caller reads the window itself.

    They join when every part's ids tile (``UnitIds.tiles``: a session
    matches through a span that started in the part, each span on its own,
    so a session is kept over the window exactly when it is kept in one of
    its parts) and the parts, rounded to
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


def _org_statement(sql: str, params: dict, deadline: ReadDeadline) -> list[tuple]:
    """One E22 statement, capped at what is left of the read's ``deadline``
    (ORG_READ_CAP_MS for all of them); raises ScopeUnavailable when it runs out
    of time or memory."""
    from tracer.services.trajectdb.errors import is_read_budget_error
    from tracer.services.trajectdb.query_service import TrajectDbQueryService

    try:
        return (
            TrajectDbQueryService()
            .execute(
                sql,
                params,
                timeout_ms=deadline.remaining_ms(floor_ms=ORG_READ_FLOOR_MS),
            )
            .rows
        )
    except Exception as exc:
        if isinstance(exc, TimeoutError) or is_read_budget_error(exc):
            raise ScopeUnavailable(ORG_TOO_SLOW) from exc
        raise


def _org_sample_plan(
    rows: dict[str, int], exact: int = ORG_EXACT_SPANS
) -> tuple[list[str], list[str], int]:
    """How E22 reads a field of the projects, given each one's spans in the
    window (``rows``): (projects read whole, projects read over one in
    ``one_in`` of the window, ``one_in``).

    Up to ``exact`` spans in all, every project is read whole. Past it, the
    largest projects are sampled until those left hold at most half of it,
    with the least ``one_in`` that brings the spans read of them under the
    other half. A value only a handful of traces carry can be missed; the
    panel then takes it typed."""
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


def _org_part(window: tuple[int, int], one_in: int) -> tuple[str, dict[str, int]]:
    """A test of the spans in one in ``one_in`` of the window (nanoseconds): the
    newest end of each of ORG_SLICES equal slices of it."""
    start, end = window
    width = (end - start) // ORG_SLICES
    read = max(width // one_in, 1)
    tests, params = [], {}
    for number in range(ORG_SLICES):
        until = end - number * width
        params |= {f"since_{number}": until - read, f"until_{number}": until}
        tests.append(
            f"(start_ns >= {{since_{number}:Int64}} AND start_ns < {{until_{number}:Int64}})"
        )
    return f"({' OR '.join(tests)})", params


class _OrgValue(NamedTuple):
    """A value of a field in a project, and how many of its traces carry it."""

    project_id: str
    value: str
    traces: float
    about: bool


def _org_field(
    system: SystemField,
    held: dict[str, int],
    window: tuple[int, int],
    exact: int,
    deadline: ReadDeadline,
) -> list[_OrgValue]:
    """The values of a field in the projects' spans, ``held`` of which are in the
    window: every one's up to ``exact`` spans, else as ``_org_sample_plan``."""
    whole, sampled, one_in = _org_sample_plan(held, exact)
    found = []
    for projects, part in ((whole, None), (sampled, _org_part(window, one_in))):
        if not projects:
            continue
        test, params = part or ("", {})
        scope = " AND ".join([_ORG_SCOPE_SQL, test] if test else [_ORG_SCOPE_SQL])
        params |= {"projects": projects, "from_ns": window[0], "to_ns": window[1]}
        stands_for = dict.fromkeys(projects, 1.0)
        if part:
            read = _org_statement(
                f"SELECT project_id, count() AS spans FROM spans WHERE {scope} "  # noqa: S608
                "GROUP BY project_id",
                params,
                deadline,
            )
            stands_for = {str(pid): held[str(pid)] / int(n) for pid, n in read}
        for pid, value, traces in _org_statement(
            f"SELECT project_id, {system.sql} AS v, uniqExact(trace_id) AS n "  # noqa: S608
            f"FROM spans WHERE {' AND '.join([scope, *system.where])} "
            "GROUP BY project_id, v ORDER BY n DESC LIMIT {most:UInt32}",
            {**params, "most": ORG_MOST_VALUES},
            deadline,
        ):
            if value not in (None, "", NIL_UUID):
                scaled = int(traces) * stands_for.get(str(pid), one_in)
                found.append(_OrgValue(str(pid), str(value), scaled, bool(part)))
    return found


def _org_named(system: SystemField, values: list[_OrgValue]) -> list[_OrgValue]:
    """The values as the panel shows them: a prompt by its name, not the ids of
    its versions. A trace that used two of them is in both counts, so what
    several ids add up to is no exact count."""
    if system.named is None:
        return values
    names = system.named(None, sorted({one.value for one in values}))
    by_name: dict[tuple[str, str], _OrgValue] = {}
    for one in values:
        name = names.get(one.value)
        if not name:
            continue
        key = one.project_id, name
        known = by_name.get(key)
        by_name[key] = (
            one._replace(value=name)
            if known is None
            else known._replace(traces=known.traces + one.traces, about=True)
        )
    return list(by_name.values())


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
    also with ``"about": True`` and its count scaled up (``_org_field``), and
    a row without a field for each project that sent anything. ORG_READ_CAP_MS
    for all of its statements; raises ScopeUnavailable when they run out of
    time or memory, and the next read of these projects takes half the spans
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
    """``_read_org_system_values`` over one in ``fewer`` of the spans a read
    takes (ORG_EXACT_SPANS)."""
    from tracer.services.read_deadlines import ReadDeadline
    from tracer.services.trajectdb.filter_value_reads import SYSTEM_FIELDS
    from tracer.services.trajectdb.span_reader import to_ns

    deadline = ReadDeadline.start(ORG_READ_CAP_MS)
    between = to_ns(_utc(window[0])), to_ns(_utc(window[1]))
    held = {
        str(pid): int(spans)
        for pid, spans in _org_statement(
            f"SELECT project_id, count() AS spans FROM spans WHERE {_ORG_SCOPE_SQL} "  # noqa: S608
            "GROUP BY project_id",
            {
                "projects": [str(pid) for pid in project_ids],
                "from_ns": between[0],
                "to_ns": between[1],
            },
            deadline,
        )
    }
    found: list[dict] = [{"project_id": pid, "field": None} for pid in held]
    read: dict[tuple, list[_OrgValue]] = {}
    for field, _, _, listed in ORG_FIELDS:
        if not listed:
            continue
        system = SYSTEM_FIELDS[_ORG_FIELD_READS.get(field, field)]
        # A prompt's name and version are read from the same column.
        source = system.sql, system.where
        if source not in read:
            exact = ORG_EXACT_ROOT_FIELD_SPANS if system.where else ORG_EXACT_SPANS
            read[source] = _org_field(system, held, between, exact // fewer, deadline)
        kept: Counter = Counter()
        for one in sorted(
            _org_named(system, read[source]), key=lambda one: (-one.traces, one.value)
        ):
            kept[one.project_id] += 1
            if kept[one.project_id] > ORG_PROJECT_VALUES:
                continue
            row = {"project_id": one.project_id, "field": field, "v": one.value}
            row["n"] = max(1, round(one.traces))
            found.append({**row, "about": True} if one.about else row)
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
