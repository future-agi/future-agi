"""Transactional Error Feed issue events and Slack/PagerDuty delivery drain."""

from __future__ import annotations

import uuid
from datetime import timedelta
from urllib.parse import quote

import requests
import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from integrations.services.pagerduty_service import (
    PagerDutyService,
    load_alert_credentials,
)
from tfc.temporal import temporal_activity
from tracer.models.feed_alert import (
    ErrorFeedAlertDelivery,
    ErrorFeedAlertIssueState,
    ErrorFeedAlertRule,
    ErrorFeedIssueEvent,
    FeedAlertChannel,
    FeedAlertDeliveryStatus,
    FeedAlertTrigger,
)
from tracer.queries.feed import priority_to_severity

logger = structlog.get_logger(__name__)
_SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}
# Delivery channel_id of PagerDuty triggers (Slack ones hold a channel ID).
PAGERDUTY_DELIVERY_CHANNEL = "pagerduty"
# Prefix of the delivery channel_id of PagerDuty resolves. Distinct from
# triggers because a rule change has no issue event of its own: its resolve is
# queued against the event that opened the incident, next to that event's
# trigger. Each resolve channel names its connection, since one rule can hold
# incidents open on two connections and both resolves may ride on one event.
# A resolve queued before the connection was part of it has the bare prefix.
PAGERDUTY_RESOLVE_CHANNEL = "pagerduty:resolve"
_PAGERDUTY_CHANNEL_Q = Q(channel_id=PAGERDUTY_DELIVERY_CHANNEL) | Q(
    channel_id__startswith=PAGERDUTY_RESOLVE_CHANNEL
)
# Until a resolve is sent the incident stays open, so a resolve keeps retrying
# at the capped hourly backoff for about a day; a trigger gives up sooner.
_TRIGGER_MAX_ATTEMPTS = 5
_RESOLVE_MAX_ATTEMPTS = 30
# A resolve that still failed after its attempts is re-armed at most this
# often while its incident is still unresolved (see _requeue_failed_resolves).
_RESOLVE_RECHECK = timedelta(hours=6)
_RESOLVE_RECHECK_BATCH = 50
_SUPERSEDED_CODES = (
    "superseded_by_resolve",
    "superseded_by_trigger",
    "superseded_by_rule",
)
_PAGERDUTY_SOURCE = "futureagi-error-feed"
_PAGERDUTY_SEVERITY = {
    "low": "info",
    "medium": "warning",
    "high": "error",
    "critical": "critical",
}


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
    if (
        not ErrorFeedAlertRule.no_workspace_objects.filter(
            organization_id=cluster.project.organization_id,
            workspace_id=cluster.project.workspace_id,
            enabled=True,
            deleted=False,
        )
        .filter(Q(project_id=cluster.project_id) | Q(project__isnull=True))
        .exists()
        # An incident still open for the issue resolves whatever rules match
        # now, including one whose rule was disabled or deleted.
        and not ErrorFeedAlertIssueState.no_workspace_objects.filter(
            cluster=cluster, pagerduty_connection__isnull=False
        ).exists()
    ):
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
            "event_kind": "new_issue" if before is None else "issue_changed",
            "before": before or {},
            "after": after,
        },
    )


def _matches(rule: ErrorFeedAlertRule, event: ErrorFeedIssueEvent) -> bool:
    before, after = event.before, event.after
    if not after.get("visible"):
        return False
    value = rule.trigger_value
    if rule.trigger_type == FeedAlertTrigger.NEW_ISSUE:
        trigger = event.event_kind == "new_issue" and not before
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
    filter_fields = {
        "sources": "source",
        "severities": "severity",
        "statuses": "status",
        "issue_groups": "issue_group",
        "issue_categories": "issue_category",
    }
    return all(
        not rule.filters.get(key) or after.get(field) in rule.filters[key]
        for key, field in filter_fields.items()
    )


