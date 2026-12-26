"""Finite, latest-state ClickHouse reads for tracing filter-value pickers.

These selectors never use ``FINAL`` or ``timeout_overflow_mode=break``. Every
physical span is collapsed with ``argMax(_version)`` before liveness, root-span,
or value predicates are applied. A server budget failure therefore becomes an
explicit degraded API response instead of a falsely exact empty picker.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import blake2b
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

import structlog
from django.conf import settings

from tracer.services.clickhouse.query_builders.voice_filter_expressions import (
    VOICE_CALL_ID_FILTER_EXPRESSION,
    VOICE_CALL_STATUS_FILTER_EXPRESSION,
    VOICE_CALL_TYPE_FILTER_EXPRESSION,
    VOICE_COST_CENTS_FILTER_EXPRESSION,
    VOICE_ENDED_REASON_FILTER_EXPRESSION,
)
from tracer.services.clickhouse.query_service import QueryExecutor
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2.id_remap_sql import (
    NIL_UUID,
    remap_left_join,
    resolved_id_expr,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ENVIRONMENT_READ_SQL,
    RELEASE_READ_SQL,
    rewrite_v1_sql_to_v2,
)
from tracer.services.clickhouse.v2.saved_tags_flag import (
    saved_tags_enabled,
    saved_tags_joinable,
)
from tracer.services.clickhouse.v2.saved_tags_overlay import (
    latest_saved_tags_select,
)
from tracer.services.clickhouse.value_recording_gate import (
    DEFAULT_URL_SOURCE_TRACES,
    UrlValueVerdicts,
    decide_url_values,
    is_over_budget,
    value_holds_a_url,
)

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import EvidenceExecute

logger = structlog.get_logger(__name__)

# Keep two seconds of the product's ten-second SLA for HTTP serialization and
# transport. Adjacent exact slices share this selector-owned wall.
FILTER_VALUE_READ_TIMEOUT_MS = settings.FILTER_VALUE_READ_TIMEOUT_MS
FILTER_VALUE_MAX_BYTES_TO_READ = settings.OBSERVABILITY_LIST_MAX_BYTES
FILTER_VALUE_MAX_MEMORY_USAGE = settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES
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

FILTER_VALUE_READ_SETTINGS: dict[str, Any] = {
    "max_threads": settings.FILTER_VALUE_READ_MAX_THREADS,
    "read_overflow_mode": "throw",
    "max_bytes_to_read": FILTER_VALUE_MAX_BYTES_TO_READ,
    "max_memory_usage": FILTER_VALUE_MAX_MEMORY_USAGE,
    "max_result_bytes": settings.DASHBOARD_FILTER_VALUE_MAX_RESULT_BYTES,
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
}

_SYSTEM_VALUE_SOURCE_COLUMNS = {
    "trace_id": "trace_id",
    "span_id": "id",
    "project": "project_id",
    "model": "model",
    "status": "status",
    "provider": "provider",
    "observation_type": "observation_type",
    "span_kind": "observation_type",
    "service_name": "service_name",
    "name": "name",
    "trace_name": "name",
    "span_name": "name",
    "session": "trace_session_id",
    "user": "end_user_id",
    "user_id": "end_user_id",
    "tag": "tags",
    "prompt_name": "prompt_version_id",
    "prompt_version": "prompt_version_id",
    "prompt_label": "prompt_label_id",
}
_VOICE_SYSTEM_VALUE_EXPRESSIONS = {
    "call_status": rewrite_v1_sql_to_v2(VOICE_CALL_STATUS_FILTER_EXPRESSION),
    "cost_cents": rewrite_v1_sql_to_v2(VOICE_COST_CENTS_FILTER_EXPRESSION),
    "call_id": rewrite_v1_sql_to_v2(VOICE_CALL_ID_FILTER_EXPRESSION),
    "call_type": rewrite_v1_sql_to_v2(VOICE_CALL_TYPE_FILTER_EXPRESSION),
    "ended_reason": rewrite_v1_sql_to_v2(VOICE_ENDED_REASON_FILTER_EXPRESSION),
}
_ENVIRONMENT_RELEASE_VALUE_EXPRESSIONS = {
    "environment": ENVIRONMENT_READ_SQL,
    "release": RELEASE_READ_SQL,
}
SYSTEM_FILTER_VALUE_METRICS = frozenset(
    {
        *_SYSTEM_VALUE_SOURCE_COLUMNS,
        *_VOICE_SYSTEM_VALUE_EXPRESSIONS,
        *_ENVIRONMENT_RELEASE_VALUE_EXPRESSIONS,
    }
)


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
    """One exact page in a finite retained-data value walk.

    ``next_segment_start`` is a retry-width hint, not a coverage claim.  When
    ClickHouse rejects a speculative slice, a response may carry the same
    ``next_segment_end`` with a narrower start; no retained row was skipped.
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
        if not self.complete:
            return {
                "query_complete": False,
                "query_status": "degraded",
                "query_error_code": "recording_gate_unavailable",
                "query_window_start": self.query_window_start.isoformat(),
                "query_window_end": self.query_window_end.isoformat(),
            }
        return {
            "query_complete": True,
            "query_status": "complete",
            "query_window_start": self.query_window_start.isoformat(),
            "query_window_end": self.query_window_end.isoformat(),
        }


@dataclass(frozen=True)
class EndUserFilterValueCursorPageRead:
    """One exact keyset page from the curated end-user dimension."""

    values: tuple[str, ...]
    has_more: bool
    next_value_after: str | None
    browse_status: Literal["continuation", "exhausted"]
    complete: bool = True


@dataclass(frozen=True)
class SessionFilterValueCursorPageRead:
    """One exact keyset page from the curated trace-session dimension."""

    values: tuple[str, ...]
    has_more: bool
    next_value_after: str | None
    browse_status: Literal["continuation", "exhausted"]


