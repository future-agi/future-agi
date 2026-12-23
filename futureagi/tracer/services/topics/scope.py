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
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

import structlog
from django.core.cache import cache
from rest_framework import status

logger = structlog.get_logger(__name__)

Window = tuple[datetime, datetime]

UNITS = ("sessions", "traces")
DATE_COLUMNS = ("created_at", "start_time")
# Matches of this many units or fewer are kept for a few minutes: one page
# asks the same question of several Topics endpoints at once.
CACHE_MAX_IDS = 20000
CACHE_SECONDS = 300
# The most units a page's filters may keep: the pages send every id to
# Postgres. Filters keeping more are refused (TOO_MANY), never sampled, since
# the pages count the ids as every match.
MAX_MATCHED = 50000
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

# One statement for every project: each span at its latest version, then
# each field's values per project, counted in traces (top 50 per field).
_ORG_VALUES_SQL = """
WITH latest_spans AS (
    SELECT
        project_id,
        trace_id,
        id,
        argMax(is_deleted, _version) AS latest_is_deleted,
        argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
        argMax(tuple(name), _version).1 AS v_name,
        argMax(tuple(status), _version).1 AS v_status,
        argMax(tuple(model), _version).1 AS v_model,
        argMax(tuple(observation_type), _version).1 AS v_node_type,
        argMax(tuple(service_name), _version).1 AS v_service_name,
        argMax(tuple(provider), _version).1 AS v_provider,
        argMax(tuple(prompt_version_id), _version).1 AS v_pv,
        argMax(tuple(prompt_label_id), _version).1 AS v_pl
    FROM spans
    PREWHERE project_id IN %(project_ids)s
      AND start_time >= %(window_start)s
      AND start_time < %(window_end)s
    GROUP BY project_id, trace_id, id, start_time
)
SELECT
    toString(project_id) AS project_id,
    kv.1 AS field,
    kv.2 AS v,
    uniqExact(trace_id) AS n
FROM latest_spans
ARRAY JOIN [
    ('name', if(latest_parent_span_id IS NULL OR latest_parent_span_id = '',
        toString(v_name), '')),
    ('status', toString(v_status)),
    ('model', toString(v_model)),
    ('node_type', toString(v_node_type)),
    ('service_name', toString(v_service_name)),
    ('provider', toString(v_provider)),
    ('prompt_name', toString(dictGetOrDefault('prompt_dict', 'prompt_name',
        ifNull(v_pv, toUUID(%(nil)s)), ''))),
    ('prompt_version', toString(dictGetOrDefault('prompt_dict', 'template_version',
        ifNull(v_pv, toUUID(%(nil)s)), ''))),
    ('prompt_label', toString(dictGetOrDefault('prompt_label_dict', 'name',
        ifNull(v_pl, toUUID(%(nil)s)), '')))
] AS kv
WHERE latest_is_deleted = 0
  AND kv.2 NOT IN ('', %(nil)s)
GROUP BY project_id, field, v
ORDER BY n DESC
LIMIT 50 BY project_id, field
"""


class ScopeUnavailable(ValueError):
    """Filters the server can't resolve. The view answers 400
    (``unavailable_response``) with this message."""


