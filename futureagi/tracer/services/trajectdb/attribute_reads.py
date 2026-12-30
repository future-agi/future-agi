"""The keys and values of span attributes, for pickers and filters.

A key's value is read as ``attributes['key']``: one narrow column file, typed row
by row (a number comes back as a number even where another span holds text under
the same key), and grouping a project by it costs milliseconds. Lists, objects
and nulls are not there. The writer keeps those as JSON in ``attributes_extra``,
which is a narrow column too, so they are grouped whole and taken apart here.

Which keys a project has is read from the names on its own spans. The server also
keeps an ``attribute_catalog``, but for all tenants together, and asking whether a
project has a key it does not have reads its spans whole (6 s for 100 such keys
over 10,000 spans).

Cursor pages walk a frozen window from its newest end, one time segment after
the other, each sized so that a statement groups a bounded number of spans. A
page's place is ``next_segment_end``, ``next_segment_start`` and an offset into
the segment's distinct values, ordered by when each was last seen. What earlier
pages showed is left out by its digest, so a changed segment repeats nothing. A
mark in the identity fields says which column is walked: ``before_identity`` for
the names of scalar attributes, ``resume_identity`` for ``attributes_extra``.

Callers check that the projects belong to the user before they build a selector.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from django.conf import settings

from tracer.services.read_deadlines.list_cursor import ListCursorError
from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    COLUMNS_AMONG_ATTRIBUTES,
    NIL_UUID,
    batches,
    to_ns,
)
from tracer.services.trajectdb.value_recording_gate import (
    decide_url_values,
    is_read_overrun,
    value_holds_a_url,
)
from tracer.utils.attribute_suggestion_contract import (
    TYPED_STRING_SUGGESTION_MAX_UTF8_BYTES,
    validate_exact_attribute_key,
)
from tracer.utils.filter_operators import JSON_ARRAY_FILTER_MAX_STRING_UTF8_BYTES
from tracer.utils.skill_files_read import (
    RESERVED_KEY_MESSAGE,
    reserved_value_key,
    stored_attribute_value,
)

logger = structlog.get_logger(__name__)

AttributeType = Literal["string", "number", "boolean", "array", "map", "json"]
JsonAttributeMode = Literal["none", "scalars", "arrays", "structured", "all"]
QueryStatus = Literal["complete", "sampled", "degraded"]
BrowseStatus = Literal["continuation", "exhausted", "limit_reached"]
# (project id, trace id, span id, start). A cursor page made here carries marks
# in it instead of a span.
PhysicalSpanIdentity = tuple[str, str, str, datetime]
AttributeValue = str | int | float | bool | tuple[Any, ...]

ATTRIBUTE_READ_HORIZON_DAYS = (7, 14, 30, 180, 365)
ATTRIBUTE_READ_WALL_TIMEOUT_MS = settings.FILTER_VALUE_READ_TIMEOUT_MS
ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS = settings.DASHBOARD_FILTER_VALUE_WALL_MS
ATTRIBUTE_READ_METADATA_TIMEOUT_MS = 750
ATTRIBUTE_READ_FALLBACK_RETAINED_START = datetime(1970, 1, 1, tzinfo=UTC)
ATTRIBUTE_READ_EXPLICIT_SEGMENT = timedelta(hours=6)
ATTRIBUTE_READ_MAX_KEYS = 1_000
ATTRIBUTE_READ_MAX_VALUES = 500
ATTRIBUTE_READ_MAX_SEARCH_BYTES = 512
ATTRIBUTE_READ_MAX_PROJECTS = 64
# A cursor page stops here and goes on in the next one, so that a walk that finds
# nothing new does not keep a picker waiting for the whole wall.
ATTRIBUTE_READ_MAX_QUERY_COUNT = 30
ATTRIBUTE_KEY_CURSOR_MAX_PAGE_SIZE = 50
ATTRIBUTE_VALUE_CURSOR_MAX_PAGE_SIZE = 50
# The pickers build one path per span slot, so a trace of 5,000 spans must not
# become 5,000 slots.
ATTRIBUTE_READ_MAX_CARDINALITY = 320

# How many spans one statement groups, and how many distinct values it returns.
# The names of a span's attributes take reading it whole, and ``attributes_extra``
# can hold whole conversations, so these are small for both.
_TYPED_SPANS, _TYPED_ROWS = 200_000, 500
_NAMED_SPANS, _NAMED_ROWS = 5_000, 200
_OVERFLOW_SPANS, _OVERFLOW_ROWS = 5_000, 200
_MIN_SEGMENT = timedelta(seconds=5)
_TICK = timedelta(microseconds=1)
# A statement over a segment that can still be cut gets this share of the time
# left, so that a smaller one can follow it.
_SPECULATIVE_SHARE = 0.5
# The part of a wall kept for the types of the keys a walk found.
_TYPES_SHARE = 0.25
_TYPE_SAMPLE = 20
_MAX_BRANCHES = 32

_NAMES_MARK = "attribute-names"
_OVERFLOW_MARK = "attributes-extra"
_OVERFLOW = "attributes['attributes_extra']"
_VALUE = "attributes[{attribute_key:String}]"
_NAMES = "mapKeys(attributes)"
# Both name a column the server keeps among the attributes and an attribute
# that a sender uses; the column holds the sender's value.
_SENDER_COLUMNS = frozenset({"environment", "release"})

_TYPE_PRIORITY: dict[str, int] = {
    "string": 0,
    "number": 1,
    "boolean": 2,
    "array": 3,
    "map": 4,
    "json": 5,
}


class InvalidAttributeKey(ValueError):
    """A requested attribute key is not safe for the public picker API."""


class ReservedAttributeKey(InvalidAttributeKey):
    """A requested key names skill file-read evidence, which is never served."""


class InvalidAttributeSearch(ValueError):
    """A requested value search is not safe for the public picker API."""


class IncompleteLatestStateReplay(RuntimeError):
    """The scope of a read is wrong, or the server's answer does not fit it."""


@dataclass(frozen=True)
class AttributeQueryPage:
    data: list[dict[str, Any]]
    query_time_ms: float
    read_rows: int | None = None
    read_bytes: int | None = None


@dataclass(frozen=True)
class AttributeReadMetadata:
    query_complete: bool
    query_status: QueryStatus
    query_error_code: str | None
    query_window_start: datetime
    query_window_end: datetime
    query_count: int

    def public_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "query_complete": self.query_complete,
            "query_status": self.query_status,
            "query_window_start": _utc_iso(self.query_window_start),
            "query_window_end": _utc_iso(self.query_window_end),
        }
        if self.query_error_code:
            payload["query_error_code"] = self.query_error_code
        return payload


