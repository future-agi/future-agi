"""Invalidate outstanding invite links for an account that has not joined yet."""


def invalidate_pending_invite_links(user) -> bool:
    """Make accept links minted before a change unusable.

    An accept link is bound to the password hash; resetting the unusable
    password of an invitee who has never signed in invalidates older links.
    """
    if user.has_usable_password() or user.is_active or user.last_login:
        return False
    user.set_unusable_password()
    user.save(update_fields=["password"])
    return True