def _is_resolution(event: ErrorFeedIssueEvent) -> bool:
    """An issue that is resolved or deleted closes its PagerDuty incident."""
    if event.event_kind != "issue_changed":
        return False
    before, after = event.before, event.after
    resolved = before.get("status") != "resolved" and after.get("status") == "resolved"
    deleted = bool(before.get("visible")) and not after.get("visible")
    return resolved or deleted


def _delivery_channel_id(rule: ErrorFeedAlertRule) -> str:
    if rule.channel == FeedAlertChannel.PAGERDUTY:
        return PAGERDUTY_DELIVERY_CHANNEL
    return rule.slack_channel_id


def pagerduty_resolve_channel(connection_id) -> str:
    """Delivery channel_id of the resolve of an incident on this connection."""
    return f"{PAGERDUTY_RESOLVE_CHANNEL}:{connection_id}"


def _is_pagerduty_channel(channel_id: str) -> bool:
    return channel_id == PAGERDUTY_DELIVERY_CHANNEL or channel_id.startswith(
        PAGERDUTY_RESOLVE_CHANNEL
    )


def _is_resolve_delivery(delivery: ErrorFeedAlertDelivery) -> bool:
    # A resolve queued before PAGERDUTY_RESOLVE_CHANNEL existed shares the
    # trigger channel and is told apart by its event.
    return delivery.channel_id.startswith(PAGERDUTY_RESOLVE_CHANNEL) or (
        delivery.channel_id == PAGERDUTY_DELIVERY_CHANNEL
        and _is_resolution(delivery.event)
    )


def _retire_unsent_pagerduty(
    rule_id, cluster_id, connection_id, error_code: str, *, keep_id=None
) -> None:
    """Fail the rule's undelivered PagerDuty events for the issue on a connection.

    They share the incident's dedup key, so one delivered after a newer event
    (including one stuck mid-send, which the drain resends) would undo it.
    Events for another connection belong to another incident and are kept.
    """
    unsent = ErrorFeedAlertDelivery.no_workspace_objects.filter(
        _PAGERDUTY_CHANNEL_Q,
        rule_id=rule_id,
        cluster_id=cluster_id,
        pagerduty_connection_id=connection_id,
        status__in=[
            FeedAlertDeliveryStatus.PENDING,
            FeedAlertDeliveryStatus.RETRY,
            FeedAlertDeliveryStatus.SENDING,
        ],
    )
    if keep_id is not None:
        unsent = unsent.exclude(pk=keep_id)
    unsent.update(
        status=FeedAlertDeliveryStatus.FAILED,
        error_code=error_code,
        next_attempt_at=None,
        updated_at=timezone.now(),
    )


def _queue_pagerduty_resolve(
    state: ErrorFeedAlertIssueState, event: ErrorFeedIssueEvent
) -> None:
    """Queue the resolve of the incident open for the state's rule and issue.

    Call with the state row locked. The resolve goes to the connection the
    incident was opened on, whatever the rule points at now; triggers, filters
    and the cooldown gate paging only. The state keeps that connection until
    the resolve is sent, so a resolve that fails stays visible and the next
    resolution of the issue queues it again.
    """
    connection_id = state.pagerduty_connection_id
    if connection_id is None:
        return
    now = timezone.now()
    delivery, created = ErrorFeedAlertDelivery.no_workspace_objects.get_or_create(
        rule_id=state.rule_id,
        event=event,
        channel_id=pagerduty_resolve_channel(connection_id),
        defaults={
            "cluster_id": state.cluster_id,
            "pagerduty_connection_id": connection_id,
            "next_attempt_at": now,
        },
    )
    if not created and delivery.status == FeedAlertDeliveryStatus.FAILED:
        # The rule changed again after this resolve failed: send it again.
        # The drain's claim is checked on updated_at too, so a drain still
        # holding an earlier claim cannot take this one for its own.
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=delivery.pk).update(
            status=FeedAlertDeliveryStatus.PENDING,
            attempts=0,
            error_code="",
            next_attempt_at=now,
            updated_at=now,
        )
    _retire_unsent_pagerduty(
        state.rule_id,
        state.cluster_id,
        connection_id,
        "superseded_by_resolve",
        keep_id=delivery.pk,
    )
    # The cooldown spaces pages for an open incident; once it is closed, the
    # issue coming back pages straight away.
    if state.last_queued_at is not None:
        state.last_queued_at = None
        state.save(update_fields=["last_queued_at", "updated_at"])


