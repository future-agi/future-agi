"""Deleting an account that invited people who have not joined yet.

``invited_by`` is cleared when the inviting account is deleted. An invitee
that has never been active would then read as an activated signup (an
organization and no inviter), so those invitees are deleted with the inviter,
as they were before the link was cleared, together with the pending invites
the inviter sent them. Every other invitee stays, with the link cleared.
"""

from contextvars import ContextVar
from functools import partial

import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver

logger = structlog.get_logger(__name__)

# The accounts whose deletion is running in this context. An invitee deleted
# here is never one of them, so an account that names itself, or an account
# being deleted, as its inviter is never deleted a second time.
_accounts_being_deleted: ContextVar[frozenset] = ContextVar(
    "accounts_being_deleted", default=frozenset()
)


@receiver(pre_delete, sender="accounts.User")
def delete_invitees_still_joining(sender, instance, using=None, **kwargs):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    being_deleted = _accounts_being_deleted.get()
    if instance.pk in being_deleted:
        return
    being_deleted = being_deleted | {instance.pk}
    token = _accounts_being_deleted.set(being_deleted)
    try:
        accounts = sender._base_manager.using(using)

        def still_joining():
            # Read while invited_by still names the inviter. A deactivated
            # account is never one of them, whatever else it carries.
            return (
                accounts.filter(
                    invited_by=instance,
                    is_active=False,
                    deactivation_source__isnull=True,
                )
                .exclude(pk__in=being_deleted)
                .exclude(sender.ever_activated_q())
            )

        candidate_ids = list(
            still_joining().order_by("pk").values_list("pk", flat=True)
        )
        for invitee_id in candidate_ids:
            # Each row is locked and decided again: an accept that commits
            # after the read above keeps that account.
            locked = still_joining().select_for_update()
            invitee = locked.filter(pk=invitee_id).first()
            if invitee is None:
                continue
            pending_invites = OrganizationInvite._base_manager.using(using).filter(
                invited_by=instance,
                target_email__iexact=invitee.email,
                status=InviteStatus.PENDING,
            )
            pending_invites.delete()
            logger.info(
                "invitee_still_joining_deleted_with_inviter", user_id=str(invitee.pk)
            )
            invitee.delete(using=using)
    finally:
        _accounts_being_deleted.reset(token)


@receiver(pre_delete, sender="accounts.Organization")
def invalidate_org_cached_tokens(sender, instance, using=None, **kwargs):
    """Evict cached access tokens for users linked to a deleted organization."""
    from accounts.models.auth_token import AuthToken
    from accounts.models.user import User

    db_alias = using or "default"
    user_ids = list(
        User._base_manager.using(db_alias)
        .filter(organization_id=instance.pk)
        .values_list("id", flat=True)
    )
    if not user_ids:
        return
    token_ids = list(
        AuthToken._base_manager.using(db_alias)
        .filter(user_id__in=user_ids, is_active=True)
        .values_list("id", flat=True)
    )
    if not token_ids:
        return
    cache_keys = [f"access_token_{tid}" for tid in token_ids]
    transaction.on_commit(
        partial(cache.delete_many, cache_keys),
        using=db_alias,
    )
