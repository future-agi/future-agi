from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilder,
    )

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import DurationField, ExpressionWrapper, F, Q
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from slack_sdk.webhook import WebhookClient

from integrations.services.pagerduty_service import (
    PagerDutyService,
    load_alert_credentials,
)
from tfc.routers import force_primary
from tfc.temporal import temporal_activity
from tfc.utils.email import email_helper
from tfc.utils.email_unsubscribe import MONITOR_ALERTS
from tfc.utils.error_codes import get_error_message
from tfc.utils.webhook_delivery import post_webhook
from tracer.models.custom_eval_config import CustomEvalConfig, EvalOutputType
from tracer.models.monitor import (
    AlertTypeChoices,
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService

logger = structlog.get_logger(__name__)

# Pruned monitor queries scale with the window, not table size; 30s covers the
# historical window crossing the hot/cold TTL boundary.
MONITOR_QUERY_TIMEOUT_MS = 30_000
MONITOR_CH_SETTINGS = {"max_threads": 4, "max_bytes_in_set": 500_000_000}

# The eval template stores the EvalOutputType value ("score"/"Pass/Fail"/
# "choices"); the CH builder branches on these normalized keys.
_EVAL_OUTPUT_TYPE_MAP = {
    EvalOutputType.SCORE.value: "SCORE",
    EvalOutputType.PASS_FAIL.value: "PASS_FAIL",
    EvalOutputType.CHOICES.value: "CHOICES",
}


def uses_choice_threshold(eval_template) -> bool:
    """True when the eval's alert metric is the share of one chosen label.

    A scoring eval may also carry labels, but its metric is the mean score, so
    a stored choice is neither validated, displayed, nor copied for it.
    """
    if eval_template is None:
        return False
    output_type = (eval_template.config or {}).get("output")
    return output_type in (
        EvalOutputType.PASS_FAIL.value,
        EvalOutputType.CHOICES.value,
    ) and bool(eval_template.choices)


class MonitorConfigError(Exception):
    """Monitor misconfiguration (e.g. deleted eval config); not retryable."""


def build_monitor_ch_builder(monitor: UserAlertMonitor) -> "MonitorMetricsQueryBuilder":
    """Construct the routed MONITOR_METRICS builder from a monitor instance."""
    # Monitors are project-scoped (the REST serializer and UI require one); a
    # NULL project would otherwise bind as ``project_id = 'None'`` and fail in
    # ClickHouse (Code 376) on every run. Checked first so a project-less eval
    # monitor reports this cause, not a missing eval config.
    if monitor.project_id is None:
        raise MonitorConfigError(get_error_message("MONITOR_PROJECT_REQUIRED"))

    if monitor.metric_type == MonitorMetricTypeChoices.DERIVED_METRIC:
        from tracer.services.derived_metrics.integrations import (
            DerivedMonitorQueryBuilder,
        )

        # Duck-types the monitor builder protocol (value/historical queries);
        # it is not a MonitorMetricsQueryBuilder subclass.
        return DerivedMonitorQueryBuilder(monitor)  # type: ignore[return-value]

    eval_config_id = None
    eval_output_type = None
    if (
        monitor.metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS
        and monitor.metric
    ):
        try:
            custom_eval_config = CustomEvalConfig.objects.get(id=monitor.metric)
        except (CustomEvalConfig.DoesNotExist, DjangoValidationError) as e:
            # ValidationError = non-UUID junk in the free CharField ``metric``
            # — a permanent misconfig, not a transient failure to retry.
            raise MonitorConfigError(f"Eval config {monitor.metric} not found") from e
        raw_output = custom_eval_config.eval_template.config.get("output")
        # Normalize the stored EvalOutputType value to the builder's key.
        eval_output_type = _EVAL_OUTPUT_TYPE_MAP.get(raw_output)
        if eval_output_type is None:
            raise MonitorConfigError(f"Eval config {monitor.metric} has no output type")
        eval_config_id = str(monitor.metric)

    # v1↔v2 dispatch — flips with CH25_QUERY_TYPES_V2_PRIMARY=MONITOR_METRICS
    from tracer.services.clickhouse.v2.dispatch import get_query_builder_class

    BuilderCls = get_query_builder_class("MONITOR_METRICS")
    try:
        return BuilderCls(
            project_id=str(monitor.project_id),
            filters=monitor.filters,
            eval_config_id=eval_config_id,
            eval_output_type=eval_output_type,
            threshold_metric_value=monitor.threshold_metric_value,
        )
    except ValueError as e:
        # Filter translation rejects the stored filters — permanent misconfig.
        raise MonitorConfigError(f"Invalid monitor filters: {e}") from e


def get_interval_kind(monitor: UserAlertMonitor) -> str:
    """Calendar bucket kind for the monitor's frequency (Trunc parity)."""
    interval = timedelta(minutes=monitor.alert_frequency)

    if monitor.metric_type == MonitorMetricTypeChoices.DAILY_TOKENS_SPENT:
        interval = timedelta(days=1)
    elif monitor.metric_type == MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT:
        interval = timedelta(days=30)

    if interval.days >= 30:
        return "month"
    if interval.days >= 1:
        return "day"
    if interval.total_seconds() >= 3600:
        return "hour"
    return "minute"


def _send_alert_email(monitor: UserAlertMonitor, message: str, alert_type: str) -> None:
    """Sends an email notification for an alert."""
    # Re-read the recipients: the monitor was loaded before the metric query,
    # and someone may have unsubscribed (or been removed) since.
    try:
        with force_primary():
            monitor.refresh_from_db(fields=["notification_emails"])
    except UserAlertMonitor.DoesNotExist:
        return
    except Exception:
        # Best effort, like the Slack and webhook senders: an escape here
        # would retry the whole monitor task and fire its alert twice.
        logger.exception(
            "monitor_alert_recipient_reload_failed", monitor_id=str(monitor.id)
        )
        return
    if not monitor.notification_emails:
        return
    try:
        email_helper(
            mail_subject=f"[{alert_type.upper()}] Alert Triggered: {monitor.name}",
            template_name="alert_user.html",
            template_data={
                "alert_name": monitor.name,
                "alert_message": message,
                "alert_type": alert_type,
            },
            to_email_list=list(monitor.notification_emails),
            notification_category=MONITOR_ALERTS,
            unsubscribe_scope=str(monitor.id),
        )
        logger.info(f"Sent {alert_type} alert email for monitor {monitor.id}")
    except Exception as e:
        logger.error(
            f"Failed to send {alert_type} alert email for monitor {monitor.id}: {e}"
        )


def _send_slack_notification(
    monitor: UserAlertMonitor, message: str, alert_type: str
) -> None:
    """Sends a Slack notification for an alert."""
    if not monitor.slack_webhook_url:
        return

    webhook = WebhookClient(monitor.slack_webhook_url)

    title = f"[{alert_type.upper()}] Alert Triggered: {monitor.name}"

    blocks = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f":bell: {title}", "emoji": True},
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": message}},
    ]

    if monitor.slack_notes:
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Notes:*\n{monitor.slack_notes}",
                },
            }
        )

    try:
        webhook.send(blocks=blocks)
        logger.info(f"Sent {alert_type} Slack notification for monitor {monitor.id}")
    except Exception as e:
        # Broad on purpose: network errors are not SlackApiError, and an escape
        # here would retry the whole task and double-fire the alert.
        logger.error(
            f"Failed to send {alert_type} Slack notification for monitor {monitor.id}: {e}"
        )


