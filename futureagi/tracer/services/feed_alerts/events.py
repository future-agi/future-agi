"""Transactional Error Feed issue events and Slack delivery drain."""

from __future__ import annotations

import uuid
from datetime import timedelta
from time import monotonic
from urllib.parse import quote

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from tfc.temporal import temporal_activity
from tracer.models.feed_alert import (
    DELIVERY_SKIPPED_RULE_DISABLED,
    ErrorFeedAlertDelivery,
    ErrorFeedAlertIssueState,
    ErrorFeedAlertRule,
    ErrorFeedIssueEvent,
    FeedAlertDeliveryStatus,
    FeedAlertTrigger,
)
from tracer.queries.feed import priority_to_severity

logger = structlog.get_logger(__name__)
_SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}
EMAIL_DELIVERY_CHANNEL_ID = "email"


def issue_snapshot(cluster) -> dict:
    return {
        "status": cluster.status,
        "severity": priority_to_severity(cluster.priority),
        "severity_assessment_status": cluster.severity_assessment_status,
        "severity_source": cluster.severity_source,
        "source": cluster.source,
        "issue_group": cluster.issue_group or "",
        "issue_category": cluster.issue_category or "",
        "occurrences": cluster.error_count,
        "title": (cluster.title or cluster.error_type or "")[:500],
        "cluster_id": cluster.cluster_id,
        "visible": not cluster.deleted,
    }


def record_issue_event(*, cluster, before: dict | None, source_key: str) -> None:
    """Call inside the same transaction as the authoritative issue write."""
    after = issue_snapshot(cluster)
    if before == after or not cluster.project.workspace_id:
        return
    event_kind = "new_issue" if before is None else "issue_changed"
    probe = ErrorFeedIssueEvent(event_kind=event_kind, before=before or {}, after=after)
    rules = (
        ErrorFeedAlertRule.no_workspace_objects.filter(
            organization_id=cluster.project.organization_id,
            workspace_id=cluster.project.workspace_id,
            enabled=True,
            deleted=False,
        )
        .filter(Q(project_id=cluster.project_id) | Q(project__isnull=True))
        .only("trigger_type", "trigger_value", "filters")
    )
    if not any(_matches(rule, probe) for rule in rules):
        return
    if not isinstance(source_key, str) or not 1 <= len(source_key) <= 255:
        raise ValueError("issue event needs a bounded idempotency key")
    ErrorFeedIssueEvent.no_workspace_objects.get_or_create(
        source_key=source_key,
        defaults={
            "organization_id": cluster.project.organization_id,
            "workspace_id": cluster.project.workspace_id,
            "project_id": cluster.project_id,
            "cluster": cluster,
            "event_kind": event_kind,
            "before": before or {},
            "after": after,
        },
    )


_FILTER_FIELDS = {
    "sources": "source",
    "severities": "severity",
    "statuses": "status",
    "issue_groups": "issue_group",
    "issue_categories": "issue_category",
}


def _filters_match(rule: ErrorFeedAlertRule, snapshot: dict) -> bool:
    filters = getattr(rule, "filters", None) or {}
    return all(
        not filters.get(key) or snapshot.get(field) in filters[key]
        for key, field in _FILTER_FIELDS.items()
    )


