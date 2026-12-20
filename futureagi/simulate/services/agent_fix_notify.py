"""Completion notifications for Epochs: opt-in/toggle per user, atomic single-send
claim across retries, and active organization membership re-check at send time."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote
from uuid import UUID

import structlog
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from simulate.models import AgentFixCandidate, AgentFixIssueJob, AgentFixRun
from simulate.selectors.agent_fix import resume_segment
from simulate.services.harness_environment import environment_name
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.email import email_helper
from tfc.utils.email_unsubscribe import EPOCH_COMPLETION
from tracer.services.feed_alerts.events import notify_issue_epoch_ended
from webhooks.core import ids as webhook_ids
from webhooks.core.payloads import canonical as canonical_webhook_json
from webhooks.publish import publish as publish_webhook
from webhooks.publish import source_hash_of as webhook_source_hash

logger = structlog.get_logger(__name__)

# Cap subscribers per Epoch so the JSONField cannot grow unboundedly.
MAX_NOTIFY_SUBSCRIBERS = 50

_STATE_COPY: dict[str, tuple[str, str, str]] = {
    AgentFixRun.State.READY: (
        "Ready for review",
        "#10b981",
        "A verified candidate is ready for your review.",
    ),
    AgentFixRun.State.OUT_OF_BUDGET: (
        "Stopped at budget",
        "#f59e0b",
        "This epoch stopped at its budget cap. Review what ran or raise the budget to continue.",
    ),
    AgentFixRun.State.OUT_OF_TIME: (
        "Stopped at time limit",
        "#f59e0b",
        "This epoch stopped at its time limit. Review what ran or extend the time limit to continue.",
    ),
    AgentFixRun.State.NO_IMPROVEMENT: (
        "No safe improvement",
        "#a1a1aa",
        "No candidate passed every check. Your current agent version stays unchanged.",
    ),
    AgentFixRun.State.NOT_REPRODUCED: (
        "Could not reproduce",
        "#a1a1aa",
        "The failing scenarios did not reproduce often enough to prove a fix.",
    ),
    AgentFixRun.State.TOO_FEW_CASES: (
        "Too few failing cases",
        "#a1a1aa",
        "Too few scenarios failed to verify a fix.",
    ),
    AgentFixRun.State.STOPPED: (
        "Stopped",
        "#a1a1aa",
        "This epoch was stopped before finishing.",
    ),
    AgentFixRun.State.FAILED: (
        "Failed",
        "#ef4444",
        "This epoch stopped because of an error. Open it to see what happened or retry.",
    ),
}


def dedupe_notify_user_ids(ids: Sequence[Any]) -> list[str]:
    seen: list[str] = []
    for raw in ids:
        text = str(raw).strip()
        if text and text not in seen:
            seen.append(text)
    return seen[:MAX_NOTIFY_SUBSCRIBERS]


_dedupe_ids = dedupe_notify_user_ids


def toggle_notify_fix_run(
    fix_run: AgentFixRun,
    *,
    user: Any,
    enabled: bool | None = None,
) -> bool:
    """Add, remove, or toggle ``user`` on ``fix_run.notify_user_ids`` under a row lock."""
    user_id = str(user.id)
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        current = _dedupe_ids(locked.notify_user_ids or [])
        already = user_id in current
        want = (not already) if enabled is None else bool(enabled)
        if want and locked.state not in AgentFixRun.ACTIVE_STATES:
            raise HostedHarnessError(
                "fix_run_finished",
                "This epoch has already finished.",
                status_code=409,
            )
        if want:
            if not already:
                if len(current) >= MAX_NOTIFY_SUBSCRIBERS:
                    raise HostedHarnessError(
                        "fix_notify_limit_reached",
                        "Maximum notification subscribers reached for this epoch.",
                        status_code=409,
                    )
                current.append(user_id)
        else:
            current = [uid for uid in current if uid != user_id]
        locked.notify_user_ids = current
        locked.save(update_fields=["notify_user_ids", "updated_at"])
    return want


def _active_org_recipient_emails(
    organization_id: Any,
    user_ids: Sequence[str],
    *,
    workspace_id: Any = None,
) -> list[str]:
    """Resolve active emails for users who STILL hold active membership in
    ``organization_id`` (and ``workspace_id`` when workspace memberships are scoped)."""
    valid_ids: list[UUID] = []
    for raw in user_ids:
        try:
            valid_ids.append(UUID(str(raw)))
        except ValueError:
            continue
    if not valid_ids:
        return []

    user_model = get_user_model()
    users = list(
        user_model.objects.filter(id__in=valid_ids, is_active=True).only(
            "id", "email", "organization_id"
        )
    )
    if not users:
        return []

    found_ids = [u.id for u in users]
    active_memberships = list(
        OrganizationMembership.no_workspace_objects.filter(
            organization_id=organization_id,
            user_id__in=found_ids,
            is_active=True,
            deleted=False,
        ).values_list("user_id", "role")
    )
    active_members = {uid for uid, _ in active_memberships}
    org_admins = {
        uid
        for uid, role in active_memberships
        if str(role or "").lower() in ("owner", "admin")
    }
    # Only fall back to legacy user.organization_id when the user has ZERO membership rows
    # (deactivated or deleted membership rows must NOT receive the fallback).
    any_membership_users = set(
        OrganizationMembership._base_manager.filter(
            organization_id=organization_id,
            user_id__in=found_ids,
        ).values_list("user_id", flat=True)
    )
    ws_restricted = False
    ws_members: set[Any] = set()
    if workspace_id is not None:
        ws_restricted = WorkspaceMembership._base_manager.filter(
            workspace_id=workspace_id, deleted=False
        ).exists()
        if ws_restricted:
            ws_members = set(
                WorkspaceMembership._base_manager.filter(
                    workspace_id=workspace_id,
                    user_id__in=found_ids,
                    deleted=False,
                ).values_list("user_id", flat=True)
            )

    emails: list[str] = []
    for user in users:
        if not (user.email or "").strip():
            continue
        has_org_access = user.id in active_members or (
            user.organization_id == organization_id
            and user.id not in any_membership_users
        )
        if not has_org_access:
            continue
        if ws_restricted and user.id not in ws_members and user.id not in org_admins:
            continue
        emails.append(user.email.strip())
    return emails


def _epoch_url(fix_run: AgentFixRun) -> str:
    base = str(
        getattr(settings, "FRONTEND_BASE_URL", "")
        or getattr(settings, "APP_BASE_URL", "")
        or ""
    ).rstrip("/")
    if not base:
        return ""
    return (
        f"{base}/dashboard/simulate/environments/"
        f"{fix_run.environment_id}/improvements/{fix_run.id}"
    )


def _issue_url(cluster_id: str) -> str:
    base = str(
        getattr(settings, "FRONTEND_BASE_URL", "")
        or getattr(settings, "APP_BASE_URL", "")
        or ""
    ).rstrip("/")
    if not base or not cluster_id:
        return ""
    return f"{base}/dashboard/error-feed/{quote(cluster_id, safe='')}"


def _epoch_webhook_url(fix_run: AgentFixRun) -> str | None:
    url = _epoch_url(fix_run)
    if url:
        return url
    base = str(getattr(settings, "BASE_URL", "") or "").rstrip("/")
    if not base:
        return None
    return (
        f"{base}/dashboard/simulate/environments/"
        f"{fix_run.environment_id}/improvements/{fix_run.id}"
    )


def _publish_epoch_webhooks(
    fix_run: AgentFixRun,
    *,
    number: int,
    status_label: str,
    summary: str,
    has_winner: bool,
    env_name: str,
    agent_name: str,
) -> None:
    occurred_at = fix_run.updated_at or timezone.now()
    proposer_model = (
        fix_run.request.get("proposer_model")
        if isinstance(fix_run.request, dict)
        else None
    )
    data = {
        "epoch": {
            "id": str(fix_run.id),
            "number": number or None,
            "state": fix_run.state,
            "status_label": status_label,
            "summary": summary,
            "has_winner": has_winner,
            "proposer_model": proposer_model
            if isinstance(proposer_model, str)
            else None,
            "finished_at": webhook_ids.iso_ms(webhook_ids.datetime_ms(occurred_at)),
        },
        "environment": {
            "id": str(fix_run.environment_id),
            "name": env_name,
        },
        "agent": {"name": agent_name} if agent_name else None,
        "links": {
            "epoch": _epoch_webhook_url(fix_run),
        },
    }
    event_types: list[str] = []
    if fix_run.state == AgentFixRun.State.FAILED:
        event_types.append("epoch.failed")
    else:
        event_types.append("epoch.completed")
        if fix_run.state == AgentFixRun.State.READY or (
            fix_run.state in AgentFixRun.PAUSE_STATES and has_winner
        ):
            event_types.append("epoch.ready_for_review")

    source_hash = webhook_source_hash(canonical_webhook_json(data))
    # A continued Epoch keeps its id and finishes again: key each segment apart, or the
    # continuation's outcome collides with the first one and is never delivered.
    segment = resume_segment(getattr(fix_run, "engine_notes", None))
    key_prefix = f"epoch:{fix_run.id}:" + (f"s{segment}:" if segment else "")
    for event_type in event_types:
        try:
            with transaction.atomic():
                publish_webhook(
                    type=event_type,
                    organization_id=fix_run.organization_id,
                    workspace_id=fix_run.workspace_id,
                    data=data,
                    source_key=f"{key_prefix}{event_type}",
                    source_hash=source_hash,
                    producer="simulate.agent_fix",
                    occurred_at=occurred_at,
                    subject_kind="epoch",
                    subject_id=str(fix_run.id),
                )
        except Exception:  # noqa: BLE001 - fail open so emails/lifecycle never break
            logger.exception(
                "agent_fix_webhook_publish_failed",
                fix_run=str(fix_run.id),
                event_type=event_type,
            )


def _root_fix_run_id(fix_run: AgentFixRun) -> Any:
    """Walk ``retried_from`` and ``attempt_of`` links back to the root fix run ID."""
    current_id = fix_run.id
    parent_id = getattr(fix_run, "retried_from_id", None) or getattr(
        fix_run, "attempt_of_id", None
    )
    seen: set[Any] = {current_id}
    while parent_id and parent_id not in seen and len(seen) < 32:
        seen.add(parent_id)
        current_id = parent_id
        row = (
            AgentFixRun.no_workspace_objects.filter(id=current_id)
            .values("retried_from_id", "attempt_of_id")
            .first()
        )
        if not row:
            break
        parent_id = row.get("retried_from_id") or row.get("attempt_of_id")
    return current_id


def _notify_issue_slack_thread(
    fix_run: AgentFixRun, *, status_label: str, number: int
) -> bool:
    """Post a one-line Slack notice on the Error Feed issue's alert thread, if any."""
    try:
        root_run_id = _root_fix_run_id(fix_run)
        issue_job = (
            AgentFixIssueJob.no_workspace_objects.select_related(
                "evidence_import__source_issue__project"
            )
            .filter(fix_run_id=root_run_id)
            .first()
        )
        if issue_job is None or not issue_job.evidence_import_id:
            return False
        issue = issue_job.evidence_import.source_issue
        if issue is None:
            return False
        pr_url = next(
            (
                cand.pull_request_url
                for cand in fix_run.candidates.all()
                if cand.outcome == AgentFixCandidate.Outcome.WINNER
                and cand.pull_request_url
            ),
            "",
        )
        epoch_label = f"Epoch {number}" if number else "Epoch"
        return notify_issue_epoch_ended(
            cluster=issue,
            ending=status_label,
            epoch_url=_epoch_url(fix_run),
            pr_url=pr_url,
            epoch_label=epoch_label,
        )
    except Exception:  # noqa: BLE001 - Slack notice never blocks completion emails
        logger.exception("agent_fix_slack_notify_failed", fix_run=str(fix_run.id))
        return False


