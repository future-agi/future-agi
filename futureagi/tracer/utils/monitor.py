from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple, Optional

if TYPE_CHECKING:
    from uuid import UUID

    from accounts.models.organization import Organization
    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilder,
    )

import structlog
from clickhouse_driver.errors import ErrorCodes
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import DurationField, ExpressionWrapper, F, Q
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from opentelemetry.instrumentation.utils import suppress_http_instrumentation

from tfc.routers import force_primary
from tfc.temporal import temporal_activity
from tfc.utils.email import email_helper
from tfc.utils.email_unsubscribe import MONITOR_ALERTS
from tfc.utils.error_codes import get_error_message
from tfc.utils.redaction import http_client_span_url_scope
from tfc.utils.slack import escape_slack_text
from tfc.utils.webhook_delivery import post_webhook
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
from tracer.services.clickhouse.read_budget import (
    clickhouse_error_code,
    clickhouse_read_error_cause,
    is_read_budget_error,
)
from tracer.utils.monitor_anomaly import (
    ANOMALY,
    INSUFFICIENT_HISTORY,
    MIN_HISTORY_PERIODS,
    ROLLING_BUCKET_SECONDS,
    AnomalyResult,
    aligned_history_window,
    anomaly_settings,
    evaluate_anomaly,
    evaluate_total_anomaly,
    full_period_values,
    max_rolling_periods,
    metric_floor,
)
from tracer.validators import validate_slack_webhook_url

logger = structlog.get_logger(__name__)

# The nominal timeout of one monitor statement. Application reads never send it to
# the server: ``MONITOR_STATEMENT_SERVER_CAP_MS`` is what ClickHouse enforces.
MONITOR_QUERY_TIMEOUT_MS = 50_000
# How long ClickHouse may spend on one statement of a check: the statement's
# ``max_execution_time``, sent as ``server_execution_cap_ms`` because application
# reads carry no other server deadline. It only stops a runaway statement: a check
# over a large project may need minutes. Checks of one monitor never pile up,
# because ``check_alerts`` starts them under a fixed task id. The two statements of
# a check fit into the time limit of ``process_monitor_task``.
MONITOR_STATEMENT_SERVER_CAP_MS = 1_500_000
# The memory of one monitor statement is the application read policy's ceiling. The
# policy turns the other per-statement caps off.
MONITOR_CH_SETTINGS = {"max_threads": 4}

# A check stopped at its time limit waits for the monitor's next check when that
# is at most this far away, and is retried within the task otherwise.
_NEXT_CHECK_SOON_MINUTES = 60

# The eval template stores the EvalOutputType value ("score"/"Pass/Fail"/
# "choices"); the CH builder branches on these normalized keys.
_EVAL_OUTPUT_TYPE_MAP = {
    EvalOutputType.SCORE.value: "SCORE",
    EvalOutputType.PASS_FAIL.value: "PASS_FAIL",
    EvalOutputType.CHOICES.value: "CHOICES",
}


def monitor_eval_output(eval_template) -> str | None:
    config = getattr(eval_template, "config", None)
    output = config.get("output") if isinstance(config, dict) else None
    return _EVAL_OUTPUT_TYPE_MAP.get(output) if isinstance(output, str) else None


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


def live_monitor_count(organization_id: "UUID | str") -> int:
    """Live (not deleted) monitors of the organization, in every workspace."""
    return UserAlertMonitor.no_workspace_objects.filter(
        organization_id=organization_id
    ).count()


def check_monitor_limit(organization: "Organization") -> None:
    """Raise FeatureUnavailable when the plan allows no more monitors for the org."""
    from tfc.ee_gating import EEResource, check_ee_can_create

    check_ee_can_create(
        EEResource.MONITORS,
        org_id=str(organization.id),
        current_count=live_monitor_count(organization.id),
    )


class MonitorConfigError(Exception):
    """Monitor misconfiguration (e.g. deleted eval config); not retryable."""


def counts_error_free_providers(monitor: UserAlertMonitor) -> bool:
    """True for a service-provider error-rate monitor whose numbers are about
    the share of providers with no errors: saved before the threshold update
    and not converted since (a percentage-change or anomaly monitor, a static
    one the conversion could not convert exactly, or one an older server saved
    while the update rolled out)."""
    return (
        monitor.metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES
        and getattr(monitor, "threshold_rule", None) == ThresholdRuleChoices.EARLIER
    )