def _matches(rule: ErrorFeedAlertRule, event: ErrorFeedIssueEvent) -> bool:
    before, after = event.before, event.after
    if not after.get("visible"):
        return False
    value = rule.trigger_value
    if rule.trigger_type == FeedAlertTrigger.NEW_ISSUE:
        created = event.event_kind == "new_issue" and not before
        if (getattr(rule, "filters", None) or {}).get("severities"):
            # Grouped issues start at a placeholder medium; wait for the first grade.
            trigger = after.get("severity_source") != "default" and (
                created or before.get("severity_source") == "default"
            )
        else:
            trigger = created
    elif rule.trigger_type == FeedAlertTrigger.SEVERITY_REACHED:
        # F6 starts at a placeholder medium; legacy clusters have a seed grade.
        assessed = after.get("severity_source") != "default"
        old_rank = _SEVERITY_RANK.get(before.get("severity"), 0)
        if before.get("severity_source") == "default":
            old_rank = 0
        trigger = bool(assessed) and old_rank < _SEVERITY_RANK[
            value
        ] <= _SEVERITY_RANK.get(after.get("severity"), 0)
    elif rule.trigger_type == FeedAlertTrigger.ESCALATING:
        trigger = (
            event.event_kind == "issue_changed"
            and before.get("status") != "escalating"
            and after.get("status") == "escalating"
        )
    else:
        trigger = before.get("occurrences", 0) < value <= after.get("occurrences", 0)
    if not trigger:
        return False
    return _filters_match(rule, after)


def _queue_event(event: ErrorFeedIssueEvent) -> None:
    with transaction.atomic():
        event = ErrorFeedIssueEvent.no_workspace_objects.select_for_update().get(
            pk=event.pk
        )
        if event.processed_at is not None:
            return
        rules = ErrorFeedAlertRule.no_workspace_objects.filter(
            organization_id=event.organization_id,
            workspace_id=event.workspace_id,
            enabled=True,
            deleted=False,
            created_at__lte=event.created_at,
        ).filter(Q(project_id=event.project_id) | Q(project__isnull=True))
        for rule in rules:
            if not _matches(rule, event):
                continue
            channels_to_queue: list[str] = []
            if getattr(rule, "slack_enabled", True) and rule.slack_channel_id:
                channels_to_queue.append(rule.slack_channel_id)
            if getattr(rule, "email_enabled", False) and (
                getattr(rule, "email_recipients", None) or []
            ):
                channels_to_queue.append(EMAIL_DELIVERY_CHANNEL_ID)
            if not channels_to_queue:
                continue
            state, _ = ErrorFeedAlertIssueState.no_workspace_objects.get_or_create(
                rule=rule, cluster=event.cluster
            )
            state = (
                ErrorFeedAlertIssueState.no_workspace_objects.select_for_update().get(
                    pk=state.pk
                )
            )
            is_occurrences = rule.trigger_type == FeedAlertTrigger.OCCURRENCES_CROSSED
            if is_occurrences and state.occurrences_high_water >= rule.trigger_value:
                continue
            if (
                state.last_queued_at
                and event.created_at
                < state.last_queued_at + timedelta(seconds=rule.cooldown_seconds)
            ):
                continue
            any_created = False
            for channel_id in channels_to_queue:
                _, created = ErrorFeedAlertDelivery.no_workspace_objects.get_or_create(
                    rule=rule,
                    event=event,
                    channel_id=channel_id,
                    defaults={
                        "cluster": event.cluster,
                        "next_attempt_at": timezone.now(),
                    },
                )
                any_created = any_created or created
            if any_created:
                state.last_event = event
                state.last_queued_at = event.created_at
                fields = ["last_event", "last_queued_at", "updated_at"]
                if is_occurrences:
                    state.occurrences_high_water = event.after.get("occurrences", 0)
                    fields.append("occurrences_high_water")
                state.save(update_fields=fields)
        event.processed_at = timezone.now()
        event.save(update_fields=["processed_at", "updated_at"])


