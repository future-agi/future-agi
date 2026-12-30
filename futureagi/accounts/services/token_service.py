import uuid

import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from accounts.authentication import (
    access_token_cache_digest,
    generate_encrypted_message,
)
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    PASSWORD_RESET_ORIGIN,
    REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
    SOS_ORIGIN,
    SOS_SESSION_LIFETIME_MINUTES,
    AuthToken,
    AuthTokenType,
)
from accounts.models.user import User

logger = structlog.get_logger(__name__)


def retire_password_reset_links(user, *, using=None):
    """Retire only reset links; the caller holds the account's write lock."""
    AuthToken.objects.using(using).filter(
        user_id=user.pk,
        auth_type=AuthTokenType.ACCESS,
        auth_origin=PASSWORD_RESET_ORIGIN,
        is_active=True,
    ).update(is_active=False)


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

    Only runs when a caller explicitly opts in (``accept_invites=True``).
    Default token issuance leaves pending invites untouched so existing
    users explicitly accept via the invite-accept link.
    """
    from accounts.models.organization_invite import OrganizationInvite
    from tfc.ee_gating import FeatureUnavailable

    pending_invites = list(OrganizationInvite.pending_for(user))
    for pending in pending_invites:
        if pending.is_expired:
            continue
        try:
            pending.accept(user)
        except FeatureUnavailable:
            logger.warning(
                "invite_accept_refused_builders_limit",
                user_id=str(user.id),
                organization_id=str(pending.organization_id),
            )
        except ValueError:
            logger.exception(
                "invite_accept_failed",
                user_id=str(user.id),
                organization_id=str(pending.organization_id),
            )


def record_last_login(user, *, at=None):
    """Persist the user's most recent completed sign-in timestamp."""
    now = at or timezone.now()
    User.objects.filter(pk=user.pk).update(last_login=now)
    user.last_login = now
    return now


def invalidate_password_reset_tokens(user):
    """Deactivate all active password-reset tokens for ``user``.

    Only rows tagged with ``PASSWORD_RESET_ORIGIN`` are touched so live
    session access tokens remain active.
    """
    AuthToken.objects.filter(
        user=user,
        auth_origin=PASSWORD_RESET_ORIGIN,
        is_active=True,
    ).update(is_active=False)


def _mint_with_row(
    user,
    token_type,
    timeout,
    auth_origin=None,
    extra_claims=None,
    refresh_family=None,
    interactive_auth_at=None,
):
    row = AuthToken.objects.create(
        user=user,
        auth_type=token_type.value,
        auth_origin=auth_origin,
        refresh_family=refresh_family,
        last_used_at=timezone.now(),
        is_active=True,
        interactive_auth_at=interactive_auth_at,
    )
    payload = {"user_id": str(user.pk), "id": str(row.pk)}
    if extra_claims:
        payload.update(extra_claims)
    token = generate_encrypted_message(payload)
    transaction.on_commit(
        lambda: cache.set(
            f"{token_type.value}_token_{row.pk}",
            {"token_digest": access_token_cache_digest(token), "user": user},
            timeout=timeout,
        ),
        robust=True,
    )
    return token, row


def _mint(
    user,
    token_type,
    timeout,
    auth_origin=None,
    extra_claims=None,
    refresh_family=None,
    interactive_auth_at=None,
):
    token, _ = _mint_with_row(
        user,
        token_type,
        timeout,
        auth_origin=auth_origin,
        extra_claims=extra_claims,
        refresh_family=refresh_family,
        interactive_auth_at=interactive_auth_at,
    )
    return token


@transaction.atomic
def issue_tokens(
    user,
    *,
    accept_invites=False,
    access_cache_seconds=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
    refresh_cache_seconds=REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
    interactive=False,
):
    """Rotate refresh credentials under the same user lock as password changes.

    ``interactive`` is True only where this request itself checked or set the
    person's password, or checked a passkey or second factor: the access row
    then records that (``AuthToken.interactive_auth_at``).
    """
    user = lock_current_user(user)
    if accept_invites:
        accept_pending_invites(user)
    invalidate_password_reset_tokens(user)
    AuthToken.objects.filter(
        user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
    ).update(is_active=False)
    family = uuid.uuid4()
    refresh_token, refresh_row = _mint_with_row(
        user, AuthTokenType.REFRESH, refresh_cache_seconds, refresh_family=family
    )
    access_token = _mint(
        user,
        AuthTokenType.ACCESS,
        access_cache_seconds,
        extra_claims={"refresh_id": str(refresh_row.pk)},
        refresh_family=family,
        interactive_auth_at=timezone.now() if interactive else None,
    )
    record_last_login(user)
    return {
        "refresh": refresh_token,
        "access": access_token,
    }


@transaction.atomic
def issue_sos_access_token(user):
    """Issue a support session's access token, with no refresh token.

    The row carries ``SOS_ORIGIN``, so the session is never taken for the
    user's own sign-in, and it changes no other session or pending invite.
    ``decode_token`` refuses it ``SOS_SESSION_LIFETIME_MINUTES`` after it was
    minted; with no refresh token, nothing renews it.
    """
    user = lock_current_user(user)
    return _mint(
        user,
        AuthTokenType.ACCESS,
        SOS_SESSION_LIFETIME_MINUTES * 60,
        auth_origin=SOS_ORIGIN,
    )