def notify_fix_run_completed(fix_run_id: Any) -> int:
    """Send completion webhooks and opt-in email(s) for a terminal Epoch at most once.

    Claims atomically via ``UPDATE ... WHERE id=%s AND notified_at IS NULL`` so
    concurrent closes or Temporal retries never double-notify. Publishes team
    webhook events regardless of per-user email opt-in, then re-checks active org
    membership for email subscribers and fails open with logging.
    """
    try:
        fix_run = (
            AgentFixRun.no_workspace_objects.select_related(
                "environment", "base_agent_version__agent_definition"
            )
            .prefetch_related("candidates")
            .filter(id=fix_run_id)
            .first()
        )
        if fix_run is None or fix_run.state in AgentFixRun.ACTIVE_STATES:
            return 0

        status_label, dot_color, default_summary = _STATE_COPY.get(
            fix_run.state, ("Finished", "#a1a1aa", "Your epoch finished.")
        )
        has_winner = any(
            c.outcome == AgentFixCandidate.Outcome.WINNER
            for c in fix_run.candidates.all()
        )
        summary = default_summary
        if fix_run.state in AgentFixRun.PAUSE_STATES and has_winner:
            if fix_run.state == AgentFixRun.State.OUT_OF_TIME:
                summary = (
                    "This epoch stopped at its time limit with a verified candidate"
                    " ready to review, or you can extend the time limit to continue."
                )
            else:
                summary = (
                    "This epoch stopped at its budget with a verified candidate ready to"
                    " review, or you can raise the budget to continue."
                )
        number = AgentFixRun.no_workspace_objects.filter(
            environment_id=fix_run.environment_id,
            created_at__lte=fix_run.created_at,
        ).count()
        env_name = environment_name(fix_run.environment)
        agent_name = (
            fix_run.base_agent_version.agent_definition.agent_name
            if fix_run.base_agent_version_id
            and fix_run.base_agent_version
            and fix_run.base_agent_version.agent_definition_id
            else ""
        )

        # Atomic single-send claim + outbox publish: only the first caller past terminal transition wins.
        with transaction.atomic():
            claimed = (
                AgentFixRun.no_workspace_objects.filter(
                    id=fix_run.id, notified_at__isnull=True
                )
                .exclude(state__in=AgentFixRun.ACTIVE_STATES)
                .update(notified_at=timezone.now())
            )
            if not claimed:
                return 0
            _publish_epoch_webhooks(
                fix_run,
                number=number,
                status_label=status_label,
                summary=summary,
                has_winner=has_winner,
                env_name=env_name,
                agent_name=agent_name,
            )
            transaction.on_commit(
                lambda: _notify_issue_slack_thread(
                    fix_run, status_label=status_label, number=number
                )
            )

        subscribers = _dedupe_ids(fix_run.notify_user_ids or [])
        if not subscribers:
            return 0

        recipients = _active_org_recipient_emails(
            fix_run.organization_id,
            subscribers,
            workspace_id=fix_run.workspace_id,
        )
        if not recipients:
            return 0

        epoch_label = f"Epoch {number}" if number else "Epoch"
        subject = f"{epoch_label} finished · {status_label} ({env_name})"
        reached = email_helper(
            mail_subject=subject,
            template_name="emails/epoch_completed.html",
            template_data={
                "subject_title": subject,
                "preheader": f"{epoch_label} in {env_name}: {status_label}",
                "status_label": status_label,
                "status_dot_color": dot_color,
                "heading": f"{epoch_label} finished",
                "summary": summary,
                "environment_name": env_name,
                "agent_name": agent_name,
                "cta_url": _epoch_url(fix_run),
                "cta_label": "Open Epoch →",
            },
            to_email_list=recipients,
            notification_category=EPOCH_COMPLETION,
        )
        logger.info(
            "agent_fix_completion_email_sent",
            fix_run=str(fix_run.id),
            state=fix_run.state,
            recipients=reached or 0,
        )
        return int(reached or 0)
    except Exception:
        logger.exception("agent_fix_completion_email_failed", fix_run=str(fix_run_id))
        return 0