def _send_webhook_notification(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    current_value: float | None = None,
    threshold_value: float | None = None,
) -> None:
    """Sends a webhook notification for an alert."""
    if not monitor.webhook_url:
        return

    app_url = (getattr(settings, "APP_URL", "") or "").rstrip("/")
    dashboard_link = f"{app_url}/dashboard/alerts" if app_url else ""

    payload = {
        "event": "alert.triggered",
        "alert_type": alert_type,
        "monitor": {
            "id": str(monitor.id),
            "name": monitor.name,
        },
        "project": {
            "id": str(monitor.project_id),
            "name": monitor.project.name if monitor.project else None,
        },
        "metric": monitor.metric_type,
        "current_value": current_value,
        "threshold_value": threshold_value,
        "message": message,
        "timestamp": timezone.now().isoformat(),
        "dashboard_url": dashboard_link,
    }

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "FutureAGI-Alerts/1.0",
    }

    try:
        post_webhook(monitor.webhook_url, json=payload, headers=headers, timeout=10)
        logger.info("monitor_webhook_sent", monitor_id=str(monitor.id))
    except Exception:  # noqa: BLE001 - best-effort delivery; logger.exception would log the URL's secrets
        # Transport exceptions can embed the entire URL, including secret query
        # parameters. Keep destination, payload and exception text out of logs.
        logger.error("monitor_webhook_failed", monitor_id=str(monitor.id))


