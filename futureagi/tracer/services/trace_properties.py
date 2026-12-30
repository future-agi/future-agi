"""The text attributes that sort a set of traces into groups."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

import structlog

from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.query_builders.skill_runtime import INDEXED_IDS
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import COLUMNS_AMONG_ATTRIBUTES, to_ns
from tracer.services.user_attribute_contract import (
    UNSUPPORTED_USER_ATTRIBUTE_PREFIXES,
)
from tracer.utils.skill_files_read import stored_file_attributes

logger = structlog.get_logger(__name__)

PROPERTY_READ_TIMEOUT_MS = 9_500
_MAX_GROUP_NAME = 60
_MAX_PROPERTIES = 50
_KEYS_PER_READ = 40
_MAX_REPLY_BYTES = 64 * 1024 * 1024
_KEY_READS_AT_ONCE = 4
# Naming the attributes of one trace by its id takes about as long as reading
# those of this many spans in a scan (measured on TrajectDB 1.14.2, with the
# reads by id running ``_KEY_READS_AT_ONCE`` at a time).
_SPANS_READ_IN_THE_TIME_OF_A_TRACE = 20

# What a span says and whom it is about sort no traces, and the bookkeeping of
# the instrumentation does so in no useful way.
_CONTENT_KEYS = (
    "input.value",
    "span.input",
    "gen_ai.prompt",
    "gen_ai.input.messages",
    "output.value",
    "span.output",
    "gen_ai.completion",
    "gen_ai.output.messages",
)
_NO_PROPERTY = re.compile(
    "|".join(
        [
            *(f"^{re.escape(one)}" for one in UNSUPPORTED_USER_ATTRIBUTE_PREFIXES),
            *(f"^{re.escape(key)}$" for key in _CONTENT_KEYS),
            r"^gen_ai\.(prompt|completion)\.[0-9]",
            r"^(fi|telemetry|otel)\.",
            r"\.span\.kind$",
            r"(^|[._])(id|ids|uuid)$",
        ]
    )
)
# Columns of a span that are also names a sender uses, with the value the
# column has when nothing was sent.
_SENT_COLUMNS = {"environment": "default", "release": ""}


class TraceAttributesUnavailable(RuntimeError):
    """The attributes of the traces could not be read."""


@dataclass(frozen=True)
class TraceProperty:
    """A text attribute that sorts traces into groups: its values, each with
    the traces that carry it on any span."""

    key: str
    values: dict[str, frozenset[str]]


def _can_sort(key: str) -> bool:
    if key in COLUMNS_AMONG_ATTRIBUTES and key not in _SENT_COLUMNS:
        return False
    return _NO_PROPERTY.search(key) is None


def _served_value(key: str, value: str) -> str | None:
    """``value`` cleaned as every other span read cleans a stored attribute."""
    kept = stored_file_attributes({key: value})
    if key not in kept:
        return None
    clean = kept[key]
    return clean if isinstance(clean, str) else json.dumps(clean, sort_keys=True)


class _Traces:
    """The live spans of some traces that began in one window.

    TrajectDB 1.14.2 reads plain columns, one attribute by name among them,
    about fifty times faster than anything computed per span. So the values are
    read plain and sorted out here, and only the names of the attributes are
    collected there.
    """

    def __init__(
        self, project_id: str, trace_ids: list[str], since: datetime, until: datetime
    ) -> None:
        self._service = TrajectDbQueryService()
        self._deadline = ReadDeadline.start(PROPERTY_READ_TIMEOUT_MS)
        self._trace_ids = trace_ids
        self._params = {
            "project_id": project_id,
            "since_ns": to_ns(since),
            "until_ns": to_ns(until),
        }

    def _rows(
        self,
        columns: str,
        trace_ids: list[str] | None,
        params: dict[str, str] | None = None,
    ) -> list:
        bound = {**self._params, **(params or {})}
        of_traces = ""
        if trace_ids is not None:
            of_traces = " AND trace_id IN {trace_ids:Array(String)}"
            bound["trace_ids"] = trace_ids
        return self._service.execute(
            f"SELECT {columns} FROM spans "  # noqa: S608 - fixed SQL; values are bound
            "WHERE project_id = {project_id:String} "
            "AND start_ns >= {since_ns:Int64} AND start_ns < {until_ns:Int64} "
            f"AND is_deleted = 0{of_traces}",
            bound,
            deadline=self._deadline,
            max_response_bytes=_MAX_REPLY_BYTES,
        ).rows

    def _keys_of(self, trace_ids: list[str] | None) -> set[str]:
        rows = self._rows("groupUniqArrayArray(mapKeys(attributes)) AS found", trace_ids)
        return set(rows[0][0] or ()) if rows else set()

    def keys(self) -> list[str]:
        """The names of the attributes these traces have. Where that is cheaper,
        those of every trace of the window."""
        spans = int(self._rows("count() AS spans", None)[0][0])
        if spans <= len(self._trace_ids) * _SPANS_READ_IN_THE_TIME_OF_A_TRACE:
            return sorted(self._keys_of(None))
        parts = [
            self._trace_ids[start : start + INDEXED_IDS]
            for start in range(0, len(self._trace_ids), INDEXED_IDS)
        ]
        with ThreadPoolExecutor(_KEY_READS_AT_ONCE) as pool:
            return sorted(set().union(*pool.map(self._keys_of, parts)))

    def texts(self, keys: Sequence[str]) -> Iterable[tuple[str, str, str]]:
        """``(trace id, key, value)`` of every text value."""
        for start in range(0, len(keys), _KEYS_PER_READ):
            part = keys[start : start + _KEYS_PER_READ]
            columns = ", ".join(
                f"attributes[{{key_{n}:String}}] AS value_{n}" for n in range(len(part))
            )
            bound = {f"key_{n}": key for n, key in enumerate(part)}
            for trace_id, *values in self._rows(
                f"trace_id, {columns}", self._trace_ids, bound
            ):
                for key, value in zip(part, values, strict=True):
                    if isinstance(value, str) and value != _SENT_COLUMNS.get(key):
                        yield trace_id, key, value


def properties_of_traces(
    project_id: str,
    trace_ids: Iterable[str],
    *,
    since: datetime,
    until: datetime,
    min_traces: int,
) -> list[TraceProperty]:
    """The text attributes that sort ``trace_ids`` into groups, by any live
    span of a trace and regardless of capitals, as a list filtered by the same
    value does. A group has at least ``min_traces`` traces.

    An attribute is a property when most of the traces that have it are in such
    a group: a free text or an id is another one each time. The most frequent
    ``_MAX_PROPERTIES`` come back. ``since`` and ``until`` bound when the spans
    began. ``ValueError`` without a project, ``TraceAttributesUnavailable``
    when the read fails.
    """
    if not project_id or not str(project_id).strip():
        raise ValueError("project_id is required for a trace-keyed read")
    ids = [str(trace_id) for trace_id in trace_ids if trace_id]
    if not ids:
        return []

    carried: dict[str, set[str]] = defaultdict(set)
    groups: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    shown: dict[tuple[str, str], str] = {}
    try:
        traces = _Traces(str(project_id), ids, since, until)
        keys = [key for key in traces.keys() if _can_sort(key)]
        for trace_id, key, value in traces.texts(keys):
            carried[key].add(trace_id)
            if value and len(value) <= _MAX_GROUP_NAME:
                folded = value.lower()
                groups[key][folded].add(trace_id)
                name = (key, folded)
                shown[name] = min(shown.get(name, value), value)
    except Exception as exc:
        logger.warning(
            "trace_properties_failed",
            error_type=type(exc).__name__,
            trace_count=len(ids),
        )
        raise TraceAttributesUnavailable("trace_attributes_read_failed") from exc

    found = []
    for key in sorted(groups, key=lambda key: (-len(carried[key]), key)):
        large = {
            folded: members
            for folded, members in groups[key].items()
            if len(members) >= min_traces
        }
        if not large or 2 * len(set().union(*large.values())) < len(carried[key]):
            continue
        values = {
            served: frozenset(members)
            for folded, members in large.items()
            if (served := _served_value(key, shown[key, folded])) is not None
        }
        if values:
            found.append(TraceProperty(key=key, values=values))
    return found[:_MAX_PROPERTIES]
