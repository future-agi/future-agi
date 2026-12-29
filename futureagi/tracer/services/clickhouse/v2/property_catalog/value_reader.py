"""Typed suggestions from the observed value index, without catalog lifecycle gates.

A suggestion that holds a URL is decided when its page is read, and is served
only where at least one of its source traces keeps its recordings. Its source
traces are the traces of the page's projects whose live spans hold the value
under the property (``_SOURCE_TRACES_SQL``), at most
``PROPERTY_CATALOG_URL_SOURCE_TRACES`` distinct ones, the most recent first,
each decided by the recording evidence read
(``tracer.services.simulation_recordings.read_trace_evidence``) as every
trace-wide surface decides its traces. A value whose every source trace read is
withheld, or that only deleted spans hold, is left out. A value with no source,
of a type the source statement does not address, or whose verdict is not
reached is left out too, and the page is reported incomplete
(``PropertyCatalogValuePage.complete``). One read
verifies at most ``PROPERTY_CATALOG_URL_VALUES_PER_READ`` such values: a page
holding more ends before the next one. A cursor resumes after the last value
served; the values examined after it are examined again by the next read. Where
a read serves nothing, its cursor resumes after the last value examined, held by
its fingerprint alone, so an empty page with ``has_more`` moves on, and no
cursor marks a value left out or carries any of its text.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.attribute_catalog_codec import (
    MAX_ARRAY_STRING_VALUE_BYTES,
    MAX_CANONICAL_VALUE_BYTES,
    MAX_FOLDED_VALUE_BYTES,
    MAX_STRING_VALUE_BYTES,
    encode_catalog_scalar,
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

from .codec import like_contains_pattern, stable_property_id
from .cursor import validate_page_size, validate_scope
from .live_values import IndexedValue, values_only_deleted_spans_hold
from .reader import ObservedRead, PropertyCatalogUnavailable, observed_table
from .runtime_limits import RUNTIME_LIMITS
from .source_adapters import system_property_value_adapter
from .value_cursor import (
    decode_property_catalog_value_cursor,
    encode_property_catalog_value_cursor,
    normalize_property_catalog_value_query,
)

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import (
        EvidenceExecute,
        TraceEvidence,
        TraceKey,
    )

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
# A value's sources are looked for within this of its ``last_seen`` first,
# then, while it is undecided, over its whole ``[first_seen, last_seen]``
# widened by this on each side.
PROPERTY_CATALOG_URL_SOURCE_WINDOW: timedelta = timedelta(hours=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# What a value holding a URL comes to.
_SERVED = "served"
_WITHHELD = "withheld"
_OMITTED = "omitted"

# The source traces of the values of one statement: for each value, at most
# ``{traces}`` distinct traces of the listed projects one of whose spans holds
# it, each once with its most recent such span, within that value's own bounds
# (microseconds), ordered by value, then live traces first, then most recent
# first, then by trace.
# ``{value}`` and ``{held}`` are one fixed pair of ``_source_columns``; every
# value, key, project and bound is a bound parameter. ``sv_live`` is 1 where
# the newest version of at least one such span is not a deletion: a deletion
# is stored as a copy of the span's newest row, so it holds the value too, and
# older rows stay readable until a merge. Only rows holding the value are
# compared, so a span whose value changed before it was deleted counts as live
# for the older value until that merge. ``sv_resource_mark`` is set where any
# stored row of the trace holding the value, live or not, has a resource path
# that is a simulation mark or link key (``{resource_mark}``); it only starts
# the evidence read and is never served.
_SOURCE_TRACES_SQL = """SELECT sv_value,
    sv_project_id,
    sv_trace_id,
    max(sv_span_last) AS sv_last,
    max(sv_span_mark) AS sv_resource_mark,
    max(sv_span_live) AS sv_live