_PAGERDUTY_SOURCE = "futureagi-monitors"
_PAGERDUTY_SEVERITY = {
    AlertTypeChoices.CRITICAL.value: "critical",
    AlertTypeChoices.WARNING.value: "warning",
}


def _monitor_pagerduty_dedup_key(monitor: UserAlertMonitor) -> str:
    """One incident per monitor: the trigger and its recovery share this key."""
    return f"futureagi-monitor:{monitor.id}"


def _monitor_pagerduty_credentials(
    monitor: UserAlertMonitor, connection_id
) -> dict | None:
    return load_alert_credentials(
        connection_id,
        organization_id=monitor.organization_id,
        workspace_id=monitor.workspace_id,
    )


_CONNECTION_UNAVAILABLE = "pagerduty_connection_unavailable"


def _send_monitor_resolve(monitor: UserAlertMonitor, connection_id) -> str | None:
    """Sends the resolve of the monitor's incident on this connection.

    Returns None once PagerDuty accepted it, else an error code. Never raises:
    a recovery must not fail the check.
    """
    try:
        credentials = (
            _monitor_pagerduty_credentials(monitor, connection_id)
            if connection_id
            else None
        )
        if credentials is None:
            logger.warning(
                "monitor_pagerduty_unavailable",
                monitor_id=str(monitor.id),
                action="resolve",
                error_code=_CONNECTION_UNAVAILABLE,
            )
            return _CONNECTION_UNAVAILABLE
        PagerDutyService().resolve_alert(
            credentials, dedup_key=_monitor_pagerduty_dedup_key(monitor)
        )
    except Exception as e:  # noqa: BLE001 - a recovery must not fail the check
        # Only the exception type: the request carries the routing key.
        logger.error(
            "monitor_pagerduty_failed",
            monitor_id=str(monitor.id),
            action="resolve",
            error_type=type(e).__name__,
        )
        status_code = getattr(getattr(e, "response", None), "status_code", None)
        return f"http_{status_code}" if isinstance(status_code, int) else "send_failed"
    return None


def _is_permanent_failure(error_code: str) -> bool:
    """Resending cannot help: the connection is gone or PagerDuty rejected it."""
    if error_code == _CONNECTION_UNAVAILABLE:
        return True
    return error_code.startswith("http_4") and error_code != "http_429"


def _resolve_current_incident(monitor: UserAlertMonitor) -> str | None:
    """Resolves the incident the marker records; None on success, else a code.

    The marker is read from the row, not the possibly stale instance, and
    cleared only if it still records the incident just resolved: not one
    opened on another connection, or triggered again on this one, while the
    resolve was being sent.
    """
    # The base manager: a deleted monitor's incident is resolved too.
    row = (
        UserAlertMonitor._base_manager.filter(pk=monitor.pk)
        .values(
            "pagerduty_incident_open",
            "pagerduty_incident_connection_id",
            "pagerduty_incident_triggered_at",
        )
        .first()
    )
    if row is None or not row["pagerduty_incident_open"]:
        return None
    connection_id = row["pagerduty_incident_connection_id"]
    error = _send_monitor_resolve(monitor, connection_id)
    if error is not None:
        return error
    cleared = UserAlertMonitor._base_manager.filter(
        pk=monitor.pk,
        pagerduty_incident_open=True,
        pagerduty_incident_connection_id=connection_id,
        pagerduty_incident_triggered_at=row["pagerduty_incident_triggered_at"],
    ).update(
        pagerduty_incident_open=False,
        pagerduty_incident_connection=None,
        pagerduty_incident_triggered_at=None,
    )
    if cleared:
        monitor.pagerduty_incident_open = False
        monitor.pagerduty_incident_connection_id = None
    logger.info("monitor_pagerduty_resolved", monitor_id=str(monitor.id))
    return None


def resolve_monitor_pagerduty_incident(monitor: UserAlertMonitor) -> bool:
    """Resolves the monitor's open incident on the connection it was opened on.

    That connection, not the monitor's current one: the monitor may have been
    pointed elsewhere, cleared, muted or deleted since. The open marker is
    cleared only after PagerDuty accepted the resolve; when the connection is
    gone the marker stays, so the incident remains visible as open. Returns
    whether the incident was resolved.
    """
    return _resolve_current_incident(monitor) is None


