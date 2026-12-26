"""Plain-text emails (SPEC §11), sent from `transaction.on_commit` so a rollback sends nothing.

Every moderation email names the appeal route (SPEC §3.4).
"""

from __future__ import annotations

from typing import cast

import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.template import Context
from django.template.backends.django import Template as DjangoTemplate
from django.template.loader import get_template

from omega_hub import conf, rules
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


def alert_subject(alert_id: str) -> str:
    return f"Omega Hub alert: {alert_id}"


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
        return False
    subject = alert_subject(alert.get("id", "operations"))
    body = f"{alert.get('message', 'Hub operations alert')}\n\n{alert}"
    return (
        outbox.enqueue(
            template="ops_alert", recipients=recipients, subject=subject, body=body
        )
        is not None
    )
