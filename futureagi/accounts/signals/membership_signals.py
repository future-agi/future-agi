"""
Django signals for membership lifecycle events.

- OrganizationMembership deletion: clears Redis cache, logs audit.
- User deletion: publishes collector revocations for the account's API keys.
- WorkspaceMembership deletion: logs audit.

Registered in accounts/apps.py ready().
"""

from collections.abc import Iterable
from threading import local as _thread_local
from typing import Any

import structlog
from django.core.exceptions import ObjectDoesNotExist
from django.db import connection as _db_connection
from django.db.models import Model, Q
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from tfc.utils.audit import get_current_actor, is_audit_muted, log_audit

logger = structlog.get_logger(__name__)

_deleting = _thread_local()


def _organizations_being_deleted():
    """Organization id -> the database transaction deleting it, for this thread."""
    if not hasattr(_deleting, "ids"):
        _deleting.ids = {}
    return _deleting.ids


def _transaction_id():
    if _db_connection.vendor != "postgresql":
        return None
    with _db_connection.cursor() as cursor:
        cursor.execute("SELECT txid_current()")
        return cursor.fetchone()[0]


def _organization_being_deleted(organization_id) -> bool:
    deleting = _organizations_being_deleted()
    if organization_id not in deleting:
        return False
    if deleting[organization_id] == _transaction_id():
        return True
    deleting.pop(organization_id, None)
    return False


def _workspace_org_being_deleted(membership) -> bool:
    if not _organizations_being_deleted():
        return False
    try:
        organization_id = membership.workspace.organization_id
    except (ObjectDoesNotExist, AttributeError):
        return True
    return _organization_being_deleted(organization_id)


@receiver(pre_delete, sender="accounts.Organization")
def organization_pre_delete(sender, instance, **kwargs):
    _organizations_being_deleted()[instance.pk] = _transaction_id()


@receiver(post_delete, sender="accounts.Organization")
def organization_post_delete(sender, instance, **kwargs):
    _organizations_being_deleted().pop(instance.pk, None)


@receiver(pre_delete, sender="accounts.WorkspaceMembership")
def revoke_deleted_workspace_grants(sender, instance, using, **kwargs):
    from accounts.services.service_grants import revoke_person_grants

    revoke_person_grants(
        instance.user_id, workspace_id=instance.workspace_id, using=using
    )


@receiver(pre_delete, sender="accounts.User")
def cancel_recipient_offers(
    sender: type[Model], instance: Model, using: str, **kwargs: Any
) -> None:
    """Close the offers named for a deleted account.

    A pending offer bound to the account, or an unbound one for its exact
    address, ends with the account. It never becomes available to another
    account whose address differs only in letter case.
    """
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User

    # Hold the account row so an accept in flight finishes before the offer closes.
    User.objects.using(using).select_for_update().filter(pk=instance.pk).first()
    named = Q(accepted_by_id=instance.pk)
    address = getattr(instance, "email", "")
    if address:
        named |= Q(accepted_by__isnull=True, target_email=address)
    OrganizationInvite._base_manager.using(using).filter(
        named, status=InviteStatus.PENDING
    ).update(status=InviteStatus.CANCELLED)


@receiver(pre_delete, sender="accounts.User")
def revoke_deleted_user_keys(
    sender: type[Model], instance: Model, using: str, **kwargs: Any
) -> None:
    """Evict a hard-deleted account's API keys from collector caches.

    The keys cascade away with the account, so the membership signals that
    run during the delete find nothing left to revoke. Snapshot the pairs
    now and publish them once the delete commits.
    """
    from accounts.key_cache import schedule_deleted_user_key_revocations

    schedule_deleted_user_key_revocations(instance.pk, using=using)