def _resolve_stale_incidents(monitor: UserAlertMonitor) -> tuple[int, list[str]]:
    """Resolves the incidents left open on connections the monitor moved off.

    Each connection is dropped from the list once its resolve is accepted.
    Returns how many were resolved and the error codes of the rest.
    """
    resolved = 0
    errors: list[str] = []
    for connection_id in list(monitor.pagerduty_stale_incident_connections or []):
        error = _send_monitor_resolve(monitor, connection_id)
        if error is not None:
            errors.append(error)
            continue
        with transaction.atomic():
            stale = (
                UserAlertMonitor._base_manager.select_for_update()
                .filter(pk=monitor.pk)
                .values_list("pagerduty_stale_incident_connections", flat=True)
                .first()
            )
            UserAlertMonitor._base_manager.filter(pk=monitor.pk).update(
                pagerduty_stale_incident_connections=[
                    item for item in (stale or []) if item != connection_id
                ]
            )
        resolved += 1
        logger.info(
            "monitor_pagerduty_resolved", monitor_id=str(monitor.id), stale=True
        )
    return resolved, errors


def _record_pagerduty_trigger(monitor: UserAlertMonitor, connection_id) -> None:
    """Records that the monitor's incident is open on this connection.

    Written after every accepted trigger and decided from the row under a
    lock, not from the instance the check loaded: a sweep may have resolved
    and cleared the incident while the check ran. An incident still open on
    another connection is kept on the stale list until its resolve is
    accepted, so it is never forgotten.
    """
    now = timezone.now()
    with transaction.atomic():
        row = (
            UserAlertMonitor._base_manager.select_for_update()
            .filter(pk=monitor.pk)
            .values(
                "pagerduty_incident_open",
                "pagerduty_incident_connection_id",
                "pagerduty_stale_incident_connections",
            )
            .first()
        )
        if row is None:
            return
        previous = (
            row["pagerduty_incident_connection_id"]
            if row["pagerduty_incident_open"]
            else None
        )
        # A trigger on a connection with a stale incident makes it current.
        stale = [
            item
            for item in (row["pagerduty_stale_incident_connections"] or [])
            if item != connection_id
        ]
        fields: dict[str, object] = {
            "pagerduty_incident_open": True,
            "pagerduty_incident_connection_id": connection_id,
            "pagerduty_incident_triggered_at": now,
        }
        if (
            previous is not None
            and previous != connection_id
            and previous not in stale
        ):
            stale.append(previous)
            # The next sweep resolves it, whatever backoff was running.
            fields["pagerduty_resolve_next_at"] = None
        fields["pagerduty_stale_incident_connections"] = stale
        UserAlertMonitor._base_manager.filter(pk=monitor.pk).update(**fields)
    monitor.pagerduty_incident_open = True
    monitor.pagerduty_incident_connection_id = connection_id
    monitor.pagerduty_incident_triggered_at = now
    monitor.pagerduty_stale_incident_connections = stale


def _send_pagerduty_trigger(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    current_value: float | None = None,
    threshold_value: float | None = None,
) -> None:
    """Opens the monitor's PagerDuty incident, or adds this alert to it."""
    connection_id = getattr(monitor, "pagerduty_connection_id", None)
    if not connection_id:
        return
    previous = getattr(monitor, "pagerduty_incident_connection_id", None)
    if (
        getattr(monitor, "pagerduty_incident_open", False) is True
        and previous is not None
        and previous != connection_id
    ):
        # Pointed at another connection while an incident was open there (the
        # stranded-incident sweep normally closes it first). If this resolve
        # fails, recording the new incident keeps the old one on the stale
        # list for the sweep.
        if not resolve_monitor_pagerduty_incident(monitor):
            logger.error(
                "monitor_pagerduty_previous_incident_unresolved",
                monitor_id=str(monitor.id),
            )
    try:
        credentials = _monitor_pagerduty_credentials(monitor, connection_id)
        if credentials is None:
            logger.warning("monitor_pagerduty_unavailable", monitor_id=str(monitor.id))
            return
        alert_type = str(alert_type)
        PagerDutyService().trigger_alert(
            credentials,
            alert_type=alert_type,
            summary=f"[{alert_type.upper()}] {monitor.name}: {message}",
            severity=_PAGERDUTY_SEVERITY.get(alert_type, "warning"),
            details={
                "monitor_id": str(monitor.id),
                "monitor_name": monitor.name,
                "project_id": str(monitor.project_id),
                "metric": monitor.metric_type,
                "alert_type": alert_type,
                "current_value": current_value,
                "threshold_value": threshold_value,
            },
            dedup_key=_monitor_pagerduty_dedup_key(monitor),
            source=_PAGERDUTY_SOURCE,
        )
        _record_pagerduty_trigger(monitor, connection_id)
        logger.info("monitor_pagerduty_triggered", monitor_id=str(monitor.id))
    except Exception as e:  # noqa: BLE001 - best-effort delivery, like the other senders
        # Only the exception type: the request carries the routing key, so
        # neither the exception text nor the response body is logged.
        logger.error(
            "monitor_pagerduty_failed",
            monitor_id=str(monitor.id),
            action="trigger",
            error_type=type(e).__name__,
        )


