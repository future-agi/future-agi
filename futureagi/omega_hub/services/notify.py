"""Plain-text emails (SPEC §11), sent from `transaction.on_commit` so a rollback sends nothing.

Every moderation email names the appeal route (SPEC §3.4).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
from typing import cast

import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import connection, transaction
from django.db.models import Q
from django.template import Context
from django.template.backends.django import Template as DjangoTemplate
from django.template.loader import get_template
from django.utils import timezone

from omega_hub import conf, rules
from omega_hub.models import EmailOutbox, EmailOutboxStatus
from omega_hub.services import outbox

logger = structlog.get_logger(__name__)


def _deliver_message(
    subject: str,
    body: str,
    from_email: str | None,
    recipients: list[str],
    fail_silently: bool = False,
) -> int:
    return send_mail(
        subject,
        body,
        from_email or getattr(settings, "DEFAULT_FROM_EMAIL", None),
        recipients,
        fail_silently=fail_silently,
    )


def _plain(name: str, context: dict) -> str:
    """A text email shows its words as they were written: nothing is escaped as for a web page."""
    template = cast(DjangoTemplate, get_template(f"omega_hub/email/{name}"))
    return str(template.template.render(Context(context, autoescape=False)))


def _send(template: str, recipients: list[str], context: dict) -> None:
    recipients = sorted({address for address in recipients if address})
    if not recipients:
        return
    contacts = rules.contacts()
    context = {
        "app_url": conf.app_url(),
        "security": contacts.get("security"),
        "discord": contacts.get("discord"),
        **context,
    }
    # One line, whatever a publisher put into a name.
    subject = " ".join(_plain(f"{template}.subject.txt", context).split())
    body = _plain(f"{template}.txt", context)

    outbox.enqueue(template=template, recipients=recipients, subject=subject, body=body)


def maintainer_emails() -> list[str]:
    from omega_hub.permissions import effective_maintainer_users

    return [user.email for user in effective_maintainer_users() if user.email]


def publisher_emails(publisher) -> list[str]:
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    if publisher.owner_user_id:
        return [publisher.owner_user.email]
    memberships = OrganizationMembership.no_workspace_objects.select_related(
        "user"
    ).filter(organization_id=publisher.owner_org_id, is_active=True)
    return [m.user.email for m in memberships if m.level_or_legacy >= Level.ADMIN]


def _submitter_email(submission) -> str | None:
    return submission.submitted_by.email if submission.submitted_by_id else None


def _sub_ctx(submission) -> dict:
    return {
        "submission": submission,
        "ref": f"{submission.publisher.handle}/{submission.name or submission.hint_name or '?'}",
        "version": submission.version or submission.hint_version or "?",
        "status_url": f"{conf.app_url()}/submissions/{submission.pk}",
    }


def checks_failed(submission) -> None:
    _send(
        "checks_failed",
        [e for e in [_submitter_email(submission)] if e],
        _sub_ctx(submission),
    )


def check_error(submission) -> None:
    ctx = _sub_ctx(submission)
    submitter = _submitter_email(submission)
    if submitter:
        _send("check_error", [submitter], ctx)
    maintainers = [e for e in maintainer_emails() if e != submitter]
    if maintainers:
        _send("check_error", maintainers, ctx)


def decision(submission, version) -> None:
    ctx = _sub_ctx(submission)
    if version is not None:
        draft = version.disclosure_draft
        ctx.update(
            {
                "version_obj": version,
                "disclosure": version.disclosure,
                "disclosure_changed": draft != version.disclosure,
                "entry_url": f"{conf.app_url()}/{submission.publisher.handle}/{version.entry.name}",
            }
        )
        recipients = [e for e in [_submitter_email(submission)] if e]
        _send("approved", recipients, ctx)
    elif submission.decision == "reject":
        _send("rejected", [e for e in [_submitter_email(submission)] if e], ctx)
    else:
        _send(
            "changes_requested", [e for e in [_submitter_email(submission)] if e], ctx
        )


def moderation(
    action: str, *, publisher, ref: str, reason: str = "", note: str = ""
) -> None:
    """Yank by a maintainer, unrank, removal, move, suspension, verification, ask_publisher."""
    _send(
        "moderation",
        publisher_emails(publisher),
        {"action": action, "ref": ref, "reason": reason, "note": note},
    )


def unsuspended(
    publisher,
    *,
    restored: list[str],
    removed: list[str],
    gone: list[str],
    off: list[str],
    days: int,
) -> None:
    """The suspension ended: which entries are back, which versions of these are off because of
    their files, which entries are still removed, and which stay so because their files may be
    deleted, as they may be `days` days after a removal."""
    _send(
        "unsuspended",
        publisher_emails(publisher),
        {
            "handle": publisher.handle,
            "restored": restored,
            "removed": removed,
            "gone": gone,
            "off": off,
            "days": days,
        },
    )


def report_resolved(report, action_taken: bool) -> None:
    _send(
        "report_resolved",
        [report.reporter.email],
        {"action_taken": action_taken, "ref": report.entry.ref},
    )


def report_asked(report) -> None:
    """The reporter learns that the publisher was asked; the outcome is a later email."""
    _send("report_asked", [report.reporter.email], {"ref": report.entry.ref})


def rules_changed(publisher, summary: str, version: int) -> None:
    _send(
        "rules_changed",
        publisher_emails(publisher),
        {"summary": summary, "version": version},
    )


def ops_recipients() -> list[str]:
    """Active maintainers plus the on-call route OMEGA_HUB_OPS_ALERT_EMAILS (conf.ops_alert_emails)."""
    return sorted({*maintainer_emails(), *conf.ops_alert_emails()})


def waiting(lines: list[str]) -> bool:
    """What waits for a maintainer (services/waiting.py). False when nobody can be told."""
    recipients = ops_recipients()
    _send("waiting", recipients, {"lines": lines})
    return bool(recipients)


UNROUTED_LOG_COOLDOWN_SECONDS = 3600
# One alert pages at most once in this time (services/ops.page).
PAGE_COOLDOWN_SECONDS = 3600
UNROUTED_ALERT_TEMPLATE = "ops_alert"


def alert_subject(alert_id: str) -> str:
    return f"Omega Hub alert: {alert_id}"


def _alert_body(alert: dict) -> str:
    return f"{alert.get('message', 'Hub operations alert')}\n\n{alert}"


def _one_check_at_a_time(subject: str) -> None:
    """Hold one alert's rows until the transaction ends, before anybody looks for them.

    A row that does not exist yet cannot be locked, so two checks at the same moment
    would both find none and each write one."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"omega-hub-ops-alert:{subject}"],
        )


