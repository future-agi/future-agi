import structlog
from django.core.cache import cache
from django.utils import timezone

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
    AuthToken,
    AuthTokenType,
)

logger = structlog.get_logger(__name__)


def accept_pending_invites(user, *, idp_verified_email=None, organization=None):
    """Accept the unexpired pending invites a sign-in shows the mailbox for.

    A sign-in is the existing user's accept only when it shows that its
    holder holds the invited address (``sign_in_proves_mailbox``): an
    identity provider asserted, for this request, that the address is
    verified (``idp_verified_email``: a Google, GitHub or SAML sign-in that
    asserts it), and it equals the invite's address (``_same_address``).
    The assertion is used here and never stored. A password sign-in,
    finishing 2FA or a passkey, a Microsoft sign-in, or loading orgs in an
    already-open session passes none and accepts nothing: the invite stays
    pending, and the invitee accepts through the link mailed to the address.
    A first membership in another org stays inactive until then. A Google,
    GitHub or SAML sign-in accepts nothing either while the account has a
    second factor enrolled, as none asks for it (``session_may_accept_invite``).

    The invites are those to the account's address, one per organization at
    most (``pending_invites_for_address``): the exact address first, a
    different case of it only when both are ASCII, and none where more than
    one would match. ``organization``, when given, limits them to that
    organization's: a SAML provider speaks for the organization whose admin
    configured it, and for no other.

    An account created for an invite (``created_for_invite``) accepts here
    only the invites of the organization whose invite created it
    (``sign_in_accepts_invite_of``). Its password may have been set through
    that organization's bound link by someone who does not hold the address,
    so another organization's invite stays pending until accepted through
    its own bound link, which is sent to the address
    (``deliver_address_invite``, ``send_invite_email``).

    An invite that may not bring back a member removed from its organization
    (``InviteReadmitRefused``) is not accepted. For an invite that had no
    stored answer, the answer is stored (decided once, then stamped); when a
    row waiting on it is one nothing shows was ever a member's, the invite is
    cancelled with it and the row kept. The next sign-in reads the same
    answer, or finds no invite to accept.
    """
    from accounts.models.organization_invite import InviteReadmitRefused
    from accounts.utils import (
        pending_invites_for_address,
        sign_in_accepts_invite_of,
        sign_in_proves_mailbox,
    )

    # An identity provider's sign-in is one step: with a factor enrolled, the
    # invite waits for an accept after it (``session_may_accept_invite``).
    if idp_verified_email and user.has_2fa_enabled:
        return

    pending_invites = pending_invites_for_address(user.email, organization=organization)
    for pending in pending_invites:
        if pending.is_expired:
            continue
        # Mailbox proof: the sign-in is the accept only for a verified email
        # equal to the address invited; otherwise the invite stays pending.
        if not sign_in_proves_mailbox(
            user, pending, idp_verified_email=idp_verified_email
        ):
            continue
        if not sign_in_accepts_invite_of(user, pending.organization_id):
            continue
        try:
            pending.accept(user)
        except InviteReadmitRefused:
            # Its answer stored, and the invite pending or cancelled: the
            # same answer at the next sign-in, so no traceback each time.
            logger.info(
                "invite_readmit_refused",
                user_id=str(user.id),
                organization_id=str(pending.organization_id),
            )
        except ValueError:
            logger.exception(
                "invite_accept_failed",
                user_id=str(user.id),
                organization_id=str(pending.organization_id),
            )


def issue_tokens(user, *, auth_origin=None):
    """Create access + refresh tokens for the user.
    Extracted from CustomTokenObtainPairView.post().
    Returns: {'access': encrypted_token, 'refresh': encrypted_token}

    ``auth_origin`` (an ``AUTH_ORIGIN_*`` value) records how the session
    started, on both tokens; None for a way in other than the login view.
    """
    accept_pending_invites(user)
    # Deactivate all previous refresh tokens for this user
    AuthToken.objects.filter(
        user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
    ).update(is_active=False)

    # Create new refresh token
    refresh_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.REFRESH.value,
        last_used_at=timezone.now(),
        is_active=True,
        auth_origin=auth_origin,
    )
    refresh_token_encrypted = generate_encrypted_message(
        {"user_id": str(user.id), "id": str(refresh_token.id)}
    )
    cache.set(
        f"refresh_token_{str(refresh_token.id)}",
        {"token": refresh_token_encrypted, "user": user},
        timeout=7 * 24 * 60 * 60,  # 7 days in seconds
    )

    # Create new access token
    access_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        last_used_at=timezone.now(),
        is_active=True,
        auth_origin=auth_origin,
    )
    access_token_encrypted = generate_encrypted_message(
        {"user_id": str(user.id), "id": str(access_token.id)}
    )
    cache.set(
        f"access_token_{str(access_token.id)}",
        {"token": access_token_encrypted, "user": user},
        timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
    )

    return {
        "access": access_token_encrypted,
        "refresh": refresh_token_encrypted,
    }


def session_origin(request):
    """How the request's session started (``auth_origin``), or None.

    Only a person's signed-in session has one (``is_browser_session``): the
    origin stored on the access token the request authenticated with. An API
    key, a forced login or a token with no stored origin gives None.
    """
    from rest_framework.exceptions import AuthenticationFailed

    from accounts.authentication import decrypt_message, is_browser_session

    if not is_browser_session(request):
        return None
    try:
        token_id = decrypt_message(request.auth).get("id")
    except AuthenticationFailed:
        # decrypt_message turns every decrypt or parse failure into this.
        return None
    if not token_id:
        return None
    return (
        AuthToken.objects.filter(
            id=token_id,
            user_id=request.user.id,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )
        .values_list("auth_origin", flat=True)
        .first()
    )


def issue_sos_tokens(user):
    """Create access + refresh tokens for an SOS (support impersonation) session.

    Unlike issue_tokens(), this does NOT deactivate the user's existing refresh
    tokens — impersonating a user must not log them out of their own session.
    Returns: {'access': encrypted_token, 'refresh': encrypted_token}
    """
    refresh_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.REFRESH.value,
        last_used_at=timezone.now(),
        is_active=True,
    )
    refresh_token_encrypted = generate_encrypted_message(
        {"user_id": str(user.id), "id": str(refresh_token.id)}
    )
    cache.set(
        f"refresh_token_{str(refresh_token.id)}",
        {"token": refresh_token_encrypted, "user": user},
        timeout=REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
    )

    access_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        last_used_at=timezone.now(),
        is_active=True,
    )
    access_token_encrypted = generate_encrypted_message(
        {"user_id": str(user.id), "id": str(access_token.id)}
    )
    cache.set(
        f"access_token_{str(access_token.id)}",
        {"token": access_token_encrypted, "user": user},
        timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
    )

    return {
        "access": access_token_encrypted,
        "refresh": refresh_token_encrypted,
    }