def _escape_slack(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _message(delivery: ErrorFeedAlertDelivery) -> tuple[str, list[dict]]:
    after = delivery.event.after
    rule = delivery.rule
    title = _escape_slack(
        " ".join(str(after.get("title") or "Error Feed issue").split())[:200]
    )
    raw_issue_id = str(after.get("cluster_id") or "")
    issue_id = _escape_slack(raw_issue_id)
    project_name = _escape_slack(str(delivery.event.project.name)[:100])
    severity = str(after.get("severity") or "unknown").lower()
    status = _escape_slack(
        str(after.get("status") or "unknown").replace("_", " ").title()
    )
    rule_name = _escape_slack(
        str(getattr(rule, "name", "") or rule.get_trigger_type_display())[:100]
    )
    severity_icon = {
        "critical": ":red_circle:",
        "high": ":red_circle:",
        "medium": ":large_yellow_circle:",
        "low": ":large_blue_circle:",
    }.get(severity, ":white_circle:")
    first_seen_at = getattr(
        getattr(delivery, "cluster", None), "first_seen", None
    ) or getattr(delivery.event, "created_at", None)
    if first_seen_at:
        timestamp = int(first_seen_at.timestamp())
        first_seen = f"<!date^{timestamp}^{{date_short_pretty}} at {{time}}|{first_seen_at:%Y-%m-%d %H:%M}>"
    else:
        first_seen = (
            "Just now"
            if getattr(delivery.event, "event_kind", "") == "new_issue"
            else "Unknown"
        )
    app_base = getattr(settings, "APP_BASE_URL", "").rstrip("/")
    issue_link = (
        f"{app_base}/dashboard/error-feed/{quote(raw_issue_id, safe='')}"
        if app_base
        else ""
    )
    alert_link = f"{app_base}/dashboard/error-feed/alerts" if app_base else ""
    headline = f"{severity_icon} " + (
        f"<{issue_link}|*{title}*>" if issue_link else f"*{title}*"
    )
    text = f"{severity_icon} Error Feed: {title} ({project_name}, {severity})"
    details = f"{headline}\nState: *{status}*   Severity: *{severity.title()}*   First seen: *{first_seen}*"
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": details}}]
    if issue_link:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"<{issue_link}|Open issue in Error Feed>",
                },
            }
        )
    alert_label = f"<{alert_link}|{rule_name}>" if alert_link else rule_name
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"Project: *{project_name}*    Alert: {alert_label}    Short ID: `{issue_id}`",
                }
            ],
        }
    )
    return text, blocks