@receiver(pre_delete, sender="accounts.OrganizationMembership")
def org_membership_pre_delete(sender, instance, **kwargs):
    """
    Before deleting an org membership, reset the user's current workspace
    if it belongs to this organization — prevents 404s after removal.
    """
    try:
        user = instance.user
        if (
            hasattr(user, "current_workspace")
            and user.current_workspace
            and user.current_workspace.organization_id == instance.organization_id
        ):
            user.current_workspace = None
            user.save(update_fields=["current_workspace"])
    except Exception:
        logger.exception("Error in org_membership_pre_delete signal")


@receiver(post_delete, sender="accounts.OrganizationMembership")
def org_membership_post_delete(sender, instance, **kwargs):
    """
    After deleting an org membership:
    1. Clear Redis cache (immediate session invalidation).
    2. Create audit log entry.
    """
    # 1. Clear Redis cache
    try:
        from accounts.views.workspace_management import clear_user_redis_cache

        clear_user_redis_cache(
            instance.user_id,
            organization_id=instance.organization_id,
            include_unscoped=True,
        )
    except Exception:
        logger.exception("Error clearing Redis cache in org_membership_post_delete")

    # 2. Audit log
    if not is_audit_muted() and not _organization_being_deleted(
        instance.organization_id
    ):
        try:
            actor = get_current_actor()
            if actor is not None and getattr(actor, "pk", None) == instance.user_id:
                actor = None
            log_audit(
                organization=instance.organization,
                action="member.removed",
                scope="organization",
                target_id=instance.user_id,
                changes={
                    "role": instance.role,
                    "level": instance.level,
                },
                actor=actor,
            )
        except Exception:
            logger.exception("Error creating audit log in org_membership_post_delete")


@receiver(post_delete, sender="accounts.WorkspaceMembership")
def ws_membership_post_delete(sender, instance, **kwargs):
    """
    After deleting a workspace membership, create audit log entry.
    Redis cache clearing is handled by the org membership signal
    (since ws memberships CASCADE from org memberships).
    """
    if not is_audit_muted() and not _workspace_org_being_deleted(instance):
        try:
            actor = get_current_actor()
            if actor is not None and getattr(actor, "pk", None) == instance.user_id:
                actor = None
            log_audit(
                organization=instance.workspace.organization,
                action="member.removed",
                scope="workspace",
                target_id=instance.user_id,
                changes={
                    "workspace_id": str(instance.workspace_id),
                    "role": instance.role,
                    "level": instance.level,
                },
                actor=actor,
            )
        except Exception:
            logger.exception("Error creating audit log in ws_membership_post_delete")


@receiver(pre_save, sender="accounts.Workspace")
def workspace_pre_save_audit(sender, instance, **kwargs):
    """Capture prior Workspace name/display_name/is_active before save for audit."""
    if is_audit_muted() or instance._state.adding or not instance.pk:
        return
    try:
        prev = (
            sender._base_manager.filter(pk=instance.pk)
            .values("name", "display_name", "is_active")
            .first()
        )
        instance._audit_prev_workspace_state = prev
    except Exception:
        logger.exception("Error capturing prior workspace state for audit log")