def _handle_alert_recovery(monitor: UserAlertMonitor) -> None:
    """Resolves the monitor's PagerDuty incident once a check finds no breach.

    Called only after a check evaluated the metric, never when data or the
    historical baseline is missing. A failed resolve keeps the incident marked
    open, so the next healthy check retries it. The resolve goes to the
    connection the incident was opened on, even if the monitor's connection
    was cleared or changed since.
    """
    # `is True`: the confidence simulation passes a plain namespace monitor.
    if getattr(monitor, "pagerduty_incident_open", False) is not True:
        return
    resolve_monitor_pagerduty_incident(monitor)


# Bounded per run: each resolve can wait up to PagerDutyService.TIMEOUT.
_STRANDED_INCIDENT_BATCH = 50
# A monitor whose resolve failed waits 2, 4, 8... minutes, at most the cap;
# one PagerDuty refused for good, or whose connection is gone, waits the cap.
_SWEEP_BACKOFF_BASE_SECONDS = 60
_SWEEP_BACKOFF_CAP = timedelta(hours=6)
# How long a sweep owns the monitors it claimed: an overlapping sweep skips
# them meanwhile. Covers a whole batch of resolves at the request timeout.
_SWEEP_CLAIM = timedelta(minutes=15)


def _stranded_incidents(now: datetime | None = None):
    """Monitors with an open incident no check will resolve.

    Checks skip muted and deleted monitors, and a check's recovery only runs
    for the monitor as configured now; so an incident left open by a mute, a
    delete or a cleared or changed connection needs resolving separately, as
    does one on the stale list. A current incident whose connection is gone is
    left marked open and not retried. Given ``now``, only monitors whose
    backoff has run out.
    """
    current = Q(
        pagerduty_incident_open=True,
        pagerduty_incident_connection__isnull=False,
        pagerduty_incident_connection__deleted=False,
    ) & (
        Q(is_mute=True)
        | Q(deleted=True)
        | Q(pagerduty_connection__isnull=True)
        | ~Q(pagerduty_connection=F("pagerduty_incident_connection"))
    )
    stranded = UserAlertMonitor._base_manager.filter(
        current | Q(pagerduty_stale_incident_connections__len__gt=0)
    )
    if now is not None:
        stranded = stranded.filter(
            Q(pagerduty_resolve_next_at__isnull=True)
            | Q(pagerduty_resolve_next_at__lte=now)
        )
    return stranded


def _current_incident_stranded(monitor: UserAlertMonitor) -> bool:
    return (
        monitor.pagerduty_incident_open
        and monitor.pagerduty_incident_connection_id is not None
        and (
            monitor.is_mute
            or monitor.deleted
            or monitor.pagerduty_connection_id
            != monitor.pagerduty_incident_connection_id
        )
    )


def _sweep_backoff(attempts: int, errors: list[str]) -> timedelta:
    if all(_is_permanent_failure(code) for code in errors):
        return _SWEEP_BACKOFF_CAP
    return min(
        _SWEEP_BACKOFF_CAP,
        timedelta(seconds=_SWEEP_BACKOFF_BASE_SECONDS * 2 ** min(attempts, 20)),
    )