def _rule_covers(rule: ErrorFeedAlertRule, connection_id, project_id) -> bool:
    """Whether the rule, as it is now, still owns an incident on the connection."""
    return (
        rule.enabled
        and not rule.deleted
        and rule.channel == FeedAlertChannel.PAGERDUTY
        and rule.pagerduty_connection_id == connection_id
        and (rule.project_id is None or rule.project_id == project_id)
    )


def resolve_uncovered_incidents(rule: ErrorFeedAlertRule) -> int:
    """Queue resolves for the open incidents a changed rule no longer covers.

    Call inside the transaction that updated, disabled or deleted the rule,
    after the write. An incident stays the rule's while the rule is enabled,
    still pages the same connection and still selects the issue's project;
    otherwise no later issue event would close it. The resolve rows commit
    with the rule change and the drain sends them. Returns how many were
    queued.
    """
    states = list(
        ErrorFeedAlertIssueState.no_workspace_objects.select_for_update(of=("self",))
        .filter(rule_id=rule.pk, pagerduty_connection__isnull=False)
        .annotate(issue_project_id=F("cluster__project_id"))
        .order_by("pk")
    )
    queued = 0
    for state in states:
        if _rule_covers(rule, state.pagerduty_connection_id, state.issue_project_id):
            continue
        queued += _queue_resolve_without_event(state)
    return queued


def _queue_resolve_without_event(state: ErrorFeedAlertIssueState) -> int:
    """Queue the state's resolve for a change that has no issue event.

    Call with the state row locked. The resolve rides on the event that opened
    the incident, or the issue's latest one. Returns how many were queued.
    """
    event = (
        ErrorFeedIssueEvent.no_workspace_objects.filter(pk=state.last_event_id).first()
        if state.last_event_id
        else None
    ) or (
        ErrorFeedIssueEvent.no_workspace_objects.filter(cluster_id=state.cluster_id)
        .order_by("-created_at", "-id")
        .first()
    )
    if event is None:
        logger.warning(
            "feed_alert_pagerduty_resolve_without_event",
            rule_id=str(state.rule_id),
            cluster_id=str(state.cluster_id),
        )
        return 0
    _queue_pagerduty_resolve(state, event)
    return 1


def resolve_project_incidents(project_ids) -> int:
    """Queue resolves for every incident open on issues of deleted projects.

    Call inside the transaction that soft-deletes the projects. Their issues
    get no further events, and a rule scoped to a deleted project still
    covers the incident, so nothing else would close it. Returns how many
    were queued.
    """
    states = list(
        ErrorFeedAlertIssueState.no_workspace_objects.select_for_update(of=("self",))
        .filter(
            cluster__project_id__in=list(project_ids),
            pagerduty_connection__isnull=False,
        )
        .order_by("pk")
    )
    return sum(_queue_resolve_without_event(state) for state in states)


def _has_live_resolve(rule_id, cluster_id, connection_id) -> bool:
    return ErrorFeedAlertDelivery.no_workspace_objects.filter(
        rule_id=rule_id,
        cluster_id=cluster_id,
        pagerduty_connection_id=connection_id,
        channel_id__startswith=PAGERDUTY_RESOLVE_CHANNEL,
        status__in=[
            FeedAlertDeliveryStatus.PENDING,
            FeedAlertDeliveryStatus.RETRY,
            FeedAlertDeliveryStatus.SENDING,
        ],
    ).exists()