@dataclass(frozen=True)
class AttributeKeyRow:
    key: str
    type: AttributeType
    count: int
    types: tuple[AttributeType, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class AttributeValueRow:
    value: AttributeValue
    type: AttributeType
    count: int


@dataclass(frozen=True)
class AttributeKeyRead:
    rows: tuple[AttributeKeyRow, ...]
    metadata: AttributeReadMetadata


@dataclass(frozen=True)
class AttributeValueRead:
    rows: tuple[AttributeValueRow, ...]
    metadata: AttributeReadMetadata


@dataclass(frozen=True)
class AttributeValueCursorPageRead:
    """One page of distinct values, the most recently seen first."""

    rows: tuple[AttributeValueRow, ...]
    metadata: AttributeReadMetadata
    has_more: bool
    next_segment_end: datetime
    next_before_identity: PhysicalSpanIdentity | None
    next_resume_identity: PhysicalSpanIdentity | None
    next_resume_member_offset: int
    seen_value_digests: tuple[str, ...]
    browse_status: BrowseStatus = "exhausted"
    next_segment_start: datetime | None = None
    appended_value_digests: tuple[str, ...] = ()
    seen_value_count: int = 0


@dataclass(frozen=True)
class AttributeKeyCursorPageRead:
    """One page of distinct keys, the most recently seen first: the scalar ones,
    then those that only ``attributes_extra`` holds."""

    rows: tuple[AttributeKeyRow, ...]
    metadata: AttributeReadMetadata
    has_more: bool
    browse_status: BrowseStatus
    next_segment_end: datetime
    next_before_identity: PhysicalSpanIdentity | None
    next_resume_identity: PhysicalSpanIdentity | None
    next_resume_key_offset: int
    seen_key_digests: tuple[str, ...]
    next_segment_start: datetime | None = None
    appended_key_digests: tuple[str, ...] = ()
    seen_key_count: int = 0


@dataclass(frozen=True)
class AttributeDetailRead:
    attribute_type: AttributeType | None
    rows: tuple[AttributeValueRow, ...]
    metadata: AttributeReadMetadata


@dataclass(frozen=True)
class AttributeCardinalityRead:
    max_spans_per_trace: int
    max_traces_per_session: int
    metadata: AttributeReadMetadata


class AttributeKeyInventory(list):
    """A list of ``{"key", "type"}`` that also says how complete it is."""

    def __init__(self, read: AttributeKeyRead, *, include_counts: bool = False):
        super().__init__(
            {
                "key": row.key,
                "type": row.type,
                **({"count": row.count} if include_counts else {}),
            }
            for row in read.rows
        )
        self.query_complete = read.metadata.query_complete
        self.query_status = read.metadata.query_status
        self.query_error_code = read.metadata.query_error_code
        self.query_window_start = read.metadata.query_window_start
        self.query_window_end = read.metadata.query_window_end
        self.query_count = read.metadata.query_count


# -- input ---------------------------------------------------------------------


def validate_attribute_key(value: Any) -> str:
    try:
        return validate_exact_attribute_key(value)
    except ValueError as exc:
        raise InvalidAttributeKey(str(exc)) from exc


def validate_value_attribute_key(value: Any) -> str:
    """The key of a value read. A key that holds skill file-read evidence, or a
    container of one, can be listed, but its values are not served."""
    key = validate_attribute_key(value)
    if reserved_value_key(key):
        raise ReservedAttributeKey(RESERVED_KEY_MESSAGE)
    return key


def validate_attribute_search(value: Any) -> str:
    if not isinstance(value, str):
        raise InvalidAttributeSearch("Attribute search must be text")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise InvalidAttributeSearch("Attribute search contains control characters")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidAttributeSearch("Attribute search must be valid UTF-8") from exc
    if len(encoded) > ATTRIBUTE_READ_MAX_SEARCH_BYTES:
        raise InvalidAttributeSearch("Attribute search is too long")
    return value


def held_as_attribute(key: str) -> bool:
    """Whether ``attributes[key]`` is what a sender stored under ``key``, and not a
    column of the server."""
    return key not in COLUMNS_AMONG_ATTRIBUTES or key in _SENDER_COLUMNS


def contains_pattern(text: str) -> str:
    """``text`` as an ILIKE pattern that matches it anywhere, literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _utc_iso(value: datetime) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


def _floor(ns: int) -> datetime:
    """The microsecond that holds ``ns``."""
    return ATTRIBUTE_READ_FALLBACK_RETAINED_START + timedelta(microseconds=ns // 1000)


# -- values ----------------------------------------------------------------------


def _json_or_none(raw: Any) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None


def _scalar(value: Any) -> tuple[AttributeType, Any] | None:
    if isinstance(value, bool):
        return "boolean", value
    if isinstance(value, (int, float)):
        number = float(value)
        return ("number", number) if math.isfinite(number) else None
    if isinstance(value, str):
        return "string", value
    return None


def _members(value: list[Any]) -> Iterator[tuple[AttributeType, Any]]:
    """The members of a list that a filter can select. The serializer refuses
    nested lists and objects, longer texts and numbers outside 64 bits."""
    for member in value:
        if isinstance(member, str):
            if not member:
                continue
            if len(member.encode("utf-8")) > JSON_ARRAY_FILTER_MAX_STRING_UTF8_BYTES:
                continue
        elif isinstance(member, bool):
            pass
        elif isinstance(member, int):
            if not -(1 << 63) <= member <= (1 << 64) - 1:
                continue
        elif not (isinstance(member, float) and math.isfinite(member)):
            continue
        yield "array", member


def _overflow_type(key: str, value: Any, mode: JsonAttributeMode) -> str | None:
    """The type of a key that only ``attributes_extra`` holds, or None where
    ``mode`` does not offer it.

    A sender's attribute named like a column is kept there whatever its type, so
    its scalars count as typed.
    """
    scalar = _scalar(value)
    if scalar is not None:
        ours = key in COLUMNS_AMONG_ATTRIBUTES
        return scalar[0] if ours or mode in {"scalars", "all"} else None
    if isinstance(value, list) and mode in {"arrays", "structured", "all"}:
        return "array"
    if isinstance(value, dict) and mode == "structured":
        return "map"
    return "json" if mode == "all" else None


def _canonical_value(attr_type: AttributeType, value: Any) -> str:
    if attr_type == "boolean":
        return "true" if value else "false"
    if attr_type == "number":
        return json.dumps(float(value), allow_nan=False, separators=(",", ":"))
    if attr_type == "array":
        # A member keeps its JSON type: 1, 1.0, true and "1" are four options.
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    return json.dumps(str(value), ensure_ascii=False, separators=(",", ":"))


def _digest(text: str) -> str:
    return hashlib.blake2s(text.encode("utf-8"), digest_size=16).hexdigest()


def attribute_value_cursor_digest(attr_type: AttributeType, value: Any) -> str:
    return _digest(f"{attr_type}\0{_canonical_value(attr_type, value)}")


def attribute_key_cursor_digest(key: str) -> str:
    return _digest(str(key))


def attribute_key_type_cursor_digest(key: str, attr_type: AttributeType) -> str:
    """A key once per type: in a workspace a later project can hold the same key
    with another type."""
    return _digest(f"workspace-key-type\0{attr_type}\0{key}")


def _search_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _number_type(type_name: str) -> AttributeType:
    if type_name == "Bool":
        return "boolean"
    return "string" if type_name == "String" else "number"


# -- statements --------------------------------------------------------------------


class V2AttributeQueryExecutor:
    """Runs the statements of a selector. ``client`` is a ``TrajectDbClient`` or
    None for the shared reader."""

    supports_execution_cap = True

    def __init__(self, client: Any = None, *, application_read: bool = False):
        if not isinstance(application_read, bool):
            raise TypeError("Application read mode must be bool")
        self._service = TrajectDbQueryService(client)

    @property
    def client(self) -> Any:
        return self._service.client

    def execute(
        self,
        query: str,
        params: Mapping[str, Any],
        *,
        timeout_ms: int,
        settings: Mapping[str, Any] | None = None,
        retained_until: float | None = None,
        execution_cap_ms: int | None = None,
    ) -> AttributeQueryPage:
        """``settings`` is ignored: TrajectDB takes its limits from its own
        configuration, and the client ends a read at ``timeout_ms``."""
        if retained_until is not None:
            left = int((retained_until - time.monotonic()) * 1000)
            if left <= 0:
                raise ReadDeadlineExceeded("Optional metadata read has no time left")
            timeout_ms = min(timeout_ms, left)
        if execution_cap_ms is not None:
            timeout_ms = min(timeout_ms, execution_cap_ms)
        started = time.monotonic()
        result = self._service.execute(query, params, timeout_ms=max(1, timeout_ms))
        return AttributeQueryPage(
            data=result.as_dicts(), query_time_ms=(time.monotonic() - started) * 1000
        )


@dataclass(frozen=True)
class _Column:
    """A narrow column whose distinct values are read, and which of its spans."""

    sql: str
    spans: int
    rows: int
    where: tuple[str, ...] = ()
    having: tuple[str, ...] = ()
    params: Mapping[str, Any] = field(default_factory=dict)
    overflow: bool = False


@dataclass(frozen=True)
class _Place:
    """Where a walk is: older than ``end``, and inside ``[start, end)`` after the
    first ``offset`` distinct values where ``start`` is set."""

    end: datetime
    start: datetime | None = None
    offset: int = 0


class _Walk:
    """The distinct values of a column, one time segment after the other."""

    def __init__(
        self,
        selector: AttributeReadSelector,
        projects: Sequence[str],
        column: _Column,
        window_start: datetime,
        place: _Place,
    ) -> None:
        self._selector = selector
        self._projects = projects
        self._column = column
        self._window_start = window_start
        self._width: timedelta | None = None
        self._floor: datetime | None = None
        self._rows: list[dict[str, Any]] = []
        self.place = place
        self.exhausted = place.end <= window_start

    def _segment(self) -> datetime | None:
        """Where the next segment starts; None when no span is older."""
        end = self.place.end
        if self._floor is None:
            first, last, count = self._selector._spread(
                self._projects, self._column, self._window_start, end
            )
            if not count:
                return None
            self._floor = max(self._window_start, _floor(first))
            end = min(end, _floor(last) + _TICK)
            self.place = _Place(end)
            span = end - self._floor
            if self._width is None:
                self._width = max(_MIN_SEGMENT, span * min(1, self._column.spans / count))
        if end <= self._floor:
            return None
        return max(self._floor, end - self._width)

    def read(self) -> list[dict[str, Any]] | None:
        """The next values, or None at the end of the window. A segment that is
        too much for one statement is cut in half, and ``place`` keeps the cut,
        so a caller that is out of time resumes with the smaller one."""
        while not self.exhausted:
            if self.place.start is None:
                start = self._segment()
                if start is None:
                    self.exhausted = True
                    break
                self.place = _Place(self.place.end, start)
            place = self.place
            width = place.end - place.start
            try:
                self._rows = self._selector._distinct(
                    self._projects, self._column, place, speculative=width > _MIN_SEGMENT
                )
            except Exception as exc:
                if not is_read_overrun(exc) or width <= _MIN_SEGMENT:
                    raise
                self._width = max(_MIN_SEGMENT, width / 2)
                self.place = _Place(place.end, place.end - self._width)
                continue
            if self._rows:
                return self._rows
            self.consumed(0)
        return None

    def consumed(self, count: int) -> None:
        """The first ``count`` values of the last answer are done with."""
        place = self.place
        if count < len(self._rows) or len(self._rows) == self._column.rows:
            self.place = replace(place, offset=place.offset + count)
            return
        self.place = _Place(place.start)
        self.exhausted = place.start <= self._window_start


class AttributeReadSelector:
    """The attribute reads of one request.

    Each public call has ``wall_timeout_ms`` for all its statements together.

    A value that holds a URL is served only where one of its traces keeps its
    recordings, decided in ``organization`` (``value_recording_gate``). That check
    runs inside the call's wall, or, with ``recording_check_deadline``, inside
    that deadline less ``recording_check_reserve_ms``, and the wall is then moved
    on by the time the check took. ``recording_memo`` shares what was read between
    the selectors of a request. With ``recording_keys_sink`` the check reads no
    evidence: it collects the traces it would ask about, and leaves every value
    with a URL out, for a caller that reads them all at once and then asks again.

    ``json_attribute_mode`` says which keys and values of ``attributes_extra``
    count: ``none``; ``scalars``; ``arrays`` (values of lists); ``structured``
    (lists and objects, what a filter can use); or ``all`` (any key, for the eval
    mapping).
    """

    def __init__(
        self,
        executor: V2AttributeQueryExecutor | None = None,
        *,
        now: datetime | None = None,
        wall_timeout_ms: int = ATTRIBUTE_READ_WALL_TIMEOUT_MS,
        clock: Callable[[], float] = time.monotonic,
        typed_only: bool = False,
        organization: Any = None,
        json_attribute_mode: JsonAttributeMode | None = None,
        application_read: bool = True,
        retained_lookup_deadline: ReadDeadline | None = None,
        recording_check_deadline: ReadDeadline | None = None,
        recording_check_reserve_ms: int = 0,
        recording_memo: dict[Any, Any] | None = None,
        recording_keys_sink: set[tuple[str, str]] | None = None,
    ):
        if json_attribute_mode is None:
            json_attribute_mode = "none" if typed_only else "scalars"
        if json_attribute_mode not in {"none", "scalars", "arrays", "structured", "all"}:
            raise ValueError("Unsupported JSON attribute discovery mode")
        self._mode: JsonAttributeMode = json_attribute_mode
        self._executor = executor or V2AttributeQueryExecutor(
            application_read=application_read
        )
        self._clock = clock
        self._wall_seconds = max(int(wall_timeout_ms), 1) / 1000
        self._deadline: float | None = None
        self._window_end = _utc(now or datetime.now(UTC))
        self._query_count = 0
        self._most_queries: int | None = None
        self._retained_lookup_deadline = retained_lookup_deadline
        self._organization = organization
        self._check_deadline = recording_check_deadline
        self._check_reserve_ms = max(int(recording_check_reserve_ms), 0)
        self._memo: dict[Any, Any] = {} if recording_memo is None else recording_memo
        self._keys_sink = recording_keys_sink
        self._unverified = False

    @property
    def executor(self) -> V2AttributeQueryExecutor:
        return self._executor

    @property
    def recording_keys_sink(self) -> set[tuple[str, str]] | None:
        return self._keys_sink

    @property
    def query_count(self) -> int:
        return self._query_count

    @property
    def query_window_end(self) -> datetime:
        return self._window_end

    # -- one operation ---------------------------------------------------------------

    def _begin(self, *, resume: bool = False, paged: bool = False) -> None:
        if not resume or self._deadline is None:
            self._deadline = self._clock() + self._wall_seconds
            self._query_count = 0
        self._most_queries = (
            self._query_count + ATTRIBUTE_READ_MAX_QUERY_COUNT if paged else None
        )
        self._unverified = False

    def _left_ms(self) -> int:
        assert self._deadline is not None
        left = int((self._deadline - self._clock()) * 1000)
        if left < 25:
            raise ReadDeadlineExceeded("Attribute read deadline exceeded")
        return left

    def _execute(
        self, sql: str, params: Mapping[str, Any], *, timeout_ms: int | None = None
    ) -> list[dict[str, Any]]:
        left = self._left_ms()
        if self._most_queries is not None and self._query_count >= self._most_queries:
            raise ReadDeadlineExceeded("Attribute page reached its query limit")
        self._query_count += 1
        return self._executor.execute(
            sql, params, timeout_ms=min(left, timeout_ms or left), settings={}
        ).data

    @staticmethod
    def _project_ids(project_ids: Iterable[Any]) -> tuple[str, ...]:
        projects: dict[str, None] = {}
        for project_id in project_ids:
            if not project_id:
                continue
            try:
                projects[str(uuid.UUID(str(project_id)))] = None
            except ValueError as exc:
                raise IncompleteLatestStateReplay(
                    "Attribute read received an invalid project identity"
                ) from exc
        if len(projects) > ATTRIBUTE_READ_MAX_PROJECTS:
            raise IncompleteLatestStateReplay(
                "Attribute read project scope exceeds its hard cap"
            )
        return tuple(projects)

    @staticmethod
    def _scope(
        projects: Sequence[str], start: datetime, end: datetime
    ) -> tuple[str, dict[str, Any]]:
        return (
            "project_id IN {projects:Array(String)} AND is_deleted = 0 "
            "AND start_ns >= {from_ns:Int64} AND start_ns < {to_ns:Int64}",
            {"projects": list(projects), "from_ns": to_ns(start), "to_ns": to_ns(end)},
        )

    def _window(
        self,
        horizon_days: int,
        window_start: datetime | None,
        window_end: datetime | None,
    ) -> tuple[datetime, datetime]:
        if (window_start is None) != (window_end is None):
            raise ValueError("window_start and window_end must be provided together")
        if window_start is not None and window_end is not None:
            start, end = _utc(window_start), _utc(window_end)
            if start >= end:
                raise ValueError("window_start must be before window_end")
            return start, end
        if not 1 <= horizon_days <= ATTRIBUTE_READ_HORIZON_DAYS[-1]:
            raise ValueError("horizon_days must be between 1 and 365")
        return self._window_end - timedelta(days=horizon_days), self._window_end

    def _metadata(
        self,
        window: tuple[datetime, datetime],
        *,
        error_code: str | None = None,
        sampled: bool = False,
    ) -> AttributeReadMetadata:
        status: QueryStatus = "complete"
        if error_code is not None:
            status = "sampled" if sampled else "degraded"
        return AttributeReadMetadata(
            query_complete=error_code is None,
            query_status=status,
            query_error_code=error_code,
            query_window_start=window[0],
            query_window_end=window[1],
            query_count=self._query_count,
        )

    def _value_metadata(self, metadata: AttributeReadMetadata) -> AttributeReadMetadata:
        """Incomplete where a value was left out because its check failed."""
        if not self._unverified:
            return metadata
        return replace(
            metadata,
            query_complete=False,
            query_status="degraded",
            query_error_code="query_failed",
        )

    def degraded_metadata(self, error_code: str) -> AttributeReadMetadata:
        """The envelope of a read that was thrown away."""
        days = timedelta(days=ATTRIBUTE_READ_HORIZON_DAYS[-1])
        return self._metadata(
            (self._window_end - days, self._window_end), error_code=error_code
        )

    # -- grouped reads of a column ---------------------------------------------------

    def _spread(
        self, projects: Sequence[str], column: _Column, start: datetime, end: datetime
    ) -> tuple[int, int, int]:
        """The first and the last start of the column's spans, and their number."""
        scope, params = self._scope(projects, start, end)
        where = " AND ".join([scope, *column.where])
        row = self._execute(
            "SELECT min(start_ns) AS first, max(start_ns) AS last, "  # noqa: S608
            f"count() AS spans FROM spans WHERE {where}",
            {**params, **column.params},
        )[0]
        return int(row["first"] or 0), int(row["last"] or 0), int(row["spans"])

    def _distinct(
        self,
        projects: Sequence[str],
        column: _Column,
        place: _Place,
        *,
        speculative: bool = False,
        order: str = "last DESC",
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """``{v, last, n}`` of each distinct value in ``[place.start, place.end)``."""
        assert place.start is not None
        scope, params = self._scope(projects, place.start, place.end)
        where = " AND ".join([scope, *column.where])
        having = f"HAVING {' AND '.join(column.having)} " if column.having else ""
        left = self._left_ms()
        return self._execute(
            f"SELECT {column.sql} AS v, max(start_ns) AS last, "  # noqa: S608
            f"count() AS n FROM spans WHERE {where} GROUP BY v {having}"
            f"ORDER BY {order}, toTypeName(v), toString(v) "
            "LIMIT {rows:UInt32} OFFSET {skip:UInt64}",
            {
                **params,
                **column.params,
                "rows": limit or column.rows,
                "skip": place.offset,
            },
            timeout_ms=int(left * _SPECULATIVE_SHARE) if speculative else left,
        )

    @staticmethod
    def typed_column(
        key: str, search: str = "", attribute_type: str | None = None
    ) -> _Column | None:
        """The scalar values under ``key``; None where that name is a column of
        the server and not an attribute."""
        if attribute_type in {"array", "map", "json"}:
            return None
        if not held_as_attribute(key):
            return None
        where = [f"{_VALUE} IS NOT NULL"]
        params: dict[str, Any] = {
            "attribute_key": key,
            "longest": TYPED_STRING_SUGGESTION_MAX_UTF8_BYTES,
        }
        if search:
            where.append(f"{_VALUE} ILIKE {{needle:String}}")
            params["needle"] = contains_pattern(search)
        having = ["toString(v) != ''", "length(toString(v)) <= {longest:UInt32}"]
        if attribute_type == "string":
            having.append("toTypeName(v) = 'String'")
        elif attribute_type == "boolean":
            having.append("toTypeName(v) = 'Bool'")
        elif attribute_type == "number":
            having.append("toTypeName(v) NOT IN ('String', 'Bool')")
        return _Column(
            _VALUE, _TYPED_SPANS, _TYPED_ROWS, tuple(where), tuple(having), params
        )

    @staticmethod
    def _names_column() -> _Column:
        """The names of each span's attributes, as one list."""
        return _Column(_NAMES, _NAMED_SPANS, _NAMED_ROWS)

    @staticmethod
    def overflow_column(key: str | None = None) -> _Column:
        """Every distinct ``attributes_extra``, or those that name ``key``.

        The writer stores the key as it is; a migrated text may hold it escaped,
        so only a plain key narrows the read.
        """
        where, params = [f"{_OVERFLOW} IS NOT NULL", f"{_OVERFLOW} != '{{}}'"], {}
        if key is not None and key.isascii() and json.dumps(key) == f'"{key}"':
            where.append(f"{_OVERFLOW} LIKE {{named:String}}")
            params["named"] = contains_pattern(f'"{key}"')
        return _Column(
            _OVERFLOW,
            _OVERFLOW_SPANS,
            _OVERFLOW_ROWS,
            tuple(where),
            params=params,
            overflow=True,
        )

    # -- values ----------------------------------------------------------------------

    def _offers(
        self, column: _Column, key: str, raw: Any
    ) -> list[tuple[AttributeType, Any]]:
        """The options one stored value gives."""
        if column.overflow:
            stored = _json_or_none(raw)
            if not isinstance(stored, dict) or key not in stored:
                return []
            value = stored_attribute_value(stored[key], key=key)
            if isinstance(value, list):
                return (
                    list(_members(value))
                    if self._mode in {"arrays", "structured", "all"}
                    else []
                )
            scalar = _scalar(value)
            if scalar is None or _overflow_type(key, value, self._mode) is None:
                return []
        else:
            scalar = _scalar(raw)
            if scalar is None:
                return []
            if scalar[0] == "string":
                if key == "environment" and raw == "default":
                    return []
                scalar = _scalar(stored_attribute_value(raw, key=key))
        if scalar is None or scalar[1] == "":
            return []
        if (
            scalar[0] == "string"
            and len(scalar[1].encode("utf-8", "replace"))
            > TYPED_STRING_SUGGESTION_MAX_UTF8_BYTES
        ):
            return []
        return [scalar]

    def _withheld(
        self,
        projects: Sequence[str],
        column: _Column,
        key: str,
        raws: Iterable[Any],
        window: tuple[datetime, datetime],
    ) -> frozenset[Any]:
        """Which of these stored values may not be shown: they hold a URL and no
        trace that holds them keeps its recordings."""
        held: dict[str, Any] = {}
        for raw in raws:
            value = raw
            if column.overflow:
                stored = _json_or_none(raw)
                value = stored.get(key) if isinstance(stored, dict) else None
            if isinstance(raw, str) and value_holds_a_url(value):
                held[raw] = value
        if not held:
            return frozenset()
        verdicts = None
        started = self._clock()
        try:
            left = (
                self._left_ms()
                if self._check_deadline is None
                else self._check_deadline.remaining_ms() - self._check_reserve_ms
            )
            if left < 25:
                raise ReadDeadlineExceeded("Attribute read deadline exceeded")
            verdicts = decide_url_values(
                list(held),
                project_ids=projects,
                value_sql=_OVERFLOW if column.overflow else "attributes[{sv_key:String}]",
                attribute_key=key,
                window_start=window[0],
                window_end=window[1],
                organization=self._organization,
                deadline=ReadDeadline.start(left),
                memo=self._memo,
                value_to_attribute=held,
                keys_sink=self._keys_sink,
            )
        except ReadDeadlineExceeded:
            logger.warning("attribute_value_recording_verdict_unavailable")
        finally:
            self._credit(started)
        if verdicts is None or verdicts.errored:
            self._unverified = True
        served = verdicts.served if verdicts is not None else frozenset()
        return frozenset(held) - served

    def _credit(self, started: float) -> None:
        """Give the call back the time a check took on the caller's own deadline,
        never past what is left of that."""
        check = self._check_deadline
        if check is None or self._deadline is None:
            return
        now = self._clock()
        left_ms = check.total_ms - check.elapsed_ms() - self._check_reserve_ms
        self._deadline = max(
            self._deadline,
            min(self._deadline + max(now - started, 0.0), now + left_ms / 1000),
        )

    def read_values(
        self,
        project_ids: Iterable[Any],
        key: str,
        *,
        search: str | None = None,
        max_values: int = ATTRIBUTE_READ_MAX_VALUES,
        horizon_days: int = 365,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> AttributeValueRead:
        """The most frequent values of a key, with the number of their spans.

        Complete unless there are more than ``max_values``, or the time ran out:
        then what was found is returned as a sample.
        """
        self._begin()
        projects = self._project_ids(project_ids)
        key = validate_value_attribute_key(key)
        needle = validate_attribute_search(search or "")
        max_values = min(max(int(max_values), 1), ATTRIBUTE_READ_MAX_VALUES)
        window = self._window(horizon_days, window_start, window_end)
        if not projects:
            return AttributeValueRead((), self._metadata(window))

        counts: Counter[tuple[AttributeType, str]] = Counter()
        values: dict[tuple[AttributeType, str], Any] = {}
        truncated = False

        def add(column: _Column, rows: list[dict[str, Any]]) -> None:
            hidden = self._withheld(
                projects, column, key, [row["v"] for row in rows], window
            )
            for row in rows:
                if isinstance(row["v"], str) and row["v"] in hidden:
                    continue
                # A member counts once for a span, however often the list has it.
                offered = {}
                for attr_type, value in self._offers(column, key, row["v"]):
                    if needle.casefold() in _search_text(value).casefold():
                        offered[(attr_type, _canonical_value(attr_type, value))] = value
                for name, value in offered.items():
                    counts[name] += int(row["n"])
                    values.setdefault(name, value)

        def walk(column: _Column) -> bool:
            """Add the column's values, newest first; whether that was all."""
            walked = _Walk(self, projects, column, window[0], _Place(window[1]))
            while (rows := walked.read()) is not None:
                add(column, rows)
                walked.consumed(len(rows))
                if len(counts) > max_values:
                    return False
            return True

        try:
            typed = self.typed_column(key, needle)
            if typed is not None:
                try:
                    rows = self._distinct(
                        projects,
                        typed,
                        _Place(window[1], window[0]),
                        speculative=True,
                        order="n DESC",
                        limit=max_values + 1,
                    )
                except Exception as exc:
                    if not is_read_overrun(exc):
                        raise
                    truncated = not walk(typed)
                else:
                    truncated = len(rows) > max_values
                    add(typed, rows)
            if self._mode != "none" or key in COLUMNS_AMONG_ATTRIBUTES:
                truncated = not walk(self.overflow_column(key)) or truncated
        except Exception as exc:
            if not is_read_overrun(exc) or not counts:
                raise
            truncated = True
        ordered = sorted(
            counts,
            key=lambda name: (
                -counts[name],
                _search_text(values[name]).casefold(),
                _search_text(values[name]),
                _TYPE_PRIORITY[name[0]],
            ),
        )
        truncated = truncated or len(ordered) > max_values
        return AttributeValueRead(
            tuple(
                AttributeValueRow(values[name], name[0], counts[name])
                for name in ordered[:max_values]
            ),
            self._value_metadata(
                self._metadata(
                    window,
                    error_code="sample_limit" if truncated else None,
                    sampled=truncated,
                )
            ),
        )

    def read_detail(
        self, project_ids: Iterable[Any], key: str, *, horizon_days: int = 365
    ) -> AttributeDetailRead:
        """The values of a key's most frequent type."""
        read = self.read_values(project_ids, key, horizon_days=horizon_days)
        totals: Counter[AttributeType] = Counter()
        for row in read.rows:
            totals[row.type] += row.count
        if not totals:
            return AttributeDetailRead(None, (), read.metadata)
        dominant = min(totals, key=lambda item: (-totals[item], _TYPE_PRIORITY[item]))
        return AttributeDetailRead(
            dominant,
            tuple(row for row in read.rows if row.type == dominant),
            read.metadata,
        )

    # -- cursor pages ------------------------------------------------------------------

    @staticmethod
    def _cursor_window(
        window_start: datetime,
        window_end: datetime,
        segment_end: datetime | None,
        segment_start: datetime | None,
    ) -> tuple[datetime, datetime, _Place]:
        start, end = _utc(window_start), _utc(window_end)
        place_end = _utc(segment_end or end)
        place_start = None if segment_start is None else _utc(segment_start)
        if start >= end or not start <= place_end <= end:
            raise ValueError("invalid attribute cursor window")
        if place_start is not None and not start <= place_start < place_end:
            raise ValueError("invalid attribute segment cursor")
        return start, end, _Place(place_end, place_start)

    @staticmethod
    def _marked(
        identity: PhysicalSpanIdentity | None, mark: str, projects: Sequence[str]
    ) -> str | None:
        """What a mark of ours carries. A cursor from before the move to TrajectDB
        names a span instead; its reader is told to start again."""
        if identity is None:
            return None
        if identity[0] not in projects or identity[1] != mark:
            raise ListCursorError("cursor_expired", "Restart from the first page.")
        return identity[2]

    def read_value_cursor_page(
        self,
        project_ids: Iterable[Any],
        key: str,
        *,
        page_size: int,
        window_start: datetime,
        window_end: datetime,
        segment_end: datetime | None = None,
        segment_start: datetime | None = None,
        before_identity: PhysicalSpanIdentity | None = None,
        resume_identity: PhysicalSpanIdentity | None = None,
        resume_member_offset: int = 0,
        seen_value_digests: Iterable[str] = (),
        seen_value_contains: Callable[[str], bool] | None = None,
        seen_value_count: int | None = None,
        search: str | None = None,
        attribute_type: AttributeType | None = None,
        continue_operation: bool = False,
    ) -> AttributeValueCursorPageRead:
        """The next values of a key that no earlier page showed.

        A page can be empty and still have more: the time ran out before a new
        value was found, and its cursor resumes there.
        """
        self._begin(resume=continue_operation, paged=True)
        projects = self._project_ids(project_ids)
        key = validate_value_attribute_key(key)
        needle = validate_attribute_search(search or "")
        if not 1 <= int(page_size) <= ATTRIBUTE_VALUE_CURSOR_MAX_PAGE_SIZE:
            raise ValueError("attribute-value page_size is out of range")
        if attribute_type is not None and attribute_type not in _TYPE_PRIORITY:
            raise ValueError("unsupported attribute type")
        start, end, place = self._cursor_window(
            window_start, window_end, segment_end, segment_start
        )
        if int(resume_member_offset) < 0:
            raise ValueError("invalid attribute cursor checkpoint")
        if before_identity is not None:
            raise ListCursorError("cursor_expired", "Restart from the first page.")
        place = replace(place, offset=int(resume_member_offset))
        seen = _Seen(seen_value_digests, seen_value_contains, seen_value_count)
        in_overflow = self._marked(resume_identity, _OVERFLOW_MARK, projects) is not None
        if not projects:
            return AttributeValueCursorPageRead(
                (), self._metadata((start, end)), False, start, None, None, 0, seen.before
            )

        columns: list[_Column] = []
        typed = self.typed_column(key, needle, attribute_type)
        if typed is not None and not in_overflow:
            columns.append(typed)
        if self._mode != "none" or key in COLUMNS_AMONG_ATTRIBUTES:
            columns.append(self.overflow_column(key))
        first = (in_overflow, place)
        rows: list[AttributeValueRow] = []
        has_more = False
        for number, column in enumerate(columns):
            if number:
                place = _Place(end)
            in_overflow = column.overflow
            walk = _Walk(self, projects, column, start, place)
            try:
                while len(rows) < page_size and (found := walk.read()) is not None:
                    walk.consumed(
                        self._take(
                            rows, seen, found, projects, column, key,
                            (start, end), needle, attribute_type, page_size,
                        )
                    )  # fmt: skip
            except Exception as exc:
                # Out of time: what is found, and where to go on, is the page.
                if not is_read_overrun(exc) or (
                    not rows and (in_overflow, walk.place) == first
                ):
                    raise
                place, has_more = walk.place, True
                break
            place = walk.place
            if not walk.exhausted:
                has_more = True
                break
            if len(rows) >= page_size and number + 1 < len(columns):
                place, in_overflow, has_more = _Place(end), True, True
                break
        mark = (projects[0], _OVERFLOW_MARK, "", start)
        return AttributeValueCursorPageRead(
            tuple(rows),
            self._value_metadata(self._metadata((start, end))),
            has_more,
            place.end if has_more else start,
            None,
            mark if has_more and in_overflow else None,
            place.offset if has_more else 0,
            seen.after(),
            "continuation" if has_more else "exhausted",
            place.start if has_more else None,
            tuple(seen.added),
            seen.count,
        )

    def _take(
        self,
        rows: list[AttributeValueRow],
        seen: _Seen,
        found: list[dict[str, Any]],
        projects: Sequence[str],
        column: _Column,
        key: str,
        window: tuple[datetime, datetime],
        needle: str,
        attribute_type: str | None,
        page_size: int,
    ) -> int:
        """Move new options from ``found`` to ``rows``. Returns how many stored
        values are done with; one whose list did not fit is read again."""
        fresh: list[tuple[Any, list[tuple[AttributeType, Any]]]] = []
        for row in found:
            offers = [
                (attr_type, value)
                for attr_type, value in self._offers(column, key, row["v"])
                if attribute_type in (None, attr_type)
                and needle.casefold() in _search_text(value).casefold()
                and not seen.has(attribute_value_cursor_digest(attr_type, value))
            ]
            fresh.append((row, offers))
        hidden = self._withheld(
            projects, column, key, [row["v"] for row, offers in fresh if offers], window
        )
        for done, (row, offers) in enumerate(fresh):
            if isinstance(row["v"], str) and row["v"] in hidden:
                continue
            for attr_type, value in offers:
                digest = attribute_value_cursor_digest(attr_type, value)
                if seen.has(digest):
                    continue
                if len(rows) >= page_size:
                    return done
                seen.add(digest)
                rows.append(AttributeValueRow(value, attr_type, int(row["n"])))
        return len(found)

    # -- keys --------------------------------------------------------------------------

    def _key_count(
        self, projects: Sequence[str], key: str, window: tuple[datetime, datetime]
    ) -> int:
        """How many spans hold a scalar under ``key``."""
        column = self.typed_column(key)
        if column is None or key in COLUMNS_AMONG_ATTRIBUTES:
            return 0
        return self._spread(projects, column, *window)[2]

    def _key_types(
        self, projects: Sequence[str], keys: Sequence[str], window: tuple[datetime, datetime]
    ) -> dict[str, tuple[AttributeType, ...]]:
        """The types of each key among a few of its spans, the most frequent
        first."""
        found: dict[str, Counter[AttributeType]] = {key: Counter() for key in keys}
        for batch in batches(list(keys), _MAX_BRANCHES):
            scope, params = self._scope(projects, *window)
            branches = []
            for number, key in enumerate(batch):
                params[f"key_{number}"] = key
                value = f"attributes[{{key_{number}:String}}]"
                branches.append(
                    f"SELECT k, t FROM (SELECT {number} AS k, "  # noqa: S608
                    f"toTypeName({value}) AS t FROM spans WHERE {scope} "
                    f"AND {value} IS NOT NULL LIMIT {_TYPE_SAMPLE})"
                )
            for row in self._execute(" UNION ALL ".join(branches), params):
                found[batch[int(row["k"])]][_number_type(row["t"])] += 1
        return {
            key: tuple(
                sorted(types, key=lambda name: (-types[name], _TYPE_PRIORITY[name]))
            )
            or ("string",)
            for key, types in found.items()
        }

    def types_of(
        self, project_ids: Iterable[Any], keys: Sequence[str]
    ) -> dict[str, tuple[AttributeType, ...]]:
        """The types of these keys at any time, the most frequent first."""
        self._begin()
        window = (
            ATTRIBUTE_READ_FALLBACK_RETAINED_START,
            self._window_end + timedelta(days=1),
        )
        return self._key_types(self._project_ids(project_ids), keys, window)

    def _all_types(
        self, projects: Sequence[str], key: str, window: tuple[datetime, datetime]
    ) -> tuple[AttributeType, ...]:
        """Every type a key has, by all its values."""
        scope, params = self._scope(projects, *window)
        try:
            rows = self._execute(
                "SELECT toTypeName(v) AS t, sum(n) AS spans FROM ("  # noqa: S608
                f"SELECT {_VALUE} AS v, count() AS n FROM spans WHERE {scope} "
                f"AND {_VALUE} IS NOT NULL GROUP BY v) GROUP BY t",
                {**params, "attribute_key": key},
                timeout_ms=int(self._left_ms() * _SPECULATIVE_SHARE),
            )
        except Exception as exc:
            if not is_read_overrun(exc):
                raise
            return self._key_types(projects, [key], window)[key]
        totals: Counter[AttributeType] = Counter()
        for row in rows:
            totals[_number_type(row["t"])] += int(row["spans"])
        return tuple(
            sorted(totals, key=lambda name: (-totals[name], _TYPE_PRIORITY[name]))
        )

    @staticmethod
    def _names(row: Mapping[str, Any]) -> list[str]:
        """The attributes of a sender among the names of a span."""
        return [
            str(name)
            for name in row["v"] or ()
            if name and name not in COLUMNS_AMONG_ATTRIBUTES
        ]

    def _overflow_keys(self, raw: Any, exact_key: str | None) -> dict[str, AttributeType]:
        stored = _json_or_none(raw)
        if not isinstance(stored, dict):
            return {}
        names = stored if exact_key is None else [exact_key] if exact_key in stored else []
        return {
            name: found
            for name in names
            if name and (found := _overflow_type(name, stored[name], self._mode))
        }

    def discover_keys(
        self,
        project_ids: Iterable[Any],
        *,
        exact_key: str | None = None,
        horizon_days: int = 365,
        max_keys: int = ATTRIBUTE_READ_MAX_KEYS,
        order_by_count_desc: bool = False,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> AttributeKeyRead:
        """The keys of the projects with the number of spans that hold each.

        Complete unless there are more than ``max_keys``, or the time ran out:
        then what was found is returned as a sample.
        """
        self._begin()
        projects = self._project_ids(project_ids)
        if exact_key is not None:
            exact_key = validate_attribute_key(exact_key)
        max_keys = min(max(int(max_keys), 1), ATTRIBUTE_READ_MAX_KEYS)
        window = self._window(horizon_days, window_start, window_end)
        if not projects:
            return AttributeKeyRead((), self._metadata(window))

        counts: Counter[str] = Counter()
        types: dict[str, tuple[AttributeType, ...]] = {}
        overflow: dict[str, Counter[AttributeType]] = {}
        truncated = False
        try:
            if exact_key is not None:
                if held := self._key_count(projects, exact_key, window):
                    counts[exact_key] = held
            else:
                names = _Walk(
                    self, projects, self._names_column(), window[0], _Place(window[1])
                )
                try:
                    while (found := names.read()) is not None:
                        for row in found:
                            for name in self._names(row):
                                counts[name] += int(row["n"])
                        names.consumed(len(found))
                        if self._left_ms() < _TYPES_SHARE * self._wall_seconds * 1000:
                            truncated = not names.exhausted
                            break
                except Exception as exc:
                    if not is_read_overrun(exc) or not counts:
                        raise
                    truncated = True
            types = self._key_types(projects, sorted(counts), window)
            if self._mode != "none" and not truncated and not (exact_key and counts):
                walk = _Walk(
                    self,
                    projects,
                    self.overflow_column(exact_key),
                    window[0],
                    _Place(window[1]),
                )
                while (found := walk.read()) is not None:
                    for row in found:
                        for name, attr_type in self._overflow_keys(
                            row["v"], exact_key
                        ).items():
                            if name not in types:
                                overflow.setdefault(name, Counter())[attr_type] += int(
                                    row["n"]
                                )
                    walk.consumed(len(found))
                    if exact_key and overflow:
                        break
        except Exception as exc:
            if not is_read_overrun(exc) or not (counts or overflow):
                raise
            truncated = True
        for name, seen in overflow.items():
            counts[name] = seen.total()
            types[name] = tuple(
                sorted(seen, key=lambda item: (-seen[item], _TYPE_PRIORITY[item]))
            )
        rows = [
            AttributeKeyRow(
                name,
                types.get(name, ("string",))[0],
                count,
                tuple(
                    sorted(types.get(name, ("string",)), key=_TYPE_PRIORITY.__getitem__)
                ),
            )
            for name, count in counts.items()
        ]
        rows.sort(key=lambda row: (row.key.casefold(), row.key))
        if order_by_count_desc:
            rows.sort(key=lambda row: -row.count)
        truncated = truncated or len(rows) > max_keys
        return AttributeKeyRead(
            tuple(rows[:max_keys]),
            self._metadata(
                window,
                error_code="sample_limit" if truncated else None,
                sampled=truncated,
            ),
        )

    def read_key_cursor_page(
        self,
        project_ids: Iterable[Any],
        *,
        page_size: int,
        window_start: datetime,
        window_end: datetime,
        segment_end: datetime | None = None,
        segment_start: datetime | None = None,
        before_identity: PhysicalSpanIdentity | None = None,
        resume_identity: PhysicalSpanIdentity | None = None,
        resume_key_offset: int = 0,
        seen_key_digests: Iterable[str] = (),
        seen_key_contains: Callable[[str], bool] | None = None,
        seen_key_count: int | None = None,
        exact_key: str | None = None,
        dedupe_by_type: bool = False,
        exhaustive_exact_types: bool = False,
        continue_operation: bool = False,
    ) -> AttributeKeyCursorPageRead:
        """The next keys that no earlier page showed.

        ``dedupe_by_type`` shows a key again for each new type of it.
        ``exact_key`` answers for that key alone and ends at the first type found,
        or with ``exhaustive_exact_types`` at the last.
        """
        self._begin(resume=continue_operation, paged=True)
        projects = self._project_ids(project_ids)
        if exact_key is not None:
            exact_key = validate_attribute_key(exact_key)
        if exhaustive_exact_types and (exact_key is None or not dedupe_by_type):
            raise ValueError(
                "exhaustive exact types require an exact key and type-aware dedupe"
            )
        if not 1 <= int(page_size) <= ATTRIBUTE_KEY_CURSOR_MAX_PAGE_SIZE:
            raise ValueError("attribute-key page_size is out of range")
        start, end, place = self._cursor_window(
            window_start, window_end, segment_end, segment_start
        )
        if before_identity is not None and resume_identity is not None:
            raise ValueError("attribute-key cursor checkpoints are mutually exclusive")
        if int(resume_key_offset) < 0:
            raise ValueError("invalid attribute cursor checkpoint")
        place = replace(place, offset=int(resume_key_offset))
        self._marked(before_identity, _NAMES_MARK, projects)
        in_overflow = self._marked(resume_identity, _OVERFLOW_MARK, projects) is not None
        seen = _Seen(seen_key_digests, seen_key_contains, seen_key_count)
        window = (start, end)
        rows: dict[str, AttributeKeyRow] = {}

        def add(name: str, found: Iterable[AttributeType], count: int) -> bool:
            """Whether the key is done with: shown now or before."""
            new = {}
            for attr_type in found:
                digest = (
                    attribute_key_type_cursor_digest(name, attr_type)
                    if dedupe_by_type
                    else attribute_key_cursor_digest(name)
                )
                if not seen.has(digest):
                    new[attr_type] = digest
            if not new:
                return True
            prior = rows.get(name)
            if prior is None and len(rows) >= page_size:
                return False
            known = (*new, *(prior.types if prior else ()))
            ordered = tuple(sorted(set(known), key=_TYPE_PRIORITY.__getitem__))
            for digest in dict.fromkeys(new.values()):
                seen.add(digest)
            dominant = prior.type if prior else next(iter(new))
            total = count + (prior.count if prior else 0)
            rows[name] = AttributeKeyRow(name, dominant, total, ordered)
            return True

        def is_new(name: str, attr_type: AttributeType | None = None) -> bool:
            """Whether the key was not shown yet; without a type, whether it can be
            new at all."""
            if not dedupe_by_type:
                return not seen.has(attribute_key_cursor_digest(name))
            return attr_type is None or not seen.has(
                attribute_key_type_cursor_digest(name, attr_type)
            )

        def page(next_place: _Place | None = None) -> AttributeKeyCursorPageRead:
            """What was found, and where the next page goes on, if it does."""
            more = next_place is not None
            mark = None
            if more:
                stage = _OVERFLOW_MARK if in_overflow else _NAMES_MARK
                mark = (projects[0], stage, "", start)
            return AttributeKeyCursorPageRead(
                tuple(rows.values()),
                self._metadata(window),
                more,
                "continuation" if more else "exhausted",
                next_place.end if next_place else start,
                None if in_overflow else mark,
                mark if in_overflow else None,
                next_place.offset if next_place else 0,
                seen.after(),
                next_place.start if next_place else None,
                tuple(seen.added),
                seen.count,
            )

        if not projects:
            return page()
        overflow = self.overflow_column(exact_key) if self._mode != "none" else None
        first = (in_overflow, place)
        if not in_overflow and exact_key is not None:
            if held := self._key_count(projects, exact_key, window):
                found = (
                    self._all_types(projects, exact_key, window)
                    if exhaustive_exact_types
                    else self._key_types(projects, [exact_key], window)[exact_key]
                )
                add(exact_key, found, held)
                if not exhaustive_exact_types:
                    return page()
        elif not in_overflow:
            walk = _Walk(self, projects, self._names_column(), start, place)
            try:
                while (listed := walk.read()) is not None:
                    room = page_size - len(rows)
                    # One more than fits says that there is another page.
                    fresh: dict[str, None] = {}
                    for row in listed:
                        fresh.update(dict.fromkeys(filter(is_new, self._names(row))))
                    asked = list(fresh)
                    if not dedupe_by_type:
                        asked = asked[: room + 1]
                    types = self._key_types(projects, asked, window) if asked else {}
                    for done, row in enumerate(listed):
                        for name in self._names(row):
                            if name in types and not add(name, types[name], int(row["n"])):
                                walk.consumed(done)
                                return page(walk.place)
                    walk.consumed(len(listed))
            except Exception as exc:
                if not is_read_overrun(exc) or (
                    not rows and (in_overflow, walk.place) == first
                ):
                    raise
                return page(walk.place)
        if overflow is None:
            return page()
        if not in_overflow:
            in_overflow, place = True, _Place(end)
        walk = _Walk(self, projects, overflow, start, place)
        try:
            while (listed := walk.read()) is not None:
                for done, row in enumerate(listed):
                    names = {
                        name: attr_type
                        for name, attr_type in self._overflow_keys(
                            row["v"], exact_key
                        ).items()
                        if exact_key is not None or is_new(name, attr_type)
                    }
                    for name, attr_type in names.items():
                        if not add(name, (attr_type,), int(row["n"])):
                            walk.consumed(done)
                            return page(walk.place)
                    if names and exact_key is not None and not exhaustive_exact_types:
                        return page()
                walk.consumed(len(listed))
        except Exception as exc:
            if not is_read_overrun(exc) or (
                not rows and (in_overflow, walk.place) == first
            ):
                raise
            return page(walk.place)
        return page()

    # -- window and shape of a project -------------------------------------------------

    def retained_window_start(
        self, project_ids: Iterable[Any], *, window_end: datetime
    ) -> datetime | None:
        """When the oldest span of the projects before ``window_end`` began, None
        without one. The start of 1970 where that cannot be read in time: a cursor
        then only walks further than it has to."""
        self._begin()
        projects = self._project_ids(project_ids)
        if not projects:
            return None
        end = _utc(window_end)
        scope, params = self._scope(projects, ATTRIBUTE_READ_FALLBACK_RETAINED_START, end)
        limit = ATTRIBUTE_READ_METADATA_TIMEOUT_MS
        try:
            if self._retained_lookup_deadline is not None:
                limit = self._retained_lookup_deadline.remaining_ms(limit)
            row = self._execute(
                "SELECT min(start_ns) AS first, count() AS spans "  # noqa: S608
                f"FROM spans WHERE {scope}",
                params,
                timeout_ms=limit,
            )[0]
        except Exception as exc:
            if not is_read_overrun(exc):
                raise
            logger.warning(
                "attribute_retained_window_metadata_budget_exceeded",
                error_class=type(exc).__name__,
            )
            return ATTRIBUTE_READ_FALLBACK_RETAINED_START
        return _floor(int(row["first"])) if int(row["spans"]) else None

    def sample_cardinality(
        self,
        project_ids: Iterable[Any],
        *,
        horizon_days: int = 30,
        ensure_session_sample: bool = True,
    ) -> AttributeCardinalityRead:
        """The most spans of a trace and the most traces of a session, each at
        most ``ATTRIBUTE_READ_MAX_CARDINALITY``. A horizon that is too much for
        one statement is cut to its last week, day and six hours."""
        self._begin()
        projects = self._project_ids(project_ids)
        window = self._window(horizon_days, None, None)
        if not projects:
            return AttributeCardinalityRead(0, 0, self._metadata(window))
        groups = {"trace": ("trace_id", "count()", "1 = 1")}
        if ensure_session_sample:
            groups["session"] = (
                "session_id",
                "uniqExact(trace_id)",
                f"session_id IS NOT NULL AND session_id NOT IN ('', '{NIL_UUID}')",
            )
        widths = [window[1] - window[0]]
        for shorter in (timedelta(days=7), timedelta(days=1), timedelta(hours=6)):
            if shorter < widths[-1]:
                widths.append(shorter)
        found = {"session": 0}
        covered = window
        for name, (column, counted, where) in groups.items():
            for width in widths:
                part = (window[1] - width, window[1])
                scope, params = self._scope(projects, *part)
                left = self._left_ms()
                last = width == widths[-1]
                try:
                    row = self._execute(
                        "SELECT max(n) AS most FROM ("  # noqa: S608
                        f"SELECT {counted} AS n FROM spans WHERE {scope} AND {where} "
                        f"GROUP BY project_id, {column})",
                        params,
                        timeout_ms=left if last else int(left * _SPECULATIVE_SHARE),
                    )
                except Exception as exc:
                    if last or not is_read_overrun(exc):
                        raise
                    continue
                found[name] = int((row[0]["most"] if row else 0) or 0)
                covered = max(covered, part)
                break
        sampled = covered != window or max(found.values()) > ATTRIBUTE_READ_MAX_CARDINALITY
        return AttributeCardinalityRead(
            min(found["trace"], ATTRIBUTE_READ_MAX_CARDINALITY),
            min(found["session"], ATTRIBUTE_READ_MAX_CARDINALITY),
            self._metadata(
                covered, error_code="sample_limit" if sampled else None, sampled=sampled
            ),
        )


class _Seen:
    """What earlier pages and this one showed, by digest."""

    def __init__(
        self,
        digests: Iterable[str],
        contains: Callable[[str], bool] | None,
        count: int | None,
    ) -> None:
        self.before = tuple(dict.fromkeys(str(digest) for digest in digests))
        if any(
            len(digest) != 32 or not set(digest) <= set("0123456789abcdef")
            for digest in self.before
        ):
            raise ValueError("invalid attribute cursor seen state")
        self._known = set(self.before)
        self._contains = contains
        self._earlier = len(self.before) if count is None else int(count)
        if self._earlier < len(self.before):
            raise ValueError("invalid attribute cursor seen state")
        self.added: list[str] = []

    @property
    def count(self) -> int:
        return self._earlier + len(self.added)

    def has(self, digest: str) -> bool:
        return digest in self._known or (
            self._contains is not None and self._contains(digest)
        )

    def add(self, digest: str) -> None:
        self._known.add(digest)
        self.added.append(digest)

    def after(self) -> tuple[str, ...]:
        """All digests, or only the new ones where the earlier ones are kept
        elsewhere."""
        if self._earlier == len(self.before):
            return (*self.before, *self.added)
        return tuple(self.added)


def merge_read_metadata(*metadata: AttributeReadMetadata) -> AttributeReadMetadata:
    """The metadata of several reads that make one answer: as good as the worst."""
    if not metadata:
        raise ValueError("At least one metadata value is required")
    complete = all(item.query_complete for item in metadata)
    degraded = next((item for item in metadata if item.query_status == "degraded"), None)
    sampled = any(item.query_status == "sampled" for item in metadata)
    status: QueryStatus = "complete"
    if not complete:
        status = "sampled" if degraded is None and sampled else "degraded"
    return AttributeReadMetadata(
        query_complete=complete,
        query_status=status,
        query_error_code=(
            degraded.query_error_code
            if degraded is not None
            else next((m.query_error_code for m in metadata if m.query_error_code), None)
        ),
        query_window_start=min(item.query_window_start for item in metadata),
        query_window_end=max(item.query_window_end for item in metadata),
        query_count=sum(item.query_count for item in metadata),
    )


__all__ = [
    "ATTRIBUTE_KEY_CURSOR_MAX_PAGE_SIZE",
    "ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS",
    "ATTRIBUTE_READ_EXPLICIT_SEGMENT",
    "ATTRIBUTE_READ_HORIZON_DAYS",
    "ATTRIBUTE_READ_MAX_PROJECTS",
    "ATTRIBUTE_READ_METADATA_TIMEOUT_MS",
    "ATTRIBUTE_VALUE_CURSOR_MAX_PAGE_SIZE",
    "AttributeCardinalityRead",
    "AttributeKeyCursorPageRead",
    "AttributeKeyInventory",
    "AttributeKeyRead",
    "AttributeKeyRow",
    "AttributeQueryPage",
    "AttributeReadMetadata",
    "AttributeReadSelector",
    "AttributeValueCursorPageRead",
    "AttributeValueRead",
    "AttributeValueRow",
    "IncompleteLatestStateReplay",
    "InvalidAttributeKey",
    "InvalidAttributeSearch",
    "ReservedAttributeKey",
    "V2AttributeQueryExecutor",
    "attribute_key_cursor_digest",
    "attribute_key_type_cursor_digest",
    "attribute_value_cursor_digest",
    "contains_pattern",
    "held_as_attribute",
    "merge_read_metadata",
    "validate_attribute_key",
    "validate_attribute_search",
    "validate_value_attribute_key",
]