def resolve_stranded_incidents(monitor_ids: list[str] | None = None) -> int:
    """Resolves stranded incidents, optionally only for these monitors.

    Takes the monitors whose backoff has run out, longest waiting first, and
    claims each one before sending so an overlapping sweep skips it. A monitor
    whose resolves all went through has its backoff reset; otherwise it waits
    longer before the next try and its incident stays marked open. Returns
    how many incidents were resolved.
    """
    now = timezone.now()
    monitors = _stranded_incidents(now)
    if monitor_ids is not None:
        monitors = monitors.filter(pk__in=monitor_ids)
    batch = list(
        monitors.order_by(
            F("pagerduty_resolve_next_at").asc(nulls_first=True), "pk"
        )[:_STRANDED_INCIDENT_BATCH]
    )
    resolved = 0
    for monitor in batch:
        claimed = UserAlertMonitor._base_manager.filter(
            pk=monitor.pk,
            pagerduty_resolve_next_at=monitor.pagerduty_resolve_next_at,
        ).update(pagerduty_resolve_next_at=now + _SWEEP_CLAIM)
        if not claimed:
            continue
        errors: list[str] = []
        if _current_incident_stranded(monitor):
            error = _resolve_current_incident(monitor)
            if error is None:
                resolved += 1
            else:
                errors.append(error)
        stale_resolved, stale_errors = _resolve_stale_incidents(monitor)
        resolved += stale_resolved
        errors += stale_errors
        if errors:
            attempts = monitor.pagerduty_resolve_attempts + 1
            UserAlertMonitor._base_manager.filter(pk=monitor.pk).update(
                pagerduty_resolve_attempts=attempts,
                pagerduty_resolve_next_at=timezone.now()
                + _sweep_backoff(attempts, errors),
            )
        else:
            UserAlertMonitor._base_manager.filter(pk=monitor.pk).update(
                pagerduty_resolve_attempts=0, pagerduty_resolve_next_at=None
            )
    return resolved


@temporal_activity(max_retries=0, time_limit=900, queue="tasks_s")
def resolve_stranded_monitor_incidents(monitor_ids: list[str] | None = None) -> None:
    """Resolves the PagerDuty incidents that muted, deleted or re-pointed
    monitors left open."""
    resolve_stranded_incidents(monitor_ids)


def schedule_stranded_incident_resolve(monitor_ids) -> None:
    """After the current transaction commits, resolve what the write stranded.

    Call after muting, deleting or editing monitors. Only monitors with an
    open incident are dispatched, and their sweep backoff is lifted so the
    change is acted on now; the activity re-checks which are stranded. Best
    effort: a failed dispatch is logged, never raised into the request, and
    the sweep in ``check_alerts`` resolves whatever this misses.
    """
    paged = UserAlertMonitor._base_manager.filter(pk__in=list(monitor_ids)).filter(
        Q(pagerduty_incident_open=True)
        | Q(pagerduty_stale_incident_connections__len__gt=0)
    )
    ids = [str(pk) for pk in paged.values_list("pk", flat=True)]
    if not ids:
        return
    UserAlertMonitor._base_manager.filter(
        pk__in=ids, pagerduty_resolve_next_at__isnull=False
    ).update(pagerduty_resolve_next_at=None)

    def dispatch() -> None:
        try:
            resolve_stranded_monitor_incidents.delay(ids)
        except Exception:  # noqa: BLE001 - the check_alerts sweep retries
            logger.exception("monitor_pagerduty_resolve_dispatch_failed")

    transaction.on_commit(dispatch)


def _handle_alert_trigger(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    time_window_start: datetime | None = None,
    now: datetime | None = None,
    current_value: float | None = None,
    threshold_value: float | None = None,
) -> None:
    """Handles the actions when an alert is triggered."""
    UserAlertMonitorLog.objects.create(
        alert=monitor,
        type=alert_type,
        message=message,
        time_window_start=time_window_start,
        time_window_end=now,
    )
    logger.info(
        "monitor_alert_fired",
        monitor_id=str(monitor.id),
        metric_type=monitor.metric_type,
        alert_type=str(alert_type),
    )
    _send_alert_email(monitor, message, alert_type)
    _send_slack_notification(monitor, message, alert_type)
    _send_webhook_notification(
        monitor, message, alert_type, current_value, threshold_value
    )
    _send_pagerduty_trigger(
        monitor, message, alert_type, current_value, threshold_value
    )


@temporal_activity(
    max_retries=0,
    time_limit=3600,
    queue="tasks_l",
)
def check_alerts() -> None:
    """
    Periodically checks all active monitors for alert conditions.
    """
    now = timezone.now()
    logger.info(f"Starting alert check job at {now}")

    monitors_to_check = UserAlertMonitor.objects.filter(is_mute=False).filter(
        Q(last_checked_at__isnull=True)
        | Q(
            last_checked_at__lte=Now()
            - ExpressionWrapper(
                F("alert_frequency") * timedelta(minutes=1),
                output_field=DurationField(),
            )
        )
    )

    monitor_ids = list(monitors_to_check.values_list("id", flat=True))
    UserAlertMonitor.objects.filter(id__in=monitor_ids).update(last_checked_at=now)

    for monitor_id in monitor_ids:
        # Isolate dispatch failures so one bad delay() doesn't drop the rest of
        # the batch (they're already stamped and won't re-dispatch this cycle).
        try:
            process_monitor_task.delay(monitor_id, now.isoformat())
        except Exception as e:
            logger.error(
                "monitor_dispatch_failed", monitor_id=str(monitor_id), error=str(e)
            )

    # Incidents muted, deleted or re-pointed monitors left open, including
    # any whose resolve failed (once its backoff runs out) or whose dispatch
    # from the write was lost.
    try:
        if _stranded_incidents(timezone.now()).exists():
            resolve_stranded_monitor_incidents.delay()
    except Exception:  # noqa: BLE001 - must not stop the monitor checks
        logger.exception("monitor_pagerduty_sweep_dispatch_failed")

    logger.info("Alert check job finished.")


