"""Strict topic-filter resolution for Observe bulk exports and schedules."""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

from tracer.services.topics.observe_filter import (
    _DATE_COLUMNS,
    DEFAULT_DAYS,
    MAX_IDS,
    SESSIONS,
    TRACE_LIST_MAX_IDS,
    TRACES,
    _parse_time,
    topic_filter_entries,
)

TRACE_EXPORT_TOPIC_MAX_IDS = TRACE_LIST_MAX_IDS
EXPORT_TOPIC_MAX_IDS = {
    TRACES: TRACE_EXPORT_TOPIC_MAX_IDS,
    SESSIONS: MAX_IDS,
}


class TopicFilterUnavailable(ValueError):
    """A topic was requested for export but cannot narrow the read."""


class TopicOverCap(TopicFilterUnavailable):
    """The topic has more than ``cap`` units in the window."""

    def __init__(self, cap: int) -> None:
        super().__init__(topic_too_large_message(cap))
        self.cap = cap


def topic_too_large_message(
    cap: int, where: str = "export window", retry: str = "export again"
) -> str:
    return (
        f"This topic has more than {cap:,} units in the {where}. "
        f"Narrow the date range and {retry}."
    )


def effective_window(filters, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Intersection of all ``created_at``/``start_time`` date filters, falling
    back to the default 30-day window when none are present."""
    now = now or timezone.now()
    starts: list[datetime] = []
    stops: list[datetime] = []
    for item in filters or []:
        if not isinstance(item, dict):
            continue
        column = item.get("column_id") or item.get("columnId")
        if column not in _DATE_COLUMNS:
            continue
        config = item.get("filter_config") or item.get("filterConfig") or {}
        op = config.get("filter_op") or config.get("filterOp")
        value = config.get("filter_value", config.get("filterValue"))
        if op == "between" and isinstance(value, list | tuple) and len(value) == 2:
            start, stop = _parse_time(value[0]), _parse_time(value[1], end=True)
            if start and stop:
                starts.append(start)
                stops.append(stop)
        elif op in ("greater_than", "greater_than_or_equal", "gt", "gte", "after"):
            start = _parse_time(value[0] if isinstance(value, list) else value)
            if start:
                starts.append(start)
        elif op in ("less_than", "less_than_or_equal", "lt", "lte", "before"):
            stop = _parse_time(value[0] if isinstance(value, list) else value, end=True)
            if stop:
                stops.append(stop)
    if not starts and not stops:
        return now - timedelta(days=DEFAULT_DAYS), now
    hi = min(stops) if stops else now
    lo = max(starts) if starts else hi - timedelta(days=DEFAULT_DAYS)
    if lo > hi:
        lo = hi
    return lo, hi


def resolve_topic_filter(
    request,
    project_id,
    param: str | None,
    window: tuple[datetime, datetime],
    limit: int | None = None,
) -> tuple[list[dict], dict]:
    """Resolve a topic strictly for an explicit ``(start, end)`` window.

    Raises ``TopicFilterUnavailable`` when Topics is off, the project is out
    of scope, or the topic parameter is malformed or unknown.
    """
    cleaned = param.strip() if isinstance(param, str) else ""
    if not cleaned:
        raise TopicFilterUnavailable("Topic filter is empty.")
    from tracer.models.topics import TopicConfig
    from tracer.services.topics.gate import topics_enabled
    from tracer.views.topics._common import scoped_project

    if not topics_enabled(request):
        raise TopicFilterUnavailable("Topics is not enabled.")
    if not project_id:
        raise TopicFilterUnavailable("Project is required.")
    project = scoped_project(request, project_id)
    if project is None:
        raise TopicFilterUnavailable("Project is out of scope.")
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    unit = getattr(config, "unit", None) or SESSIONS
    entries, meta = topic_filter_entries(str(project.pk), cleaned, unit, window, limit)
    if not entries or not meta:
        raise TopicFilterUnavailable("Topic is unknown or malformed.")
    return entries, meta


def resolve_topic_filter_within_cap(
    request,
    project_id,
    param: str | None,
    window: tuple[datetime, datetime],
    cap: int,
) -> list[dict]:
    """``resolve_topic_filter``'s entries; raises ``TopicOverCap`` when the
    topic has more than ``cap`` units in the window."""
    entries, meta = resolve_topic_filter(request, project_id, param, window, cap)
    if meta["topic_filter"]["truncated"]:
        raise TopicOverCap(cap)
    return entries