FROM (
    WITH %(sv_values)s AS sv_wanted,
        %(sv_lows)s AS sv_low,
        %(sv_highs)s AS sv_high
    SELECT {value} AS sv_value,
        toString(project_id) AS sv_project_id,
        trace_id AS sv_trace_id,
        start_time AS sv_span_last,
        max({resource_mark}) AS sv_span_mark,
        argMax(is_deleted, _version) = 0 AS sv_span_live
    FROM spans
    PREWHERE project_id IN %(sv_projects)s
        AND start_time >= fromUnixTimestamp64Micro(toInt64(%(sv_from)s), 'UTC')
        AND start_time <= fromUnixTimestamp64Micro(toInt64(%(sv_to)s), 'UTC')
    WHERE {held}
        AND has(sv_wanted, sv_value)
        AND toUnixTimestamp64Micro(start_time)
            >= arrayElement(sv_low, indexOf(sv_wanted, sv_value))
        AND toUnixTimestamp64Micro(start_time)
            <= arrayElement(sv_high, indexOf(sv_wanted, sv_value))
    GROUP BY sv_value, sv_project_id, observation_type, service_name, start_time,
        sv_trace_id, id
)
GROUP BY sv_value, sv_project_id, sv_trace_id
ORDER BY sv_value, sv_live DESC, sv_last DESC, sv_project_id, sv_trace_id
LIMIT {traces} BY sv_value"""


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
    # False where a value that deleted spans hold was left out before every live
    # span could be asked for it (``live_values``), and
    # False where a value holding a URL was left out without a verdict (no
    # source, a type the source statement does not address, or a read or
    # lookup that failed); a value its verdict withholds, or that only deleted
    # spans hold, leaves it True.
    complete: bool = True


_Values = tuple[PropertyCatalogValue, ...]


class PropertyCatalogValueReader:
    def __init__(
        self,
        executor=None,
        *,
        catalog_database,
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
        # Runs the source and evidence statements on the trace store: the
        # evidence read's own executor unless one is given.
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
        predicate = """k.organization_id = %(organization_id)s AND k.workspace_id = %(workspace_id)s
            AND k.project_id IN %(project_ids)s AND k.source_kind = %(source_kind)s
            AND k.attribute_key = %(attribute_key)s"""
        type_sql = f"""
SELECT DISTINCT toString(k.attribute_type) AS attribute_type
FROM {observed_table(self.observed.database, "observed_attribute_keys")} AS k
PREWHERE {predicate}
ORDER BY attribute_type LIMIT 7
"""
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
                attribute_types=selected,
                search=like_contains_pattern(query["search"]),
                after_rank=after[0],
                after_fingerprint=after[1],
                after_json=after[2],
                limit=page_size + 1,
            )
            sql = f"""
SELECT toString(k.attribute_type) AS attribute_type,
       indexOf(['string','number','boolean','array','map','json'], toString(k.attribute_type)) AS attribute_type_rank,
       k.value_fingerprint AS value_fingerprint, k.value_json AS value_json,
       min(k.value_search_text_folded) AS value_search_text_folded,
       min(k.first_seen) AS first_seen, max(k.last_seen) AS last_seen
FROM {observed_table(self.observed.database, "observed_attribute_values")} AS k
PREWHERE {predicate}
WHERE k.attribute_type IN %(attribute_types)s
  AND k.value_search_text_folded LIKE %(search)s
GROUP BY k.attribute_type, k.value_fingerprint, k.value_json
HAVING tuple(attribute_type_rank, value_fingerprint, value_json)
    > tuple(%(after_rank)s, %(after_fingerprint)s, %(after_json)s)