def _queue_event(event: ErrorFeedIssueEvent) -> None:
    with transaction.atomic():
        event = ErrorFeedIssueEvent.no_workspace_objects.select_for_update().get(
            pk=event.pk
        )
        if event.processed_at is not None:
            return
        resolution = _is_resolution(event)
        # Locked, in the order update_rule takes them (rule, then state): a
        # rule edited while this event is processed would otherwise be paged
        # from its old copy, retiring the resolve the edit just queued.
        rules = list(
            ErrorFeedAlertRule.no_workspace_objects.select_for_update()
            .filter(
                organization_id=event.organization_id,
                workspace_id=event.workspace_id,
                enabled=True,
                deleted=False,
                created_at__lte=event.created_at,
            )
            .filter(Q(project_id=event.project_id) | Q(project__isnull=True))
            .order_by("pk")
        )
        for rule in rules:
            if rule.channel == FeedAlertChannel.PAGERDUTY and resolution:
                # Never pages; the open incidents are resolved below.
                continue
            if not _matches(rule, event):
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
            is_pagerduty = rule.channel == FeedAlertChannel.PAGERDUTY
            delivery, created = (
                ErrorFeedAlertDelivery.no_workspace_objects.get_or_create(
                    rule=rule,
                    event=event,
                    channel_id=_delivery_channel_id(rule),
                    defaults={
                        "cluster": event.cluster,
                        "next_attempt_at": timezone.now(),
                        "pagerduty_connection_id": (
                            rule.pagerduty_connection_id if is_pagerduty else None
                        ),
                    },
                )
            )
            if created:
                previous = state.pagerduty_connection_id if is_pagerduty else None
                if (
                    previous is not None
                    and previous != rule.pagerduty_connection_id
                    and not _has_live_resolve(rule.pk, event.cluster_id, previous)
                ):
                    # The marker moves to the new connection below. The
                    # incident still open on the old one keeps a resolve of
                    # its own, which stays its record until it is sent.
                    _queue_pagerduty_resolve(state, event)
                state.last_event = event
                state.last_queued_at = event.created_at
                fields = ["last_event", "last_queued_at", "updated_at"]
                if is_pagerduty:
                    _retire_unsent_pagerduty(
                        rule.pk,
                        event.cluster_id,
                        rule.pagerduty_connection_id,
                        "superseded_by_trigger",
                        keep_id=delivery.pk,
                    )
                    # Where the incident is open from now on. A resolve still
                    # unsent for another connection keeps its own target, and
                    # _requeue_failed_resolves re-arms it if it fails.
                    state.pagerduty_connection_id = rule.pagerduty_connection_id
                    fields.append("pagerduty_connection")
                if is_occurrences:
                    state.occurrences_high_water = event.after.get("occurrences", 0)
                    fields.append("occurrences_high_water")
                state.save(update_fields=fields)
        if resolution:
            # Every incident still open for the issue, whichever rule opened it
            # and whatever that rule matches now: a disabled, deleted or
            # re-scoped rule no longer appears in the loop above.
            open_states = (
                ErrorFeedAlertIssueState.no_workspace_objects.select_for_update()
                .filter(cluster_id=event.cluster_id, pagerduty_connection__isnull=False)
                .order_by("pk")
            )
            for state in open_states:
                _queue_pagerduty_resolve(state, event)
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


def pagerduty_dedup_key(rule_id, cluster_id) -> str:
    """One incident per rule and issue: the trigger and its resolve share it."""
    return f"futureagi-feed-alert:{rule_id}:{cluster_id}"