@receiver(post_save, sender="accounts.Workspace")
def workspace_post_save_audit(sender, instance, created, **kwargs):
    """Record workspace creation, rename/update, and soft-deletion audit entries."""
    if is_audit_muted():
        return
    try:
        from accounts.models.audit_log import AuditAction, AuditScope

        actor = get_current_actor() or getattr(instance, "created_by", None)
        if created:
            log_audit(
                organization=instance.organization,
                action=AuditAction.WORKSPACE_CREATED,
                scope=AuditScope.WORKSPACE,
                target_id=instance.id,
                changes={
                    "name": instance.name,
                    "display_name": instance.display_name,
                },
                actor=actor,
            )
            return

        prev = getattr(instance, "_audit_prev_workspace_state", None)
        if not prev:
            return

        if prev["is_active"] and not instance.is_active:
            log_audit(
                organization=instance.organization,
                action=AuditAction.WORKSPACE_DELETED,
                scope=AuditScope.WORKSPACE,
                target_id=instance.id,
                changes={
                    "name": instance.name,
                    "display_name": instance.display_name,
                },
                actor=get_current_actor(),
            )
        elif (
            prev["name"] != instance.name
            or prev["display_name"] != instance.display_name
        ):
            changes = {}
            if prev["name"] != instance.name:
                changes["name"] = {"old": prev["name"], "new": instance.name}
            if prev["display_name"] != instance.display_name:
                changes["display_name"] = {
                    "old": prev["display_name"],
                    "new": instance.display_name,
                }
            log_audit(
                organization=instance.organization,
                action=AuditAction.WORKSPACE_UPDATED,
                scope=AuditScope.WORKSPACE,
                target_id=instance.id,
                changes=changes,
                actor=get_current_actor(),
            )
    except Exception:
        logger.exception("Error creating audit log in workspace_post_save_audit")


def schedule_virtual_bundle_group_resync(
    org_id: Any,
    *,
    workspace_id: Any = None,
    workspace_ids: Iterable[Any] | None = None,
) -> None:
    """Schedule a post-commit gateway virtual-bundle group resync.

    Used by Workspace/WorkspaceMembership model signals as well as queryset
    ``.update()`` paths that bypass Django model signals.
    """
    if not org_id:
        return
    oid = str(org_id)
    normalized_ids: list[str] = []
    seen: set[str] = set()
    if workspace_id is not None:
        wid = str(workspace_id).strip()
        if wid and wid not in seen:
            seen.add(wid)
            normalized_ids.append(wid)
    if workspace_ids is not None:
        for raw_wid in workspace_ids:
            if raw_wid is None:
                continue
            wid = str(raw_wid).strip()
            if wid and wid not in seen:
                seen.add(wid)
                normalized_ids.append(wid)
    if not normalized_ids:
        return
    from django.db import transaction

    wids_tuple = tuple(normalized_ids)
    single_id_only = workspace_ids is None and len(wids_tuple) == 1

    def _resync() -> None:
        from agentcc.services.connector_virtual_bundles import (
            sync_virtual_bundle_group_access,
        )

        if single_id_only:
            sync_virtual_bundle_group_access(org_id=oid, workspace_id=wids_tuple[0])
        else:
            sync_virtual_bundle_group_access(org_id=oid, workspace_ids=wids_tuple)

    # robust: a failed resync is logged and the hooks registered after it still
    # run, such as the key cache refresh that follows a workspace removal.
    transaction.on_commit(_resync, robust=True)


@receiver(post_save, sender="accounts.WorkspaceMembership")
@receiver(post_delete, sender="accounts.WorkspaceMembership")
def ws_membership_virtual_bundle_group_sync(sender, instance, **kwargs):
    """Keep gateway virtual-bundle group access aligned when workspace seats change."""
    workspace_id = getattr(instance, "workspace_id", None)
    if not workspace_id:
        return
    org_id = None
    state = getattr(instance, "_state", None)
    if state is not None and "workspace" in getattr(state, "fields_cache", {}):
        org_id = getattr(state.fields_cache["workspace"], "organization_id", None)
    if org_id is None:
        from accounts.models.workspace import Workspace

        org_id = (
            Workspace.no_workspace_objects.filter(pk=workspace_id)
            .values_list("organization_id", flat=True)
            .first()
        )
    schedule_virtual_bundle_group_resync(org_id, workspace_id=workspace_id)


@receiver(post_save, sender="accounts.Workspace")
@receiver(post_delete, sender="accounts.Workspace")
def workspace_virtual_bundle_group_sync(sender, instance, **kwargs):
    """Keep gateway virtual-bundle group access aligned when a workspace changes."""
    schedule_virtual_bundle_group_resync(
        getattr(instance, "organization_id", None),
        workspace_id=getattr(instance, "pk", None),
    )
