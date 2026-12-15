import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenType,
)
from accounts.models.user import User

logger = structlog.get_logger(__name__)


class CredentialStateChanged(ValueError):
    """The account no longer matches the caller's credential snapshot."""


def lock_current_user(user):
    current = (
        User.objects.select_for_update(no_key=True)
        .filter(pk=user.pk, is_active=True)
        .first()
    )
    if current is None or not constant_time_compare(current.password, user.password):
        raise CredentialStateChanged("Credentials changed; sign in again.")
    return current


def accept_pending_invites(user):
    """Accept every unexpired pending invite for this user.

    In the app only ``issue_tokens(..., accept_invites=True)`` calls this,
    and no sign-in path passes it: signing in, finishing 2FA or a passkey, and
    loading the organization list accept nothing. An existing account accepts
    an invite only by the POST of the link in its invite email
    (accounts.views.invite_join).
    """
    from accounts.models.organization_invite import OrganizationInvite

    pending_invites = list(OrganizationInvite.pending_for(user))
    for pending in pending_invites:
        if pending.is_expired:
            continue
        try:
            pending.accept(user)
        except ValueError:
            logger.exception(
                "invite_accept_failed",
                user_id=str(user.id),
                organization_id=str(pending.organization_id),
            )


def _mint(user, token_type, timeout, auth_origin=None):
    row = AuthToken.objects.create(
        user=user,
        auth_type=token_type.value,
        auth_origin=auth_origin,
        last_used_at=timezone.now(),
        is_active=True,
    )
    token = generate_encrypted_message({"user_id": str(user.pk), "id": str(row.pk)})
    transaction.on_commit(
        lambda: cache.set(
            f"{token_type.value}_token_{row.pk}",
            {"token": token, "user": user},
            timeout=timeout,
        ),
        robust=True,
    )
    return token


@transaction.atomic
def issue_tokens(
    user,
    *,
    accept_invites=False,
    access_cache_seconds=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
    refresh_cache_seconds=REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
):
    """Rotate refresh credentials under the same user lock as password changes.

    Every caller leaves ``accept_invites`` False: issuing tokens accepts no
    invite, which the invite link's POST alone accepts.
    """
    user = lock_current_user(user)
    if accept_invites:
        accept_pending_invites(user)
    AuthToken.objects.filter(
        user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
    ).update(is_active=False)
    return {
        "refresh": _mint(user, AuthTokenType.REFRESH, refresh_cache_seconds),
        "access": _mint(user, AuthTokenType.ACCESS, access_cache_seconds),
    }


@transaction.atomic
def issue_sos_tokens(user):
    """Issue a support pair without changing other sessions or pending invites.

    Both rows carry ``SOS_ORIGIN``, so the session is never taken for the
    user's own sign-in.
    """
    user = lock_current_user(user)
    return {
        "refresh": _mint(
            user,
            AuthTokenType.REFRESH,
            REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
            auth_origin=SOS_ORIGIN,
        ),
        "access": _mint(
            user,
            AuthTokenType.ACCESS,
            AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
            auth_origin=SOS_ORIGIN,
        ),
    }