def _window(*, lookback_days: int, now: datetime | None) -> tuple[datetime, datetime]:
    if not 1 <= int(lookback_days) <= 365:
        raise ValueError("filter-value lookback must be between 1 and 365 days")
    end = now or datetime.now(UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    else:
        end = end.astimezone(UTC)
    return end - timedelta(days=int(lookback_days)), end


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _value_digest(value: str) -> str:
    return blake2b(value.encode("utf-8"), digest_size=16).hexdigest()


def _latest_tag_value_cte() -> str:
    """One ``latest_spans`` row per span or trace carrying tags to suggest.

    Span tags, trace tags and saved tags share the lookback window. A saved row
    replaces the ingested tags of its entity (an explicit empty list included),
    so a removed tag drops out once nothing carries it. Saved rows of entities
    with no ingested row in the window count when they were written in it.
    Used only while ``saved_tags_joinable()`` (flag on, table present).
    """

    saved_span_tags = latest_saved_tags_select(
        "project_id IN %(project_ids)s AND entity_type = 'span'"
    )
    saved_trace_tags = latest_saved_tags_select(
        "project_id IN %(project_ids)s AND entity_type = 'trace'"
    )
    return f"""
        span_tag_rows AS (
            SELECT
                project_id,
                id AS entity_id,
                argMax(is_deleted, _version) AS latest_is_deleted,
                argMax(tuple(tags), _version).1 AS raw_value
            FROM spans
            PREWHERE project_id IN %(project_ids)s
              AND start_time >= %(window_start)s
              AND start_time < %(window_end)s
            GROUP BY project_id, trace_id, id, start_time
        ),
        trace_tag_rows AS (
            SELECT
                project_id,
                toString(id) AS entity_id,
                argMax(is_deleted, _version) AS latest_is_deleted,
                argMax(tuple(tags), _version).1 AS raw_value
            FROM traces
            PREWHERE project_id IN %(project_ids)s
              AND created_at >= %(window_start)s
              AND created_at < %(window_end)s
            GROUP BY project_id, id
        ),
        saved_span_tags AS ({saved_span_tags}),
        saved_trace_tags AS ({saved_trace_tags}),
        latest_spans AS (
            SELECT latest_is_deleted, raw_value
            FROM (
                SELECT
                    ingested.latest_is_deleted AS latest_is_deleted,
                    if(
                        saved.entity_id != '', saved.latest_tags, ingested.raw_value
                    ) AS raw_value
                FROM span_tag_rows AS ingested
                LEFT JOIN saved_span_tags AS saved
                    ON saved.project_id = ingested.project_id
                    AND saved.entity_id = ingested.entity_id
                UNION ALL
                SELECT
                    ingested.latest_is_deleted AS latest_is_deleted,
                    if(
                        saved.entity_id != '', saved.latest_tags, ingested.raw_value
                    ) AS raw_value
                FROM trace_tag_rows AS ingested
                LEFT JOIN saved_trace_tags AS saved
                    ON saved.project_id = ingested.project_id
                    AND saved.entity_id = ingested.entity_id
                UNION ALL
                SELECT 0 AS latest_is_deleted, latest_tags AS raw_value
                FROM saved_span_tags
                WHERE latest_version >= %(window_start)s
                  AND latest_version < %(window_end)s
                  AND (project_id, entity_id) NOT IN (
                      SELECT project_id, entity_id FROM span_tag_rows
                  )
                UNION ALL
                SELECT 0 AS latest_is_deleted, latest_tags AS raw_value
                FROM saved_trace_tags
                WHERE latest_version >= %(window_start)s
                  AND latest_version < %(window_end)s
                  AND (project_id, entity_id) NOT IN (
                      SELECT project_id, entity_id FROM trace_tag_rows
                  )
            )
        )
    """


def _latest_span_value_cte(source_column: str) -> str:
    if source_column == "tags" and saved_tags_joinable():
        return _latest_tag_value_cte()
    return f"""
        latest_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(is_deleted, _version) AS latest_is_deleted,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(tuple({source_column}), _version).1 AS raw_value
            FROM spans
            PREWHERE project_id IN %(project_ids)s
              AND start_time >= %(window_start)s
              AND start_time < %(window_end)s
            GROUP BY project_id, trace_id, id, start_time
        )
    """


def _latest_voice_value_cte() -> str:
    """Latest root fields needed by normalized voice response expressions."""

    return """
        latest_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(is_deleted, _version) AS latest_is_deleted,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(observation_type, _version) AS latest_observation_type,
                argMax(tuple(provider), _version).1 AS provider,
                argMax(tuple(cost), _version).1 AS cost,
                argMax(attrs_string, _version) AS attrs_string,
                argMax(attrs_number, _version) AS attrs_number,
                argMax(tuple(attributes_extra), _version).1 AS attributes_extra
            FROM spans
            PREWHERE project_id IN %(project_ids)s
              AND start_time >= %(window_start)s
              AND start_time < %(window_end)s
            GROUP BY project_id, trace_id, id, start_time
        )
    """


def _system_value_expression(metric_name: str) -> tuple[str, str]:
    """Return the code-owned value expression and any remap join."""

    if metric_name == "session":
        join = remap_left_join(
            "latest_spans.raw_value",
            "trace_session_id_remap",
            "filter_value_session_remap",
        )
        value = resolved_id_expr("latest_spans.raw_value", "filter_value_session_remap")
        return value, join
    if metric_name == "tag":
        if not saved_tags_enabled():
            return "arrayJoin(JSONExtract(latest_spans.raw_value, 'Array(String)'))", ""
        # A saved tag is a string or a ``{"name", "color"}`` object; suggest
        # the name either way, never the colour.
        return (
            "arrayJoin(arrayFilter(tag_name -> tag_name != '', arrayMap("
            "tag_item -> if(toString(JSONType(tag_item)) = 'Object', "
            "JSONExtractString(tag_item, 'name'), JSONExtractString(tag_item)), "
            "JSONExtractArrayRaw(latest_spans.raw_value))))",
            "",
        )
    if metric_name == "prompt_name":
        return "dictGet('prompt_dict', 'prompt_name', latest_spans.raw_value)", ""
    if metric_name == "prompt_version":
        return (
            "dictGet('prompt_dict', 'template_version', latest_spans.raw_value)",
            "",
        )
    if metric_name == "prompt_label":
        return "dictGet('prompt_label_dict', 'name', latest_spans.raw_value)", ""
    return "latest_spans.raw_value", ""


def _system_metric_value_source(metric_name: str) -> tuple[str, str, str]:
    """Return ``(latest_value_cte, value_expression, join)`` for a system metric."""

    voice_expression = _VOICE_SYSTEM_VALUE_EXPRESSIONS.get(metric_name)
    if voice_expression is not None:
        return _latest_voice_value_cte(), voice_expression, ""
    env_rel_expression = _ENVIRONMENT_RELEASE_VALUE_EXPRESSIONS.get(metric_name)
    if env_rel_expression is not None:
        return (
            _latest_span_value_cte(env_rel_expression),
            "latest_spans.raw_value",
            "",
        )
    try:
        source_column = _SYSTEM_VALUE_SOURCE_COLUMNS[metric_name]
    except KeyError as exc:
        raise ValueError("unsupported system filter-value metric") from exc
    value_expression, join = _system_value_expression(metric_name)
    return _latest_span_value_cte(source_column), value_expression, join


def system_metric_url_source_spec(
    metric_name: str,
) -> tuple[str, str, bool] | None:
    """Return ``(value_sql, held_sql, use_tag_array)`` for span source lookup."""

    if metric_name == "tag":
        return "", "", True
    voice_expression = _VOICE_SYSTEM_VALUE_EXPRESSIONS.get(metric_name)
    if voice_expression is not None:
        return (
            f"ifNull(toString({voice_expression}), '')",
            "(parent_span_id IS NULL OR parent_span_id = '') "
            "AND observation_type = 'conversation'",
            False,
        )
    if metric_name in {"name", "trace_name"}:
        return (
            "toString(name)",
            "name != '' AND (parent_span_id IS NULL OR parent_span_id = '')",
            False,
        )
    if metric_name == "span_name":
        return "toString(name)", "name != ''", False
    if metric_name == "prompt_name":
        return (
            "dictGet('prompt_dict', 'prompt_name', prompt_version_id)",
            "prompt_version_id IS NOT NULL "
            f"AND prompt_version_id != toUUID('{NIL_UUID}')",
            False,
        )
    if metric_name == "prompt_version":
        return (
            "dictGet('prompt_dict', 'template_version', prompt_version_id)",
            "prompt_version_id IS NOT NULL "
            f"AND prompt_version_id != toUUID('{NIL_UUID}')",
            False,
        )
    if metric_name == "prompt_label":
        return (
            "dictGet('prompt_label_dict', 'name', prompt_label_id)",
            f"prompt_label_id IS NOT NULL AND prompt_label_id != toUUID('{NIL_UUID}')",
            False,
        )
    if metric_name == "project":
        return (
            "toString(project_id)",
            f"project_id != toUUID('{NIL_UUID}')",
            False,
        )
    if metric_name == "session":
        return (
            "toString(trace_session_id)",
            "trace_session_id IS NOT NULL "
            f"AND trace_session_id != toUUID('{NIL_UUID}')",
            False,
        )
    if metric_name in {"user", "user_id"}:
        return (
            "toString(end_user_id)",
            f"end_user_id IS NOT NULL AND end_user_id != toUUID('{NIL_UUID}')",
            False,
        )
    env_rel_expression = _ENVIRONMENT_RELEASE_VALUE_EXPRESSIONS.get(metric_name)
    if env_rel_expression is not None:
        return env_rel_expression, f"{env_rel_expression} != ''", False
    source_column = _SYSTEM_VALUE_SOURCE_COLUMNS.get(metric_name)
    if source_column is None:
        return None
    return f"toString({source_column})", f"{source_column} != ''", False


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
    """Gate URL-bearing system filter values by source-trace recording verdicts.

    Returns ``(kept, dropped)``. A URL-bearing value is kept only when one of
    its source traces keeps its recordings. Withheld values and values that
    cannot be verified (no span source, e.g. a saved-only tag; a failed or
    timed-out lookup; a read-only lane) are dropped, and every other value of
    the page is still served.
    """

    url_values = tuple(dict.fromkeys(v for v in values if value_holds_a_url(v)))
    if not url_values:
        return tuple(values), frozenset()

    spec = system_metric_url_source_spec(metric_name)
    if spec is None:
        dropped = frozenset(url_values)
        return tuple(v for v in values if v not in dropped), dropped

    value_sql, held_sql, use_tag_array = spec
    verdicts = decide_url_values(
        url_values,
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
    )
    dropped = frozenset(v for v in url_values if v not in verdicts.served)
    kept = tuple(v for v in values if v not in dropped)
    return kept, dropped


def gate_end_user_filter_values(
    analytics: QueryExecutor,
    values: Sequence[str],
    *,
    project_ids: Sequence[str],
    source_column: str,
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
    memo: dict[Any, Any] | None = None,
) -> tuple[tuple[str, ...], bool]:
    """Gate URL-bearing end-user filter values via ``end_users`` -> ``spans``.

    A URL-bearing value is kept only when one of its end users' source traces
    keeps its recordings; withheld and unverifiable values are dropped and the
    returned values stay complete (the flag is True).
    """

    if source_column not in {"user_id", "user_id_type", "user_id_hash"}:
        raise ValueError("unsupported end-user filter-value column")
    url_values = tuple(dict.fromkeys(v for v in values if value_holds_a_url(v)))
    if not url_values:
        return tuple(values), True

    verdicts = decide_end_user_url_values(
        analytics,
        url_values,
        project_ids=project_ids,
        source_column=source_column,
        organization=organization,
        deadline=deadline,
        trace_execute=trace_execute,
        memo=memo,
    )
    kept = tuple(v for v in values if not value_holds_a_url(v) or v in verdicts.served)
    return kept, True


def decide_end_user_url_values(
    analytics: QueryExecutor,
    url_values: Sequence[str],
    *,
    project_ids: Sequence[str],
    source_column: str,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    widen_on_miss: bool = False,
    slice_over_budget: bool = False,
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
    memo: dict[Any, Any] | None = None,
) -> UrlValueVerdicts:
    """``decide_url_values`` for a column of ``end_users``: a value is served
    where one of the end users holding it has a source trace that keeps its
    recordings, and withheld where every one of them is withheld."""

    if source_column not in {"user_id", "user_id_type", "user_id_hash"}:
        raise ValueError("unsupported end-user filter-value column")
    url_values = tuple(dict.fromkeys(url_values))
    unchecked = UrlValueVerdicts(frozenset(), frozenset(), frozenset(url_values))
    project_scope = tuple(dict.fromkeys(str(p) for p in project_ids if p))
    if not project_scope:
        return unchecked

    result_limit = max(256, len(url_values) * DEFAULT_URL_SOURCE_TRACES)
    lookup_sql = f"""
        WITH latest_end_users AS (
            SELECT
                project_id,
                end_user_id,
                argMax(is_deleted, version) AS latest_is_deleted,
                argMax(tuple({source_column}), version).1 AS raw_value
            FROM end_users
            PREWHERE project_id IN %(project_ids)s
            GROUP BY project_id, end_user_id
        )
        SELECT DISTINCT
            toString(raw_value) AS val,
            toString(end_user_id) AS end_user_id
        FROM latest_end_users
        WHERE latest_is_deleted = 0
          AND raw_value IS NOT NULL
          AND toString(raw_value) IN %(url_values)s
        LIMIT %(result_limit)s
    """
    try:
        query_timeout_ms = (
            deadline.remaining_ms(FILTER_VALUE_READ_TIMEOUT_MS)
            if deadline is not None
            else FILTER_VALUE_READ_TIMEOUT_MS
        )
        result = analytics.execute_ch_query(
            lookup_sql,
            {
                "project_ids": project_scope,
                "url_values": url_values,
                "result_limit": result_limit,
            },
            timeout_ms=query_timeout_ms,
            settings={
                **FILTER_VALUE_READ_SETTINGS,
                "max_result_rows": result_limit,
                # The values are written into the statement: those of a widget
                # can be longer than the server's 256 KiB default lets through.
                "max_query_size": 16 * 1024 * 1024,
            },
        )
    except Exception as exc:  # noqa: BLE001 - unverified URL values are dropped
        logger.warning(
            "end_user_url_value_unverified",
            values=len(url_values),
            error_type=type(exc).__name__,
        )
        over_budget = is_over_budget(exc)
        return replace(unchecked, errored=not over_budget, over_budget=over_budget)

    rows = list(result.data or [])
    ids_by_value: dict[str, list[str]] = {}
    all_ids: list[str] = []
    seen_ids: set[str] = set()
    for row in rows:
        raw_val = row.get("val")
        end_user_id = row.get("end_user_id")
        if not isinstance(raw_val, str) or not end_user_id:
            continue
        uid = str(end_user_id)
        ids_by_value.setdefault(raw_val, []).append(uid)
        if uid not in seen_ids:
            seen_ids.add(uid)
            all_ids.append(uid)

    if not all_ids:
        return unchecked

    verdicts = decide_url_values(
        all_ids,
        project_ids=project_scope,
        value_sql="toString(end_user_id)",
        held_sql=f"end_user_id IS NOT NULL AND end_user_id != toUUID('{NIL_UUID}')",
        window_start=window_start,
        window_end=window_end,
        widen_on_miss=widen_on_miss,
        slice_over_budget=slice_over_budget,
        organization=organization,
        deadline=deadline,
        trace_execute=trace_execute,
        memo=memo,
    )
    served = frozenset(
        value
        for value, uids in ids_by_value.items()
        if any(uid in verdicts.served for uid in uids)
    )
    withheld = frozenset(
        value
        for value, uids in ids_by_value.items()
        if all(uid in verdicts.withheld for uid in uids)
    )
    return replace(
        verdicts,
        served=served,
        withheld=withheld,
        omitted=frozenset(url_values) - served - withheld,
    )


def gate_session_filter_options(
    options: Sequence[dict[str, Any]],
    *,
    project_ids: Sequence[str],
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
    memo: dict[Any, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Gate hydrated session filter options whose labels or ids hold a URL.

    A URL-bearing option is kept only when one of its session's source traces
    keeps its recordings; withheld and unverifiable options are dropped and the
    returned options stay complete (the flag is True).
    """

    url_flags: list[bool] = []
    session_ids: list[str] = []
    for option in options:
        holds_url = any(
            value_holds_a_url(option.get(field))
            for field in ("value", "label", "description")
        )
        url_flags.append(holds_url)
        if not holds_url:
            continue
        session_id = option.get("value")
        if isinstance(session_id, str) and session_id:
            session_ids.append(session_id)

    if not any(url_flags):
        return list(options), True

    project_scope = tuple(dict.fromkeys(str(p) for p in project_ids if p))
    if not project_scope or not session_ids:
        return [
            option
            for option, holds_url in zip(options, url_flags, strict=True)
            if not holds_url
        ], True

    verdicts = decide_url_values(
        session_ids,
        project_ids=project_scope,
        value_sql="toString(trace_session_id)",
        held_sql=(
            f"trace_session_id IS NOT NULL AND trace_session_id != toUUID('{NIL_UUID}')"
        ),
        organization=organization,
        deadline=deadline,
        trace_execute=trace_execute,
        memo=memo,
    )
    kept = [
        option
        for option, holds_url in zip(options, url_flags, strict=True)
        if not holds_url
        or (isinstance(option.get("value"), str) and option["value"] in verdicts.served)
    ]
    return kept, True


def read_span_system_filter_values(
    analytics: QueryExecutor,
    *,
    project_ids: list[str] | tuple[str, ...],
    metric_name: str,
    search: str = "",
    limit: int = FILTER_VALUE_LEGACY_MAX,
    lookback_days: int = 7,
    now: datetime | None = None,
    deadline: ReadDeadline | None = None,
    organization: Any = None,
    trace_execute: EvidenceExecute | None = None,
) -> FilterValueRead:
    """Return exact latest-state values within one finite partition window.

    ``query_complete=False/sample_limit`` means the exact distinct vocabulary
    exceeded the public picker cap; a timeout/resource exception is deliberately
    allowed to reach the API boundary for sanitized degraded handling.
    """

    if not 1 <= int(limit) <= FILTER_VALUE_LEGACY_MAX:
        raise ValueError(
            f"filter-value limit must be between 1 and {FILTER_VALUE_LEGACY_MAX}"
        )
    voice_expression = _VOICE_SYSTEM_VALUE_EXPRESSIONS.get(metric_name)
    latest_value_cte, value_expression, join = _system_metric_value_source(metric_name)
    window_start, window_end = _window(lookback_days=lookback_days, now=now)
    project_scope = tuple(dict.fromkeys(str(value) for value in project_ids if value))
    if not project_scope:
        return FilterValueRead((), True, None, window_start, window_end)
    if voice_expression is not None:
        root_clause = (
            "AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '') "
            "AND latest_observation_type = 'conversation'"
        )
    elif metric_name in {"name", "trace_name"}:
        root_clause = (
            "AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')"
        )
    else:
        root_clause = ""
    search_clause = (
        "AND positionCaseInsensitiveUTF8(toString(raw_picker_value), "
        "%(filter_value_search)s) > 0"
        if search
        else ""
    )
    query = f"""
        WITH {latest_value_cte}
        SELECT DISTINCT toString(raw_picker_value) AS val
        FROM (
            SELECT {value_expression} AS raw_picker_value
            FROM latest_spans
            {join}
            WHERE latest_is_deleted = 0
              {root_clause}
        )
        WHERE raw_picker_value IS NOT NULL
          AND toString(raw_picker_value) NOT IN (
              '', '00000000-0000-0000-0000-000000000000'
          )
          {search_clause}
        ORDER BY val
        LIMIT %(result_limit)s
    """
    params: dict[str, Any] = {
        "project_ids": project_scope,
        "window_start": window_start,
        "window_end": window_end,
        "result_limit": int(limit) + 1,
    }
    if search:
        params["filter_value_search"] = search
    query_timeout_ms = (
        deadline.remaining_ms(FILTER_VALUE_READ_TIMEOUT_MS)
        if deadline is not None
        else FILTER_VALUE_READ_TIMEOUT_MS
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=query_timeout_ms,
        settings={
            **FILTER_VALUE_READ_SETTINGS,
            "max_result_rows": int(limit) + 1,
        },
    )
    rows = tuple(str(row["val"]) for row in (result.data or []))
    truncated = len(rows) > int(limit)
    gated_values, _dropped = _gate_system_filter_values(
        rows[: int(limit)],
        project_ids=project_scope,
        metric_name=metric_name,
        window_start=window_start,
        window_end=window_end,
        organization=organization,
        deadline=deadline,
        trace_execute=trace_execute,
    )
    return FilterValueRead(
        gated_values,
        not truncated,
        "sample_limit" if truncated else None,
        window_start,
        window_end,
        has_more=truncated,
    )


def read_end_user_filter_value_cursor_page(
    analytics: QueryExecutor,
    *,
    project_ids: list[str] | tuple[str, ...],
    source_column: Literal["user_id", "user_id_type", "user_id_hash"],
    page_size: int,
    search: str = "",
    value_after: str | None = None,
    deadline: ReadDeadline | None = None,
    organization: Any = None,
    trace_execute: EvidenceExecute | None = None,
) -> EndUserFilterValueCursorPageRead:
    """Read an exact keyset page from the latest curated end-user state.

    The former endpoint used ``FINAL DISTINCT ... LIMIT 500`` and offered no
    way to reach a 501st value.  This query collapses ReplacingMergeTree state
    explicitly, applies liveness after ``argMax``, and advances by the ordered
    public value.  Consequently every retained value is reachable through a
    finite chain without an offset scan or a cardinality sample.
    """

    if source_column not in {"user_id", "user_id_type", "user_id_hash"}:
        raise ValueError("unsupported end-user filter-value column")
    if not 1 <= int(page_size) <= FILTER_VALUE_MAX_PAGE_SIZE:
        raise ValueError(
            f"filter-value page_size must be between 1 and {FILTER_VALUE_MAX_PAGE_SIZE}"
        )
    project_scope = tuple(dict.fromkeys(str(value) for value in project_ids if value))
    if not project_scope:
        return EndUserFilterValueCursorPageRead((), False, None, "exhausted")

    search_clause = (
        "AND positionCaseInsensitiveUTF8(val, %(filter_value_search)s) > 0"
        if search
        else ""
    )
    scan_after = value_after
    emitted: list[str] = []
    memo: dict[Any, Any] = {}
    for _ in range(FILTER_VALUE_CURSOR_MAX_QUERIES):
        after_clause = "AND val > %(value_after)s" if scan_after is not None else ""
        query = f"""
            WITH latest_end_users AS (
                SELECT
                    project_id,
                    end_user_id,
                    argMax(is_deleted, version) AS latest_is_deleted,
                    argMax(tuple({source_column}), version).1 AS raw_value
                FROM end_users
                PREWHERE project_id IN %(project_ids)s
                GROUP BY project_id, end_user_id
            )
            SELECT DISTINCT toString(raw_value) AS val
            FROM latest_end_users
            WHERE latest_is_deleted = 0
              AND raw_value IS NOT NULL
              AND toString(raw_value) != ''
              {search_clause}
              {after_clause}
            ORDER BY val
            LIMIT %(result_limit)s
        """
        params: dict[str, Any] = {
            "project_ids": project_scope,
            "result_limit": int(page_size) + 1,
        }
        if search:
            params["filter_value_search"] = search
        if scan_after is not None:
            params["value_after"] = scan_after
        query_timeout_ms = (
            deadline.remaining_ms(FILTER_VALUE_READ_TIMEOUT_MS)
            if deadline is not None
            else FILTER_VALUE_READ_TIMEOUT_MS
        )
        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=query_timeout_ms,
            settings={
                **FILTER_VALUE_READ_SETTINGS,
                "max_result_rows": int(page_size) + 1,
            },
        )
        rows = tuple(str(row["val"]) for row in (result.data or []))
        batch_has_more = len(rows) > int(page_size)
        batch = rows[: int(page_size)]
        if not emitted and not any(value_holds_a_url(value) for value in batch):
            return EndUserFilterValueCursorPageRead(
                batch,
                batch_has_more,
                batch[-1] if batch_has_more and batch else None,
                "continuation" if batch_has_more else "exhausted",
            )
        kept_batch, complete = gate_end_user_filter_values(
            analytics,
            batch,
            project_ids=project_scope,
            source_column=source_column,
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
            memo=memo,
        )
        if not complete:
            return EndUserFilterValueCursorPageRead(
                (), False, None, "exhausted", complete=False
            )
        room = int(page_size) - len(emitted)
        added = kept_batch[:room]
        emitted.extend(added)
        remaining_kept = len(kept_batch) > len(added)
        if len(emitted) >= int(page_size):
            has_more = remaining_kept or batch_has_more
            return EndUserFilterValueCursorPageRead(
                tuple(emitted),
                has_more,
                emitted[-1] if has_more else None,
                "continuation" if has_more else "exhausted",
            )
        if not batch_has_more or not batch:
            return EndUserFilterValueCursorPageRead(
                tuple(emitted), False, None, "exhausted"
            )
        scan_after = batch[-1]

    if emitted:
        return EndUserFilterValueCursorPageRead(
            tuple(emitted), True, emitted[-1], "continuation"
        )
    return EndUserFilterValueCursorPageRead(
        (), False, None, "exhausted", complete=False
    )


def read_session_filter_value_cursor_page(
    analytics: QueryExecutor,
    *,
    project_ids: list[str] | tuple[str, ...],
    page_size: int,
    search: str = "",
    value_after: str | None = None,
    overlay_session_ids: list[str] | tuple[str, ...] = (),
    deadline: ReadDeadline | None = None,
) -> SessionFilterValueCursorPageRead:
    """Read an exact keyset page from the curated trace-session state.

    Session labels do not live on spans: the immutable external id is in the
    curated ``trace_sessions`` dimension and an optional user-edited label is
    a small PostgreSQL overlay. Reading raw span ids and filtering hydrated
    labels after each time-slice page made an exact search appear to have an
    effectively endless continuation. This selector applies external-id/raw-
    id search before ``LIMIT`` and accepts the bounded overlay matches selected
    by the API, so every continuation advances by the public canonical UUID.
    """

    if not 1 <= int(page_size) <= FILTER_VALUE_MAX_PAGE_SIZE:
        raise ValueError(
            f"filter-value page_size must be between 1 and {FILTER_VALUE_MAX_PAGE_SIZE}"
        )
    project_scope = tuple(dict.fromkeys(str(value) for value in project_ids if value))
    if not project_scope:
        return SessionFilterValueCursorPageRead((), False, None, "exhausted")

    overlay_scope = tuple(
        dict.fromkeys(str(value) for value in overlay_session_ids if value)
    )
    resolved_session_id = resolved_id_expr(
        "latest_trace_sessions.trace_session_id",
        "filter_value_session_remap",
    )
    session_remap_join = remap_left_join(
        "latest_trace_sessions.trace_session_id",
        "trace_session_id_remap",
        "filter_value_session_remap",
    )
    search_clause = ""
    if search:
        overlay_clause = (
            " OR resolved_session_id IN %(overlay_session_ids)s"
            if overlay_scope
            else ""
        )
        search_clause = f"""
          AND (
                arrayExists(
                    label -> positionCaseInsensitiveUTF8(
                        label, %(filter_value_search)s
                    ) > 0,
                    external_session_ids
                )
                OR positionCaseInsensitiveUTF8(
                    toString(resolved_session_id), %(filter_value_search)s
                ) > 0
                {overlay_clause}
          )
        """
    after_clause = (
        "AND toString(resolved_session_id) > %(value_after)s"
        if value_after is not None
        else ""
    )
    query = f"""
        WITH latest_trace_sessions AS (
            SELECT
                project_id,
                trace_session_id,
                argMax(tuple(external_session_id), version).1
                    AS external_session_id,
                argMax(is_deleted, version) AS latest_is_deleted
            FROM trace_sessions
            PREWHERE project_id IN %(project_ids)s
            GROUP BY project_id, trace_session_id
        ), resolved_sessions AS (
            SELECT
                latest_trace_sessions.project_id AS project_id,
                {resolved_session_id} AS resolved_session_id,
                latest_trace_sessions.external_session_id AS external_session_id
            FROM latest_trace_sessions
            {session_remap_join}
            WHERE latest_trace_sessions.latest_is_deleted = 0
        ), session_values AS (
            SELECT
                resolved_session_id,
                groupUniqArray(external_session_id) AS external_session_ids
            FROM resolved_sessions
            WHERE resolved_session_id != toUUID('{NIL_UUID}')
            GROUP BY resolved_session_id
        )
        SELECT toString(resolved_session_id) AS val
        FROM session_values
        WHERE 1
          {search_clause}
          {after_clause}
        ORDER BY val
        LIMIT %(result_limit)s
    """
    params: dict[str, Any] = {
        "project_ids": project_scope,
        "result_limit": int(page_size) + 1,
    }
    if search:
        params["filter_value_search"] = search
    if overlay_scope:
        params["overlay_session_ids"] = overlay_scope
    if value_after is not None:
        params["value_after"] = value_after
    query_timeout_ms = (
        deadline.remaining_ms(FILTER_VALUE_READ_TIMEOUT_MS)
        if deadline is not None
        else FILTER_VALUE_READ_TIMEOUT_MS
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=query_timeout_ms,
        settings={
            **FILTER_VALUE_READ_SETTINGS,
            "max_result_rows": int(page_size) + 1,
        },
    )
    rows = tuple(str(row["val"]) for row in (result.data or []))
    has_more = len(rows) > int(page_size)
    values = rows[: int(page_size)]
    return SessionFilterValueCursorPageRead(
        values,
        has_more,
        values[-1] if has_more and values else None,
        "continuation" if has_more else "exhausted",
    )


def _no_voice_row_between(
    analytics: QueryExecutor,
    *,
    project_scope: tuple[str, ...],
    window_start: datetime,
    window_end: datetime,
    deadline: ReadDeadline,
) -> bool:
    """Whether these projects have no conversation row at all in the window.

    The walk's floor is the oldest part of the whole table, which holds every
    project's rows. This ends the walk at the requested projects' own oldest call
    instead. Every stored version counts, deleted ones included, so ``True`` never
    hides a value. The two leading sorting-key columns bound the read and it stops
    at the first row. A read that could not finish proves nothing: ``False``.
    """

    try:
        result = analytics.execute_ch_query(
            """
            SELECT 1 AS found
            FROM spans
            PREWHERE project_id IN %(project_ids)s
              AND observation_type = 'conversation'
              AND start_time >= %(window_start)s
              AND start_time < %(window_end)s
            LIMIT 1
            """,
            {
                "project_ids": project_scope,
                "window_start": window_start,
                "window_end": window_end,
            },
            timeout_ms=deadline.remaining_ms(FILTER_VALUE_READ_TIMEOUT_MS),
            settings={**FILTER_VALUE_READ_SETTINGS, "max_result_rows": 1},
        )
    except Exception as exc:
        if not is_read_budget_error(exc):
            raise
        return False
    return not result.data


def read_span_system_filter_value_cursor_page(
    analytics: QueryExecutor,
    *,
    project_ids: list[str] | tuple[str, ...],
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
    """Walk exact system values over a frozen retained-data window.

    Each statement owns one bounded time slice.  Successful empty slices grow
    geometrically; dense failures narrow the *same* unconsumed frontier.  The
    value keyset completes a dense slice without OFFSET, while server-held
    digests suppress values already emitted from newer slices.
    """

    if not 1 <= int(page_size) <= FILTER_VALUE_MAX_PAGE_SIZE:
        raise ValueError(
            f"filter-value page_size must be between 1 and {FILTER_VALUE_MAX_PAGE_SIZE}"
        )
    deadline = deadline or ReadDeadline.start(FILTER_VALUE_READ_TIMEOUT_MS)
    start = _utc(window_start)
    end = _utc(window_end)
    current_end = _utc(segment_end or end)
    if start >= end or not start < current_end <= end:
        raise ValueError("invalid system filter-value cursor window")
    active_start = _utc(segment_start) if segment_start is not None else None
    if active_start is not None and not (
        start <= active_start < current_end
        and current_end - active_start <= FILTER_VALUE_CURSOR_MAX_SEGMENT
    ):
        raise ValueError("invalid system filter-value segment cursor")
    if value_after is not None and active_start is None:
        raise ValueError("system filter-value keyset requires a segment")
    seen = tuple(dict.fromkeys(str(value) for value in seen_value_digests))
    if any(
        len(value) != 32 or any(char not in "0123456789abcdef" for char in value)
        for value in seen
    ):
        raise ValueError("invalid system filter-value seen state")
    seen_set = set(seen)
    resolved_seen_count = (
        len(seen) if seen_value_count is None else int(seen_value_count)
    )
    if resolved_seen_count < len(seen) or resolved_seen_count < 0:
        raise ValueError("invalid system filter-value seen state")

    def value_was_seen(digest: str) -> bool:
        return digest in seen_set or (
            seen_value_contains is not None and seen_value_contains(digest)
        )

    project_scope = tuple(dict.fromkeys(str(value) for value in project_ids if value))
    if not project_scope:
        return FilterValueCursorPageRead(
            (), start, end, False, start, None, None, seen, "exhausted"
        )

    voice_expression = _VOICE_SYSTEM_VALUE_EXPRESSIONS.get(metric_name)
    latest_value_cte, value_expression, join = _system_metric_value_source(metric_name)
    if voice_expression is not None:
        root_clause = (
            "AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '') "
            "AND latest_observation_type = 'conversation'"
        )
    elif metric_name in {"name", "trace_name"}:
        root_clause = (
            "AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')"
        )
    else:
        root_clause = ""

    width = (
        current_end - active_start
        if active_start is not None
        else FILTER_VALUE_CURSOR_INITIAL_SEGMENT
    )
    initial_state = (
        current_end,
        active_start if active_start is not None else max(start, current_end - width),
        value_after,
    )
    emitted: list[str] = []
    emitted_digests: list[str] = []
    after = value_after
    last_safe_after = value_after
    slice_dropped: frozenset[str] = frozenset()
    memo: dict[Any, Any] = {}
    query_count = 0
    last_slice_empty = False

    while current_end > start and len(emitted) < int(page_size):
        current_start = (
            active_start
            if active_start is not None
            else max(start, current_end - width)
        )
        search_clause = (
            "AND positionCaseInsensitiveUTF8(toString(raw_picker_value), "
            "%(filter_value_search)s) > 0"
            if search
            else ""
        )
        after_clause = "AND val > %(value_after)s" if after is not None else ""
        query = f"""
            WITH {latest_value_cte}
            SELECT val
            FROM (
                SELECT DISTINCT toString(raw_picker_value) AS val
                FROM (
                    SELECT {value_expression} AS raw_picker_value
                    FROM latest_spans
                    {join}
                    WHERE latest_is_deleted = 0
                      {root_clause}
                )
                WHERE raw_picker_value IS NOT NULL
                  AND toString(raw_picker_value) NOT IN (
                      '', '00000000-0000-0000-0000-000000000000'
                  )
                  {search_clause}
            )
            WHERE 1
              {after_clause}
            ORDER BY val
            LIMIT %(result_limit)s
        """
        params: dict[str, Any] = {
            "project_ids": project_scope,
            "window_start": current_start,
            "window_end": current_end,
            "result_limit": FILTER_VALUE_CURSOR_SCAN_LIMIT,
        }
        if search:
            params["filter_value_search"] = search
        if after is not None:
            params["value_after"] = after
        try:
            query_timeout_ms = deadline.remaining_ms(FILTER_VALUE_READ_TIMEOUT_MS)
        except ReadDeadlineExceeded:
            # A prior exact slice/keyset page already provides an advancing
            # public checkpoint. Never start another eight-second statement
            # after the request-owned wall is exhausted.
            progress_state = (current_end, current_start, after)
            if progress_state != initial_state:
                break
            raise
        try:
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=query_timeout_ms,
                settings={
                    **FILTER_VALUE_READ_SETTINGS,
                    "max_result_rows": FILTER_VALUE_CURSOR_SCAN_LIMIT,
                },
            )
        except Exception as exc:
            if not is_read_budget_error(exc):
                raise
            last_slice_empty = False
            narrowed_width = max(
                FILTER_VALUE_CURSOR_MIN_SEGMENT,
                (current_end - current_start) / 2,
            )
            if narrowed_width >= current_end - current_start:
                # Earlier exact slices in this same request may already have
                # produced selectable values or certified duplicate-only
                # coverage. Do not discard that progress merely because the
                # next, still-unconsumed floor slice is dense. Return the
                # partial page with a checkpoint at that frontier; an explicit
                # Load more can retry it with the accumulated seen-value proof.
                # A first-slice failure at the same frontier still fails loudly.
                progress_state = (current_end, current_start, after)
                if emitted or progress_state != initial_state:
                    break
                raise
            width = narrowed_width
            active_start = max(start, current_end - width)
            after = None
            last_safe_after = None
            slice_dropped = frozenset()
            query_count += 1
            if query_count < FILTER_VALUE_CURSOR_MAX_QUERIES:
                continue
            break

        query_count += 1
        rows = tuple(str(row["val"]) for row in (result.data or []))
        if any(value_holds_a_url(value) for value in rows):
            _kept, slice_dropped = _gate_system_filter_values(
                rows,
                project_ids=project_scope,
                metric_name=metric_name,
                window_start=current_start,
                window_end=current_end,
                organization=organization,
                deadline=deadline,
                trace_execute=trace_execute,
                memo=memo,
            )
        else:
            slice_dropped = frozenset()
        emitted_before_query = len(emitted)
        for value in rows:
            after = value
            if value in slice_dropped:
                continue
            last_safe_after = value
            digest = _value_digest(value)
            if value_was_seen(digest) or digest in emitted_digests:
                continue
            emitted.append(value)
            emitted_digests.append(digest)
            if len(emitted) >= int(page_size):
                break

        slice_exhausted = len(rows) < FILTER_VALUE_CURSOR_SCAN_LIMIT
        if len(emitted) >= int(page_size):
            active_start = current_start
            break
        if not slice_exhausted:
            active_start = current_start
            if query_count >= FILTER_VALUE_CURSOR_MAX_QUERIES:
                break
            continue

        current_end = current_start
        active_start = None
        after = None
        last_safe_after = None
        slice_dropped = frozenset()
        last_slice_empty = not rows
        if not rows or len(emitted) == emitted_before_query:
            width = min(width * 2, FILTER_VALUE_CURSOR_MAX_SEGMENT)
        if query_count >= FILTER_VALUE_CURSOR_MAX_QUERIES:
            break

    if (
        voice_expression is not None
        and last_slice_empty
        and active_start is None
        and current_end > start
        and _no_voice_row_between(
            analytics,
            project_scope=project_scope,
            window_start=start,
            window_end=current_end,
            deadline=deadline,
        )
    ):
        current_end = start

    if after is not None and after in slice_dropped:
        after = last_safe_after
        candidate_start = (
            active_start
            if active_start is not None
            else max(start, current_end - width)
        )
        if (current_end, candidate_start, after) == initial_state:
            return FilterValueCursorPageRead(
                (),
                start,
                end,
                False,
                current_end,
                None,
                None,
                seen,
                "exhausted",
                (),
                resolved_seen_count,
                complete=False,
            )

    exhausted = current_end <= start and active_start is None and after is None
    has_more = not exhausted
    next_start = (
        active_start
        if has_more and active_start is not None
        else max(start, current_end - width)
        if has_more
        else None
    )
    next_state = (current_end, next_start, after)
    if has_more and next_state == initial_state:
        raise ReadDeadlineExceeded("Exact system filter-value cursor made no progress")
    seen_after = (
        (*seen, *emitted_digests)
        if resolved_seen_count == len(seen)
        else tuple(emitted_digests)
    )
    return FilterValueCursorPageRead(
        tuple(emitted),
        start,
        end,
        has_more,
        current_end,
        next_start,
        after,
        seen_after,
        "continuation" if has_more else "exhausted",
        tuple(emitted_digests),
        resolved_seen_count + len(emitted_digests),
    )


def read_session_message_filter_values(
    analytics: QueryExecutor,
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
    """Return a finite page of first/last messages from latest live root spans."""

    if message_position not in {"first", "last"}:
        raise ValueError("message_position must be first or last")
    if page < 0 or not 1 <= int(page_size) <= FILTER_VALUE_LEGACY_MAX:
        raise ValueError(
            "session filter-value page_size must be between 1 and "
            f"{FILTER_VALUE_LEGACY_MAX}"
        )
    window_start, window_end = _window(lookback_days=lookback_days, now=now)
    session_join = remap_left_join(
        "latest_roots.latest_trace_session_id",
        "trace_session_id_remap",
        "message_session_remap",
    )
    resolved_session = resolved_id_expr(
        "latest_roots.latest_trace_session_id", "message_session_remap"
    )
    aggregate = "argMin" if message_position == "first" else "argMax"
    search_clause = (
        "AND positionCaseInsensitiveUTF8(val, %(filter_value_search)s) > 0"
        if search
        else ""
    )
    from tracer.services.clickhouse.v2 import trajectory_sql

    state = trajectory_sql.trajectory_read_state()
    if trajectory_sql.require_logical_reads_for(project_id, state):
        query = _logical_session_message_values_sql(
            aggregate=aggregate,
            session_join=session_join,
            resolved_session=resolved_session,
            search_clause=search_clause,
        )
    elif state.projects_pointers:
        # The scope has no item: the stored input is the content, but a
        # compacted message the gate could not see fails the read (503)
        # instead of listing its preview.
        query = _guarded_session_message_values_sql(
            aggregate=aggregate,
            session_join=session_join,
            resolved_session=resolved_session,
            search_clause=search_clause,
        )
    else:
        query = _session_message_values_sql(
            aggregate=aggregate,
            session_join=session_join,
            resolved_session=resolved_session,
            search_clause=search_clause,
        )
    params: dict[str, Any] = {
        "project_id": str(project_id),
        "window_start": window_start,
        "window_end": window_end,
        "result_limit": int(page_size) + 1,
        "result_offset": int(page) * int(page_size),
    }
    if search:
        params["filter_value_search"] = search
    try:
        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=FILTER_VALUE_READ_TIMEOUT_MS,
            settings={
                **FILTER_VALUE_READ_SETTINGS,
                "max_result_rows": int(page_size) + 1,
            },
        )
    except Exception as exc:
        typed = trajectory_sql.logical_content_error(exc)
        if typed is None:
            raise
        trajectory_sql.report_logical_content_failure(
            typed, params, surface="session_message_filter_values"
        )
        raise typed from exc
    rows = tuple(str(row["val"]) for row in (result.data or []))
    has_more = len(rows) > int(page_size)
    candidate_values = rows[: int(page_size)]
    url_values = tuple(
        dict.fromkeys(v for v in candidate_values if value_holds_a_url(v))
    )
    if url_values:
        verdicts = decide_url_values(
            url_values,
            project_ids=[str(project_id)],
            value_sql="toString(input)",
            held_sql=(
                "input != '' "
                "AND (parent_span_id IS NULL OR parent_span_id = '') "
                "AND trace_session_id IS NOT NULL "
                f"AND trace_session_id != toUUID('{NIL_UUID}')"
            ),
            window_start=window_start,
            window_end=window_end,
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
        )
        # Withheld and unverifiable URL values are dropped; the page stays
        # complete so the other session messages are still listed.
        served = tuple(
            v
            for v in candidate_values
            if not value_holds_a_url(v) or v in verdicts.served
        )
        return FilterValueRead(
            served,
            True,
            None,
            window_start,
            window_end,
            has_more=has_more,
        )
    # This is a genuine numbered page, not a cardinality sample. A has-more
    # sentinel does not make the returned page inexact.
    return FilterValueRead(
        candidate_values,
        True,
        None,
        window_start,
        window_end,
        has_more=has_more,
    )


def _session_message_values_sql(
    *, aggregate: str, session_join: str, resolved_session: str, search_clause: str
) -> str:
    """The dev statement: each session's first/last root input as stored."""
    return f"""
        WITH latest_roots AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(is_deleted, _version) AS latest_is_deleted,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(tuple(trace_session_id), _version).1
                    AS latest_trace_session_id,
                argMax(tuple(input), _version).1 AS latest_input
            FROM spans
            PREWHERE project_id = toUUID(%(project_id)s)
              AND start_time >= %(window_start)s
              AND start_time < %(window_end)s
            GROUP BY project_id, trace_id, id, start_time
        ),
        session_messages AS (
            SELECT
                {resolved_session} AS resolved_trace_session_id,
                {aggregate}(latest_input, start_time) AS val
            FROM latest_roots
            {session_join}
            WHERE latest_is_deleted = 0
              AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')
              AND latest_trace_session_id IS NOT NULL
              AND latest_trace_session_id != toUUID('{NIL_UUID}')
            GROUP BY resolved_trace_session_id
        )
        SELECT DISTINCT toString(val) AS val
        FROM session_messages
        WHERE val IS NOT NULL
          AND toString(val) != ''
          {search_clause}
        ORDER BY val
        LIMIT %(result_limit)s OFFSET %(result_offset)s
    """


def _logical_session_message_values_sql(
    *, aggregate: str, session_join: str, resolved_session: str, search_clause: str
) -> str:
    """The same statement over each message's logical text.

    The session's first/last latest live root is chosen exactly as in the
    dev statement (the input, its encoding and envelope travel as one value
    through the same ``argMin``/``argMax``); its text is then the stored
    input on an inline side and the rebuilt text on a compacted one
    (``trajectory_sql.logical_text_join_sql``), so DISTINCT, the search and
    the order see what an inline row holds. A compacted message whose
    content did not rebuild fails the read (503), never a preview.
    """
    from tracer.services.clickhouse.v2 import trajectory_sql

    join, text = trajectory_sql.logical_text_join_sql(
        trajectory_sql.INPUT_SIDE,
        project_sql="project_id = toUUID(%(project_id)s)",
        alias="session_message_rows",
    )
    return _pointer_session_message_values_sql(
        aggregate=aggregate,
        session_join=session_join,
        resolved_session=resolved_session,
        search_clause=search_clause,
        text=text,
        join=join,
    )


def _guarded_session_message_values_sql(
    *, aggregate: str, session_join: str, resolved_session: str, search_clause: str
) -> str:
    """The dev statement for a scope the item gate found without items, while
    the pointer columns exist (READY or KILLED).

    Each session's message is chosen as in the logical statement and its
    value is the stored input, as in the dev statement; a chosen message
    that is compacted all the same fails the read instead of listing its
    preview (``trajectory_sql.inline_scope_guard_text_sql``, over the
    message's own write time): with ``LOGICAL_CONTENT_NOT_YET_VISIBLE``
    (retried) when it was written within the fresh window and its items can
    still be on their way to this replica, else with
    ``LOGICAL_CONTENT_UNAVAILABLE``. A root that is no session's first/last
    message is not read, so it cannot fail the read.
    """
    from tracer.services.clickhouse.v2 import trajectory_sql

    return _pointer_session_message_values_sql(
        aggregate=aggregate,
        session_join=session_join,
        resolved_session=resolved_session,
        search_clause=search_clause,
        text=trajectory_sql.inline_scope_guard_text_sql(
            trajectory_sql.INPUT_SIDE, "session_message_rows"
        ),
        join="",
    )


def _pointer_session_message_values_sql(
    *,
    aggregate: str,
    session_join: str,
    resolved_session: str,
    search_clause: str,
    text: str,
    join: str,
) -> str:
    """The message statement over rows that carry the pointer columns and the
    span's write time: ``text`` (over ``session_message_rows``, with
    ``join``) is the value of each session's chosen message."""
    return f"""
        WITH latest_roots AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(is_deleted, _version) AS latest_is_deleted,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(tuple(trace_session_id), _version).1
                    AS latest_trace_session_id,
                argMax(
                    tuple(input, payload_encoding, payload_envelope, created_at),
                    _version
                ) AS latest_message
            FROM spans
            PREWHERE project_id = toUUID(%(project_id)s)
              AND start_time >= %(window_start)s
              AND start_time < %(window_end)s
            GROUP BY project_id, trace_id, id, start_time
        ),
        session_messages AS (
            SELECT
                {resolved_session} AS resolved_trace_session_id,
                {aggregate}(tuple(latest_message, latest_roots.project_id), start_time)
                    AS session_message
            FROM latest_roots
            {session_join}
            WHERE latest_is_deleted = 0
              AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')
              AND latest_trace_session_id IS NOT NULL
              AND latest_trace_session_id != toUUID('{NIL_UUID}')
            GROUP BY resolved_trace_session_id
        ),
        session_message_rows AS (
            SELECT
                tupleElement(session_message, 2) AS project_id,
                tupleElement(tupleElement(session_message, 1), 1) AS input,
                tupleElement(tupleElement(session_message, 1), 2) AS payload_encoding,
                tupleElement(tupleElement(session_message, 1), 3) AS payload_envelope,
                tupleElement(tupleElement(session_message, 1), 4) AS created_at
            FROM session_messages
        ),
        session_message_texts AS (
            SELECT {text} AS val
            FROM session_message_rows
            {join}
        )
        SELECT DISTINCT toString(val) AS val
        FROM session_message_texts
        WHERE val IS NOT NULL
          AND toString(val) != ''
          {search_clause}
        ORDER BY val
        LIMIT %(result_limit)s OFFSET %(result_offset)s
    """


__all__ = [
    "FILTER_VALUE_CURSOR_INITIAL_SEGMENT",
    "FILTER_VALUE_CURSOR_MAX_QUERIES",
    "FILTER_VALUE_CURSOR_MAX_SEGMENT",
    "FILTER_VALUE_CURSOR_MIN_SEGMENT",
    "FILTER_VALUE_CURSOR_SCAN_LIMIT",
    "FILTER_VALUE_MAX_BYTES_TO_READ",
    "FILTER_VALUE_MAX_MEMORY_USAGE",
    "FILTER_VALUE_READ_SETTINGS",
    "FILTER_VALUE_READ_TIMEOUT_MS",
    "SYSTEM_FILTER_VALUE_METRICS",
    "EndUserFilterValueCursorPageRead",
    "FilterValueCursorPageRead",
    "FilterValueRead",
    "SessionFilterValueCursorPageRead",
    "decide_end_user_url_values",
    "gate_end_user_filter_values",
    "gate_session_filter_options",
    "read_end_user_filter_value_cursor_page",
    "read_session_filter_value_cursor_page",
    "read_session_message_filter_values",
    "read_span_system_filter_value_cursor_page",
    "read_span_system_filter_values",
    "system_metric_url_source_spec",
]