def _send_delivery(delivery_id: uuid.UUID) -> None:
    retry_after = None
    with transaction.atomic():
        delivery = (
            ErrorFeedAlertDelivery.no_workspace_objects.select_for_update()
            .select_related("rule", "event", "event__project", "cluster")
            .get(pk=delivery_id)
        )
        if delivery.status not in {
            FeedAlertDeliveryStatus.PENDING,
            FeedAlertDeliveryStatus.RETRY,
            FeedAlertDeliveryStatus.SENDING,
        }:
            return
        if (
            delivery.status == FeedAlertDeliveryStatus.SENDING
            and delivery.updated_at > timezone.now() - timedelta(minutes=5)
        ):
            return
        delivery.status = FeedAlertDeliveryStatus.SENDING
        delivery.attempts += 1
        delivery.save(update_fields=["status", "attempts", "updated_at"])

    rule = delivery.rule
    if delivery.channel_id == EMAIL_DELIVERY_CHANNEL_ID:
        recipients = list(getattr(rule, "email_recipients", None) or [])
        if (
            not rule.enabled
            or rule.deleted
            or not getattr(rule, "email_enabled", False)
            or not recipients
        ):
            delivery.status = FeedAlertDeliveryStatus.FAILED
            delivery.error_code = DELIVERY_SKIPPED_RULE_DISABLED
        else:
            from tfc.utils.email import email_helper
            from tfc.utils.email_unsubscribe import ERROR_FEED_ALERTS

            after = delivery.event.after
            title = " ".join(str(after.get("title") or "Error Feed issue").split())[
                :200
            ]
            project_name = str(delivery.event.project.name)[:100]
            severity = str(after.get("severity") or "unknown").lower()
            status_label = (
                str(after.get("status") or "unknown").replace("_", " ").title()
            )
            issue_id = str(after.get("cluster_id") or "")
            frontend_base = (
                getattr(settings, "FRONTEND_BASE_URL", "")
                or getattr(settings, "APP_BASE_URL", "")
            ).rstrip("/")
            issue_url = (
                f"{frontend_base}/dashboard/error-feed/{quote(issue_id, safe='')}"
                if frontend_base and issue_id
                else ""
            )
            alert_message = (
                f"{title} — Project: {project_name} · Severity: {severity.title()} · "
                f"State: {status_label}"
                + (f" · Inspect: {issue_url}" if issue_url else "")
            )
            try:
                template_data = {
                    "alert_name": rule.name,
                    "alert_message": alert_message,
                    "alert_type": "Error Feed",
                }
                if frontend_base:
                    template_data["base_url"] = frontend_base
                    template_data["alert_url"] = (
                        issue_url or f"{frontend_base}/dashboard/error-feed/alerts"
                    )
                    template_data["alert_action"] = (
                        "Open issue" if issue_url else "Open Error Feed alerts"
                    )
                    template_data["alert_hint"] = (
                        "Open the issue in Error Feed to see its traces, change its "
                        "state, or edit the alert rule."
                        if issue_url
                        else "Open Error Feed alerts to edit or pause this rule."
                    )
                email_helper(
                    mail_subject=f"[Error Feed · {severity.upper()}] {title}",
                    template_name="alert_user.html",
                    template_data=template_data,
                    to_email_list=recipients,
                    notification_category=ERROR_FEED_ALERTS,
                    unsubscribe_scope=str(rule.id),
                )
                delivery.status = FeedAlertDeliveryStatus.SENT
                delivery.sent_at = timezone.now()
                delivery.error_code = ""
                ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.pk).update(
                    last_triggered_at=delivery.sent_at
                )
            except Exception:
                logger.exception(
                    "feed_alert_email_send_failed", delivery_id=str(delivery.id)
                )
                delivery.error_code = "email_send_failed"
                delivery.status = (
                    FeedAlertDeliveryStatus.FAILED
                    if delivery.attempts >= 5
                    else FeedAlertDeliveryStatus.RETRY
                )
    else:
        connection = (
            IntegrationConnection.no_workspace_objects.filter(
                pk=rule.slack_connection_id,
                organization_id=rule.organization_id,
                workspace_id=rule.workspace_id,
                platform=IntegrationPlatform.SLACK,
                status=ConnectionStatus.ACTIVE,
                deleted=False,
            ).first()
            if rule.slack_connection_id
            else None
        )
        if not rule.enabled or rule.deleted or not getattr(rule, "slack_enabled", True):
            delivery.status = FeedAlertDeliveryStatus.FAILED
            delivery.error_code = DELIVERY_SKIPPED_RULE_DISABLED
        elif connection is None:
            delivery.status = FeedAlertDeliveryStatus.FAILED
            delivery.error_code = "rule_or_integration_unavailable"
        else:
            from integrations.services.slack_service import SlackApiError, SlackService

            try:
                text, blocks = _message(delivery)
                credentials = CredentialManager.decrypt(
                    bytes(connection.encrypted_credentials)
                )
                sent = SlackService().post_message(
                    credentials, delivery.channel_id, text, blocks=blocks
                )
                delivery.status = FeedAlertDeliveryStatus.SENT
                delivery.slack_ts = str(sent.get("ts") or "")
                delivery.sent_at = timezone.now()
                delivery.error_code = ""
                ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.pk).update(
                    last_triggered_at=delivery.sent_at
                )
            except SlackApiError as exc:
                delivery.error_code = str(exc.code)[:100]
                retry_after = exc.retry_after
                permanent = exc.code in {
                    "invalid_auth",
                    "account_inactive",
                    "channel_not_found",
                    "not_in_channel",
                    "missing_scope",
                }
                delivery.status = (
                    FeedAlertDeliveryStatus.FAILED
                    if permanent or delivery.attempts >= 5
                    else FeedAlertDeliveryStatus.RETRY
                )
            except Exception:
                logger.exception(
                    "feed_alert_slack_send_failed", delivery_id=str(delivery.id)
                )
                delivery.error_code = "send_failed"
                delivery.status = (
                    FeedAlertDeliveryStatus.FAILED
                    if delivery.attempts >= 5
                    else FeedAlertDeliveryStatus.RETRY
                )
    if delivery.status == FeedAlertDeliveryStatus.RETRY:
        delivery.next_attempt_at = timezone.now() + timedelta(
            seconds=max(
                min(3600, 30 * 2**delivery.attempts),
                min(3600, retry_after or 0),
            )
        )
    else:
        delivery.next_attempt_at = None
    delivery.save(
        update_fields=[
            "status",
            "slack_ts",
            "sent_at",
            "error_code",
            "next_attempt_at",
            "updated_at",
        ]
    )