def _pagerduty_trigger_fields(delivery: ErrorFeedAlertDelivery) -> dict:
    after = delivery.event.after
    rule = delivery.rule
    title = " ".join(str(after.get("title") or "Error Feed issue").split())[:200]
    issue_id = str(after.get("cluster_id") or "")
    project_name = str(delivery.event.project.name)[:100]
    severity = str(after.get("severity") or "unknown").lower()
    app_base = getattr(settings, "APP_BASE_URL", "").rstrip("/")
    issue_link = (
        f"{app_base}/dashboard/error-feed/{quote(issue_id, safe='')}"
        if app_base and issue_id
        else ""
    )
    return {
        "alert_type": f"error_feed_{rule.trigger_type}",
        "summary": f"Error Feed: {title} ({project_name}, {severity})",
        "severity": _PAGERDUTY_SEVERITY.get(severity, "warning"),
        "details": {
            "issue_id": issue_id,
            "project": project_name,
            "status": str(after.get("status") or ""),
            "severity": severity,
            "occurrences": after.get("occurrences"),
            "alert_rule": str(rule.name)[:100],
            "trigger": rule.trigger_type,
            "issue_url": issue_link,
        },
    }


def _send_pagerduty_delivery(delivery: ErrorFeedAlertDelivery) -> None:
    """Trigger or resolve the rule's incident for the issue.

    Sets the delivery outcome; the caller schedules a retry and saves it.
    Both go to the connection recorded on the delivery. A trigger needs the
    rule to still page that connection; a resolve does not, since it closes an
    incident opened before the rule was changed, disabled or deleted.
    """
    rule = delivery.rule
    resolve = _is_resolve_delivery(delivery)
    if delivery.pagerduty_connection_id is None:
        # Queued by a build that predates the column (a rolling deploy): it
        # targeted the rule's connection, or for a resolve the incident's.
        marker = (
            ErrorFeedAlertIssueState.no_workspace_objects.filter(
                rule_id=delivery.rule_id, cluster_id=delivery.cluster_id
            )
            .values_list("pagerduty_connection_id", flat=True)
            .first()
            if resolve
            else None
        )
        delivery.pagerduty_connection_id = marker or rule.pagerduty_connection_id
    if not resolve and not _rule_covers(
        rule, delivery.pagerduty_connection_id, delivery.cluster.project_id
    ):
        delivery.status = FeedAlertDeliveryStatus.FAILED
        delivery.error_code = "rule_or_integration_unavailable"
        return
    try:
        credentials = load_alert_credentials(
            delivery.pagerduty_connection_id,
            organization_id=rule.organization_id,
            workspace_id=rule.workspace_id,
        )
        if credentials is None:
            # A resolve keeps the incident marked open on its state, so the
            # rule health shows this failure until an operator acts on it.
            delivery.status = FeedAlertDeliveryStatus.FAILED
            delivery.error_code = (
                "pagerduty_connection_unavailable"
                if resolve
                else "rule_or_integration_unavailable"
            )
            return
        dedup_key = pagerduty_dedup_key(rule.pk, delivery.cluster_id)
        service = PagerDutyService()
        if resolve:
            service.resolve_alert(credentials, dedup_key=dedup_key)
        else:
            service.trigger_alert(
                credentials,
                **_pagerduty_trigger_fields(delivery),
                dedup_key=dedup_key,
                source=_PAGERDUTY_SOURCE,
            )
        delivery.status = FeedAlertDeliveryStatus.SENT
        delivery.sent_at = timezone.now()
        delivery.error_code = ""
        if not resolve:
            ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.pk).update(
                last_triggered_at=delivery.sent_at
            )
    except Exception as exc:  # noqa: BLE001 - every failure becomes a delivery outcome
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        # 4xx other than rate limiting means a rejected key or event; resending
        # the same event cannot succeed.
        permanent = (
            isinstance(exc, requests.HTTPError)
            and isinstance(status_code, int)
            and 400 <= status_code < 500
            and status_code != 429
        )
        delivery.error_code = (
            f"http_{status_code}" if isinstance(status_code, int) else "send_failed"
        )
        max_attempts = _RESOLVE_MAX_ATTEMPTS if resolve else _TRIGGER_MAX_ATTEMPTS
        delivery.status = (
            FeedAlertDeliveryStatus.FAILED
            if permanent or delivery.attempts >= max_attempts
            else FeedAlertDeliveryStatus.RETRY
        )
        # Only the exception type: the request carries the routing key, so
        # neither the exception text nor the response body is logged.
        logger.warning(
            "feed_alert_pagerduty_send_failed",
            delivery_id=str(delivery.id),
            error_type=type(exc).__name__,
            status_code=status_code if isinstance(status_code, int) else None,
        )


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
    is_pagerduty = _is_pagerduty_channel(delivery.channel_id)
    connection = (
        None
        if is_pagerduty or rule.slack_connection_id is None
        else IntegrationConnection.no_workspace_objects.filter(
            pk=rule.slack_connection_id,
            organization_id=rule.organization_id,
            workspace_id=rule.workspace_id,
            platform=IntegrationPlatform.SLACK,
            status=ConnectionStatus.ACTIVE,
            deleted=False,
        ).first()
    )
    if is_pagerduty:
        _send_pagerduty_delivery(delivery)
    elif not rule.enabled or rule.deleted or connection is None:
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
    _record_outcome(delivery, is_pagerduty=is_pagerduty)