# Topic alerts (Insights › Topics) are evaluated by
# tracer.services.topics.alerts.process_topic_monitor from the Topics store.
TOPIC_METRIC_TYPES = ("topic_measure", "topic_volume", "topic_new")


def build_monitor_ch_builder(monitor: UserAlertMonitor) -> "MonitorMetricsQueryBuilder":
    """Construct the routed MONITOR_METRICS builder from a monitor instance."""
    # Monitors are project-scoped (the REST serializer and UI require one); a
    # NULL project would otherwise bind as ``project_id = 'None'`` and fail in
    # ClickHouse (Code 376) on every run. Checked first so a project-less eval
    # monitor reports this cause, not a missing eval config.
    if monitor.project_id is None:
        raise MonitorConfigError(get_error_message("MONITOR_PROJECT_REQUIRED"))
    if monitor.metric_type in TOPIC_METRIC_TYPES:
        raise MonitorConfigError("Topic alerts are drawn on their topic page.")

    if monitor.metric_type == MonitorMetricTypeChoices.DERIVED_METRIC:
        from tracer.services.derived_metrics.integrations import (
            DerivedMonitorQueryBuilder,
        )

        # Duck-types the monitor builder protocol (value/historical queries);
        # it is not a MonitorMetricsQueryBuilder subclass.
        return DerivedMonitorQueryBuilder(monitor)  # type: ignore[return-value]

    if monitor.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
        from tracer.services.feedback_score_alerts import FeedbackScores

        # Scores are Postgres rows: this one reads its numbers itself
        # (``value``, ``stats``, ``series``) and builds no ClickHouse query.
        return FeedbackScores(monitor)  # type: ignore[return-value]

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
        eval_output_type = monitor_eval_output(custom_eval_config.eval_template)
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
            provider_error_free=counts_error_free_providers(monitor),
        )
    except ValueError as e:
        # Filter translation rejects the stored filters — permanent misconfig.
        raise MonitorConfigError(f"Invalid monitor filters: {e}") from e


def _metric_window_duration(monitor: UserAlertMonitor) -> timedelta:
    """Measured trailing window for a monitor's metric type."""
    if monitor.metric_type in (
        MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
        MonitorMetricTypeChoices.DAILY_COST,
    ):
        return timedelta(days=1)
    if monitor.metric_type == MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT:
        return timedelta(days=30)
    return timedelta(minutes=monitor.alert_frequency)


def get_evaluation_window_seconds(monitor: UserAlertMonitor) -> int:
    """Length of one evaluation window in seconds."""
    return int(_metric_window_duration(monitor).total_seconds())


def get_baseline_bucket_seconds(monitor: UserAlertMonitor) -> int | None:
    """Percentage-change baseline bucket for window-sum metrics: one
    evaluation window, so the baseline mean is per window like the value it
    is compared with. None keeps calendar buckets (DAILY / MONTHLY metrics)."""
    if monitor.metric_type in (
        MonitorMetricTypeChoices.COUNT_OF_ERRORS,
        MonitorMetricTypeChoices.TOKEN_USAGE,
    ):
        return get_evaluation_window_seconds(monitor)
    return None


def get_interval_kind(monitor: UserAlertMonitor) -> str:
    """Calendar bucket kind for the monitor's frequency (Trunc parity)."""
    interval = _metric_window_duration(monitor)

    if interval.days >= 30:
        return "month"
    if interval.days >= 1:
        return "day"
    if interval.total_seconds() >= 3600:
        return "hour"
    return "minute"


class AlertTold(NamedTuple):
    """What an alert says beside its message where it is not about a metric of
    the Alerts page: the page it leads to, and whether it is good news (a
    failure that came to its end), which no reader should take for an alarm."""

    headline: str
    url: str
    action: str
    hint: str
    good: bool = False


def _alert_title(
    monitor: UserAlertMonitor, alert_type: str, told: AlertTold | None = None
) -> str:
    """The subject of an alert's email and the header of its Slack message."""
    if told is not None and told.good:
        return told.headline
    return f"[{alert_type.upper()}] Alert Triggered: {monitor.name}"