def _unrouted_alert(alert_id: str) -> EmailOutbox | None:
    return (
        EmailOutbox.objects.select_for_update()
        .filter(
            template=UNROUTED_ALERT_TEMPLATE,
            subject=alert_subject(alert_id),
            status=EmailOutboxStatus.DEAD,
            recipients=[],
        )
        .order_by("created_at")
        .first()
    )


def _already_paged(subject: str, now: datetime) -> bool:
    """Whether a page for the alert is on its way, or went out within the page cooldown.

    A dead page reached nobody, and one sent before the cooldown was about an earlier
    time: neither stands for the alert that fires now."""
    cooldown_start = now - timedelta(seconds=PAGE_COOLDOWN_SECONDS)
    return (
        EmailOutbox.objects.filter(template=UNROUTED_ALERT_TEMPLATE, subject=subject)
        .filter(
            Q(status__in=[EmailOutboxStatus.PENDING, EmailOutboxStatus.SENDING])
            | Q(status=EmailOutboxStatus.SENT, created_at__gt=cooldown_start)
        )
        .exists()
    )


def ops_alert(alert: dict) -> bool:
    recipients = ops_recipients()
    if not recipients:
        # Until maintainers are granted (`omega_hub_maintainer grant`) or
        # OMEGA_HUB_OPS_ALERT_EMAILS is set, a page has nobody to reach.
        # Log at WARNING with a per-alert hourly cooldown so unconfigured
        # environments do not emit repeated error events, while returning
        # False so the caller retries once recipients are configured.
        alert_id = alert.get("id") or "operations"
        cooldown_key = f"omega_hub:alert-unrouted-logged:{alert_id}"
        if cache.add(cooldown_key, True, timeout=UNROUTED_LOG_COOLDOWN_SECONDS):
            logger.warning(
                "omega_hub_ops_alert_unrouted",
                alert=alert.get("id"),
                reason="no active hub_maintainer and no OMEGA_HUB_OPS_ALERT_EMAILS",
            )
        try:
            _retain_unrouted_alert(alert)
        except Exception as exc:  # noqa: BLE001
            # A failed retention write must not stop the page loop.
            logger.error(
                "omega_hub_ops_alert_retention_failed",
                alert=alert_id,
                error=str(exc)[:300] or exc.__class__.__name__,
            )
        return False

    alert_id = alert.get("id") or "operations"
    subject = alert_subject(alert_id)
    body = _alert_body(alert)
    with transaction.atomic():
        _one_check_at_a_time(subject)
        reusable = EmailOutbox.objects.select_for_update().filter(
            template=UNROUTED_ALERT_TEMPLATE,
            subject=subject,
            status__in=[
                EmailOutboxStatus.DEAD,
                EmailOutboxStatus.PENDING,
                EmailOutboxStatus.SENDING,
            ],
        )
        # A retained unrouted row is the durable intent for this page. Prefer it over
        # an older routed dead row so the current check queues only one email.
        row = (
            reusable.filter(recipients=[]).order_by("created_at").first()
            or reusable.exclude(recipients=[]).order_by("created_at").first()
        )
        if row is not None:
            if row.status == EmailOutboxStatus.SENDING:
                return True
            was_pending = row.status == EmailOutboxStatus.PENDING
            now = timezone.now()
            row.recipients = recipients
            row.subject = subject
            row.body = body
            row.status = EmailOutboxStatus.PENDING
            row.attempts = 0
            row.dead_at = None
            row.next_attempt_at = now
            row.created_at = now
            row.last_error = ""
            row.save(
                update_fields=[
                    "recipients",
                    "subject",
                    "body",
                    "status",
                    "attempts",
                    "dead_at",
                    "next_attempt_at",
                    "created_at",
                    "last_error",
                    "updated_at",
                ]
            )
            if not was_pending:
                row_id = str(row.pk)
                transaction.on_commit(partial(outbox.dispatch, row_id))
            return True

        row = outbox.enqueue(
            template=UNROUTED_ALERT_TEMPLATE,
            recipients=recipients,
            subject=subject,
            body=body,
        )
    return row is not None


