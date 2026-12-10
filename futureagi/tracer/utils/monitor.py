import logging
import math
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilder,
    )

import requests
import structlog
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import DurationField, ExpressionWrapper, F, Q
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from slack_sdk.webhook import WebhookClient
from tfc.temporal import temporal_activity
from tfc.utils.email import email_helper
from tfc.utils.email_unsubscribe import MONITOR_ALERTS
from tfc.utils.error_codes import get_error_message
from tfc.utils.webhook_delivery import post_webhook, validate_webhook_url

from tracer.models.custom_eval_config import CustomEvalConfig, EvalOutputType
from tracer.models.monitor import (
    AlertTypeChoices,
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
    ThresholdRuleChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.utils import monitor_anomaly
from tfc.routers import force_primary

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


# The value kind of an annotation label, as the annotation chart reads its
# scores (tracer.utils.graphs_optimized._get_output_type_from_annotation_type).
# A text label has no value to alert on.
ANNOTATION_SCORE_OUTPUT_TYPES = {
    "thumbs_up_down": "bool",
    "numeric": "float",
    "star": "float",
    "categorical": "str_list",
}


def annotation_score_label(monitor_project, label_id):
    """The live annotation label ``label_id`` of the monitor's project and its
    organization, or None (no such label, another project's or organization's,
    deleted, or an id that is not a UUID)."""
    from model_hub.models.develop_annotations import AnnotationsLabels

    if monitor_project is None or not label_id:
        return None
    try:
        return AnnotationsLabels.no_workspace_objects.filter(
            id=label_id,
            project_id=monitor_project.id,
            organization_id=monitor_project.organization_id,
        ).first()
    except (DjangoValidationError, ValueError):
        return None


def categorical_label_options(label) -> list[str]:
    """The option labels of a categorical annotation label, in order."""
    options = (label.settings or {}).get("options") or []
    return [
        str(option.get("label"))
        for option in options
        if isinstance(option, dict) and option.get("label") not in (None, "")
    ]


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


def uses_earlier_rule(monitor: UserAlertMonitor) -> bool:
    """True for a percentage-change monitor saved before the threshold update
    and not edited since: it is still judged against a band around the
    history's mean (tracer.utils.monitor_earlier_rule)."""
    return (
        monitor.threshold_type == ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE
        and monitor.threshold_rule == ThresholdRuleChoices.EARLIER
    )


def counts_error_free_providers(monitor: UserAlertMonitor) -> bool:
    """True for a service-provider error-rate monitor whose numbers are about
    the share of providers with no errors: saved before the threshold update
    and neither converted nor edited since (a percentage-change monitor, a
    static one the conversion could not convert exactly, or one an older
    server saved while the update rolled out)."""
    return (
        monitor.metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES
        and monitor.threshold_rule == ThresholdRuleChoices.EARLIER
    )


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

    annotation_label_id = None
    annotation_output_type = None
    threshold_metric_value = monitor.threshold_metric_value
    if monitor.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
        label = annotation_score_label(monitor.project, monitor.metric)
        if label is None:
            raise MonitorConfigError(
                f"Annotation label {monitor.metric} not found in the monitor's project"
            )
        annotation_output_type = ANNOTATION_SCORE_OUTPUT_TYPES.get(label.type)
        if annotation_output_type is None:
            raise MonitorConfigError(
                f"Annotation label {monitor.metric} has no value to alert on"
            )
        annotation_label_id = str(label.id)
        # A categorical monitor counts the share holding its saved option. An
        # option renamed or removed from the label since then matches no
        # score, so the share would read 0 for every window: read no value
        # instead (no alert on missing data), and say so. The option text is
        # the customer's words and is not logged.
        if annotation_output_type == "str_list" and (
            str(threshold_metric_value or "") not in categorical_label_options(label)
        ):
            logger.warning(
                "monitor_feedback_option_not_in_label",
                monitor_id=str(monitor.id),
                label_id=annotation_label_id,
            )
            threshold_metric_value = None

    # v1↔v2 dispatch — flips with CH25_QUERY_TYPES_V2_PRIMARY=MONITOR_METRICS
    from tracer.services.clickhouse.v2.dispatch import get_query_builder_class

    BuilderCls = get_query_builder_class("MONITOR_METRICS")
    try:
        return BuilderCls(
            project_id=str(monitor.project_id),
            filters=monitor.filters,
            eval_config_id=eval_config_id,
            eval_output_type=eval_output_type,
            threshold_metric_value=threshold_metric_value,
            provider_error_free=counts_error_free_providers(monitor),
            annotation_label_id=annotation_label_id,
            annotation_output_type=annotation_output_type,
        )
    except ValueError as e:
        # Filter translation rejects the stored filters — permanent misconfig.
        raise MonitorConfigError(f"Invalid monitor filters: {e}") from e


# Metrics whose value is a total over the period: their previous-period
# baseline is the history window's total divided by the periods in it.
TOKEN_METRICS = (
    MonitorMetricTypeChoices.TOKEN_USAGE,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
    MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
)
PER_PERIOD_TOTAL_METRICS = (
    MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    *TOKEN_METRICS,
    MonitorMetricTypeChoices.DAILY_COST,
)


# Metrics whose value covers the trailing day whatever the check frequency.
DAILY_METRICS = (
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
    MonitorMetricTypeChoices.DAILY_COST,
)


def period_seconds_for(metric_type, alert_frequency) -> int:
    """Length of one evaluation period for a metric and check frequency
    (minutes): the window one metric value covers."""
    if metric_type in DAILY_METRICS:
        return 24 * 60 * 60
    if metric_type == MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT:
        return 30 * 24 * 60 * 60
    return int(alert_frequency or 0) * 60


def get_period_seconds(monitor: UserAlertMonitor) -> int:
    """Length of one evaluation period: the window one metric value covers."""
    return period_seconds_for(monitor.metric_type, monitor.alert_frequency)


def baseline_periods(monitor: UserAlertMonitor, history: timedelta) -> float | None:
    """Evaluation periods in a history window: window / period, with no floor.

    A history shorter than one period is a fraction of it (15 minutes of a
    1-hour period is 0.25), so a total over it is scaled up to one period, a
    rate comparison. None when the period or the window is not positive (a bad
    row): there is nothing to scale by, so no baseline.
    """
    period_seconds = get_period_seconds(monitor)
    history_seconds = history.total_seconds()
    if period_seconds <= 0 or history_seconds <= 0:
        return None
    return history_seconds / period_seconds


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


# slack_sdk logs the full request URL (the webhook secret) on retries and on
# failures, and those records become log lines and Sentry breadcrumbs/events.
# Give the client a logger that never emits; failures are reported below by
# exception type only.
_SLACK_CLIENT_LOGGER = logging.getLogger("tracer.monitor.slack_client")
_SLACK_CLIENT_LOGGER.setLevel(logging.CRITICAL + 1)
_SLACK_CLIENT_LOGGER.propagate = False
_SLACK_CLIENT_LOGGER.addHandler(logging.NullHandler())


def _send_slack_notification(
    monitor: UserAlertMonitor, message: str, alert_type: str
) -> None:
    """Sends a Slack notification for an alert."""
    if not monitor.slack_webhook_url:
        return

    webhook = WebhookClient(monitor.slack_webhook_url, logger=_SLACK_CLIENT_LOGGER)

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
    except Exception as exc:
        # Broad on purpose: network errors are not SlackApiError, and an escape
        # here would retry the whole task and double-fire the alert. Transport
        # error text can echo the webhook URL; keep only the exception type and
        # drop the exception before logging so it is not a captured frame local.
        error_type = type(exc).__name__
        del exc
        logger.error(
            f"Failed to send {alert_type} Slack notification for monitor {monitor.id}: {error_type}"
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


def _send_pagerduty_notification(
    monitor: UserAlertMonitor, message: str, alert_type: str
) -> None:
    """Sends a best-effort PagerDuty Events API v2 trigger event."""
    if not monitor.pagerduty_routing_key:
        return

    try:
        payload = {
            "routing_key": monitor.pagerduty_routing_key,
            "event_action": "trigger",
            "dedup_key": f"futureagi-observe:{monitor.id}:{alert_type}",
            "payload": {
                "summary": message[:1024],
                "severity": {
                    "critical": "critical",
                    "warning": "warning",
                }.get(alert_type, "info"),
                "source": "futureagi-observe",
                "custom_details": {
                    "monitor_id": str(monitor.id),
                    "monitor_name": monitor.name,
                    "metric": monitor.metric or monitor.metric_type,
                },
            },
        }
        response = requests.post(
            "https://events.pagerduty.com/v2/enqueue",
            json=payload,
            timeout=10,
            # Never forward the routing key to a redirected destination.
            allow_redirects=False,
        )
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise ValueError("Unexpected PagerDuty redirect")
        logger.info("monitor_pagerduty_sent", monitor_id=str(monitor.id))
    except Exception:  # noqa: BLE001 - delivery must not retry the other channels
        # Neither exception text nor payload belongs in logs: either may contain
        # the routing key or the alert's private message.
        logger.error("monitor_pagerduty_failed", monitor_id=str(monitor.id))


def _send_dynatrace_notification(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    current_value: float | None = None,
    threshold_value: float | None = None,
) -> None:
    """Best-effort Events API v2 trigger, using the DNS-pinned webhook transport."""
    if not getattr(monitor, "dynatrace_environment_url", None) or not getattr(
        monitor, "dynatrace_api_token", None
    ):
        return
    try:
        environment = monitor.dynatrace_environment_url
        validate_webhook_url(environment, https_only=True)
        if "?" in environment or "#" in environment:
            raise ValueError("Environment URL must not contain a query or fragment")
        properties = {
            "monitor_id": str(monitor.id),
            "monitor_name": monitor.name,
            "metric": monitor.metric or monitor.metric_type,
            "threshold": str(threshold_value),
            "observed_value": str(current_value),
            "project_id": str(monitor.project_id),
            "project_name": monitor.project.name if monitor.project else "",
            "alert_type": str(alert_type),
        }
        post_webhook(
            environment.rstrip("/") + "/api/v2/events/ingest",
            json={"eventType": "CUSTOM_ALERT", "title": message[:1024], "properties": properties},
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Api-Token {monitor.dynatrace_api_token}",
            },
            timeout=10,
        )
        logger.info("monitor_dynatrace_sent", monitor_id=str(monitor.id))
    except Exception:  # best effort; never log destination, token or response text
        logger.error("monitor_dynatrace_failed", monitor_id=str(monitor.id))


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
    with transaction.atomic():
        # Metric and historical queries can outlive a mute; recheck before
        # firing. The row lock makes a duplicate check of this window wait here.
        live = UserAlertMonitor.objects.select_for_update(of=("self",)).filter(
            pk=monitor.pk, is_mute=False
        )
        # Select a column: exists() selects none, which drops the OF clause.
        if live.values_list("pk", flat=True).first() is None:
            return
        # One alert per window: a retried or duplicated check of the same
        # window neither writes nor sends it again. A deleted row was still
        # delivered, so it counts too.
        if (
            now is not None
            and UserAlertMonitorLog.all_objects.filter(
                alert=monitor,
                time_window_start=time_window_start,
                time_window_end=now,
            ).exists()
        ):
            logger.info(
                "monitor_alert_window_already_fired", monitor_id=str(monitor.id)
            )
            return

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
    _send_pagerduty_notification(monitor, message, alert_type)
    _send_dynatrace_notification(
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

    if monitor.is_mute:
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


def _get_metric_window_start(
    monitor: UserAlertMonitor, start_time: datetime, end_time: datetime
) -> datetime:
    """Use the same trailing window for metric queries and alert evidence."""
    if monitor.metric_type in DAILY_METRICS:
        return end_time - timedelta(days=1)
    if monitor.metric_type == MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT:
        return end_time - timedelta(days=30)
    return start_time


def _process_monitor(monitor: UserAlertMonitor, now: datetime) -> None:
    """Processes a single monitor."""
    time_window_start = _get_metric_window_start(
        monitor, now - timedelta(minutes=monitor.alert_frequency), now
    )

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

    # Preserve trailing-window semantics for direct metric-query callers too.
    ch_start = _get_metric_window_start(monitor, start_time, end_time)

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


def get_previous_period_baseline(
    monitor: UserAlertMonitor,
    start_time: datetime,
    end_time: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
    *,
    analytics: AnalyticsQueryService | None = None,
    timeout_ms: int = MONITOR_QUERY_TIMEOUT_MS,
) -> float | None:
    """What a percentage-change monitor compares with: the metric's value for
    one evaluation period, from the history window ``[start_time, end_time)``.

    The alert worker and the monitor graph both call this, so the graph's
    current bucket is judged exactly as the worker fires. Count and token
    metrics: the window's total over the periods in it (empty periods count as
    0; a window shorter than one period is scaled up to one, so 15 minutes of
    a 1-hour period is its total times 4). Rate, latency and eval metrics: the
    metric pooled over the window, as the value query computes it. None when
    the window has no data: not enough history, so there is no percentage
    alert. A real zero (data, no errors) is 0.0. None also for a period or
    window that is not positive. Raises on CH errors.
    """
    analytics = analytics or AnalyticsQueryService()
    builder = builder or build_monitor_ch_builder(monitor)

    periods = baseline_periods(monitor, end_time - start_time)
    if periods is None:
        return None
    query, params = builder.build_historical_stats_query(
        monitor.metric_type,
        start_time,
        end_time,
        periods=periods,
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=timeout_ms,
        settings=MONITOR_CH_SETTINGS,
    )
    baseline = result.data[0].get("mean") if result.data else None
    if baseline is None or not math.isfinite(baseline):
        return None
    return float(baseline)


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

    elif uses_earlier_rule(monitor):
        # Imported here: the earlier rule builds on this module.
        from tracer.utils.monitor_earlier_rule import check_percentage_band

        check_percentage_band(monitor, current_value, time_window_start, now, builder)

    elif monitor.threshold_type == ThresholdCalculationMethodChoices.ANOMALY_DETECTION:
        _check_anomaly_threshold(
            monitor, current_value, time_window_start, now, builder
        )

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
    return alert_type


def percentage_change_threshold(
    historical_mean: float, percent: float, sign: int
) -> float:
    """The value ``percent``% above (sign 1) or below (sign -1) the previous
    period's mean. ``abs`` keeps a rise above and a fall below a negative mean.
    A zero mean gives a threshold of zero: any move off a clean baseline in
    the monitored direction breaches it (0 errors before, errors now)."""
    return historical_mean + sign * abs(historical_mean) * percent / 100


def _check_percentage_change_threshold(
    monitor: UserAlertMonitor,
    current_value: float,
    time_window_start: datetime,
    now: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> None:
    """Checks for alerts based on percentage change from the previous period."""
    historical_start = time_window_start - timedelta(
        minutes=monitor.auto_threshold_time_window
    )

    baseline = get_previous_period_baseline(
        monitor, historical_start, time_window_start, builder
    )

    if baseline is None:
        logger.warning(
            "monitor_percentage_change_no_history",
            monitor_id=str(monitor.id),
            metric_type=monitor.metric_type,
        )
        return

    breach = percentage_change_breach(monitor, current_value, baseline)
    if breach:
        alert_type, threshold_val = breach
        message = (
            f"Metric '{monitor.name}' for project '{monitor.project.name}' "
            f"({current_value:.2f}) breached the {alert_type} threshold "
            f"({monitor.threshold_operator} {threshold_val:.2f}): "
            f"{_previous_period_phrase(monitor, baseline)}."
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


def get_anomaly_history(
    monitor: UserAlertMonitor,
    time_window_start: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
    *,
    analytics: AnalyticsQueryService | None = None,
    timeout_ms: int = MONITOR_QUERY_TIMEOUT_MS,
) -> list[float | None]:
    """One value per full evaluation period in the ``anomaly_history_periods``
    periods before ``time_window_start``. Periods with no data are missing (not
    zero), so a quiet project has too little history rather than a flat
    baseline. Raises on CH errors."""
    analytics = analytics or AnalyticsQueryService()
    builder = builder or build_monitor_ch_builder(monitor)

    period_seconds = get_period_seconds(monitor)
    if period_seconds <= 0:
        return []
    # Whole epoch-aligned periods, at most MAX_HISTORY_DAYS back.
    periods = min(
        monitor.anomaly_history_periods,
        monitor_anomaly.max_history_periods(period_seconds),
    )
    history_start, history_end = monitor_anomaly.aligned_history_window(
        time_window_start, period_seconds, periods
    )
    query, params = builder.build_time_series_query(
        monitor.metric_type, history_start, history_end, period_seconds
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=timeout_ms,
        settings=MONITOR_CH_SETTINGS,
    )
    return monitor_anomaly.full_period_values(
        result.data, history_start, history_end, period_seconds
    )


def _record_anomaly_state(monitor, state: str, at: datetime) -> None:
    """Keep the monitor's last evaluation state where the alert's details can
    show it (normal, anomaly or insufficient_history). Best effort: a failed
    write never stops the check."""
    try:
        UserAlertMonitor.no_workspace_objects.filter(pk=monitor.id).update(
            last_evaluation_state=state, last_evaluation_at=at
        )
    except Exception:
        logger.warning(
            "monitor_anomaly_state_not_recorded",
            monitor_id=str(getattr(monitor, "id", "")),
            exc_info=True,
        )


def _check_anomaly_threshold(
    monitor: UserAlertMonitor,
    current_value: float,
    time_window_start: datetime,
    now: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> None:
    """Alerts (critical) when the value is outside mean +/- k * std of the
    previous periods, on the side the monitor's operator watches."""
    history = get_anomaly_history(monitor, time_window_start, builder)
    result = monitor_anomaly.evaluate_anomaly(
        current_value,
        history,
        monitor.anomaly_std_multiplier,
        monitor.threshold_operator,
        metric_floor=monitor_anomaly.metric_floor(monitor.metric_type),
    )
    _record_anomaly_state(monitor, result.state, now)

    if result.state == monitor_anomaly.INSUFFICIENT_HISTORY:
        logger.warning(
            "monitor_anomaly_insufficient_history",
            monitor_id=str(monitor.id),
            metric_type=monitor.metric_type,
            periods_found=len(monitor_anomaly._finite(history)),
            periods_needed=monitor_anomaly.MIN_HISTORY_PERIODS,
        )
        return
    if result.state != monitor_anomaly.ANOMALY:
        return

    above = monitor.threshold_operator != ComparisonOperatorChoices.LESS_THAN
    bound = result.upper if above else result.lower
    message = (
        f"Metric '{monitor.name}' for project '{monitor.project.name}' "
        f"({current_value:.2f}) is an anomaly: "
        f"{'above' if above else 'below'} the expected range "
        f"({result.lower:.2f} to {result.upper:.2f}, the mean {result.mean:.2f} "
        f"+/- {monitor.anomaly_std_multiplier:g} standard deviations over the "
        f"last {len(monitor_anomaly._finite(history))} periods)."
    )
    _handle_alert_trigger(
        monitor,
        message,
        AlertTypeChoices.CRITICAL,
        time_window_start,
        now,
        current_value=current_value,
        threshold_value=bound,
    )


def percentage_change_breach(
    monitor: UserAlertMonitor, current_value: float, baseline: float
) -> tuple[str, float] | None:
    """(alert type, threshold) when ``current_value`` breaches the monitor's
    percentage of ``baseline``; None when it does not.

    The comparison is ``current > baseline * (1 + p)`` (``<`` and ``1 - p`` for
    less-than), so nothing divides: against a zero baseline any increase fires
    a greater-than monitor, and an unchanged zero never alerts.
    """
    op = monitor.threshold_operator
    sign = 1 if op == ComparisonOperatorChoices.GREATER_THAN else -1
    for alert_type, percent in (
        (AlertTypeChoices.CRITICAL, monitor.critical_threshold_value),
        (AlertTypeChoices.WARNING, monitor.warning_threshold_value),
    ):
        if percent is None:
            continue
        threshold = baseline * (1 + sign * percent / 100)
        if _compare(current_value, op, threshold):
            return alert_type, threshold
    return None


def _plain_number(value: float) -> str:
    """4.0 -> "4", 2.5 -> "2.5", 0.004 -> "0.004" (a small rate never reads 0)."""
    if value != 0 and abs(value) < 0.01:
        return f"{value:.2g}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _plain_duration(minutes: int) -> str:
    """60 -> "hour", 180 -> "3 hours", 10080 -> "7 days", 90 -> "90 minutes"."""
    if minutes % (24 * 60) == 0:
        count, unit = minutes // (24 * 60), "day"
    elif minutes % 60 == 0:
        count, unit = minutes // 60, "hour"
    else:
        count, unit = minutes, "minute"
    return unit if count == 1 else f"{count} {unit}s"


def _previous_period_phrase(monitor: UserAlertMonitor, baseline: float) -> str:
    """The baseline in words: "up from 4 in the previous period"; for a longer
    history "up from an average of 4 per period over the previous 7 days"; for
    a shorter one "up from a rate of 4 per period over the previous 15 minutes".
    """
    direction = (
        "up"
        if monitor.threshold_operator == ComparisonOperatorChoices.GREATER_THAN
        else "down"
    )
    value = _plain_number(baseline)
    history_minutes = monitor.auto_threshold_time_window
    # Exactly one period: the baseline is that period's value.
    periods = baseline_periods(monitor, timedelta(minutes=history_minutes))
    if periods is None or periods == 1:
        return f"{direction} from {value} in the previous period"
    if monitor.metric_type in PER_PERIOD_TOTAL_METRICS:
        # A longer history's total is averaged per period; a shorter one's is
        # scaled up to one period, a rate. Neither is one period's count.
        kind = "an average" if periods > 1 else "a rate"
        value = f"{kind} of {value} per period"
    history = _plain_duration(history_minutes)
    return f"{direction} from {value} over the previous {history}"


def _compare(value1: float, operator: str, value2: float) -> bool:
    """Compares two values based on the operator."""
    if operator == ComparisonOperatorChoices.GREATER_THAN:
        return value1 > value2
    elif operator == ComparisonOperatorChoices.LESS_THAN:
        return value1 < value2
    return False