def _record_outcome(delivery: ErrorFeedAlertDelivery, *, is_pagerduty: bool) -> bool:
    """Write the send outcome only if this drain still owns the delivery.

    Another drain may have retired the row while it was being sent (a newer
    trigger or resolve supersedes it), or reclaimed it as stale and sent it
    again. The write is conditional on the claim this drain made (its status,
    attempt and claim time, so a row re-armed and claimed again since is not
    mistaken for it), and neither is overwritten. A sent resolve then clears
    the incident marker if it still points at the connection the resolve went
    to; a sent trigger records its connection on a state that has none (one
    queued by a build that predates the marker). Returns whether it wrote.
    """
    now = timezone.now()
    with transaction.atomic():
        state = None
        if is_pagerduty:
            # The state first, then the delivery: the order the queue path
            # takes them in, so the two cannot deadlock.
            state = (
                ErrorFeedAlertIssueState.no_workspace_objects.select_for_update()
                .filter(rule_id=delivery.rule_id, cluster_id=delivery.cluster_id)
                .first()
            )
        written = ErrorFeedAlertDelivery.no_workspace_objects.filter(
            pk=delivery.pk,
            status=FeedAlertDeliveryStatus.SENDING,
            attempts=delivery.attempts,
            updated_at=delivery.updated_at,
        ).update(
            status=delivery.status,
            slack_ts=delivery.slack_ts,
            sent_at=delivery.sent_at,
            error_code=delivery.error_code,
            next_attempt_at=delivery.next_attempt_at,
            pagerduty_connection_id=delivery.pagerduty_connection_id,
            updated_at=now,
        )
        if not written:
            logger.info(
                "feed_alert_delivery_outcome_dropped",
                delivery_id=str(delivery.id),
                outcome=str(delivery.status),
            )
            return False
        if (
            state is not None
            and delivery.status == FeedAlertDeliveryStatus.SENT
            and delivery.pagerduty_connection_id is not None
        ):
            if _is_resolve_delivery(delivery):
                if state.pagerduty_connection_id == delivery.pagerduty_connection_id:
                    state.pagerduty_connection_id = None
                    state.save(update_fields=["pagerduty_connection", "updated_at"])
            elif state.pagerduty_connection_id is None:
                state.pagerduty_connection_id = delivery.pagerduty_connection_id
                state.save(update_fields=["pagerduty_connection", "updated_at"])
    return True