def _retain_unrouted_alert(alert: dict) -> None:
    alert_id = alert.get("id") or "operations"
    subject = alert_subject(alert_id)
    body = _alert_body(alert)
    with transaction.atomic():
        _one_check_at_a_time(subject)
        retained = _unrouted_alert(alert_id)
        now = timezone.now()
        if retained is None:
            # Only after the locked lookup: a replay does not take the alert's lock, so
            # the row it has just routed is seen here and not by an earlier query.
            if _already_paged(subject, now):
                return
            EmailOutbox.objects.create(
                template=UNROUTED_ALERT_TEMPLATE,
                recipients=[],
                subject=subject,
                body=body,
                status=EmailOutboxStatus.DEAD,
                dead_at=now,
                last_error="No operations alert recipients configured",
            )
            return
        retained.body = body
        retained.created_at = now
        retained.dead_at = now
        retained.last_error = "No operations alert recipients configured"
        retained.save(
            update_fields=["body", "created_at", "dead_at", "last_error", "updated_at"]
        )


def replay_unrouted_ops_alerts() -> int:
    """Move retained unrouted pages into the normal durable delivery queue."""
    recipients = ops_recipients()
    if not recipients:
        return 0
    row_ids = list(
        EmailOutbox.objects.filter(
            template=UNROUTED_ALERT_TEMPLATE,
            status=EmailOutboxStatus.DEAD,
            recipients=[],
        )
        .order_by("created_at")
        .values_list("pk", flat=True)
    )
    replayed = 0
    for row_id in row_ids:
        try:
            with transaction.atomic():
                retained = (
                    EmailOutbox.objects.select_for_update()
                    .filter(
                        pk=row_id,
                        template=UNROUTED_ALERT_TEMPLATE,
                        status=EmailOutboxStatus.DEAD,
                        recipients=[],
                    )
                    .first()
                )
                if retained is None:
                    continue
                now = timezone.now()
                retained.recipients = recipients
                retained.status = EmailOutboxStatus.PENDING
                retained.attempts = 0
                retained.dead_at = None
                retained.next_attempt_at = now
                retained.created_at = now
                retained.last_error = ""
                retained.save(
                    update_fields=[
                        "recipients",
                        "status",
                        "attempts",
                        "dead_at",
                        "next_attempt_at",
                        "created_at",
                        "last_error",
                        "updated_at",
                    ]
                )
                committed_row_id = str(retained.pk)
                transaction.on_commit(partial(outbox.dispatch, committed_row_id))
                replayed += 1
        except Exception as exc:  # noqa: BLE001 - one bad row must not block replay
            logger.error(
                "omega_hub_ops_alert_replay_failed",
                outbox_id=str(row_id),
                error=str(exc)[:300] or exc.__class__.__name__,
            )
    return replayed
