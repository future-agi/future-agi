"""Launch waitlist services: state for user-info, profiling saves, posts, grant, reject, release."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial
from typing import Any

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistGrantReason,
    WaitlistNotification,
    WaitlistRejectionReason,
    WaitlistSettings,
    WaitlistStatus,
)
from accounts.waitlist import notifications
from accounts.waitlist.fit import fit_score
from accounts.waitlist.gate import org_is_gated, waitlist_env_enabled
from accounts.waitlist.post_link import parse_post_link
from tfc.ee_loader import is_cloud_env
from tfc.routers import force_primary
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)

Kind = WaitlistNotification.Kind
GrantReason = WaitlistGrantReason
WAITING_STATUSES = (WaitlistStatus.WAITLISTED, WaitlistStatus.PRIORITY_REVIEW)

POST_NOT_USABLE = "This post can't be used."


# ---------------------------------------------------------------------------
# State read by user-info, onboarding and the waitlist screen
# ---------------------------------------------------------------------------


def waitlist_status(org: Organization | None) -> str | None:
    """None | waitlisted | priority_review | granted. Agrees with the gate (kill switch)."""
    if org is None or not waitlist_env_enabled():
        return None
    with force_primary():
        entry = WaitlistEntry.objects.filter(organization=org).only("status").first()
    if entry is None:
        return None
    if entry.status != WaitlistStatus.GRANTED and not org_is_gated(org):
        return WaitlistStatus.GRANTED
    return entry.status


@dataclass(frozen=True)
class ProfilingProgress:
    role_saved: bool
    goals_saved: bool


def profiling_progress(user: User) -> ProfilingProgress:
    """The one rule for the profiling steps (role, goals), legacy config included."""
    config = user.config or {}
    legacy = config.get("onboarding", {}) or {}
    role_saved = bool(user.role or legacy.get("role"))
    goals_saved = role_saved and (
        bool(user.goals)
        or bool(config.get("onboarding_completed_at"))
        or bool(legacy.get("completed"))
    )
    return ProfilingProgress(role_saved=role_saved, goals_saved=goals_saved)


def profiling_entry(user: User, org: Organization | None) -> WaitlistEntry | None:
    """The user's own entry for this org, only with the env switch on (zero I/O off)."""
    if org is None or not waitlist_env_enabled():
        return None
    return WaitlistEntry.objects.filter(organization=org, user=user).first()


def profiling_step(user: User, org: Organization | None) -> str:
    """role | goals | building | done."""
    progress = profiling_progress(user)
    if not progress.role_saved:
        return "role"
    if not progress.goals_saved:
        return "goals"
    entry = profiling_entry(user, org)
    if (
        entry is not None
        and entry.status != WaitlistStatus.GRANTED
        and entry.profiled_at is None
        and org_is_gated(org)
    ):
        return "building"
    return "done"


def org_setup_pending(user: User, org: Organization | None) -> bool | None:
    """Granted (or kill-switched) owner who has not submitted org setup yet."""
    if org is None or not waitlist_env_enabled():
        return None
    if not WaitlistEntry.objects.filter(organization=org, user=user).exists():
        return False
    return waitlist_status(org) == WaitlistStatus.GRANTED and bool(org.is_new)


def waitlist_state(entry: WaitlistEntry) -> dict[str, Any]:
    """The waitlist screen state (GET /accounts/waitlist/)."""
    status = waitlist_status(entry.organization) or entry.status
    rejected = status == WaitlistStatus.WAITLISTED and entry.rejection_reason
    return {
        "status": status,
        "post_url": entry.post_url or None,
        "rejection_reason": entry.rejection_reason if rejected else None,
        "call_url": WaitlistSettings.load().book_call_url or None,
        "building": entry.building,
    }


# ---------------------------------------------------------------------------
# User writes: build fields and the post link
# ---------------------------------------------------------------------------


