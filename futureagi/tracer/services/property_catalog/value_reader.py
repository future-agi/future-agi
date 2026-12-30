"""Typed value suggestions from the observed value index.

A suggestion that holds a URL is decided when its page is read, by the traces of
the page's projects whose live spans hold it
(``trajectdb.value_recording_gate``): it is served where one of them keeps its
recordings. One that every trace withholds, or that no live span holds, is left
out. One that could not be checked is left out too, and the page is reported
incomplete (``PropertyCatalogValuePage.complete``).

One read checks at most ``PROPERTY_CATALOG_URL_VALUES_PER_READ`` such values: a
page holding more ends before the next one. A cursor resumes after the last value
served, so what was examined after it is examined again. Where a read serves
nothing, its cursor resumes after the last value examined, held by its fingerprint
alone: an empty page with ``has_more`` still moves on, and no cursor marks a value
that was left out or carries any of its text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded
from tracer.services.trajectdb.span_reader import from_ns
from tracer.services.trajectdb.value_recording_gate import (
    decide_url_values,
    value_holds_a_url,
)
from tracer.utils.property_registry import (
    parse_property_registry_id,
    validate_property_source_binding,
)
from tracer.utils.skill_files_read import (
    RESERVED_KEY_MESSAGE,
    reserved_value_key,
    stored_attribute_value,
)

from .attribute_catalog_codec import (
    MAX_ARRAY_STRING_VALUE_BYTES,
    MAX_CANONICAL_VALUE_BYTES,
    MAX_FOLDED_VALUE_BYTES,
    MAX_STRING_VALUE_BYTES,
    encode_catalog_scalar,
)
from .codec import like_contains_pattern, stable_property_id
from .cursor import validate_page_size, validate_scope
from .live_values import IndexedValue, span_column, values_without_a_live_span
from .reader import (
    SCOPE_SQL,
    ObservedRead,
    PropertyCatalogUnavailable,
    observed_table,
)
from .runtime_limits import RUNTIME_LIMITS
from .source_adapters import system_property_value_adapter
from .value_cursor import (
    decode_property_catalog_value_cursor,
    encode_property_catalog_value_cursor,
    normalize_property_catalog_value_query,
)

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import EvidenceExecute

logger = structlog.get_logger(__name__)

PROPERTY_CATALOG_VALUE_ADAPTER = "span_attribute_value"
PROPERTY_CATALOG_VALUE_MAX_PAGE_SIZE = RUNTIME_LIMITS.max_page_size
PROPERTY_CATALOG_VALUE_MAX_SEARCH_BYTES = RUNTIME_LIMITS.max_search_bytes
_ATTRIBUTE_TYPES = ("string", "number", "boolean", "array", "map", "json")
_SELECTABLE_ATTRIBUTE_TYPES = frozenset(_ATTRIBUTE_TYPES[:4])
_ATTRIBUTE_TYPE_RANK = {kind: i + 1 for i, kind in enumerate(_ATTRIBUTE_TYPES)}

# The most values holding a URL one read verifies by their source traces; a
# page holding more ends before the next one, and its cursor resumes there.
# Read when a page is read, so a test can set it low.
PROPERTY_CATALOG_URL_VALUES_PER_READ: int = 16
# The most distinct source traces read for one value holding a URL.
PROPERTY_CATALOG_URL_SOURCE_TRACES: int = 16
# A value's traces are looked for within this of the time it was last seen, and
# then at any time.
PROPERTY_CATALOG_URL_SOURCE_WINDOW: timedelta = timedelta(hours=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# What a value holding a URL comes to.
_SERVED = "served"
_WITHHELD = "withheld"
_OMITTED = "omitted"

_RANK_SQL = (
    "indexOf(['string','number','boolean','array','map','json'], attribute_type)"
)


class PropertyCatalogValueUnavailable(PropertyCatalogUnavailable):
    pass


class PropertyCatalogValueNotReady(PropertyCatalogValueUnavailable):
    """Only explicit native-adapter dispatch, never a failed observation query."""


@dataclass(frozen=True, slots=True)
class PropertyCatalogValue:
    value: Any
    attribute_type: str
    scalar_kind: str
    value_fingerprint: str
    value_json: str
    first_seen: datetime
    last_seen: datetime


@dataclass(frozen=True, slots=True)
class PropertyCatalogValuePage:
    values: tuple[PropertyCatalogValue, ...]
    has_more: bool
    next_cursor: str | None
    attribute_types: tuple[str, ...]
    query_count: int
    # False where a value holding a URL was left out unchecked (its type is not
    # looked up in the spans, or a read failed), and where the spans could not be
    # asked which values only deleted ones hold.
    complete: bool = True


_Values = tuple[PropertyCatalogValue, ...]


class PropertyCatalogValueReader:
    def __init__(
        self,
        executor=None,
        *,
        catalog_database=None,
        deadline=None,
        organization: Any = None,
        trace_execute: EvidenceExecute | None = None,
    ):
        self.observed = ObservedRead(
            executor, catalog_database=catalog_database, deadline=deadline
        )
        # The request's organization, in which the source traces of a value
        # holding a URL are decided; unknown where none is given.
        self.organization = organization
        # Runs the statements that decide a value with a URL: the evidence read's
        # own executor unless one is given.
        self._trace_execute = trace_execute

    def read_page(self, *, scope, query, page_size, cursor_token=None):
        scope = self._validate_scope(scope)
        query = normalize_property_catalog_value_query(query)
        validate_page_size(page_size)
        decoded = parse_property_registry_id(query["property_id"])
        validate_property_source_binding(decoded, query["source"])
        source_kind = decoded["property_kind"]
        if source_kind == "custom_attribute":
            stable_property_id(source_kind, decoded["metric_name"])
            # The observed index lists the values under every key name; those
            # of skill file-read evidence, or of the containers holding it,
            # are not served.
            if reserved_value_key(decoded["metric_name"]):
                raise ValueError(RESERVED_KEY_MESSAGE)
        if source_kind not in {"custom_attribute", "system_attribute"}:
            raise PropertyCatalogValueNotReady("native_value_adapter")
        if (
            source_kind == "system_attribute"
            and system_property_value_adapter(
                decoded["definition_source"], decoded["metric_name"]
            )
            != PROPERTY_CATALOG_VALUE_ADAPTER
        ):
            raise PropertyCatalogValueNotReady("native_value_adapter")
        if query["attribute_type"] and query["attribute_type"] not in _ATTRIBUTE_TYPES:
            raise ValueError("invalid attribute_type")
        if len(query["search"].encode()) > PROPERTY_CATALOG_VALUE_MAX_SEARCH_BYTES:
            raise ValueError("search exceeds the property catalog limit")
        cursor = (
            decode_property_catalog_value_cursor(
                cursor_token, scope=scope, query=query, page_size=page_size
            )
            if cursor_token
            else None
        )
        if not scope["project_ids"]:
            return PropertyCatalogValuePage((), False, None, (), 0)
        params = {
            **ObservedRead.scope_params(scope),
            "source_kind": source_kind,
            "attribute_key": decoded["metric_name"],
        }
        predicate = (
            f"{SCOPE_SQL} AND source_kind = {{source_kind:String}} "
            "AND attribute_key = {attribute_key:String}"
        )
        type_sql = (
            "SELECT DISTINCT attribute_type "  # noqa: S608 - fixed SQL
            f"FROM {observed_table(None, 'observed_attribute_keys')} "
            f"WHERE {predicate} ORDER BY attribute_type LIMIT 7"
        )
        try:
            types = tuple(
                row["attribute_type"]
                for row in self.observed.execute(type_sql, params, 7)
            )
            if len(set(types)) != len(types) or not set(types) <= set(_ATTRIBUTE_TYPES):
                raise PropertyCatalogValueUnavailable("invalid_observed_types")
            selected = tuple(
                t
                for t in types
                if t in _SELECTABLE_ATTRIBUTE_TYPES
                and (not query["attribute_type"] or t == query["attribute_type"])
            )
            if not selected:
                return PropertyCatalogValuePage(
                    (), False, None, types, self.observed.query_count
                )
            after = cursor.order if cursor else (0, "", "")
            params.update(
                attribute_types=list(selected),
                search=like_contains_pattern(query["search"]),
                after_rank=after[0],
                after_fingerprint=after[1],
                after_json=after[2],
                limit=page_size + 1,
            )
            sql = (
                f"SELECT attribute_type, {_RANK_SQL} AS attribute_type_rank, "  # noqa: S608
                "value_fingerprint, value_json, "
                "min(value_search_text_folded) AS folded, "
                "min(first_seen) AS first_seen, max(last_seen) AS last_seen "
                f"FROM {observed_table(None, 'observed_attribute_values')} "
                f"WHERE {predicate} "
                "AND attribute_type IN {attribute_types:Array(String)} "
                "AND value_search_text_folded LIKE {search:String} "
                f"AND ({_RANK_SQL} > {{after_rank:Int64}} "
                f"OR ({_RANK_SQL} = {{after_rank:Int64}} "
                "AND (value_fingerprint > {after_fingerprint:String} "
                "OR (value_fingerprint = {after_fingerprint:String} "
                "AND value_json > {after_json:String})))) "
                "GROUP BY attribute_type, value_fingerprint, value_json "
                "ORDER BY attribute_type_rank, value_fingerprint, value_json "
                "LIMIT {limit:UInt32}"
            )
            rows = self.observed.execute(sql, params, page_size + 1)
            values = tuple(self._decode_value(row) for row in rows)
            previous = after
            for value in values:
                position = (
                    _ATTRIBUTE_TYPE_RANK[value.attribute_type],
                    value.value_fingerprint,
                    value.value_json,
                )
                if position <= previous:
                    raise PropertyCatalogValueUnavailable("value_order_invalid")
                previous = position
            has_more = len(values) > page_size
            values = values[:page_size]
            values, candidates, capped = _within_url_value_cap(values)
            has_more = has_more or capped
            attribute_key = decoded["metric_name"]
            served, complete = self._served_values(
                values, candidates, scope, source_kind, attribute_key
            )
            # A value stored with skill file-read evidence (text under an
            # ordinary key that names the namespace, kept from before writers
            # cleaned it) is not served, so neither a listing nor a search can
            # show it. The catalog holds values exactly as stored, so a cleaned
            # copy would not select the rows it names; the value is left out.
            served = tuple(
                value
                for value in served
                if not _holds_file_evidence(value.value, key=attribute_key)
            )
            # The index keeps the values of deleted spans.
            served, settled = self._without_deleted_values(
                served, candidates, scope, source_kind, attribute_key
            )
            complete = complete and settled
            next_cursor = None
            if has_more:
                # The cursor resumes after the last value served, so a value
                # examined but not served is examined again by the next read.
                # Where this read served nothing, it resumes after the last
                # value examined (never empty: the first value is always
                # examined), so every read moves on. That value was left out,
                # so it is held by its fingerprint alone, whatever left it out.
                if served:
                    last = served[-1]
                    held = _cursor_value_json(last, key=attribute_key)
                else:
                    last = values[-1]
                    held = _HELD_BY_FINGERPRINT
                next_cursor = encode_property_catalog_value_cursor(
                    scope=scope,
                    query=query,
                    page_size=page_size,
                    order=(
                        _ATTRIBUTE_TYPE_RANK[last.attribute_type],
                        last.value_fingerprint,
                        held,
                    ),
                )
            return PropertyCatalogValuePage(
                served,
                has_more,
                next_cursor,
                types,
                self.observed.query_count,
                complete,
            )
        except PropertyCatalogValueUnavailable:
            raise
        except PropertyCatalogUnavailable as exc:
            raise PropertyCatalogValueUnavailable(exc.reason) from exc

    def _served_values(
        self,
        values: _Values,
        candidates: _Values,
        scope: dict[str, Any],
        source_kind: str,
        attribute_key: str,
    ) -> tuple[_Values, bool]:
        """The page's values as served, and whether every value holding a URL
        (``candidates``) reached a verdict.

        A value holding a URL is served only where one of its source traces
        keeps its recordings (``_url_value_verdicts``); every other value is
        served as indexed. Where the catalog deadline ran out before any value
        of the page was decided, the page is unavailable.
        """
        if not candidates:
            return values, True
        verdicts = self._url_value_verdicts(
            candidates, scope, source_kind, attribute_key
        )
        outcome = {
            id(value): verdict
            for value, verdict in zip(candidates, verdicts, strict=True)
        }
        served = tuple(
            value for value in values if outcome.get(id(value), _SERVED) == _SERVED
        )
        if _OMITTED not in verdicts:
            return served, True
        if (
            len(candidates) == len(values)
            and all(verdict == _OMITTED for verdict in verdicts)
            and self._deadline_spent()
        ):
            raise PropertyCatalogValueUnavailable("deadline_exceeded")
        return served, False

    def _without_deleted_values(
        self,
        served: _Values,
        candidates: _Values,
        scope: dict[str, Any],
        source_kind: str,
        attribute_key: str,
    ) -> tuple[_Values, bool]:
        """``served`` without the values no live span holds, and whether each was
        asked about (``live_values``).
        Those holding a URL (``candidates``) were decided by their traces."""
        decided = {id(value) for value in candidates}
        asked = [value for value in served if id(value) not in decided]
        if not asked:
            return served, True
        left_out, settled = values_without_a_live_span(
            [
                IndexedValue(
                    value.value,
                    value.attribute_type,
                    _micros(value.first_seen),
                    _micros(value.last_seen),
                )
                for value in asked
            ],
            source_kind=source_kind,
            attribute_key=attribute_key,
            projects=[str(project) for project in scope["project_ids"]],
            executor=self.observed.executor,
            deadline=self.observed.deadline,
        )
        gone = {id(asked[position]) for position in left_out}
        return tuple(value for value in served if id(value) not in gone), settled

    def _deadline_spent(self) -> bool:
        try:
            self.observed.deadline.remaining_ms()
        except ReadDeadlineExceeded:
            return True
        return False

    def _url_value_verdicts(
        self,
        candidates: _Values,
        scope: dict[str, Any],
        source_kind: str,
        attribute_key: str,
    ) -> list[str]:
        """What each value holding a URL comes to: ``_SERVED`` where one of its
        traces keeps its recordings, ``_WITHHELD`` where none does or no live span
        holds it, and ``_OMITTED`` where that could not be found out."""
        column = span_column(source_kind, attribute_key, "string")
        asked = [
            value
            for value in candidates
            if column is not None and value.attribute_type == "string"
        ]
        if len(asked) < len(candidates):
            logger.info(
                "property_catalog_url_value_unaddressed",
                values=len(candidates) - len(asked),
            )
        if column is None or not asked:
            return [_OMITTED] * len(candidates)
        margin = PROPERTY_CATALOG_URL_SOURCE_WINDOW
        try:
            verdicts = decide_url_values(
                [value.value for value in asked],
                project_ids=[str(project) for project in scope["project_ids"]],
                value_sql=column,
                attribute_key=attribute_key,
                window_start=min(value.last_seen for value in asked) - margin,
                window_end=max(value.last_seen for value in asked) + margin,
                widen_on_miss=True,
                organization=self.organization,
                deadline=self.observed.deadline,
                trace_execute=self._trace_execute,
                source_trace_limit=max(1, int(PROPERTY_CATALOG_URL_SOURCE_TRACES)),
            )
        except ReadDeadlineExceeded:
            return [_OMITTED] * len(candidates)

        def outcome(value: PropertyCatalogValue) -> str:
            if value.attribute_type != "string":
                return _OMITTED
            if value.value in verdicts.served:
                return _SERVED
            unknown = verdicts.errored and value.value in verdicts.omitted
            return _OMITTED if unknown else _WITHHELD

        return [outcome(value) for value in candidates]

    @staticmethod
    def _decode_value(row):
        def reject_constant(value):
            raise ValueError("non-finite catalog value")

        try:
            raw = row["value_json"]
            if (
                not isinstance(raw, str)
                or len(raw.encode()) > MAX_CANONICAL_VALUE_BYTES
            ):
                raise ValueError("invalid value size")
            value = json.loads(raw, parse_float=Decimal, parse_constant=reject_constant)
            encoded = encode_catalog_scalar(value)
            kind = row["attribute_type"]
            if isinstance(value, str) and len(value.encode()) > (
                MAX_ARRAY_STRING_VALUE_BYTES
                if kind == "array"
                else MAX_STRING_VALUE_BYTES
            ):
                raise ValueError("ineligible string value")
            first_seen, last_seen = from_ns(row["first_seen"]), from_ns(row["last_seen"])
            if (
                kind not in _SELECTABLE_ATTRIBUTE_TYPES
                or (kind != "array" and kind != encoded.kind)
                or encoded.value_json != raw
                or encoded.fingerprint != row["value_fingerprint"]
                or encoded.search_text.casefold() != row["folded"]
                or len(row["folded"].encode())
                > MAX_FOLDED_VALUE_BYTES
                or first_seen is None
                or last_seen is None
                or first_seen > last_seen
            ):
                raise ValueError("invalid canonical value")
            return PropertyCatalogValue(
                value,
                kind,
                encoded.kind,
                encoded.fingerprint,
                raw,
                first_seen,
                last_seen,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PropertyCatalogValueUnavailable("value_payload_invalid") from exc

    _validate_scope = staticmethod(validate_scope)


def _holds_file_evidence(value: Any, *, key: str) -> bool:
    """Whether reads serve *value*, stored under *key*, differently from how it
    is stored (``stored_attribute_value``), because it holds skill file-read
    evidence, on its own or once joined to *key*."""
    if isinstance(value, tuple):
        value = list(value)
    return stored_attribute_value(value, key=key) is not value


def _holds_a_url(value: Any) -> bool:
    return isinstance(value, str) and value_holds_a_url(value)


# What a cursor holds in place of a value's JSON where it holds the value by its
# fingerprint alone: every scalar's JSON sorts before "~", so the cursor still
# moves past the value.
_HELD_BY_FINGERPRINT = "~"


def _cursor_value_json(value: PropertyCatalogValue, *, key: str) -> str:
    """The text of a value, stored under *key*, in the position a cursor holds
    for it. A value holding a URL is held by its fingerprint alone, whether it
    was served or not, so a cursor reads the same either way and never carries
    the text of a value that may be withheld. A value holding skill file-read
    evidence (``_holds_file_evidence``) is never served, and is held the same
    way. Any other value is held by its JSON."""
    if _holds_a_url(value.value) or _holds_file_evidence(value.value, key=key):
        return _HELD_BY_FINGERPRINT
    return value.value_json


def _within_url_value_cap(values: _Values) -> tuple[_Values, _Values, bool]:
    """The page's values up to the last one examined, the values among them
    that hold a URL, and whether the page ends before a further one: one read
    verifies at most ``PROPERTY_CATALOG_URL_VALUES_PER_READ`` of them, and the
    first is always examined, so every page moves on."""
    cap = max(1, int(PROPERTY_CATALOG_URL_VALUES_PER_READ))
    candidates: list[PropertyCatalogValue] = []
    for index, value in enumerate(values):
        if not _holds_a_url(value.value):
            continue
        if len(candidates) == cap:
            return values[:index], tuple(candidates), True
        candidates.append(value)
    return values, tuple(candidates), False


def _micros(moment: datetime) -> int:
    """``moment`` in microseconds since the epoch; a naive one is read as UTC,
    as the index stores it."""
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return (aware - _EPOCH) // timedelta(microseconds=1)
