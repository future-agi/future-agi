"""The values a filter on a system field can take, for the filter pickers.

A field is one SQL expression over a live span. Most are narrow columns, so the
distinct values of a week are one fast statement. Three kinds need more: a
session is shown under its surviving id, a prompt by its name, and a tag from
what users edited as well as from what was ingested.

A read either answers for its whole window or raises. A cursor page walks a
frozen window from its newest end: an empty time slice makes the next one wider,
one that is too much for a statement is cut in half, and what earlier pages
showed is left out by its digest.

A value that holds a URL is shown only where one of its traces keeps its
recordings (``value_recording_gate``); every other value of the page is served.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import blake2b
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

import structlog
from django.conf import settings

from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb.attribute_reads import contains_pattern
from tracer.services.trajectdb.params import datetime_text
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    VOICE_NUMBER_METRICS,
    VOICE_TEXT_METRICS,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    LIVE_SQL,
    NIL_UUID,
    ROOT_SQL,
    SESSION_REMAP,
    TYPE_SQL,
    SpanReadScope,
    TrajectDbSpanReader,
    batches,
    to_ns,
)
from tracer.services.trajectdb.value_recording_gate import (
    DEFAULT_URL_SOURCE_TRACES,
    decide_url_values,
    is_read_overrun,
    value_holds_a_url,
    withheld_traces,
)
from tracer.services.trajectdb.writers.tags import ENTITY_SPAN, ENTITY_TRACE

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import EvidenceExecute

logger = structlog.get_logger(__name__)

FILTER_VALUE_READ_TIMEOUT_MS = settings.FILTER_VALUE_READ_TIMEOUT_MS
FILTER_VALUE_CURSOR_MIN_SEGMENT = timedelta(
    seconds=settings.FILTER_VALUE_CURSOR_MIN_SEGMENT_SECONDS
)
FILTER_VALUE_CURSOR_INITIAL_SEGMENT = timedelta(
    seconds=settings.FILTER_VALUE_CURSOR_INITIAL_SEGMENT_SECONDS
)
FILTER_VALUE_CURSOR_MAX_SEGMENT = timedelta(
    seconds=settings.FILTER_VALUE_CURSOR_MAX_SEGMENT_SECONDS
)
FILTER_VALUE_CURSOR_MAX_QUERIES = settings.FILTER_VALUE_CURSOR_MAX_QUERIES
FILTER_VALUE_CURSOR_SCAN_LIMIT = settings.FILTER_VALUE_CURSOR_SCAN_LIMIT
FILTER_VALUE_MAX_PAGE_SIZE = settings.DASHBOARD_FILTER_VALUE_MAX_PAGE_SIZE
FILTER_VALUE_LEGACY_MAX = settings.DASHBOARD_FILTER_VALUE_LEGACY_MAX
# TrajectDB takes its limits from its own configuration, so a statement has none.
# Kept for callers that pass it on.
FILTER_VALUE_READ_SETTINGS: dict[str, Any] = {}

# How many ids or tag lists are turned into names in one read.
_MAX_NAMED = 20_000
_BATCH = 2000


class FilterValueMetadata(TypedDict):
    query_complete: bool
    query_status: Literal["complete", "sampled", "degraded"]
    query_window_start: str
    query_window_end: str
    query_error_code: NotRequired[str]


@dataclass(frozen=True)
class FilterValueRead:
    values: tuple[str, ...]
    query_complete: bool
    query_error_code: str | None
    query_window_start: datetime
    query_window_end: datetime
    has_more: bool = False

    @property
    def query_status(self) -> Literal["complete", "sampled", "degraded"]:
        if self.query_complete:
            return "complete"
        if self.query_error_code == "sample_limit" and self.values:
            return "sampled"
        return "degraded"

    def metadata(self) -> FilterValueMetadata:
        payload: FilterValueMetadata = {
            "query_complete": self.query_complete,
            "query_status": self.query_status,
            "query_window_start": self.query_window_start.isoformat(),
            "query_window_end": self.query_window_end.isoformat(),
        }
        if self.query_error_code is not None:
            payload["query_error_code"] = self.query_error_code
        return payload


@dataclass(frozen=True)
class FilterValueCursorPageRead:
    """One page of a walk through a window.

    ``next_segment_start`` is how wide the next slice should be, not what was
    read: a slice that was too much is offered again with a narrower start.
    """

    values: tuple[str, ...]
    query_window_start: datetime
    query_window_end: datetime
    has_more: bool
    next_segment_end: datetime
    next_segment_start: datetime | None
    next_value_after: str | None
    seen_value_digests: tuple[str, ...]
    browse_status: Literal["continuation", "exhausted"]
    appended_value_digests: tuple[str, ...] = ()
    seen_value_count: int = 0
    complete: bool = True

    def metadata(self) -> FilterValueMetadata:
        payload: FilterValueMetadata = {
            "query_complete": self.complete,
            "query_status": "complete" if self.complete else "degraded",
            "query_window_start": self.query_window_start.isoformat(),
            "query_window_end": self.query_window_end.isoformat(),
        }
        if not self.complete:
            payload["query_error_code"] = "recording_gate_unavailable"
        return payload


@dataclass(frozen=True)
class EndUserFilterValueCursorPageRead:
    values: tuple[str, ...]
    has_more: bool
    next_value_after: str | None
    browse_status: Literal["continuation", "exhausted"]
    complete: bool = True


@dataclass(frozen=True)
class SessionFilterValueCursorPageRead:
    values: tuple[str, ...]
    has_more: bool
    next_value_after: str | None
    browse_status: Literal["continuation", "exhausted"]


def _window(*, lookback_days: int, now: datetime | None) -> tuple[datetime, datetime]:
    if not 1 <= int(lookback_days) <= 365:
        raise ValueError("filter-value lookback must be between 1 and 365 days")
    end = _utc(now or datetime.now(UTC))
    return end - timedelta(days=int(lookback_days)), end


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _value_digest(value: str) -> str:
    return blake2b(value.encode("utf-8"), digest_size=16).hexdigest()


def _projects(project_ids: Iterable[Any]) -> list[str]:
    return list(dict.fromkeys(str(value) for value in project_ids if value))


def _read(
    analytics: TrajectDbQueryService | None,
    sql: str,
    params: dict[str, Any],
    deadline: ReadDeadline | None,
) -> list[tuple[Any, ...]]:
    limit = FILTER_VALUE_READ_TIMEOUT_MS
    return (
        (analytics or TrajectDbQueryService())
        .execute(
            sql,
            params,
            timeout_ms=limit if deadline is None else deadline.remaining_ms(limit),
        )
        .rows
    )


# -- system fields -------------------------------------------------------------------


@dataclass(frozen=True)
class SystemField:
    """How a field is read from ``spans``: its value, and which spans count.
    ``named`` turns stored ids into the values shown, by id."""

    sql: str
    where: tuple[str, ...] = ()
    named: Callable[
        [TrajectDbQueryService | None, list[str], Any], dict[str, str]
    ] | None = None


def _sessions(
    analytics: TrajectDbQueryService | None, ids: list[str], organization: Any = None
) -> dict[str, str]:
    del organization
    reader = TrajectDbSpanReader(None if analytics is None else analytics.client)
    return reader.resolve_session_ids_to_canonical(ids)


def _organization_id(organization: Any) -> str | None:
    value = getattr(organization, "id", organization)
    if value is None or value == "":
        return None
    return str(value)


def _mirrored(
    analytics: TrajectDbQueryService | None,
    table: str,
    columns: str,
    ids: Iterable[str],
    organization: Any = None,
    *,
    organization_column: bool = True,
) -> dict[str, tuple[Any, ...]]:
    found: dict[str, tuple[Any, ...]] = {}
    organization_id = _organization_id(organization)
    if not organization_column:
        ownership = ""
    elif organization_id is None:
        ownership = "AND ifNull(organization_id, '') = ''"
    else:
        ownership = "AND ifNull(organization_id, '') IN ('', {organization_id:String})"
    for batch in batches(sorted(set(ids)), _BATCH):
        params: dict[str, Any] = {"ids": batch}
        if organization_id is not None:
            params["organization_id"] = organization_id
        for row in _read(
            analytics,
            f"SELECT id, {columns} FROM {table} "  # noqa: S608 - fixed names
            f"WHERE id IN {{ids:Array(String)}} AND _peerdb_is_deleted = 0 {ownership}",
            params,
            None,
        ):
            found[str(row[0])] = row[1:]
    return found


def _prompts(
    analytics: TrajectDbQueryService | None,
    ids: list[str],
    organization: Any = None,
) -> dict[str, tuple[str, str]]:
    """``{prompt version id: (prompt name, version label)}``."""
    versions = _mirrored(
        analytics,
        "pg_model_hub_promptversion",
        "original_template_id, template_version",
        ids,
        organization,
        organization_column=False,
    )
    names = _mirrored(
        analytics,
        "pg_model_hub_prompttemplate",
        "name",
        {str(template) for template, _ in versions.values() if template},
        organization,
    )
    return {
        version: (str(names[str(template)][0] or ""), str(label or ""))
        for version, (template, label) in versions.items()
        if str(template) in names
    }


def _prompt_names(
    analytics: TrajectDbQueryService | None, ids: list[str], organization: Any = None
) -> dict[str, str]:
    return {
        key: name for key, (name, _) in _prompts(analytics, ids, organization).items()
    }


def _prompt_versions(
    analytics: TrajectDbQueryService | None, ids: list[str], organization: Any = None
) -> dict[str, str]:
    return {
        key: f"{name} {label}"
        for key, (name, label) in _prompts(analytics, ids, organization).items()
    }


def _prompt_labels(
    analytics: TrajectDbQueryService | None, ids: list[str], organization: Any = None
) -> dict[str, str]:
    labels = _mirrored(
        analytics, "pg_model_hub_promptlabel", "name", ids, organization
    )
    return {key: str(row[0] or "") for key, row in labels.items()}


_CONVERSATION = (f"{TYPE_SQL} = 'conversation'", ROOT_SQL)
# The column ``prompt_version`` holds the id of the version.
_VERSION_SQL = "attributes['prompt_version']"
_LABEL_SQL = "attributes['prompt_label_id']"
SYSTEM_FIELDS: dict[str, SystemField] = {
    "trace_id": SystemField("trace_id"),
    "span_id": SystemField("span_id"),
    "project": SystemField("project_id"),
    "model": SystemField("model"),
    "status": SystemField("status"),
    "provider": SystemField("provider"),
    "observation_type": SystemField(TYPE_SQL),
    "span_kind": SystemField(TYPE_SQL),
    "service_name": SystemField("attributes['service_name']"),
    "name": SystemField("name", (ROOT_SQL,)),
    "trace_name": SystemField("name", (ROOT_SQL,)),
    "span_name": SystemField("name"),
    "environment": SystemField("attributes['environment']"),
    "release": SystemField("attributes['release']"),
    "session": SystemField("session_id", named=_sessions),
    "prompt_name": SystemField(_VERSION_SQL, named=_prompt_names),
    "prompt_version": SystemField(_VERSION_SQL, named=_prompt_versions),
    "prompt_label": SystemField(_LABEL_SQL, named=_prompt_labels),
    # The list filters compare the same expressions.
    **{
        name: SystemField(VOICE_TEXT_METRICS[name], _CONVERSATION)
        for name in ("call_status", "call_id", "call_type", "ended_reason")
    },
    "cost_cents": SystemField(
        f"toString({VOICE_NUMBER_METRICS['cost_cents']})", _CONVERSATION
    ),
}
_TAG_METRICS = frozenset({"tag", "tags"})
SYSTEM_FILTER_VALUE_METRICS = frozenset({*SYSTEM_FIELDS, *_TAG_METRICS})

_TEMPLATE_NAME_SQL = (
    "dictGet('pg_prompt_template_dict', 'name', "
    f"dictGet('pg_prompt_version_dict', 'original_template_id', {_VERSION_SQL}))"
)
# The same names in SQL, only for finding the traces of a name that holds a URL.
_NAME_SQL = {
    "prompt_name": _TEMPLATE_NAME_SQL,
    "prompt_version": (
        f"concat({_TEMPLATE_NAME_SQL}, ' ', "
        f"dictGet('pg_prompt_version_dict', 'template_version', {_VERSION_SQL}))"
    ),
    "prompt_label": f"dictGet('pg_prompt_label_dict', 'name', {_LABEL_SQL})",
}


def _held(sql: str) -> str:
    return f"{sql} IS NOT NULL AND {sql} NOT IN ('', '{NIL_UUID}')"


def system_metric_url_source_spec(metric_name: str) -> tuple[str, str, bool] | None:
    """``(value_sql, held_sql, use_tag_array)`` for ``decide_url_values``."""
    if metric_name in _TAG_METRICS:
        return "", "", True
    if metric_name in {"user", "user_id"}:
        return "end_user_id", _held("end_user_id"), False
    system = SYSTEM_FIELDS.get(metric_name)
    if system is None:
        return None
    return (
        _NAME_SQL.get(metric_name, system.sql),
        " AND ".join([*system.where, _held(system.sql)]),
        False,
    )


def _span_scope(
    projects: Sequence[str], start: datetime, end: datetime
) -> tuple[str, dict[str, Any]]:
    return (
        "project_id IN {projects:Array(String)} AND is_deleted = 0 "
        "AND start_ns >= {from_ns:Int64} AND start_ns < {to_ns:Int64}",
        {"projects": list(projects), "from_ns": to_ns(start), "to_ns": to_ns(end)},
    )


def _tag_names(raw: Any) -> list[str]:
    """The names in a stored tag list, or in one ingested tag. A tag is a name or
    a ``{"name", "color"}`` object, which can be stored as its JSON text."""
    if isinstance(raw, str) and raw[:1] in ("[", "{"):
        try:
            raw = json.loads(raw)
        except ValueError:
            return [raw]
    if isinstance(raw, dict):
        raw = raw.get("name")
    if isinstance(raw, list):
        return [name for item in raw for name in _tag_names(item)]
    return [raw] if isinstance(raw, str) else []


def _tag_values(
    analytics: TrajectDbQueryService | None,
    projects: Sequence[str],
    start: datetime,
    end: datetime,
    deadline: ReadDeadline | None,
) -> set[str]:
    """Every tag of the spans and traces of the window.

    A span or trace a user edited has its saved tags in place of the ingested
    ones, an empty list included. A saved list also counts where only the edit
    lies in the window.
    """
    scope, params = _span_scope(projects, start, end)
    params |= {
        "from_text": datetime_text(start),
        "to_text": datetime_text(end),
        "most": _MAX_NAMED + 1,
    }
    saved = "FROM saved_tags WHERE project_id IN {projects:Array(String)} AND " + LIVE_SQL
    traces = (
        "FROM curated_traces WHERE project_id IN {projects:Array(String)} "
        f"AND {LIVE_SQL} AND created_at >= {{from_text:String}} "
        "AND created_at < {to_text:String}"
    )
    names = _read(
        analytics,
        "SELECT arrayJoin(tags) AS tag FROM spans "  # noqa: S608 - fixed SQL
        f"WHERE {scope} AND span_id NOT IN "
        f"(SELECT entity_id {saved} AND entity_type = '{ENTITY_SPAN}') "
        "GROUP BY tag LIMIT {most:UInt32}",
        params,
        deadline,
    )
    lists = _read(
        analytics,
        f"SELECT DISTINCT tags {traces} AND trace_id NOT IN "
        f"(SELECT entity_id {saved} AND entity_type = '{ENTITY_TRACE}') "
        "LIMIT {most:UInt32}",
        params,
        deadline,
    )
    if len(names) > _MAX_NAMED or len(lists) > _MAX_NAMED:
        raise ReadDeadlineExceeded("too many tags for one read")
    for entity, owners in (
        (ENTITY_SPAN, f"SELECT span_id FROM spans WHERE {scope}"),
        (ENTITY_TRACE, f"SELECT trace_id {traces}"),
    ):
        lists += _read(
            analytics,
            f"SELECT DISTINCT tags {saved} AND entity_type = '{entity}' "
            "AND ((version >= {from_ns:Int64} AND version < {to_ns:Int64}) "
            f"OR entity_id IN ({owners})) LIMIT {{most:UInt32}}",
            params,
            deadline,
        )
    return {name for (raw,) in [*names, *lists] for name in _tag_names(raw)}


def _system_values(
    analytics: TrajectDbQueryService | None,
    projects: Sequence[str],
    metric_name: str,
    start: datetime,
    end: datetime,
    *,
    search: str,
    after: str | None,
    limit: int,
    deadline: ReadDeadline | None,
    organization: Any = None,
) -> list[str]:
    """The first ``limit`` values after ``after``, in order."""
    system = SYSTEM_FIELDS.get(metric_name)
    if metric_name not in _TAG_METRICS and system is None:
        raise ValueError("unsupported system filter-value metric")
    if system is not None and system.named is None:
        scope, params = _span_scope(projects, start, end)
        where = [scope, *system.where, _held(system.sql)]
        if search:
            where.append(f"{system.sql} ILIKE {{needle:String}}")
            params["needle"] = contains_pattern(search)
        if after is not None:
            where.append(f"{system.sql} > {{after:String}}")
            params["after"] = after
        rows = _read(
            analytics,
            f"SELECT {system.sql} AS val FROM spans "  # noqa: S608 - fixed SQL
            f"WHERE {' AND '.join(where)} "
            "GROUP BY val ORDER BY val LIMIT {rows:UInt32}",
            {**params, "rows": limit},
            deadline,
        )
        return [str(row[0]) for row in rows]
    if system is None:
        values = _tag_values(analytics, projects, start, end, deadline)
    else:
        scope, params = _span_scope(projects, start, end)
        rows = _read(
            analytics,
            f"SELECT {system.sql} AS raw FROM spans "  # noqa: S608 - fixed SQL
            f"WHERE {' AND '.join([scope, *system.where, _held(system.sql)])} "
            "GROUP BY raw LIMIT {most:UInt32}",
            {**params, "most": _MAX_NAMED + 1},
            deadline,
        )
        if len(rows) > _MAX_NAMED:
            raise ReadDeadlineExceeded("too many ids for one read")
        values = set(
            system.named(analytics, [str(row[0]) for row in rows], organization).values()
        )
    needle = search.casefold()
    return sorted(
        value
        for value in values
        if value.strip()
        and needle in value.casefold()
        and (after is None or value > after)
    )[:limit]


def _gate_system_filter_values(
    values: Sequence[str],
    *,
    project_ids: Sequence[str],
    metric_name: str,
    window_start: datetime | None,
    window_end: datetime | None,
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
    memo: dict[Any, Any] | None = None,
) -> tuple[tuple[str, ...], frozenset[str]]:
    """``(the values that may be shown, those that may not)``."""
    held = tuple(dict.fromkeys(value for value in values if value_holds_a_url(value)))
    if not held:
        return tuple(values), frozenset()
    dropped = frozenset(held)
    spec = system_metric_url_source_spec(metric_name)
    if spec is not None:
        value_sql, held_sql, use_tag_array = spec
        dropped -= decide_url_values(
            held,
            project_ids=project_ids,
            value_sql=value_sql,
            held_sql=held_sql,
            window_start=window_start,
            window_end=window_end,
            use_tag_array=use_tag_array,
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
            memo=memo,
        ).served
    return tuple(value for value in values if value not in dropped), dropped


def read_span_system_filter_values(
    analytics: TrajectDbQueryService | None,
    *,
    project_ids: Sequence[Any],
    metric_name: str,
    search: str = "",
    limit: int = FILTER_VALUE_LEGACY_MAX,
    lookback_days: int = 7,
    now: datetime | None = None,
    deadline: ReadDeadline | None = None,
    organization: Any = None,
    trace_execute: EvidenceExecute | None = None,
) -> FilterValueRead:
    """The values of a field in the last days, in order. More than ``limit`` of
    them make the answer a sample (``sample_limit``); a failed read raises."""
    if not 1 <= int(limit) <= FILTER_VALUE_LEGACY_MAX:
        raise ValueError(
            f"filter-value limit must be between 1 and {FILTER_VALUE_LEGACY_MAX}"
        )
    if metric_name not in SYSTEM_FILTER_VALUE_METRICS:
        raise ValueError("unsupported system filter-value metric")
    start, end = _window(lookback_days=lookback_days, now=now)
    projects = _projects(project_ids)
    if not projects:
        return FilterValueRead((), True, None, start, end)
    rows = _system_values(
        analytics, projects, metric_name, start, end,
        search=search, after=None, limit=int(limit) + 1, deadline=deadline,
        organization=organization,
    )  # fmt: skip
    more = len(rows) > int(limit)
    values, _ = _gate_system_filter_values(
        rows[: int(limit)],
        project_ids=projects,
        metric_name=metric_name,
        window_start=start,
        window_end=end,
        organization=organization,
        deadline=deadline,
        trace_execute=trace_execute,
    )
    return FilterValueRead(
        values, not more, "sample_limit" if more else None, start, end, has_more=more
    )


def read_span_system_filter_value_cursor_page(
    analytics: TrajectDbQueryService | None,
    *,
    project_ids: Sequence[Any],
    metric_name: str,
    page_size: int,
    window_start: datetime,
    window_end: datetime,
    search: str = "",
    segment_end: datetime | None = None,
    segment_start: datetime | None = None,
    value_after: str | None = None,
    seen_value_digests: tuple[str, ...] = (),
    seen_value_contains: Callable[[str], bool] | None = None,
    seen_value_count: int | None = None,
    deadline: ReadDeadline | None = None,
    organization: Any = None,
    trace_execute: EvidenceExecute | None = None,
) -> FilterValueCursorPageRead:
    """The next values of a field that no earlier page showed, slice by slice
    from the newest end of the window."""
    if not 1 <= int(page_size) <= FILTER_VALUE_MAX_PAGE_SIZE:
        raise ValueError(
            f"filter-value page_size must be between 1 and {FILTER_VALUE_MAX_PAGE_SIZE}"
        )
    if metric_name not in SYSTEM_FILTER_VALUE_METRICS:
        raise ValueError("unsupported system filter-value metric")
    deadline = deadline or ReadDeadline.start(FILTER_VALUE_READ_TIMEOUT_MS)
    start, end = _utc(window_start), _utc(window_end)
    slice_end = _utc(segment_end or end)
    if start >= end or not start < slice_end <= end:
        raise ValueError("invalid system filter-value cursor window")
    slice_start = None if segment_start is None else _utc(segment_start)
    if slice_start is not None and not (
        start <= slice_start < slice_end
        and slice_end - slice_start <= FILTER_VALUE_CURSOR_MAX_SEGMENT
    ):
        raise ValueError("invalid system filter-value segment cursor")
    if value_after is not None and slice_start is None:
        raise ValueError("system filter-value keyset requires a segment")
    seen = tuple(dict.fromkeys(str(value) for value in seen_value_digests))
    if any(
        len(digest) != 32 or not set(digest) <= set("0123456789abcdef") for digest in seen
    ):
        raise ValueError("invalid system filter-value seen state")
    earlier = len(seen) if seen_value_count is None else int(seen_value_count)
    if earlier < len(seen):
        raise ValueError("invalid system filter-value seen state")
    projects = _projects(project_ids)
    if not projects:
        return FilterValueCursorPageRead(
            (), start, end, False, start, None, None, seen, "exhausted"
        )

    known = set(seen)
    width = (
        FILTER_VALUE_CURSOR_INITIAL_SEGMENT
        if slice_start is None
        else slice_end - slice_start
    )
    after = value_after
    # Where a page may resume: after a value that was shown or seen. One that was
    # left out must not be named in a cursor.
    safe_after = value_after
    emitted: list[str] = []
    digests: list[str] = []
    memo: dict[Any, Any] = {}

    def place() -> tuple[datetime, datetime, str | None]:
        return slice_end, slice_start or max(start, slice_end - width), safe_after

    first = place()
    queries = 0
    while (
        slice_end > start
        and len(emitted) < int(page_size)
        and queries < FILTER_VALUE_CURSOR_MAX_QUERIES
    ):
        slice_start = slice_start or max(start, slice_end - width)
        queries += 1
        try:
            rows = _system_values(
                analytics, projects, metric_name, slice_start, slice_end,
                search=search, after=after,
                limit=FILTER_VALUE_CURSOR_SCAN_LIMIT, deadline=deadline,
                organization=organization,
            )  # fmt: skip
        except Exception as exc:
            if not is_read_overrun(exc):
                raise
            narrower = max(FILTER_VALUE_CURSOR_MIN_SEGMENT, (slice_end - slice_start) / 2)
            out_of_time = deadline.elapsed_ms() + 25 >= deadline.total_ms
            if narrower >= slice_end - slice_start or out_of_time:
                # What was found before this slice is still a page.
                if emitted or place() != first:
                    break
                raise
            width, after, safe_after = narrower, None, None
            slice_start = max(start, slice_end - width)
            continue
        _, dropped = _gate_system_filter_values(
            rows,
            project_ids=projects,
            metric_name=metric_name,
            window_start=slice_start,
            window_end=slice_end,
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
            memo=memo,
        )
        before = len(emitted)
        for value in rows:
            after = value
            if value in dropped:
                continue
            safe_after = value
            digest = _value_digest(value)
            if digest in known or (
                seen_value_contains is not None and seen_value_contains(digest)
            ):
                continue
            known.add(digest)
            emitted.append(value)
            digests.append(digest)
            if len(emitted) >= int(page_size):
                break
        if len(emitted) >= int(page_size) and rows and after != rows[-1]:
            break
        if len(rows) == FILTER_VALUE_CURSOR_SCAN_LIMIT:
            continue
        slice_end, slice_start, after, safe_after = slice_start, None, None, None
        if len(emitted) == before:
            width = min(width * 2, FILTER_VALUE_CURSOR_MAX_SEGMENT)

    has_more = slice_end > start
    next_end, next_start, next_after = place()
    if has_more and place() == first and not emitted:
        # A slice full of values that may not be shown: there is no place to go
        # on from that would not name one.
        return FilterValueCursorPageRead(
            (), start, end, False, next_end, None, None, seen, "exhausted",
            (), earlier, complete=False,
        )  # fmt: skip
    return FilterValueCursorPageRead(
        tuple(emitted),
        start,
        end,
        has_more,
        next_end,
        next_start if has_more else None,
        next_after if has_more else None,
        (*seen, *digests) if earlier == len(seen) else tuple(digests),
        "continuation" if has_more else "exhausted",
        tuple(digests),
        earlier + len(digests),
    )


# -- users and sessions ----------------------------------------------------------------

_USER_COLUMNS = frozenset({"user_id", "user_id_type", "user_id_hash"})


def _user_column(source_column: str) -> str:
    if source_column not in _USER_COLUMNS:
        raise ValueError("unsupported end-user filter-value column")
    return source_column


def gate_end_user_filter_values(
    analytics: TrajectDbQueryService | None,
    values: Sequence[str],
    *,
    project_ids: Sequence[Any],
    source_column: str,
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
    memo: dict[Any, Any] | None = None,
) -> tuple[tuple[str, ...], bool]:
    """The values that may be shown: one with a URL needs a user of that name with
    a trace that keeps its recordings. The answer is always complete (True)."""
    column = _user_column(source_column)
    held = tuple(dict.fromkeys(value for value in values if value_holds_a_url(value)))
    if not held:
        return tuple(values), True
    projects = _projects(project_ids)
    users: dict[str, list[str]] = {}
    try:
        if projects:
            for value, user in _read(
                analytics,
                f"SELECT DISTINCT {column}, end_user_id "  # noqa: S608 - fixed name
                "FROM curated_end_users WHERE project_id IN {projects:Array(String)} "
                f"AND {LIVE_SQL} AND {column} IN {{held:Array(String)}} "
                "LIMIT {most:UInt32}",
                {
                    "projects": projects,
                    "held": list(held),
                    "most": max(256, len(held) * DEFAULT_URL_SOURCE_TRACES),
                },
                deadline,
            ):
                users.setdefault(str(value), []).append(str(user))
    except Exception as exc:  # noqa: BLE001 - what cannot be checked is left out
        logger.warning(
            "end_user_url_value_unverified",
            values=len(held),
            error_type=type(exc).__name__,
        )
    served: frozenset[str] = frozenset()
    if users:
        served = decide_url_values(
            list(dict.fromkeys(user for ids in users.values() for user in ids)),
            project_ids=projects,
            value_sql="end_user_id",
            held_sql=_held("end_user_id"),
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
            memo=memo,
        ).served
    dropped = {value for value in held if not served.intersection(users.get(value, ()))}
    return tuple(value for value in values if value not in dropped), True


def read_end_user_filter_value_cursor_page(
    analytics: TrajectDbQueryService | None,
    *,
    project_ids: Sequence[Any],
    source_column: Literal["user_id", "user_id_type", "user_id_hash"],
    page_size: int,
    search: str = "",
    value_after: str | None = None,
    deadline: ReadDeadline | None = None,
    organization: Any = None,
    trace_execute: EvidenceExecute | None = None,
) -> EndUserFilterValueCursorPageRead:
    """The next names, types or hashes of the projects' users, in order."""
    column = _user_column(source_column)
    if not 1 <= int(page_size) <= FILTER_VALUE_MAX_PAGE_SIZE:
        raise ValueError(
            f"filter-value page_size must be between 1 and {FILTER_VALUE_MAX_PAGE_SIZE}"
        )
    projects = _projects(project_ids)
    if not projects:
        return EndUserFilterValueCursorPageRead((), False, None, "exhausted")
    where = [
        "project_id IN {projects:Array(String)}",
        LIVE_SQL,
        f"{column} IS NOT NULL",
        f"{column} != ''",
    ]
    params: dict[str, Any] = {"projects": projects, "rows": int(page_size) + 1}
    if search:
        where.append(f"{column} ILIKE {{needle:String}}")
        params["needle"] = contains_pattern(search)
    emitted: list[str] = []
    memo: dict[Any, Any] = {}
    after = value_after
    for _ in range(FILTER_VALUE_CURSOR_MAX_QUERIES):
        bound = list(where)
        if after is not None:
            bound.append(f"{column} > {{after:String}}")
            params["after"] = after
        rows = [
            str(row[0])
            for row in _read(
                analytics,
                f"SELECT {column} AS val FROM curated_end_users "  # noqa: S608
                f"WHERE {' AND '.join(bound)} "
                "GROUP BY val ORDER BY val LIMIT {rows:UInt32}",
                params,
                deadline,
            )
        ]
        more = len(rows) > int(page_size)
        batch = rows[: int(page_size)]
        kept, _ = gate_end_user_filter_values(
            analytics,
            batch,
            project_ids=projects,
            source_column=column,
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
            memo=memo,
        )
        room = int(page_size) - len(emitted)
        emitted.extend(kept[:room])
        more = more or len(kept) > room
        if len(emitted) >= int(page_size) or not more:
            return EndUserFilterValueCursorPageRead(
                tuple(emitted),
                more,
                emitted[-1] if more else None,
                "continuation" if more else "exhausted",
            )
        after = batch[-1]
    if emitted:
        return EndUserFilterValueCursorPageRead(
            tuple(emitted), True, emitted[-1], "continuation"
        )
    return EndUserFilterValueCursorPageRead((), False, None, "exhausted", complete=False)