def save_build_fields(
    user: User,
    organization: Organization,
    building: str,
    stage: str,
    needed_by: str,
) -> WaitlistEntry:
    """Write the build answers and fit score; the first save queues "on the list" once."""
    with transaction.atomic():
        entry = WaitlistEntry.objects.select_for_update().get(
            organization=organization, user=user
        )
        entry.building = building
        entry.stage = stage
        entry.needed_by = needed_by
        entry.fit_score = fit_score(entry)
        fields = ["building", "stage", "needed_by", "fit_score", "updated_at"]
        first_save = entry.profiled_at is None
        if first_save:
            entry.profiled_at = timezone.now()
            fields.append("profiled_at")
        entry.save(update_fields=fields)
        if first_save and entry.status != WaitlistStatus.GRANTED:
            notifications.enqueue(entry, Kind.ON_LIST)
    return entry


class PostNotAccepted(Exception):
    """A field error for ``url``; ``code`` goes to the error envelope."""

    def __init__(self, message: str, code: str = ApiErrorCode.INVALID.value):
        super().__init__(message)
        self.message = message
        self.code = code


def submit_post(user: User, raw_url: str) -> WaitlistEntry:
    """Accept a post link: priority review, alert the team. Raises PostNotAccepted."""
    parsed = parse_post_link(raw_url)
    if parsed is None:
        raise PostNotAccepted(POST_NOT_USABLE)
    canonical_url, status_id = parsed
    with transaction.atomic():
        entry = (
            WaitlistEntry.objects.select_for_update()
            .select_related("organization")
            .get(user=user)
        )
        if entry.status != WaitlistStatus.WAITLISTED or entry.profiled_at is None:
            raise PostNotAccepted(
                get_error_message("WAITLIST_POST_NOT_ALLOWED"),
                ApiErrorCode.WAITLIST_POST_NOT_ALLOWED.value,
            )
        if (
            WaitlistEntry.objects.filter(post_status_id=status_id)
            .exclude(pk=entry.pk)
            .exists()
        ):
            raise PostNotAccepted(POST_NOT_USABLE)
        entry.post_url = canonical_url
        entry.post_status_id = status_id
        entry.post_submitted_at = timezone.now()
        entry.rejection_reason = ""
        entry.rejected_at = None
        entry.rejected_by = None
        entry.status = WaitlistStatus.PRIORITY_REVIEW
        entry.status_version += 1
        try:
            with transaction.atomic():
                entry.save()
        except IntegrityError:
            # Another user claimed the same post id between the check and the write.
            raise PostNotAccepted(POST_NOT_USABLE) from None
        notifications.enqueue(entry, Kind.POST_RECEIVED)
        notifications.enqueue(entry, Kind.SLACK_PRIORITY)
    return entry


# ---------------------------------------------------------------------------
# Team actions: grant, reject, release, switches
# ---------------------------------------------------------------------------


def _audit(
    entry: WaitlistEntry,
    *,
    action: str,
    old: str,
    new: str,
    actor: User | None,
    metadata: dict[str, Any],
) -> None:
    from accounts.models.audit_log import AuditScope
    from tfc.utils.audit import log_audit

    log_audit(
        organization=entry.organization,
        action=action,
        scope=AuditScope.ORGANIZATION,
        target_id=entry.id,
        changes={"status": {"old": old, "new": new}},
        metadata=metadata,
        actor=actor,
    )