@temporal_activity(
    max_retries=3,
    time_limit=3600,
    queue="tasks_l",
)
def process_monitor_task(monitor_id: str, now_iso: str) -> None:
    """Processes a single monitor; logs failures and re-raises for Temporal retry."""
    now = parse_datetime(now_iso)
    if now is None:
        raise ValueError(f"Invalid now_iso timestamp: {now_iso!r}")
    try:
        monitor = UserAlertMonitor.objects.get(id=monitor_id)
    except UserAlertMonitor.DoesNotExist:
        logger.info("monitor_gone_before_check", monitor_id=str(monitor_id))
        return

    logger.info(f"Checking monitor: {monitor.name} ({monitor.id}) at {now}")
    try:
        _process_monitor(monitor, now)
    except MonitorConfigError as e:
        # Permanent misconfiguration — log and don't retry.
        logger.warning(
            "monitor_misconfigured", monitor_id=str(monitor.id), error=str(e)
        )
        return
    except Exception as e:
        logger.error(
            "monitor_check_failed",
            monitor_id=str(monitor.id),
            metric_type=monitor.metric_type,
            error=str(e),
        )
        raise


def _process_monitor(monitor: UserAlertMonitor, now: datetime) -> None:
    """Processes a single monitor."""
    if monitor.metric_type == MonitorMetricTypeChoices.DERIVED_METRIC:
        from tracer.services.derived_metrics.integrations import process_derived_monitor

        return process_derived_monitor(monitor, now)

    time_window_start = now - timedelta(minutes=monitor.alert_frequency)

    # Build once: value + historical share the builder (avoids a second eval
    # config read and filter translation per percentage-change cycle).
    builder = build_monitor_ch_builder(monitor)

    metric_value = _get_metric_value(monitor, time_window_start, now, builder)
    if metric_value is None:
        logger.warning(
            "monitor_no_data",
            monitor_id=str(monitor.id),
            metric_type=monitor.metric_type,
        )
        return

    _check_thresholds_and_alert(monitor, metric_value, time_window_start, now, builder)


def _get_metric_value(
    monitor: UserAlertMonitor,
    start_time: datetime,
    end_time: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> float | None:
    """Metric value for the time window, from ClickHouse. Raises on CH errors."""
    analytics = AnalyticsQueryService()
    builder = builder or build_monitor_ch_builder(monitor)
    metric_type = monitor.metric_type

    # DAILY/MONTHLY are trailing windows regardless of alert_frequency.
    ch_start = start_time
    if metric_type == MonitorMetricTypeChoices.DAILY_TOKENS_SPENT:
        ch_start = end_time - timedelta(days=1)
    elif metric_type == MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT:
        ch_start = end_time - timedelta(days=30)

    query, params = builder.build_metric_value_query(metric_type, ch_start, end_time)
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=MONITOR_QUERY_TIMEOUT_MS,
        settings=MONITOR_CH_SETTINGS,
    )
    if hasattr(builder, "validate_result"):
        builder.validate_result()
    if result.data:
        return result.data[0].get("value")
    return None