def _send_alert_email(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    told: AlertTold | None = None,
) -> None:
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
    page = {}
    if told is not None:
        page = {
            "alert_name": told.headline if told.good else monitor.name,
            "alert_good": told.good,
            "alert_url": told.url,
            "alert_action": told.action,
            "alert_hint": told.hint,
            # The button leads there.
            "alert_message": message.removesuffix(told.url).rstrip(),
        }
    try:
        email_helper(
            mail_subject=_alert_title(monitor, alert_type, told),
            template_name="alert_user.html",
            template_data={
                "alert_name": monitor.name,
                "alert_message": message,
                "alert_type": alert_type,
                **page,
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


def _extract_delivery_status_code(exc: Exception) -> int | None:
    """Return an integer HTTP status code from a delivery exception, if any."""
    direct = getattr(exc, "status_code", None)
    if isinstance(direct, int) and not isinstance(direct, bool):
        return direct
    response = getattr(exc, "response", None)
    nested = getattr(response, "status_code", None)
    if isinstance(nested, int) and not isinstance(nested, bool):
        return nested
    status = getattr(exc, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


def _classify_delivery_failure(exc: Exception, status_code: int | None) -> str:
    """Return a fixed, secret-free failure reason for webhook delivery logs."""
    exc_name = type(exc).__name__
    if isinstance(exc, TimeoutError) or "Timeout" in exc_name:
        return "timeout"
    if status_code is not None:
        if 400 <= status_code < 500:
            return "client_error"
        if 500 <= status_code < 600:
            return "server_error"
        return "unexpected_status"
    if isinstance(exc, ValueError) and exc.args == (
        "Webhook destination did not accept the notification.",
    ):
        return "unexpected_status"
    if isinstance(exc, OSError) or any(
        token in exc_name for token in ("SSL", "Connection", "MaxRetry", "HTTPError")
    ):
        return "transport_error"
    return "delivery_error"


def _send_slack_notification(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    told: AlertTold | None = None,
) -> None:
    """Sends a Slack notification for an alert."""
    url = monitor.slack_webhook_url
    if not url:
        return
    try:
        validate_slack_webhook_url(url)
    except DjangoValidationError:
        logger.warning("monitor_slack_destination_invalid", monitor_id=str(monitor.id))
        return

    sign = ":white_check_mark:" if told is not None and told.good else ":bell:"
    # Slack refuses a header over 150 characters.
    title = f"{sign} {_alert_title(monitor, alert_type, told)}"[:150]

    blocks = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title, "emoji": True},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": escape_slack_text(message)},
        },
    ]

    if monitor.slack_notes:
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Notes:*\n{escape_slack_text(monitor.slack_notes)}",
                },
            }
        )

    try:
        # The path carries a Slack token; keep it out of HTTP spans and errors.
        with (
            suppress_http_instrumentation(),
            http_client_span_url_scope(redact_path=True),
        ):
            post_webhook(
                url,
                json={"blocks": blocks},
                headers={"Content-Type": "application/json"},
                timeout=30,
                expected_status=200,
            )
        logger.info("monitor_slack_sent", monitor_id=str(monitor.id))
    except Exception as exc:  # noqa: BLE001 - best-effort; error text can carry the URL
        # Best effort: a delivery failure must not retry the whole alert.
        # Log only fixed classification metadata — never exception text, URL, or body.
        status_code = _extract_delivery_status_code(exc)
        logger.error(
            "monitor_slack_failed",
            monitor_id=str(monitor.id),
            error_type=type(exc).__name__,
            status_code=status_code,
            reason=_classify_delivery_failure(exc, status_code),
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
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
) -> None:
    """Sends a PagerDuty Events API v2 trigger notification for an alert."""
    routing_key = monitor.pagerduty_routing_key
    if not routing_key:
        return

    severity = {"critical": "critical", "warning": "warning"}.get(
        str(alert_type), "info"
    )
    payload = {
        "routing_key": routing_key,
        "event_action": "trigger",
        "dedup_key": f"futureagi-observe:{monitor.id}:{alert_type}",
        "payload": {
            "summary": message[:1024],
            "severity": severity,
            "source": "futureagi-observe",
            "custom_details": {
                "monitor_id": str(monitor.id),
                "monitor_name": monitor.name,
                "metric": monitor.metric or monitor.metric_type,
            },
        },
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "FutureAGI-Alerts/1.0",
    }

    try:
        with (
            suppress_http_instrumentation(),
            http_client_span_url_scope(redact_path=True),
        ):
            post_webhook(
                "https://events.pagerduty.com/v2/enqueue",
                json=payload,
                headers=headers,
                timeout=10,
            )
        logger.info("monitor_pagerduty_sent", monitor_id=str(monitor.id))
    except Exception:  # noqa: BLE001 - best-effort delivery; never log routing key or payload
        logger.error("monitor_pagerduty_failed", monitor_id=str(monitor.id))