def _active_slack_connection(
    rule: ErrorFeedAlertRule,
) -> IntegrationConnection | None:
    if not rule.slack_connection_id:
        return None
    return IntegrationConnection.no_workspace_objects.filter(
        pk=rule.slack_connection_id,
        organization_id=rule.organization_id,
        workspace_id=rule.workspace_id,
        platform=IntegrationPlatform.SLACK,
        status=ConnectionStatus.ACTIVE,
        deleted=False,
    ).first()


def _escape_slack_url(url: str) -> str:
    cleaned = " ".join(str(url).split())
    return _escape_slack(cleaned).replace("|", "%7C")


def _epoch_ended_slack_line(
    *,
    ending: str,
    epoch_url: str = "",
    pr_url: str = "",
    epoch_label: str = "Epoch",
) -> str:
    label = _escape_slack(" ".join(str(epoch_label or "Epoch").split())[:80])
    outcome = _escape_slack(" ".join(str(ending or "Finished").split())[:120])
    parts = [f"{label} ended: {outcome}"]
    if pr_url:
        parts.append(f"<{_escape_slack_url(pr_url)}|View PR>")
    if epoch_url:
        parts.append(f"<{_escape_slack_url(epoch_url)}|View epoch>")
    return " · ".join(parts)


def notify_issue_epoch_ended(
    *,
    cluster,
    ending: str,
    epoch_url: str = "",
    pr_url: str = "",
    epoch_label: str = "Epoch",
) -> bool:
    """Post a one-line epoch-finished notice to the issue's Slack alert thread, or to
    the alert rule's channel when no alert thread exists. Fails open."""
    if cluster is None:
        return False
    channel_id = ""
    thread_ts: str | None = None
    connection: IntegrationConnection | None = None

    deliveries = (
        ErrorFeedAlertDelivery.no_workspace_objects.select_related("rule")
        .filter(
            cluster=cluster,
            status=FeedAlertDeliveryStatus.SENT,
            rule__enabled=True,
            rule__deleted=False,
            rule__slack_enabled=True,
            rule__slack_connection_id__isnull=False,
        )
        .exclude(channel_id=EMAIL_DELIVERY_CHANNEL_ID)
        .exclude(slack_ts="")
        .order_by("-sent_at", "-created_at")[:5]
    )
    for delivery in deliveries:
        conn = _active_slack_connection(delivery.rule)
        if conn is not None and delivery.channel_id and delivery.slack_ts:
            connection = conn
            channel_id = delivery.channel_id
            thread_ts = delivery.slack_ts
            break

    if connection is None:
        project = getattr(cluster, "project", None)
        org_id = getattr(project, "organization_id", None)
        ws_id = getattr(project, "workspace_id", None)
        project_id = getattr(cluster, "project_id", None)
        if org_id is None or ws_id is None:
            return False
        snapshot = issue_snapshot(cluster)
        if not snapshot.get("visible"):
            return False
        rules = (
            ErrorFeedAlertRule.no_workspace_objects.filter(
                organization_id=org_id,
                workspace_id=ws_id,
                enabled=True,
                deleted=False,
                slack_enabled=True,
                slack_connection_id__isnull=False,
            )
            .filter(Q(project_id=project_id) | Q(project__isnull=True))
            .exclude(slack_channel_id="")
            .order_by("project_id", "-created_at")[:50]
        )
        for rule in rules:
            if not _filters_match(rule, snapshot):
                continue
            conn = _active_slack_connection(rule)
            if conn is not None and rule.slack_channel_id:
                connection = conn
                channel_id = rule.slack_channel_id
                thread_ts = None
                break

    if connection is None or not channel_id:
        return False

    from integrations.services.slack_service import SlackApiError, SlackService

    text = _epoch_ended_slack_line(
        ending=ending,
        epoch_url=epoch_url,
        pr_url=pr_url,
        epoch_label=epoch_label,
    )
    try:
        credentials = CredentialManager.decrypt(bytes(connection.encrypted_credentials))
        SlackService().post_message(credentials, channel_id, text, thread_ts=thread_ts)
        return True
    except SlackApiError as exc:
        logger.warning(
            "feed_alert_epoch_ended_slack_api_error",
            cluster_id=str(getattr(cluster, "id", "")),
            error_code=str(exc.code)[:100],
        )
        return False
    except Exception:  # noqa: BLE001 - Slack notice never blocks epoch completion
        logger.exception(
            "feed_alert_epoch_ended_slack_failed",
            cluster_id=str(getattr(cluster, "id", "")),
        )
        return False