def _get_historical_stats(
    monitor: UserAlertMonitor,
    start_time: datetime,
    end_time: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> tuple[float | None, float | None]:
    """Historical (mean, stddev) for the window, from ClickHouse. Raises on CH errors."""
    analytics = AnalyticsQueryService()
    builder = builder or build_monitor_ch_builder(monitor)

    query, params = builder.build_historical_stats_query(
        monitor.metric_type,
        start_time,
        end_time,
        interval_kind=get_interval_kind(monitor),
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=MONITOR_QUERY_TIMEOUT_MS,
        settings=MONITOR_CH_SETTINGS,
    )
    if result.data:
        row = result.data[0]
        return row.get("mean"), row.get("stddev")
    return None, None


def _check_thresholds_and_alert(
    monitor: UserAlertMonitor,
    current_value: float,
    time_window_start: datetime,
    now: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> None:
    """Checks the metric value against the monitor's thresholds and alerts if needed."""

    if monitor.threshold_type == ThresholdCalculationMethodChoices.STATIC:
        _check_static_threshold(monitor, current_value, time_window_start, now)

    elif monitor.threshold_type == ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE:
        _check_percentage_change_threshold(
            monitor, current_value, time_window_start, now, builder
        )


def _check_static_threshold(
    monitor: UserAlertMonitor,
    current_value: float,
    time_window_start: datetime,
    now: datetime,
    *,
    comparison_value: float | None = None,
) -> str | None:
    """Check static thresholds, optionally against a conservative confidence bound."""
    op = monitor.threshold_operator
    critical_val = monitor.critical_threshold_value
    warning_val = monitor.warning_threshold_value

    alert_type = None
    threshold_val = None

    checked_value = current_value if comparison_value is None else comparison_value
    if critical_val is not None and _compare(checked_value, op, critical_val):
        alert_type = AlertTypeChoices.CRITICAL
        threshold_val = critical_val
    elif warning_val is not None and _compare(checked_value, op, warning_val):
        alert_type = AlertTypeChoices.WARNING
        threshold_val = warning_val

    if alert_type:
        message = (
            f"Metric '{monitor.name}' for Project '{monitor.project.name}'"
            f"({current_value:.2f}) breached the {alert_type} threshold "
            f"({monitor.threshold_operator} {threshold_val})."
        )
        if comparison_value is not None:
            message += f" The entire fixed-window 95% interval is beyond the threshold (nearest bound {comparison_value:.6g})."
        _handle_alert_trigger(
            monitor,
            message,
            alert_type,
            time_window_start,
            now,
            current_value=current_value,
            threshold_value=threshold_val,
        )
    else:
        _handle_alert_recovery(monitor)
    return alert_type


def _check_percentage_change_threshold(
    monitor: UserAlertMonitor,
    current_value: float,
    time_window_start: datetime,
    now: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> None:
    """Checks for alerts based on percentage change from historical mean."""
    historical_start = time_window_start - timedelta(
        minutes=monitor.auto_threshold_time_window
    )

    historical_mean, historical_stddev = _get_historical_stats(
        monitor, historical_start, time_window_start, builder
    )

    if historical_mean is None or historical_stddev is None:
        logger.warning(
            f"Could not calculate historical mean/stddev for monitor {monitor.id} "
            f"({monitor.metric_type}). Skipping percentage change check."
        )
        return

    op = monitor.threshold_operator
    sign = 1 if op == ComparisonOperatorChoices.GREATER_THAN else -1

    critical_dev = historical_stddev * (
        1 + (monitor.critical_threshold_value or 0) / 100
    )
    warning_dev = historical_stddev * (1 + (monitor.warning_threshold_value or 0) / 100)

    critical_threshold = (
        (historical_mean + sign * critical_dev)
        if monitor.critical_threshold_value is not None
        else None
    )
    warning_threshold = (
        (historical_mean + sign * warning_dev)
        if monitor.warning_threshold_value is not None
        else None
    )

    alert_type = None
    threshold_val = None

    if critical_threshold is not None and _compare(
        current_value, op, critical_threshold
    ):
        alert_type = AlertTypeChoices.CRITICAL
        threshold_val = critical_threshold
    elif warning_threshold is not None and _compare(
        current_value, op, warning_threshold
    ):
        alert_type = AlertTypeChoices.WARNING
        threshold_val = warning_threshold

    if alert_type:
        message = (
            f"Metric '{monitor.name}' for project '{monitor.project.name}' "
            f"({current_value:.2f}) breached the {alert_type} threshold "
            f"({monitor.threshold_operator} {threshold_val:.2f}) based on historical data "
            f"(mean: {historical_mean:.2f}, stddev: {historical_stddev:.2f})."
        )
        _handle_alert_trigger(
            monitor,
            message,
            alert_type,
            time_window_start,
            now,
            current_value=current_value,
            threshold_value=threshold_val,
        )
    else:
        _handle_alert_recovery(monitor)


def _compare(value1: float, operator: str, value2: float) -> bool:
    """Compares two values based on the operator."""
    if operator == ComparisonOperatorChoices.GREATER_THAN:
        return value1 > value2
    elif operator == ComparisonOperatorChoices.LESS_THAN:
        return value1 < value2
    return False
