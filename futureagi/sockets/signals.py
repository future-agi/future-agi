"""Close relay sockets when a membership, account or sign-in stops granting access.

Covers membership saves (deactivation and soft delete), hard deletes
(including cascades from a deleted user), account deactivation, and access
tokens turned off or deleted one at a time (for example in the Django admin).
Bulk ``QuerySet.update`` calls send no signal; their callers notify directly,
and delivery revalidation covers anything else.
"""

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from sockets.membership import close_sockets_for_membership, revalidate_user_sockets


def _touches(update_fields, *names):
    return update_fields is None or any(name in update_fields for name in names)


@receiver(
    post_save,
    sender="accounts.OrganizationMembership",
    dispatch_uid="sockets_close_on_membership_saved",
)
def close_sockets_when_membership_ends(sender, instance, created, **kwargs):
    if instance.is_active and not instance.deleted:
        return
    if created or not _touches(kwargs.get("update_fields"), "is_active", "deleted"):
        return
    close_sockets_for_membership(instance.user_id, instance.organization_id)


@receiver(
    post_delete,
    sender="accounts.OrganizationMembership",
    dispatch_uid="sockets_close_on_membership_deleted",
)
def close_sockets_when_membership_deleted(sender, instance, **kwargs):
    close_sockets_for_membership(instance.user_id, instance.organization_id)


@receiver(
    post_save,
    sender="accounts.User",
    dispatch_uid="sockets_close_on_user_deactivated",
)
def close_sockets_when_user_deactivated(sender, instance, created, **kwargs):
    if instance.is_active or created:
        return
    if not _touches(kwargs.get("update_fields"), "is_active"):
        return
    close_sockets_for_membership(instance.pk)


def _is_access_token(token) -> bool:
    from accounts.models.auth_token import AuthTokenType

    return bool(token.auth_type == AuthTokenType.ACCESS.value)


@receiver(
    post_save,
    sender="accounts.AuthToken",
    dispatch_uid="sockets_close_on_token_turned_off",
)
def close_sockets_when_token_turned_off(sender, instance, created, **kwargs):
    """Sockets opened with an access token close once it is saved inactive
    or deleted. ``AuthToken.delete()`` marks the row deleted and saves it, so
    a single delete (the admin's delete button) arrives here."""

    if created or not _is_access_token(instance):
        return
    if instance.is_active and not instance.deleted:
        return
    if not _touches(kwargs.get("update_fields"), "is_active", "deleted"):
        return
    revalidate_user_sockets(instance.user_id)


@receiver(
    post_delete,
    sender="accounts.AuthToken",
    dispatch_uid="sockets_close_on_token_deleted",
)
def close_sockets_when_token_deleted(sender, instance, **kwargs):
    """Sockets opened with an access token close once its row is removed
    (``QuerySet.delete``, for example the admin's bulk delete action).

    A removed token that was already inactive cannot hold an open socket, so
    it sends nothing; removing a user's history of tokens stays quiet.
    """

    if not instance.is_active or instance.deleted or not _is_access_token(instance):
        return
    revalidate_user_sockets(instance.user_id)