def gate_session_filter_options(
    options: Sequence[dict[str, Any]],
    *,
    project_ids: Sequence[Any],
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
    memo: dict[Any, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """The session options that may be shown: one whose id, label or description
    holds a URL needs a trace of the session that keeps its recordings. The answer
    is always complete (True)."""
    held = [
        any(
            value_holds_a_url(option.get(name))
            for name in ("value", "label", "description")
        )
        for option in options
    ]
    sessions = [
        option["value"]
        for option, url in zip(options, held, strict=True)
        if url and isinstance(option.get("value"), str) and option["value"]
    ]
    projects = _projects(project_ids)
    served: frozenset[str] = frozenset()
    if sessions and projects:
        served = decide_url_values(
            sessions,
            project_ids=projects,
            value_sql="session_id",
            held_sql=_held("session_id"),
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
            memo=memo,
        ).served
    return [
        option
        for option, url in zip(options, held, strict=True)
        if not url or option.get("value") in served
    ], True


def read_session_filter_value_cursor_page(
    analytics: TrajectDbQueryService | None,
    *,
    project_ids: Sequence[Any],
    page_size: int,
    search: str = "",
    value_after: str | None = None,
    overlay_session_ids: Sequence[Any] = (),
    deadline: ReadDeadline | None = None,
) -> SessionFilterValueCursorPageRead:
    """The next sessions of the projects by id.

    ``search`` looks in the sender's session id and in our own;
    ``overlay_session_ids`` are the sessions whose name in Postgres matches. A
    migrated session has several rows and is shown once, under its surviving id,
    at the place of the first of its rows that match. ``next_value_after`` is that
    place, so it need not be the last value.
    """
    if not 1 <= int(page_size) <= FILTER_VALUE_MAX_PAGE_SIZE:
        raise ValueError(
            f"filter-value page_size must be between 1 and {FILTER_VALUE_MAX_PAGE_SIZE}"
        )
    projects = _projects(project_ids)
    if not projects:
        return SessionFilterValueCursorPageRead((), False, None, "exhausted")
    reader = TrajectDbSpanReader(
        None if analytics is None else analytics.client,
        deadline=deadline,
        timeout_ms=FILTER_VALUE_READ_TIMEOUT_MS,
    )
    where = [
        "project_id IN {projects:Array(String)}",
        LIVE_SQL,
        f"trace_session_id != '{NIL_UUID}'",
    ]
    params: dict[str, Any] = {"projects": projects}
    if search:
        found = [
            "external_session_id ILIKE {needle:String}",
            "trace_session_id ILIKE {needle:String}",
        ]
        params["needle"] = contains_pattern(search)
        if named := _projects(overlay_session_ids):
            _, aliases = reader.resolve_ids(SESSION_REMAP, named)
            found.append("trace_session_id IN {named:Array(String)}")
            params["named"] = sorted(aliases)
        where.append(f"({' OR '.join(found)})")
    matching = (
        "FROM curated_trace_sessions WHERE " + " AND ".join(where)  # noqa: S608
    )
    values: list[str] = []
    after = value_after or ""
    while True:
        rows = [
            str(row[0])
            for row in reader.query(
                f"SELECT trace_session_id AS raw {matching} "
                "AND trace_session_id > {after:String} "
                "GROUP BY raw ORDER BY raw LIMIT {rows:UInt32}",
                {**params, "after": after, "rows": int(page_size) + 1},
            )
        ]
        groups = reader.remap_groups(SESSION_REMAP, rows)
        if groups:
            # The rows of each group that match, to show it at the first of them.
            members = [
                str(row[0])
                for batch in batches(sorted(groups), _BATCH)
                for row in reader.query(
                    f"SELECT DISTINCT trace_session_id {matching} "
                    "AND trace_session_id IN {members:Array(String)}",
                    {**params, "members": batch},
                )
            ]
            first: dict[str, str] = {}
            for raw in sorted(members, reverse=True):
                first[groups[raw]] = raw
        for raw in rows:
            survivor = groups.get(raw, raw)
            if raw in groups and first[survivor] != raw:
                after = raw
                continue
            if len(values) == int(page_size):
                return SessionFilterValueCursorPageRead(
                    tuple(values), True, after, "continuation"
                )
            values.append(survivor)
            after = raw
        if len(rows) <= int(page_size):
            return SessionFilterValueCursorPageRead(
                tuple(values), False, None, "exhausted"
            )


def read_session_message_filter_values(
    analytics: TrajectDbQueryService | None,
    *,
    project_id: str,
    message_position: str,
    search: str = "",
    page: int = 0,
    page_size: int = FILTER_VALUE_MAX_PAGE_SIZE,
    lookback_days: int = 30,
    now: datetime | None = None,
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
) -> FilterValueRead:
    """One numbered page of the first or last messages of the project's sessions:
    the input of the earliest or latest root span."""
    if message_position not in {"first", "last"}:
        raise ValueError("message_position must be first or last")
    if page < 0 or not 1 <= int(page_size) <= FILTER_VALUE_LEGACY_MAX:
        raise ValueError(
            "session filter-value page_size must be between 1 and "
            f"{FILTER_VALUE_LEGACY_MAX}"
        )
    start, end = _window(lookback_days=lookback_days, now=now)
    deadline = deadline or ReadDeadline.start(FILTER_VALUE_READ_TIMEOUT_MS)
    reader = TrajectDbSpanReader(
        None if analytics is None else analytics.client, deadline=deadline
    )
    scope, params = _span_scope([str(project_id)], start, end)
    # Which span is a root costs a whole span to know, so the sessions' traces are
    # ordered by their first span, and a trace's root is read only when its turn
    # comes.
    traces = reader.query(
        "SELECT session_id, trace_id, min(start_ns) AS began "  # noqa: S608
        f"FROM spans WHERE {scope} AND {_held('session_id')} "
        "GROUP BY session_id, trace_id",
        params,
    )
    sessions = reader.resolve_session_ids_to_canonical(row[0] for row in traces)
    waiting: dict[str, list[str]] = {}
    for session, trace_id, _ in sorted(
        traces, key=lambda row: (row[2], row[1]), reverse=message_position == "first"
    ):
        waiting.setdefault(sessions[session], []).append(trace_id)
    sources: dict[str, list[tuple[str, str]]] = {}
    one = SpanReadScope.of(project_id=str(project_id))
    while waiting:
        turn = {session: ids.pop() for session, ids in waiting.items()}
        roots = reader.first_roots(
            one,
            sorted(set(turn.values())),
            ["input"],
            where=[
                _held("session_id"),
                "start_ns >= {from_ns:Int64}",
                "start_ns < {to_ns:Int64}",
            ],
            params={"from_ns": to_ns(start), "to_ns": to_ns(end)},
        )
        for session, trace_id in turn.items():
            root = roots.get(trace_id)
            if root is None:
                continue
            waiting[session] = []
            if text := str(root["input"] or ""):
                sources.setdefault(text, []).append((str(project_id), trace_id))
        waiting = {session: ids for session, ids in waiting.items() if ids}
    needle = search.casefold()
    matching = sorted(text for text in sources if needle in text.casefold())
    first = int(page) * int(page_size)
    shown = matching[first : first + int(page_size)]
    held = {text: sources[text] for text in shown if value_holds_a_url(text)}
    if held:
        shown = [
            text
            for text in shown
            if text not in held
            or _keeps_one(held, text, organization, deadline, trace_execute)
        ]
    return FilterValueRead(
        tuple(shown),
        True,
        None,
        start,
        end,
        has_more=len(matching) > first + int(page_size),
    )


def _keeps_one(
    held: dict[str, list[tuple[str, str]]],
    text: str,
    organization: Any,
    deadline: ReadDeadline,
    trace_execute: EvidenceExecute | None,
) -> bool:
    from tracer.services import simulation_recordings as recordings

    keys = [
        recordings.trace_evidence_key(*key)
        for key in held[text][:DEFAULT_URL_SOURCE_TRACES]
    ]
    try:
        withheld = withheld_traces(
            {text: keys},
            attribute_key=None,
            organization=organization,
            execute=trace_execute or recordings.evidence_execute,
            deadline=deadline,
            memo={},
        )
    except Exception as exc:  # noqa: BLE001 - what cannot be checked is left out
        logger.warning(
            "session_message_url_value_unverified", error_type=type(exc).__name__
        )
        return False
    return any(key not in withheld for key in keys)


__all__ = [
    "FILTER_VALUE_CURSOR_INITIAL_SEGMENT",
    "FILTER_VALUE_CURSOR_MAX_QUERIES",
    "FILTER_VALUE_CURSOR_MAX_SEGMENT",
    "FILTER_VALUE_CURSOR_MIN_SEGMENT",
    "FILTER_VALUE_CURSOR_SCAN_LIMIT",
    "FILTER_VALUE_LEGACY_MAX",
    "FILTER_VALUE_MAX_PAGE_SIZE",
    "FILTER_VALUE_READ_SETTINGS",
    "FILTER_VALUE_READ_TIMEOUT_MS",
    "SYSTEM_FILTER_VALUE_METRICS",
    "EndUserFilterValueCursorPageRead",
    "FilterValueCursorPageRead",
    "FilterValueRead",
    "SessionFilterValueCursorPageRead",
    "gate_end_user_filter_values",
    "gate_session_filter_options",
    "read_end_user_filter_value_cursor_page",
    "read_session_filter_value_cursor_page",
    "read_session_message_filter_values",
    "read_span_system_filter_value_cursor_page",
    "read_span_system_filter_values",
    "system_metric_url_source_spec",
]
