"""Read and mute a project's Observe monitors for the public API.

Monitors are ``tracer.models.monitor.UserAlertMonitor`` rows, read from
Postgres. A monitor is listed with what the app's list shows (name, metric,
thresholds, mute state, last trigger) and its delivery channels by kind only:
an address, webhook URL, routing key or token is never returned. The
continuation token is the shared signed list cursor, bound to the caller, the
project and the query, carrying the last row's ``(created_at, id)``.

Muting writes the one field the app's bulk mute writes (``is_mute``), so the
evaluator and scheduler, which read it, treat both alike.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from django.db.models import Max, Q

from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
from tracer.services.public_query.scores import _keyset
from tracer.services.public_query.service import PublicPage, _iso, cursor_scope
from tracer.services.read_deadlines.list_cursor import (
    decode_list_cursor,
    encode_list_cursor,
)

CURSOR_RESOURCE = "public_monitors"
DEFAULT_MONITORS_LIMIT = 50
MAX_MONITORS_LIMIT = 100
MAX_EVENTS = 20
# A monitor list has no time window; the cursor format needs one, so it carries
# a fixed span that no row's position depends on.
_CURSOR_FROM = datetime(2000, 1, 1, tzinfo=UTC)
_CURSOR_TO = datetime(2100, 1, 1, tzinfo=UTC)

# (kind, test of the model row); the order is the order of ``channels``.
_CHANNELS = (
    ("email", lambda m: bool(m.notification_emails)),
    ("slack", lambda m: bool(m.slack_webhook_url)),
    ("webhook", lambda m: bool(m.webhook_url)),
    ("pagerduty", lambda m: bool(m.pagerduty_routing_key)),
    ("dynatrace", lambda m: bool(m.dynatrace_environment_url)),
)


def project_monitors(project):
    """The project's live monitors, one project and organization only."""
    return UserAlertMonitor.no_workspace_objects.filter(
        project_id=project.id,
        organization_id=project.organization_id,
        deleted=False,
    ).annotate(last_triggered=Max("useralertmonitorlog__created_at"))


def get_monitor(project, monitor_id):
    return project_monitors(project).filter(id=monitor_id).first()


def monitor_record(monitor) -> dict[str, Any]:
    return {
        "id": str(monitor.id),
        "name": monitor.name,
        "metric_type": monitor.metric_type,
        "metric": monitor.metric,
        "threshold": {
            "operator": monitor.threshold_operator,
            "type": monitor.threshold_type,
            "critical": monitor.critical_threshold_value,
            "warning": monitor.warning_threshold_value,
            "alert_frequency_minutes": monitor.alert_frequency,
            # One of the eval's choices or the categorical label's options,
            # checked on save; the app shows it beside the metric's name.
            "metric_value": monitor.threshold_metric_value or None,
        },
        "muted": bool(monitor.is_mute),
        "channels": [kind for kind, present in _CHANNELS if present(monitor)],
        "last_triggered_at": _iso(getattr(monitor, "last_triggered", None)),
        "created_at": _iso(monitor.created_at),
    }


def event_record(event) -> dict[str, Any]:
    return {
        "id": str(event.id),
        "triggered_at": _iso(event.created_at),
        "resolved_at": _iso(event.resolved_at),
        "severity": event.type,
        "resolved": bool(event.resolved),
    }


def monitor_detail(monitor) -> dict[str, Any]:
    events = UserAlertMonitorLog.objects.filter(alert_id=monitor.id).order_by(
        "-created_at", "-id"
    )[:MAX_EVENTS]
    return {**monitor_record(monitor), "events": [event_record(e) for e in events]}


def set_muted(project, monitor_id, muted: bool):
    """Set ``is_mute``; the monitor's record, or None when it is not here.

    Mute stays a single-column update; unmute goes through ``save()`` so the
    model re-validates the Slack destination and refuses an invalid URL. A
    repeat is a no-op that answers the same.
    """
    monitor = get_monitor(project, monitor_id)
    if monitor is None:
        return None
    if monitor.is_mute != muted:
        if muted:
            UserAlertMonitor.no_workspace_objects.filter(
                pk=monitor.pk, project_id=project.id
            ).update(is_mute=True)
        else:
            monitor.is_mute = False
            # save() re-checks the Slack destination when a muted row is enabled.
            monitor.save(update_fields=["is_mute"])
        monitor = get_monitor(project, monitor_id)
        if monitor is None:
            return None
    return monitor


def list_monitors(
    request,
    project,
    *,
    limit: int = DEFAULT_MONITORS_LIMIT,
    cursor: str | None = None,
) -> PublicPage:
    limit = max(1, min(int(limit), MAX_MONITORS_LIMIT))
    scope = cursor_scope(request, project)
    cursor_query = {"project_id": str(project.id)}
    rows = project_monitors(project)
    seen_rows = 0
    if cursor:
        state = decode_list_cursor(
            cursor,
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
        )
        after_at, after_id = _keyset(tuple(state.order))
        seen_rows = state.seen_rows
        rows = rows.filter(
            Q(created_at__gt=after_at) | Q(created_at=after_at, id__gt=after_id)
        )
    page = list(rows.order_by("created_at", "id")[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = encode_list_cursor(
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
            window_start=_CURSOR_FROM,
            window_end=_CURSOR_TO,
            order=(last.created_at, str(last.id)),
            seen_rows=seen_rows + len(page),
        )
    return PublicPage(
        data=[monitor_record(monitor) for monitor in page],
        next_cursor=next_cursor,
        has_more=has_more,
    )
