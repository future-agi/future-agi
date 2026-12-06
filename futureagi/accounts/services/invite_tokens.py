"""Invalidate outstanding invite links for an account that has not joined yet."""

from django.db import transaction


def invalidate_pending_invite_links(user, organization) -> bool:
    """Make accept links minted before a change in ``organization`` unusable.

    An accept link (``default_token_generator``) is bound to the account's
    password hash, ``last_login`` and email. Every invite route gives a new
    invitee a generated password, so this resets that hash to a new unusable
    one; ``accept_invitation_mail`` sets the password the invitee chooses, so
    a link minted after this call (a resend) still works.

    Only an invitee still waiting on the accept is changed: inactive, never
    signed in, never active, with a pending invite in ``organization``. An
    account that has signed in keeps its password. An account whose own
    organization is another one only ever accepts the invite there, so a
    change in ``organization`` leaves it alone. An account with no
    organization of its own (an invitee created from an address alone, or a
    signup awaiting its activation) is reset only for a pending invite in
    ``organization``; its organization is left as it is, so it is never taken
    for a turned-off account. The row is read again under a lock, so a
    concurrent accept is seen.
    Returns whether the links were reset.
    """
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    with transaction.atomic():
        current = (
            type(user)
            .objects.select_for_update(no_key=True)
            .filter(pk=user.pk)
            .first()
        )
        if current is None:
            return False
        if (
            current.is_active
            or current.last_login is not None
            or current.organization_id not in (None, organization.id)
            or current.ever_activated
        ):
            return False
        if not OrganizationInvite.objects.filter(
            organization_id=organization.id,
            target_email__iexact=current.email,
            status=InviteStatus.PENDING,
        ).exists():
            return False
        current.set_unusable_password()
        current.save(update_fields=["password"])
    user.password = current.password
    return True