def notify_issue_job_ended(job_id: Any) -> int:
    """Send a single completion email if an issue job ended before launching an Epoch."""
    try:
        with transaction.atomic():
            job = (
                AgentFixIssueJob.no_workspace_objects.select_for_update(of=("self",))
                .select_related("environment", "evidence_import__source_issue")
                .filter(id=job_id)
                .first()
            )
            if job is None or job.fix_run_id is not None or not job.ending:
                return 0
            if isinstance(job.ending, dict) and job.ending.get("notified_at"):
                return 0
            launch = job.launch if isinstance(job.launch, dict) else {}
            subscribers = _dedupe_ids(launch.get("notify_user_ids") or [])
            if not subscribers:
                return 0
            # Claim atomically under the job's row lock before leaving the transaction.
            job.ending = {**job.ending, "notified_at": timezone.now().isoformat()}
            job.save(update_fields=["ending", "updated_at"])

        recipients = _active_org_recipient_emails(
            job.organization_id,
            subscribers,
            workspace_id=job.workspace_id,
        )
        if not recipients:
            return 0

        env_name = environment_name(job.environment)
        issue = job.evidence_import.source_issue if job.evidence_import_id else None
        cluster_id = issue.cluster_id if issue is not None else ""
        heading = (
            f"Epoch for {cluster_id} ended before starting"
            if cluster_id
            else "Epoch ended before starting"
        )
        ending_msg = str(
            (job.ending or {}).get("message")
            or "The baseline did not produce a launchable epoch."
        )
        subject = f"{heading} ({env_name})"
        reached = email_helper(
            mail_subject=subject,
            template_name="emails/epoch_completed.html",
            template_data={
                "subject_title": subject,
                "preheader": f"{heading} in {env_name}",
                "status_label": "Ended before starting",
                "status_dot_color": "#f59e0b",
                "heading": heading,
                "summary": ending_msg,
                "environment_name": env_name,
                "agent_name": "",
                "cta_url": _issue_url(cluster_id),
                "cta_label": "Open issue →" if cluster_id else "",
            },
            to_email_list=recipients,
            notification_category=EPOCH_COMPLETION,
        )
        logger.info(
            "agent_fix_issue_ending_email_sent",
            job=str(job.id),
            recipients=reached or 0,
        )
        return int(reached or 0)
    except Exception:
        logger.exception("agent_fix_issue_ending_email_failed", job=str(job_id))
        return 0