ORDER BY attribute_type_rank, value_fingerprint, value_json LIMIT %(limit)s
"""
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
            # The index keeps the values of deleted spans. One that no live
            # span holds is left out; where that is not proven, the page is
            # incomplete.
            served, proven = self._without_deleted_values(
                served, candidates, scope, source_kind, attribute_key
            )
            complete = complete and proven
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
        """``served`` without the values that only deleted spans hold, and
        whether each value left out was proven to be one (``live_values``).
        Values holding a URL (``candidates``) are decided by their source
        traces instead."""
        from tracer.services import simulation_recordings as recordings

        decided = {id(value) for value in candidates}
        asked = [value for value in served if id(value) not in decided]
        left_out, proven = values_only_deleted_spans_hold(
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
            execute=self._trace_execute or recordings.evidence_execute,
            deadline=self.observed.deadline,
        )
        gone = {id(asked[position]) for position in left_out}
        return tuple(value for value in served if id(value) not in gone), proven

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
        """What each value holding a URL comes to: ``_SERVED`` where one of
        its source traces keeps its recordings, ``_WITHHELD`` where every
        source trace read is withheld or only deleted spans hold it, and
        ``_OMITTED`` where it has no source, its type is not addressed by the
        source statement, or no verdict is reached.

        Sources are looked for within ``PROPERTY_CATALOG_URL_SOURCE_WINDOW``
        of each value's ``last_seen`` first, then over its whole seen range
        while it is undecided (``_source_window``). Every verdict is reached
        in this read, with a memo of its own, so nothing of it is kept for
        another read. A statement, read or lookup that fails leaves each
        value it was asked for omitted.
        """
        from tracer.services import simulation_recordings as recordings

        verdicts = [_OMITTED] * len(candidates)
        columns = _source_columns(source_kind, attribute_key)
        todo = [
            index
            for index, value in enumerate(candidates)
            if columns is not None and value.attribute_type == "string"
        ]
        if len(todo) < len(candidates):
            logger.info(
                "property_catalog_url_value_unaddressed",
                values=len(candidates) - len(todo),
            )
        if columns is None or not todo:
            return verdicts
        execute = self._trace_execute or recordings.evidence_execute
        memo: dict[Any, Any] = {}
        limit = max(1, int(PROPERTY_CATALOG_URL_SOURCE_TRACES))
        for widest in (False, True):
            if not todo:
                break
            try:
                sources, resource_marked = self._source_traces(
                    {index: str(candidates[index].value) for index in todo},
                    {
                        index: _source_window(candidates[index], widest=widest)
                        for index in todo
                    },
                    columns,
                    scope,
                    attribute_key,
                    limit,
                    execute,
                )
                withheld = self._withheld_traces(
                    sources,
                    candidates,
                    attribute_key,
                    execute,
                    memo,
                    resource_marked,
                )
            except Exception as exc:  # noqa: BLE001 - no verdict: values omitted
                logger.warning(
                    "property_catalog_url_value_unverified",
                    values=len(todo),
                    error_type=type(exc).__name__,
                )
                break
            undecided: list[int] = []
            for index in todo:
                keys = sources.get(index, [])
                value = candidates[index]
                if any(key not in withheld for key in keys):
                    verdicts[index] = _SERVED
                elif (
                    widest
                    or len(keys) >= limit
                    or _micros(value.first_seen) >= _micros(value.last_seen)
                ):
                    # No live trace, but listed: only deleted spans hold it.
                    verdicts[index] = _WITHHELD if index in sources else _OMITTED
                else:
                    undecided.append(index)
            todo = undecided
        return verdicts

    def _source_traces(
        self,
        values: Mapping[int, str],
        bounds: Mapping[int, tuple[int, int]],
        columns: tuple[str, str],
        scope: dict[str, Any],
        attribute_key: str,
        limit: int,
        execute: EvidenceExecute,
    ) -> tuple[dict[int, list[TraceKey]], set[TraceKey]]:
        """The source traces of each value (by its index), at most ``limit``
        of each, the most recent first, and which of them have a resource path
        that is a simulation mark or link key: read from the spans of the
        scope's projects only, each value within its own ``bounds``
        (``_SOURCE_TRACES_SQL``), in statements whose inlined text stays
        under the evidence read's statement bound, under the catalog
        deadline and the evidence read's own settings. A value that only
        deleted spans hold is listed with no trace; one no span holds is not
        listed."""
        from tracer.services import simulation_recordings as recordings

        value_sql, held_sql = columns
        statement = _SOURCE_TRACES_SQL.format(
            value=value_sql,
            held=held_sql,
            traces=limit,
            resource_mark=recordings.recording_resource_path_sql(),
        )
        projects = tuple(str(project) for project in scope["project_ids"])
        fixed = (
            len(statement.encode())
            + 4 * len(attribute_key.encode())
            + sum(2 * len(project.encode()) + 4 for project in projects)
            + 128
        )
        by_value = {text: index for index, text in values.items()}
        found: dict[int, list[TraceKey]] = {}
        marked: set[TraceKey] = set()
        for batch in _source_batches(
            list(values), values, recordings.EVIDENCE_STATEMENT_BYTES - fixed
        ):
            lows = [bounds[index][0] for index in batch]
            highs = [bounds[index][1] for index in batch]
            rows = execute(
                statement,
                {
                    "sv_key": attribute_key,
                    "sv_projects": projects,
                    "sv_values": [values[index] for index in batch],
                    "sv_lows": lows,
                    "sv_highs": highs,
                    "sv_from": min(lows),
                    "sv_to": max(highs),
                },
                recordings.evidence_statement_settings(limit * len(batch)),
                int(self.observed.deadline.remaining_ms()),
            )
            for row in rows:
                value = row.get("sv_value")
                index = by_value.get(value) if isinstance(value, str) else None
                if index is None:
                    continue
                key = recordings.trace_evidence_key(
                    row["sv_project_id"], row["sv_trace_id"]
                )
                keys = found.setdefault(index, [])
                if not row.get("sv_live", 1):
                    continue
                if key not in keys and len(keys) < limit:
                    keys.append(key)
                if key in keys and row.get("sv_resource_mark"):
                    marked.add(key)
        return found, marked

    def _withheld_traces(
        self,
        sources: Mapping[int, list[TraceKey]],
        candidates: _Values,
        attribute_key: str,
        execute: EvidenceExecute,
        memo: dict[Any, Any],
        resource_marked: Collection[TraceKey] = (),
    ) -> set[TraceKey]:
        """Which of the source traces the recording gate withholds, decided
        now in this reader's organization.

        One gate is built for all the (value, source trace) pairs, each read
        as one row holding the value under its key, beside every physical row
        of the traces as the evidence read finds them. The read runs where the
        organization has any simulation call, or is unknown, or a value names
        a call or a simulation mark (``spans_may_link_a_call``), as on every
        trace-wide surface, or a source trace is in ``resource_marked`` (a
        span of it has a resource path that is a simulation mark or link
        key). A trace over the evidence bounds, set aside by the
        page budget, whose own read overruns a cap, or with more evidence than
        the cap is withheld; a read or lookup that fails raises.
        """
        from tracer.services import simulation_recordings as recordings

        pairs = [(index, key) for index, keys in sources.items() for key in keys]
        if not pairs:
            return set()
        rows = [{attribute_key: candidates[index].value} for index, _ in pairs]
        keys = [key for _, key in pairs]
        traces = list(dict.fromkeys(keys))
        evidence: TraceEvidence | None = None
        if any(key in resource_marked for key in traces) or (
            recordings.spans_may_link_a_call(
                self.organization, [(row, None) for row in rows], memo
            )
        ):
            evidence = recordings.read_trace_evidence(
                traces, execute=execute, deadline=self.observed.deadline, memo=memo
            )
        gate = recordings.TracePageRecordingGate(
            self.organization, rows, keys, evidence=evidence, memo=memo
        )
        return {key for key in traces if gate.withholds_trace(key)}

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
            fingerprint = row["value_fingerprint"]
            if isinstance(fingerprint, bytes):
                fingerprint = fingerprint.decode("ascii")
            if (
                kind not in _SELECTABLE_ATTRIBUTE_TYPES
                or (kind != "array" and kind != encoded.kind)
                or encoded.value_json != raw
                or encoded.fingerprint != fingerprint
                or encoded.search_text.casefold() != row["value_search_text_folded"]
                or len(row["value_search_text_folded"].encode())
                > MAX_FOLDED_VALUE_BYTES
                or row["first_seen"] > row["last_seen"]
            ):
                raise ValueError("invalid canonical value")
            return PropertyCatalogValue(
                value,
                kind,
                encoded.kind,
                encoded.fingerprint,
                raw,
                row["first_seen"],
                row["last_seen"],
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
    """Whether a value holds a URL: whether strict mode, the one rule a
    withheld trace is served by, would change it. Text with no ``://``, no
    ``%`` and no backslash holds none in any spelling strict mode reads, so it
    is not decoded."""
    from tracer.services.simulation_recordings import strict_mode_value

    if not isinstance(value, str) or not any(
        token in value for token in ("://", "%", "\\")
    ):
        return False
    return bool(strict_mode_value(value) != value)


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


def _source_columns(source_kind: str, attribute_key: str) -> tuple[str, str] | None:
    """The span column a string value is indexed from, as the source
    statement's value expression and the predicate that a span holds one: a
    custom attribute from the typed string attributes (by their key index),
    the system ``model`` from its own column. ``None`` for any other source,
    whose values are then omitted."""
    if source_kind == "custom_attribute":
        return "attrs_string[%(sv_key)s]", "mapContains(attrs_string, %(sv_key)s)"
    if source_kind == "system_attribute" and attribute_key == "model":
        return "toString(model)", "model != ''"
    return None


def _micros(moment: datetime) -> int:
    """``moment`` in microseconds since the epoch; a naive one is read as UTC,
    as the index stores it."""
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return (aware - _EPOCH) // timedelta(microseconds=1)


def _source_window(value: PropertyCatalogValue, *, widest: bool) -> tuple[int, int]:
    """Where a value's sources are looked for, in microseconds: within
    ``PROPERTY_CATALOG_URL_SOURCE_WINDOW`` of its ``last_seen``, or, with
    ``widest``, over its whole seen range widened by as much."""
    margin = PROPERTY_CATALOG_URL_SOURCE_WINDOW // timedelta(microseconds=1)
    last = _micros(value.last_seen)
    first = _micros(value.first_seen) if widest else last
    return first - margin, last + margin


def _source_batches(
    indexes: Sequence[int], values: Mapping[int, str], room: int
) -> list[list[int]]:
    """``indexes`` in statements whose inlined values take at most ``room``
    bytes of text, in order; a value too large to share one has its own."""
    batches: list[list[int]] = []
    current: list[int] = []
    size = 0
    for index in indexes:
        # Each value is inlined once, escaped, beside its two bounds.
        cost = 2 * len(values[index].encode()) + 64
        if current and size + cost > room:
            batches.append(current)
            current, size = [], 0
        current.append(index)
        size += cost
    if current:
        batches.append(current)
    return batches