def _requeue_failed_resolves(now) -> int:
    """Re-arm resolves that ran out of attempts while their incident is open.

    A resolve fails for good after its attempts, a rejected event or an
    unavailable connection, and nothing else may queue it again: its rule can
    be deleted, or the marker can have moved to another connection. So every
    _RESOLVE_RECHECK the latest such resolve per rule, issue and connection is
    sent again, unless a newer delivery on that connection took over or the
    rule pages that incident again for an issue that is still open. Bounded:
    one batch per drain, each row at most once per interval. Returns how many
    were re-armed.
    """
    newer = ErrorFeedAlertDelivery.no_workspace_objects.filter(
        _PAGERDUTY_CHANNEL_Q,
        rule_id=OuterRef("rule_id"),
        cluster_id=OuterRef("cluster_id"),
        pagerduty_connection_id=OuterRef("pagerduty_connection_id"),
        created_at__gt=OuterRef("created_at"),
    )
    candidates = list(
        ErrorFeedAlertDelivery.no_workspace_objects.filter(
            channel_id__startswith=PAGERDUTY_RESOLVE_CHANNEL,
            status=FeedAlertDeliveryStatus.FAILED,
            pagerduty_connection__isnull=False,
            updated_at__lt=now - _RESOLVE_RECHECK,
        )
        .exclude(error_code__in=_SUPERSEDED_CODES)
        .filter(~Exists(newer))
        .order_by("updated_at", "id")
        .values_list("id", flat=True)[:_RESOLVE_RECHECK_BATCH]
    )
    requeued = 0
    for delivery_id in candidates:
        try:
            requeued += _requeue_failed_resolve(delivery_id, now)
        except Exception:
            logger.exception(
                "feed_alert_resolve_recheck_failed", delivery_id=str(delivery_id)
            )
    return requeued


def _requeue_failed_resolve(delivery_id, now) -> int:
    with transaction.atomic():
        delivery = ErrorFeedAlertDelivery.no_workspace_objects.select_related(
            "rule", "cluster", "cluster__project"
        ).get(pk=delivery_id)
        # The state first, then the delivery, like every other writer.
        state = (
            ErrorFeedAlertIssueState.no_workspace_objects.select_for_update()
            .filter(rule_id=delivery.rule_id, cluster_id=delivery.cluster_id)
            .first()
        )
        cluster = delivery.cluster
        connection_id = delivery.pagerduty_connection_id
        still_paged = (
            state is not None
            and state.pagerduty_connection_id == connection_id
            and _rule_covers(delivery.rule, connection_id, cluster.project_id)
            and cluster.status != "resolved"
            and not cluster.deleted
            and not cluster.project.deleted
        )
        unchanged = ErrorFeedAlertDelivery.no_workspace_objects.filter(
            pk=delivery_id,
            status=FeedAlertDeliveryStatus.FAILED,
            updated_at=delivery.updated_at,
        )
        if still_paged:
            # The rule pages this incident again and the issue is open: the
            # issue's next resolution queues a resolve of its own.
            unchanged.update(error_code="superseded_by_rule", updated_at=now)
            return 0
        return unchanged.update(
            status=FeedAlertDeliveryStatus.PENDING,
            attempts=0,
            error_code="",
            next_attempt_at=now,
            updated_at=now,
        )


@temporal_activity(max_retries=0, time_limit=120, queue="tasks_s")
def drain_feed_alerts() -> None:
    """Recover missed dispatch and process bounded event/delivery batches."""
    event_ids = list(
        ErrorFeedIssueEvent.no_workspace_objects.filter(processed_at__isnull=True)
        .order_by("created_at", "id")
        .values_list("id", flat=True)[:100]
    )
    for event_id in event_ids:
        try:
            _queue_event(ErrorFeedIssueEvent.no_workspace_objects.get(pk=event_id))
        except Exception:
            logger.exception("feed_alert_event_failed", event_id=str(event_id))
    now = timezone.now()
    try:
        _requeue_failed_resolves(now)
    except Exception:
        logger.exception("feed_alert_resolve_recheck_failed")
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
        try:
            _send_delivery(delivery_id)
        except Exception:
            logger.exception("feed_alert_delivery_failed", delivery_id=str(delivery_id))