def _send_dynatrace_notification(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    current_value: float | None = None,
    threshold_value: float | None = None,
) -> None:
    """Sends a Dynatrace Events API v2 notification for an alert."""
    environment_url = (monitor.dynatrace_environment_url or "").strip().rstrip("/")
    api_token = monitor.dynatrace_api_token
    if not environment_url or not api_token:
        return

    properties = {
        "dt.event.description": message[:4000],
        "futureagi.monitor_id": str(monitor.id),
        "futureagi.monitor_name": str(monitor.name),
        "futureagi.metric": str(monitor.metric or monitor.metric_type),
        "futureagi.alert_type": str(alert_type),
    }
    if current_value is not None:
        properties["futureagi.current_value"] = str(current_value)
    if threshold_value is not None:
        properties["futureagi.threshold_value"] = str(threshold_value)

    payload = {
        "eventType": (
            "ERROR_EVENT" if str(alert_type) == "critical" else "CUSTOM_ALERT"
        ),
        "title": f"[{str(alert_type).upper()}] {monitor.name}"[:1000],
        "properties": properties,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Api-Token {api_token}",
        "User-Agent": "FutureAGI-Alerts/1.0",
    }

    try:
        with (
            suppress_http_instrumentation(),
            http_client_span_url_scope(redact_path=True),
        ):
            post_webhook(
                f"{environment_url}/api/v2/events/ingest",
                json=payload,
                headers=headers,
                timeout=10,
            )
        logger.info("monitor_dynatrace_sent", monitor_id=str(monitor.id))
    except Exception:  # noqa: BLE001 - best-effort delivery; never log URL, token, or payload
        logger.error("monitor_dynatrace_failed", monitor_id=str(monitor.id))


def _handle_alert_trigger(
    monitor: UserAlertMonitor,
    message: str,
    alert_type: str,
    time_window_start: datetime | None = None,
    now: datetime | None = None,
    current_value: float | None = None,
    threshold_value: float | None = None,
    told: AlertTold | None = None,
) -> bool:
    """Handles the actions when an alert is triggered. False when the monitor
    was muted meanwhile, so nothing was recorded or sent for the window."""
    # Re-check mute status and window uniqueness under a row lock so a
    # concurrent mute or duplicate tick cannot fire twice for the same window.
    with transaction.atomic():
        if (
            UserAlertMonitor.objects.select_for_update(of=("self",))
            .filter(pk=monitor.pk, is_mute=False)
            .values_list("pk", flat=True)
            .first()
            is None
        ):
            logger.info(
                "monitor_alert_suppressed_muted",
                monitor_id=str(monitor.id),
            )
            return False
        if (
            now is not None
            and UserAlertMonitorLog.all_objects.filter(
                alert=monitor,
                time_window_start=time_window_start,
                time_window_end=now,
            ).exists()
        ):
            logger.info(
                "monitor_alert_window_already_fired",
                monitor_id=str(monitor.id),
            )
            return True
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
    words = () if told is None else (told,)
    if told is not None and told.good:
        # The log keeps its two types; what is sent to people and to other
        # tools is no alarm.
        alert_type = "info"
    _send_alert_email(monitor, message, alert_type, *words)
    _send_slack_notification(monitor, message, alert_type, *words)
    _send_webhook_notification(
        monitor, message, alert_type, current_value, threshold_value
    )
    _send_pagerduty_notification(monitor, message, alert_type)
    _send_dynatrace_notification(
        monitor, message, alert_type, current_value, threshold_value
    )
    return True


