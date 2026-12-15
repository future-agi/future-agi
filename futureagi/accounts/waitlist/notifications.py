"""Waitlist outbox: one email or Slack alert per status change, sent off the request path."""

from __future__ import annotations

from datetime import timedelta
from functools import partial

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistNeededBy,
    WaitlistNotification,
    WaitlistRejectionReason,
    WaitlistStage,
)
from tfc.utils.email import email_helper
from tfc.utils.slack import SlackWebhookError, escape_slack_text, post_slack_webhook

logger = structlog.get_logger(__name__)

Kind = WaitlistNotification.Kind

MAX_ATTEMPTS = 10
CLAIM_TIMEOUT = timedelta(minutes=10)
REDISPATCH_AFTER = timedelta(minutes=2)
REDISPATCH_BATCH = 50

SPOT_READY_PATH = "/auth/jwt/setup-org?step=2"

_STAGE_LABELS: dict[str, str] = {
    WaitlistStage.EXPLORING: "Exploring",
    WaitlistStage.PROTOTYPE: "Prototype",
    WaitlistStage.PRODUCTION: "In production",
}
_NEEDED_BY_LABELS: dict[str, str] = {
    WaitlistNeededBy.THIS_WEEK: "this week",
    WaitlistNeededBy.THIS_MONTH: "this month",
    WaitlistNeededBy.EXPLORING: "just exploring",
}

# kind -> (subject, template)
_EMAILS: dict[str, tuple[str, str]] = {
    Kind.ON_LIST: ("You're on the Future AGI early-access list", "waitlist_email.html"),
    Kind.POST_RECEIVED: ("We got your post", "waitlist_post_received.html"),
    Kind.SPOT_READY: ("Your Future AGI access is ready", "waitlist_spot_ready.html"),
    Kind.POST_NOT_FOUND: (
        "We couldn't find your post",
        "waitlist_post_not_found.html",
    ),
}


def enqueue(entry: WaitlistEntry, kind: str) -> WaitlistNotification:
    """Queue one notification for the entry's current status version; dispatch on commit."""
    notification, created = WaitlistNotification.objects.get_or_create(
        entry=entry, kind=kind, version=entry.status_version
    )
    if created:
        transaction.on_commit(partial(dispatch_notification, notification.id))
    return notification


def dispatch_notification(notification_id: int | str) -> None:
    """Start the send activity. A failed dispatch is left for the sweep."""
    from temporalio.common import WorkflowIDConflictPolicy

    import tfc.temporal.background_tasks.activities  # noqa: F401
    from tfc.temporal.drop_in import start_activity

    try:
        start_activity(
            "send_waitlist_notification_activity",
            args=(str(notification_id),),
            queue="default",
            task_id=f"waitlist-notification-{notification_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=2,
        )
    except Exception:
        logger.warning(
            "waitlist_notification_dispatch_deferred",
            notification_id=str(notification_id),
            exc_info=True,
        )


def send(notification_id: int | str) -> bool:
    """Claim, deliver and mark one notification. Raises on failure so Temporal retries."""
    now = timezone.now()
    claimed = (
        WaitlistNotification.objects.filter(
            pk=notification_id, sent_at__isnull=True, attempts__lt=MAX_ATTEMPTS
        )
        .filter(Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - CLAIM_TIMEOUT))
        .update(claimed_at=now, attempts=F("attempts") + 1)
    )
    if not claimed:
        return False
    notification = WaitlistNotification.objects.select_related("entry__user").get(
        pk=notification_id
    )
    try:
        _deliver(notification)
    except Exception:
        WaitlistNotification.objects.filter(pk=notification.pk).update(claimed_at=None)
        if notification.attempts >= MAX_ATTEMPTS:
            logger.error(
                "waitlist_notification_abandoned",
                notification_id=str(notification.pk),
                kind=notification.kind,
                attempts=notification.attempts,
            )
        raise
    WaitlistNotification.objects.filter(pk=notification.pk).update(
        sent_at=timezone.now()
    )
    return True


def redispatch_pending() -> int:
    """Re-dispatch unsent notifications whose dispatch or send did not finish."""
    now = timezone.now()
    ids = list(
        WaitlistNotification.objects.filter(
            sent_at__isnull=True,
            created_at__lt=now - REDISPATCH_AFTER,
            attempts__lt=MAX_ATTEMPTS,
        )
        .filter(Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - CLAIM_TIMEOUT))
        .order_by("created_at")
        .values_list("pk", flat=True)[:REDISPATCH_BATCH]
    )
    for notification_id in ids:
        dispatch_notification(notification_id)
    return len(ids)


def _deliver(notification: WaitlistNotification) -> None:
    entry = notification.entry
    if notification.version != entry.status_version:
        # The entry moved on (e.g. a new post after a reject): the message is stale.
        logger.info(
            "waitlist_notification_stale",
            notification_id=str(notification.pk),
            kind=notification.kind,
        )
        return
    if notification.kind == Kind.SLACK_PRIORITY:
        _send_slack_alert(entry)
        return
    subject, template = _EMAILS[notification.kind]
    email_helper(
        subject, template, _email_context(notification.kind, entry), [entry.user.email]
    )


def _first_name(entry: WaitlistEntry) -> str:
    parts = (entry.user.name or "").split()
    return parts[0] if parts else ""


def _email_context(kind: str, entry: WaitlistEntry) -> dict[str, str]:
    """No user-written text (``building``) goes into an email."""
    context = {"name": _first_name(entry)}
    if kind == Kind.POST_RECEIVED:
        context["post_url"] = entry.post_url
    elif kind == Kind.SPOT_READY:
        context["app_url"] = f"{settings.FRONTEND_BASE_URL}{SPOT_READY_PATH}"
        context["email"] = entry.user.email
    elif kind == Kind.POST_NOT_FOUND:
        reason = entry.rejection_reason
        context["reason_label"] = (
            WaitlistRejectionReason(reason).label if reason else ""
        )
    return context


def _admin_url(entry: WaitlistEntry) -> str:
    try:
        path = reverse("admin:accounts_waitlistentry_change", args=[entry.id])
    except NoReverseMatch:
        path = f"/admin/accounts/waitlistentry/{entry.id}/change/"
    return f"{settings.BASE_URL.rstrip('/')}{path}"


def slack_alert_text(entry: WaitlistEntry) -> str:
    """The #waitlist-priority message. User text is escaped; links are server-built."""
    user = entry.user
    return (
        f"New priority review: {escape_slack_text(user.email)}"
        f" · {escape_slack_text(user.role or '-')}"
        f" · {_STAGE_LABELS.get(entry.stage, '-')}"
        f" · needs it {_NEEDED_BY_LABELS.get(entry.needed_by, '-')}"
        f' — "{escape_slack_text(entry.building)}"'
        f" · Post: {entry.post_url}"
        f" · <{_admin_url(entry)}|Review in admin →>"
    )


def _send_slack_alert(entry: WaitlistEntry) -> None:
    url = settings.WAITLIST_SLACK_WEBHOOK_URL
    if not url:
        logger.debug("waitlist_slack_alert_skipped", entry_id=str(entry.id))
        return
    try:
        post_slack_webhook(url, slack_alert_text(entry))
    except SlackWebhookError as exc:
        logger.warning(
            "waitlist_slack_alert_failed",
            entry_id=str(entry.id),
            status_code=exc.status_code,
            error_type=type(exc.__cause__ or exc).__name__,
        )
        # Drop the cause: a client error's text can carry the webhook URL.
        raise SlackWebhookError(exc.status_code) from None