DRAIN_BUDGET_SECONDS = 90
# Reserve half the budget for event queueing so deliveries are never starved.
EVENT_STAGE_SECONDS = DRAIN_BUDGET_SECONDS // 2
# Budget is checked between items; one Slack call or query may run past it.
DRAIN_TIME_LIMIT_SECONDS = 180


@temporal_activity(max_retries=0, time_limit=DRAIN_TIME_LIMIT_SECONDS, queue="tasks_s")
def drain_feed_alerts() -> None:
    """Recover missed dispatch and process bounded event/delivery batches."""
    started = monotonic()
    cursor = Q()
    while monotonic() - started < EVENT_STAGE_SECONDS:
        batch = list(
            ErrorFeedIssueEvent.no_workspace_objects.filter(processed_at__isnull=True)
            .filter(cursor)
            .order_by("created_at", "id")
            .values_list("id", "created_at")[:100]
        )
        if not batch:
            break
        for event_id, _ in batch:
            if monotonic() - started >= EVENT_STAGE_SECONDS:
                logger.warning("feed_alert_drain_budget_reached", stage="events")
                break
            try:
                _queue_event(ErrorFeedIssueEvent.no_workspace_objects.get(pk=event_id))
            except Exception:
                logger.exception("feed_alert_event_failed", event_id=str(event_id))
        last_id, last_at = batch[-1]
        cursor = Q(created_at__gt=last_at) | Q(created_at=last_at, id__gt=last_id)
    now = timezone.now()
    due_ids = list(
        ErrorFeedAlertDelivery.no_workspace_objects.filter(
            Q(
                status__in=[
                    FeedAlertDeliveryStatus.PENDING,
                    FeedAlertDeliveryStatus.RETRY,
                ],
                next_attempt_at__lte=now,
            )
            | Q(
                status=FeedAlertDeliveryStatus.SENDING,
                updated_at__lt=now - timedelta(minutes=5),
            )
        )
        .order_by("created_at", "id")
        .values_list("id", flat=True)[:100]
    )
    for delivery_id in due_ids:
        if monotonic() - started >= DRAIN_BUDGET_SECONDS:
            logger.warning("feed_alert_drain_budget_reached", stage="deliveries")
            break
        try:
            _send_delivery(delivery_id)
        except Exception:
            logger.exception("feed_alert_delivery_failed", delivery_id=str(delivery_id))