@temporal_activity(
    max_retries=0,
    time_limit=3600,
    queue="tasks_l",
)
def check_alerts() -> None:
    """
    Periodically checks all active monitors for alert conditions.

    A monitor has one check at a time: its task id is fixed, so a start is
    refused while an earlier check is queued, running or being retried. The
    refused monitor stays due, and the next run starts its check.
    """
    from temporalio.common import WorkflowIDConflictPolicy

    from tfc.temporal.drop_in.runner import is_workflow_already_started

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

    previous_checks = dict(monitors_to_check.values_list("id", "last_checked_at"))
    UserAlertMonitor.objects.filter(id__in=list(previous_checks)).update(
        last_checked_at=now
    )

    for monitor_id, previous_check in previous_checks.items():
        # Isolate dispatch failures so one bad start doesn't drop the rest of
        # the batch (they're already stamped and won't re-dispatch this cycle).
        try:
            process_monitor_task.apply_async(
                args=(monitor_id, now.isoformat()),
                task_id=f"process_monitor_task-{monitor_id}",
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except Exception as e:
            if is_workflow_already_started(e):
                UserAlertMonitor.objects.filter(
                    id=monitor_id, last_checked_at=now
                ).update(last_checked_at=previous_check)
                logger.warning(
                    "monitor_check_still_running", monitor_id=str(monitor_id)
                )
                continue
            logger.error(
                "monitor_dispatch_failed", monitor_id=str(monitor_id), error=str(e)
            )

    logger.info("Alert check job finished.")


@temporal_activity(
    max_retries=3,
    # At most two statements (``MONITOR_STATEMENT_SERVER_CAP_MS`` each) and the
    # notifications. The monitor's next check cannot start before this one closes,
    # so a hung attempt is given up here.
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
        if is_read_budget_error(e):
            # ClickHouse gave no value, so nothing is compared: no alert fires
            # and the alert log stays as it is (an open entry would show the
            # monitor as triggered). A statement stopped at its time limit is
            # likely to need as long again; other refusals, such as memory
            # pressure, can pass within the task's retries.
            error_code = clickhouse_error_code(clickhouse_read_error_cause(e))
            retry = (
                error_code != ErrorCodes.TIMEOUT_EXCEEDED
                or monitor.alert_frequency > _NEXT_CHECK_SOON_MINUTES
            )
            logger.warning(
                "monitor_check_not_evaluated",
                monitor_id=str(monitor.id),
                metric_type=monitor.metric_type,
                error_type=type(e).__name__,
                error_code=error_code,
                retry=retry,
            )
            if retry:
                raise
            return
        logger.error(
            "monitor_check_failed",
            monitor_id=str(monitor.id),
            metric_type=monitor.metric_type,
            error=str(e),
        )
        raise


def _process_monitor(monitor: UserAlertMonitor, now: datetime) -> None:
    """Processes a single monitor."""
    if monitor.metric_type in TOPIC_METRIC_TYPES:
        # Topic alerts read the Topics store, never a ClickHouse builder.
        process_topic_monitor: Callable[[UserAlertMonitor, datetime], None] | None
        try:
            from tracer.services.topics.alerts import process_topic_monitor
        except ImportError:
            process_topic_monitor = None
        if process_topic_monitor is None:
            raise MonitorConfigError("Topic alerts are not available in this build.")
        return process_topic_monitor(monitor, now)

    if monitor.metric_type == MonitorMetricTypeChoices.DERIVED_METRIC:
        from tracer.services.derived_metrics.integrations import process_derived_monitor

        return process_derived_monitor(monitor, now)

    time_window_start = now - _metric_window_duration(monitor)

    # An eval whose own version change someone marked as expected (the
    # explainer's "Mark as expected") stepped because of it: no alert on
    # that step until it leaves the days the check reads.
    if _eval_step_marked_expected(monitor, time_window_start, now):
        logger.info("monitor_expected_step_skipped", monitor_id=str(monitor.id))
        return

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
        if (
            monitor.threshold_type
            == ThresholdCalculationMethodChoices.ANOMALY_DETECTION
        ):
            from tracer.services.clickhouse.query_builders.monitor_metrics import (
                NULL_ON_NO_SPEND_METRICS,
            )

            if (
                monitor.metric_type in NULL_ON_NO_SPEND_METRICS
                and monitor.threshold_operator == ComparisonOperatorChoices.LESS_THAN
            ):
                # Spend that stopped is the deepest drop below a spend baseline.
                _check_anomaly(
                    monitor, 0.0, time_window_start, now, builder, no_data=True
                )
            else:
                _record_anomaly_state(monitor, "", now)
        return

    _check_thresholds_and_alert(monitor, metric_value, time_window_start, now, builder)


def _eval_step_marked_expected(
    monitor: UserAlertMonitor, time_window_start: datetime, now: datetime
) -> bool:
    """Whether a percentage-change eval monitor's eval changed version,
    marked as expected from an explanation of that eval, inside the days
    its check compares (the previous period and the window): that step is
    the change the check would send. A static threshold reads a level, not
    a step, so it is never skipped. False for any other monitor, and when
    the marks cannot be read (the check then runs as before)."""
    percentage = ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE
    if (
        monitor.metric_type != MonitorMetricTypeChoices.EVALUATION_METRICS
        or monitor.threshold_type != percentage
        or not monitor.metric
        or monitor.project_id is None
    ):
        return False
    try:
        from tracer.services.topics.alerts import eval_expected_step
    except ImportError:
        return False
    try:
        previous = timedelta(minutes=monitor.auto_threshold_time_window)
        since = time_window_start - previous
        found = eval_expected_step(monitor.project, str(monitor.metric), since, now)
        return bool(found)
    except Exception:  # noqa: BLE001 - a mark that can't be read never stops a check
        logger.warning("monitor_expected_step_unread", monitor_id=str(monitor.id))
        return False


def _get_metric_value(
    monitor: UserAlertMonitor,
    start_time: datetime,
    end_time: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> float | None:
    """Metric value for the time window, from ClickHouse. Raises on CH errors."""
    builder = builder or build_monitor_ch_builder(monitor)
    metric_type = monitor.metric_type
    if metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
        return builder.value(start_time, end_time)  # type: ignore[attr-defined,no-any-return]  # FeedbackScores
    analytics = AnalyticsQueryService()

    # DAILY/MONTHLY are trailing windows regardless of alert_frequency.
    ch_start = start_time
    if metric_type in (
        MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
        MonitorMetricTypeChoices.DAILY_COST,
    ):
        ch_start = end_time - timedelta(days=1)
    elif metric_type == MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT:
        ch_start = end_time - timedelta(days=30)

    query, params = builder.build_metric_value_query(metric_type, ch_start, end_time)
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=MONITOR_QUERY_TIMEOUT_MS,
        server_execution_cap_ms=MONITOR_STATEMENT_SERVER_CAP_MS,
        settings=MONITOR_CH_SETTINGS,
    )
    if hasattr(builder, "validate_result"):
        builder.validate_result()
    if result.data:
        return result.data[0].get("value")  # type: ignore[no-any-return]  # untyped row
    return None


def _get_historical_stats(
    monitor: UserAlertMonitor,
    start_time: datetime,
    end_time: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> tuple[float | None, float | None]:
    """Historical (mean, stddev) for the window, from ClickHouse. Raises on CH errors."""
    builder = builder or build_monitor_ch_builder(monitor)
    if monitor.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
        return builder.stats(start_time, end_time)  # type: ignore[attr-defined,no-any-return]  # FeedbackScores
    analytics = AnalyticsQueryService()

    query, params = builder.build_historical_stats_query(
        monitor.metric_type,
        start_time,
        end_time,
        interval_kind=get_interval_kind(monitor),
        bucket_seconds=get_baseline_bucket_seconds(monitor),
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=MONITOR_QUERY_TIMEOUT_MS,
        server_execution_cap_ms=MONITOR_STATEMENT_SERVER_CAP_MS,
        settings=MONITOR_CH_SETTINGS,
    )
    if result.data:
        row = result.data[0]
        return row.get("mean"), row.get("stddev")
    return None, None


def _get_metric_series(
    monitor: UserAlertMonitor,
    start_time: datetime,
    end_time: datetime,
    period_seconds: int,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
) -> list[dict]:
    """``{timestamp, value}`` per period of the window. Raises on CH errors."""
    builder = builder or build_monitor_ch_builder(monitor)
    if monitor.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
        return builder.series(  # type: ignore[attr-defined,no-any-return]  # FeedbackScores
            start_time, end_time, period_seconds
        )
    # A bucket without spend is NULL, as the value of a window without spend is.
    query, params = builder.build_time_series_query(
        monitor.metric_type,
        start_time,
        end_time,
        period_seconds,
        null_on_no_spend=True,
    )
    result = AnalyticsQueryService().execute_ch_query(
        query,
        params,
        timeout_ms=MONITOR_QUERY_TIMEOUT_MS,
        server_execution_cap_ms=MONITOR_STATEMENT_SERVER_CAP_MS,
        settings=MONITOR_CH_SETTINGS,
    )
    if hasattr(builder, "validate_result"):
        builder.validate_result()
    return result.data or []


class AnomalyBaseline(NamedTuple):
    """How an anomaly monitor's band is drawn: the settings a check uses and
    the past buckets it reads."""

    std_multiplier: float
    bucket_seconds: int
    # How many buckets one evaluated value covers, and how many are read
    # before it.
    width: int
    buckets: int
    # A period without rows counts as 0; so does one without spend.
    zero_fill: bool
    no_spend_is_zero: bool

    @property
    def rolling(self) -> bool:
        return self.width > 1


def anomaly_baseline(monitor: UserAlertMonitor) -> AnomalyBaseline:
    """The baseline the worker and the graph judge ``monitor`` with."""
    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        NULL_ON_NO_SPEND_METRICS,
        ZERO_ON_EMPTY_VALUE_METRICS,
    )

    metric_type = monitor.metric_type
    # A drop below a spend baseline counts its periods without spend as 0,
    # whatever the current value: a full stop and a near stop are judged
    # against the same baseline.
    spend_drop = (
        metric_type in NULL_ON_NO_SPEND_METRICS
        and monitor.threshold_operator == ComparisonOperatorChoices.LESS_THAN
    )
    window_seconds = get_evaluation_window_seconds(monitor)
    # A 30-day total is judged against the daily totals before its window
    # (see ROLLING_BUCKET_SECONDS).
    rolling = metric_type == MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT
    bucket_seconds = ROLLING_BUCKET_SECONDS if rolling else window_seconds
    width = window_seconds // bucket_seconds
    fields = UserAlertMonitor._meta
    k, periods = anomaly_settings(
        monitor.anomaly_std_multiplier,
        monitor.anomaly_history_periods,
        bucket_seconds,
        default_std_multiplier=fields.get_field("anomaly_std_multiplier").default,
        default_history_periods=fields.get_field("anomaly_history_periods").default,
    )
    if rolling:
        periods = min(periods, max_rolling_periods(window_seconds, bucket_seconds))
    return AnomalyBaseline(
        std_multiplier=k,
        bucket_seconds=bucket_seconds,
        width=width,
        buckets=periods + width - 1,
        zero_fill=spend_drop or rolling or metric_type in ZERO_ON_EMPTY_VALUE_METRICS,
        no_spend_is_zero=spend_drop,
    )


def anomaly_baseline_values(
    baseline: AnomalyBaseline, rows, start: datetime, end: datetime
) -> list[float | None]:
    """The values a band is learned from: one per whole bucket of
    ``[start, end]``."""
    values = full_period_values(
        rows, start, end, baseline.bucket_seconds, zero_fill=baseline.zero_fill
    )
    if baseline.no_spend_is_zero:
        return [value or 0.0 for value in values]
    return values


def judge_anomaly(
    monitor: UserAlertMonitor, current_value: float, history
) -> AnomalyResult:
    """``current_value`` against the band the monitor's settings draw around
    ``history``; the worker and the graph judge with this one."""
    baseline = anomaly_baseline(monitor)
    floor = metric_floor(str(monitor.metric_type))
    if baseline.rolling:
        return evaluate_total_anomaly(
            current_value,
            history,
            baseline.width,
            baseline.std_multiplier,
            monitor.threshold_operator,
            metric_floor=floor,
        )
    return evaluate_anomaly(
        current_value,
        history,
        baseline.std_multiplier,
        monitor.threshold_operator,
        metric_floor=floor,
    )


def _check_anomaly(
    monitor: UserAlertMonitor,
    current_value: float,
    time_window_start: datetime,
    now: datetime,
    builder: Optional["MonitorMetricsQueryBuilder"] = None,
    *,
    no_data: bool = False,
) -> None:
    """Judge the value against the band over the monitor's past periods, and
    alert when it leaves it.

    One alert per departure: sent when the value goes outside, not again at
    every check while it stays there. The first judgement of a monitor never
    sends: monitors saved long before they were judged at all would otherwise
    all alert at once. A value still outside at the next check does.

    ``no_data``: the window had no value and ``current_value`` stands in for
    it; without a baseline the state stays ``""`` (no data)."""
    baseline = anomaly_baseline(monitor)
    start, end = aligned_history_window(
        time_window_start, baseline.bucket_seconds, baseline.buckets
    )
    history = _anomaly_history(monitor, builder, baseline, start, end)
    # No spend now is judged only against a baseline with spend: otherwise
    # every idle window would be a drop.
    if no_data and sum(1 for value in history if value) < MIN_HISTORY_PERIODS:
        _record_anomaly_state(monitor, "", now)
        return
    result = judge_anomaly(monitor, current_value, history)

    state = result.state
    if state == ANOMALY and not _departure_already_sent(monitor, now):
        if monitor.last_evaluation_at is None or (
            monitor.last_evaluation_state == INSUFFICIENT_HISTORY
        ):
            # Left empty, so the next check may send.
            state = ""
        elif not _send_anomaly(
            monitor,
            current_value,
            result,
            time_window_start,
            now,
            unit="days" if baseline.rolling else "periods",
        ):
            return
    _record_anomaly_state(monitor, state, now)


def _anomaly_history(
    monitor: UserAlertMonitor,
    builder: Optional["MonitorMetricsQueryBuilder"],
    baseline: AnomalyBaseline,
    start: datetime,
    end: datetime,
) -> list[float | None]:
    """The baseline's values, one per whole bucket in ``[start, end]``.

    The buckets are closed, so checks until ``end`` moves reuse them: cached
    per monitor edit and window for at most one bucket and one day."""
    edited = monitor.updated_at.timestamp() if monitor.updated_at else ""
    key = (
        f"monitor-anomaly-history:{monitor.pk}:{edited}:{baseline.bucket_seconds}:"
        f"{int(start.timestamp())}:{int(end.timestamp())}:"
        f"{int(baseline.zero_fill)}{int(baseline.no_spend_is_zero)}"
    )
    try:
        cached: list[float | None] | None = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning(
            "monitor_anomaly_history_cache_unread", monitor_id=str(monitor.id)
        )
        cached = None
    if cached is not None:
        return cached

    rows = _get_metric_series(monitor, start, end, baseline.bucket_seconds, builder)
    history = anomaly_baseline_values(baseline, rows, start, end)
    try:
        cache.set(key, history, min(baseline.bucket_seconds, 24 * 60 * 60))
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning(
            "monitor_anomaly_history_cache_unwritten", monitor_id=str(monitor.id)
        )
    return history


def _record_anomaly_state(monitor: UserAlertMonitor, state: str, now: datetime) -> None:
    """Store what the check found; ``""`` also means the last check had no data."""
    # A queryset update: the instance was read before the statements, and saving
    # it would overwrite edits made since. Only on the rule that was judged: an
    # edit made meanwhile starts anew.
    UserAlertMonitor.objects.filter(
        pk=monitor.pk, updated_at=monitor.updated_at
    ).update(last_evaluation_state=state, last_evaluation_at=now)


# A monitor not judged for this many checks (muted, for one) starts a new
# departure when it is judged outside again.
_DEPARTURE_GAP_CHECKS = 3


def _departure_already_sent(monitor: UserAlertMonitor, now: datetime) -> bool:
    if monitor.last_evaluation_state != ANOMALY or monitor.last_evaluation_at is None:
        return False
    gap = timedelta(minutes=monitor.alert_frequency * _DEPARTURE_GAP_CHECKS)
    return now - monitor.last_evaluation_at <= gap


def _send_anomaly(
    monitor: UserAlertMonitor,
    current_value: float,
    result: AnomalyResult,
    time_window_start: datetime,
    now: datetime,
    *,
    unit: str,
) -> bool:
    """Alert on a value outside the band; False when the monitor was muted."""
    message = (
        f"Metric '{monitor.name}' for project '{monitor.project.name}' "  # type: ignore[union-attr]  # its reader requires a project
        f"({current_value:.2f}) is outside its expected range "
        f"({result.lower:.2f} to {result.upper:.2f}; mean {result.mean:.2f} "
        f"over the last {result.count} {unit})."
    )
    return _handle_alert_trigger(
        monitor,
        message,
        AlertTypeChoices.CRITICAL,
        time_window_start,
        now,
        current_value=current_value,
        threshold_value=result.edge,
    )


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

    elif monitor.threshold_type == ThresholdCalculationMethodChoices.ANOMALY_DETECTION:
        _check_anomaly(monitor, current_value, time_window_start, now, builder)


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
            f"Metric '{monitor.name}' for Project '{monitor.project.name}'"  # type: ignore[union-attr]  # its reader requires a project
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

    critical_threshold = (
        percentage_change_threshold(
            historical_mean, monitor.critical_threshold_value, sign
        )
        if monitor.critical_threshold_value is not None
        else None
    )
    warning_threshold = (
        percentage_change_threshold(
            historical_mean, monitor.warning_threshold_value, sign
        )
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
            f"Metric '{monitor.name}' for project '{monitor.project.name}' "  # type: ignore[union-attr]  # its reader requires a project
            f"({current_value:.2f}) breached the {alert_type} threshold "
            f"({monitor.threshold_operator} {threshold_val:.2f}) based on historical data "
            f"(previous period mean: {historical_mean:.2f})."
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


def _compare(value1: float, operator: str, value2: float) -> bool:
    """Compares two values based on the operator."""
    if operator == ComparisonOperatorChoices.GREATER_THAN:
        return value1 > value2
    elif operator == ComparisonOperatorChoices.LESS_THAN:
        return value1 < value2
    return False