def grant_entry(
    entry: WaitlistEntry,
    *,
    actor: User | None,
    reason: str = GrantReason.ADMIN,
    source: str = "admin",
) -> bool:
    """Open the org: clear the gate, enable the system key, audit, seed, email. Idempotent."""
    from accounts.key_cache import publish_key_revocation
    from accounts.models.audit_log import AuditAction
    from accounts.utils import ensure_demo_seed_intent

    with transaction.atomic():
        entry = (
            WaitlistEntry.objects.select_for_update()
            .select_related("organization")
            .get(pk=entry.pk)
        )
        org_id = entry.organization_id
        if entry.status == WaitlistStatus.GRANTED:
            # Repair: a granted org must never stay gated.
            Organization.objects.filter(pk=org_id, waitlist_gated=True).update(
                waitlist_gated=False
            )
            return False
        Organization.objects.filter(pk=org_id).update(waitlist_gated=False)
        for key in OrgApiKey.no_workspace_objects.filter(
            organization_id=org_id, type="system", deleted=False, enabled=False
        ):
            key.enabled = True
            key.save(update_fields=["enabled", "updated_at"])
            # A partial save does not publish; the collector may hold a negative entry.
            transaction.on_commit(
                partial(publish_key_revocation, key.api_key, key.secret_key)
            )
        old = entry.status
        entry.status = WaitlistStatus.GRANTED
        entry.granted_at = timezone.now()
        entry.granted_by = actor
        entry.granted_reason = reason
        entry.status_version += 1
        entry.save(
            update_fields=[
                "status",
                "granted_at",
                "granted_by",
                "granted_reason",
                "status_version",
                "updated_at",
            ]
        )
        _audit(
            entry,
            action=AuditAction.WAITLIST_GRANTED,
            old=old,
            new=WaitlistStatus.GRANTED,
            actor=actor,
            metadata={"reason": reason, "source": source},
        )
        ensure_demo_seed_intent(org_id, entry.user_id, dispatch=True)
        notifications.enqueue(entry, Kind.SPOT_READY)
    return True


def reject_entry(entry: WaitlistEntry, *, actor: User, reason: str) -> bool:
    """Back to the list from priority review; the user may share a new post."""
    from accounts.models.audit_log import AuditAction

    with transaction.atomic():
        entry = (
            WaitlistEntry.objects.select_for_update()
            .select_related("organization")
            .get(pk=entry.pk)
        )
        if entry.status != WaitlistStatus.PRIORITY_REVIEW:
            return False
        old = entry.status
        entry.status = WaitlistStatus.WAITLISTED
        entry.rejection_reason = reason
        entry.rejected_at = timezone.now()
        entry.rejected_by = actor
        entry.status_version += 1
        entry.save(
            update_fields=[
                "status",
                "rejection_reason",
                "rejected_at",
                "rejected_by",
                "status_version",
                "updated_at",
            ]
        )
        _audit(
            entry,
            action=AuditAction.WAITLIST_REJECTED,
            old=old,
            new=WaitlistStatus.WAITLISTED,
            actor=actor,
            metadata={"reason": reason, "source": "admin"},
        )
        # Off-topic/other rejections just show the normal waitlist screen.
        if reason == WaitlistRejectionReason.POST_UNAVAILABLE:
            notifications.enqueue(entry, Kind.POST_NOT_FOUND)
    return True


def release_all_waiting(
    *,
    actor: User | None,
    reason: str = GrantReason.WAITLIST_DISABLED,
    source: str = "command",
    entry_ids: Iterable[uuid.UUID] | None = None,
    limit: int | None = None,
) -> int:
    """Grant every waiting entry (or only ``entry_ids``) in one transaction. Idempotent.

    ``limit`` grants one bounded batch and skips rows a concurrent caller holds.
    """
    with transaction.atomic():
        waiting = WaitlistEntry.objects.select_for_update(
            skip_locked=limit is not None
        ).filter(status__in=WAITING_STATUSES)
        if entry_ids is not None:
            waiting = waiting.filter(pk__in=list(entry_ids))
        waiting = waiting.order_by("created_at")
        if limit is not None:
            waiting = waiting[:limit]
        return sum(
            grant_entry(entry, actor=actor, reason=reason, source=source)
            for entry in waiting
        )


def set_waitlist_enabled(
    enabled: bool, actor: User | None, *, source: str = "admin"
) -> int:
    """The runtime switch. Off releases everyone waiting in the same transaction."""
    with transaction.atomic():
        WaitlistSettings.objects.get_or_create(pk=1)
        row = WaitlistSettings.objects.select_for_update().get(pk=1)
        row.enabled = enabled
        row.updated_by = actor
        row.save(update_fields=["enabled", "updated_by", "updated_at"])
        if enabled:
            return 0
        return release_all_waiting(
            actor=actor, reason=GrantReason.WAITLIST_DISABLED, source=source
        )


