"""Deleting an account that invited people who have not joined yet.

``invited_by`` is cleared when the inviting account is deleted. An invitee
that has never been active would then read as an activated signup (an
organization and no inviter), so those invitees are deleted with the inviter,
as they were before the link was cleared, together with the pending invites
the inviter sent them. Every other invitee stays, with the link cleared.
"""

import structlog
from django.db.models.signals import pre_delete
from django.dispatch import receiver

logger = structlog.get_logger(__name__)


@receiver(pre_delete, sender="accounts.User")
def delete_invitees_still_joining(sender, instance, **kwargs):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    # Read while invited_by still names the inviter. A deactivated account is
    # never one of them, whatever else it carries.
    still_joining = sender._base_manager.filter(
        invited_by=instance,
        is_active=False,
        deactivation_source__isnull=True,
    ).exclude(sender.ever_activated_q())
    for invitee in still_joining:
        OrganizationInvite._base_manager.filter(
            invited_by=instance,
            target_email__iexact=invitee.email,
            status=InviteStatus.PENDING,
        ).delete()
        logger.info(
            "invitee_still_joining_deleted_with_inviter", user_id=str(invitee.pk)
        )
        invitee.delete()