class TooManyUnits(ScopeUnavailable, TimeoutError):
    """Filters that keep more than MAX_MATCHED units. A TimeoutError too:
    Explore answers one by asking for narrower filters, and would fail on any
    other ScopeUnavailable."""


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
        [str(project_id), unit, items, start.isoformat(), end.isoformat(), int(limit)]
    )
    return "topics:scope:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _canonical(unit: str, row_id: str) -> str:
    """A session id as the facts key it (a dashed lower-case UUID when it
    parses); any other id as it is."""
    if unit != "sessions":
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
    any trace or call in it matches. Every match is returned, so the counts
    drawn from them are exact; a caller that refuses more than some number
    of units passes ``limit``, one more than that, and gets no more than the
    builders' fixed hash sample of that many ids: never a population.

    The window is widened to whole minutes, so a page's requests share one
    read. Raises ScopeUnavailable when the filters can't be read, take too
    long, or keep more than MAX_MATCHED units."""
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
    # One more than the most a page takes tells "too many" from all.
    most = int(limit) if limit else MAX_MATCHED + 1
    key = _cache_key(project_id, unit, narrowing, start, end, most)
    # A cache outage only costs a read.
    try:
        hit = cache.get(key)
    except Exception:  # noqa: BLE001
        logger.warning("topics_scope_cache_unreadable", exc_info=True)
        hit = None
    if hit is not None:
        return set(hit)

    from tracer.services import instant_eval_rows as rows_service
    from tracer.services.clickhouse.read_budget import is_read_budget_error

    wire = [*narrowing, _window_item(start, end)]
    try:
        pinned, _, _ = rows_service._frozen_filters(wire, rows_service.ROW_TYPE[unit])
        picked = rows_service.pick_rows(
            str(project_id), unit, pinned, n=most, after=None
        )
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
    ids = {_canonical(unit, row_id) for row_id, _ in picked if row_id}
    if len(ids) <= CACHE_MAX_IDS:
        try:
            cache.set(key, sorted(ids), CACHE_SECONDS)
        except Exception:  # noqa: BLE001
            logger.warning("topics_scope_cache_unwritable", exc_info=True)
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


def _phrase(item: dict) -> str:
    config = _config(item)
    op = str(config.get("filter_op") or "equals")
    name = _label(item)
    values = _values(op, config.get("filter_value"))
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
def _read_org_system_values(project_ids: list[str], window: Window) -> list[dict]:
    """Each value field's values per project in the window, counted in
    traces: [{"project_id", "field", "v", "n"}]. One bounded statement;
    raises ScopeUnavailable when it runs out of time or memory."""
    from tracer.services.clickhouse.filter_value_reads import (
        FILTER_VALUE_READ_SETTINGS,
    )
    from tracer.services.clickhouse.read_budget import is_read_budget_error
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    # Without a zone: ClickHouse reads the literal in the column's own zone,
    # UTC, while the driver writes an aware time in the server's.
    start, end = (_utc(value).replace(tzinfo=None) for value in window)
    params = {
        "project_ids": tuple(str(pid) for pid in project_ids),
        "window_start": start,
        "window_end": end,
        "nil": NIL_UUID,
    }
    settings = {
        key: value
        for key, value in FILTER_VALUE_READ_SETTINGS.items()
        if key not in ("max_result_bytes", "result_overflow_mode")
    }
    try:
        result = V2AnalyticsQueryService().execute_ch_query(
            _ORG_VALUES_SQL,
            params,
            timeout_ms=None,
            settings=settings,
            server_execution_cap_ms=ORG_READ_CAP_MS,
        )
    except TimeoutError as exc:
        raise ScopeUnavailable("Filter fields took too long to read.") from exc
    except Exception as exc:
        if is_read_budget_error(exc):
            raise ScopeUnavailable("Filter fields took too long to read.") from exc
        raise
    return list(result.data or [])


def org_filter_fields(project_ids: list[str], window: Window) -> list[dict]:
    """The System fields at least two of the projects send in the window
    (every field when only one project sent anything), with each listed
    field's values merged across them, most common first:
    [{"column_id", "label", "type", "projects", "values": [{"v", "count"}]}].
    Number fields and those whose values aren't listed (tags, users) count
    every project that sent anything."""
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
    for row in rows:
        field, value = row.get("field"), row.get("v")
        if field not in ORG_VALUE_FIELDS or value in (None, ""):
            continue
        projects_by_field[field].add(str(row.get("project_id")))
        counts_by_field[field][str(value)] += int(row.get("n") or 0)
    fields = []
    for column_id, label, kind, listed in ORG_FIELDS:
        if listed:
            projects = len(projects_by_field.get(column_id, ()))
            ranked = sorted(
                counts_by_field.get(column_id, Counter()).items(),
                key=lambda pair: (-pair[1], pair[0]),
            )[:ORG_VALUES_PER_FIELD]
            values = [{"v": value, "count": count} for value, count in ranked]
        else:
            projects, values = len(active), []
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