def _credential_evidence() -> Any:
    """Waiting entries annotated with credentials only a user action can create."""
    from agentcc.models.api_key import AgentccAPIKey

    org = OuterRef("organization_id")
    active_members = (
        OrganizationMembership.no_workspace_objects.filter(
            organization_id=org, is_active=True
        )
        .order_by()
        .values("organization_id")
        .annotate(n=Count("pk"))
        .filter(n__gt=1)
    )
    return (
        WaitlistEntry.objects.filter(status__in=WAITING_STATUSES)
        .annotate(
            has_user_key=Exists(
                OrgApiKey.no_workspace_objects.filter(
                    organization_id=org,
                    type__in=("user", "mcp"),
                    deleted=False,
                    enabled=True,
                )
            ),
            has_gateway_key=Exists(
                AgentccAPIKey.no_workspace_objects.filter(
                    organization_id=org, status=AgentccAPIKey.ACTIVE, deleted=False
                )
            ),
            has_members=Exists(active_members),
        )
        .filter(Q(has_user_key=True) | Q(has_gateway_key=True) | Q(has_members=True))
    )


def _evidence_kinds(entry: Any) -> list[str]:
    return [
        kind
        for kind, present in (
            ("user_key", entry.has_user_key),
            ("gateway_key", entry.has_gateway_key),
            ("members", entry.has_members),
        )
        if present
    ]


def waiting_with_user_credentials() -> list[uuid.UUID]:
    """Waiting entries whose org holds a user-minted credential (open during an env-off window)."""
    return list(_credential_evidence().values_list("pk", flat=True))


def reconcile_env_switch() -> int:
    """Optional deploy-time reconcile; the sweep does the same release. Returns released."""
    if not is_cloud_env(settings.CLOUD_DEPLOYMENT):
        logger.info("waitlist_reconcile_skipped", reason="not_cloud")
        return 0
    env_on = waitlist_env_enabled()
    if env_on:
        evidence = list(_credential_evidence())
        for entry in evidence:
            logger.warning(
                "waitlist_released_with_live_credentials",
                entry_id=str(entry.pk),
                evidence=_evidence_kinds(entry),
            )
        released = (
            release_all_waiting(
                actor=None,
                reason=GrantReason.WAITLIST_DISABLED,
                source="env_reconcile",
                entry_ids=[entry.pk for entry in evidence],
            )
            if evidence
            else 0
        )
    else:
        released = release_all_waiting(
            actor=None, reason=GrantReason.WAITLIST_DISABLED, source="env_off"
        )
    logger.info("waitlist_reconcile_done", env_on=env_on, released=released)
    return released


# Each grant dispatches on commit; keep a tick well inside the activity time limit.
SWEEP_RELEASE_BATCH = 50


def waitlist_sweep() -> int:
    """Minute safety net: releases while either switch is off, reports, retries the outbox."""
    released = 0
    env_on = waitlist_env_enabled()
    waiting = False
    # The env switch is never on outside Cloud, where nobody is ever gated.
    if is_cloud_env(settings.CLOUD_DEPLOYMENT):
        with force_primary():
            waiting = WaitlistEntry.objects.filter(status__in=WAITING_STATUSES).exists()
    if waiting and not env_on:
        # The env switch went off; no deploy step has to run for this.
        released = release_all_waiting(
            actor=None,
            reason=GrantReason.WAITLIST_DISABLED,
            source="env_off",
            limit=SWEEP_RELEASE_BATCH,
        )
        logger.warning("waitlist_env_off_released", released=released)
    elif waiting:
        with force_primary():
            runtime_on = WaitlistSettings.objects.filter(pk=1, enabled=True).exists()
        if not runtime_on:
            # The runtime switch is off; catches signups that slipped through its cache.
            released = release_all_waiting(
                actor=None,
                reason=GrantReason.WAITLIST_DISABLED,
                source="sweep",
                limit=SWEEP_RELEASE_BATCH,
            )
        else:
            evidence = list(_credential_evidence())
            if evidence:
                logger.error(
                    "waitlist_waiting_org_has_live_credentials",
                    entries=[
                        {"entry_id": str(e.pk), "evidence": _evidence_kinds(e)}
                        for e in evidence
                    ],
                )
    notifications.redispatch_pending()
    return released
