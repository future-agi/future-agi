import structlog
from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS, transaction
from django.utils import timezone

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
    AuthToken,
    AuthTokenType,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)

logger = structlog.get_logger(__name__)


def accept_pending_invites(user):
    """Accept every unexpired pending invite for this user.

    Signing in, finishing 2FA or a passkey, or loading orgs in an
    already-open session is the existing user's accept. A first
    membership in another org stays inactive until this runs.
    """
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    pending_invites = list(
        OrganizationInvite.objects.filter(
            target_email__iexact=user.email,
            status=InviteStatus.PENDING,
        )
    )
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


def _select_login_membership(user: User) -> OrganizationMembership | None:
    """Keep an active saved organization, or select the highest active role."""
    # Serialize the choice with explicit switches, which update the same row.
    user.refresh_from_db(
        fields=["config"], from_queryset=User.objects.select_for_update(no_key=True)
    )
    config = user.config or {}
    saved_id = config.get("currentOrganizationId") or config.get(
        "selected_organization_id"
    )
    memberships = (
        OrganizationMembership.no_workspace_objects.using(DEFAULT_DB_ALIAS)
        .filter(user=user, is_active=True)
        .select_related("organization")
        .order_by("created_at", "pk")
    )
    # max keeps the oldest membership when roles tie.
    membership = max(
        memberships,
        key=lambda m: (str(m.organization_id) == saved_id, m.level_or_legacy),
        default=None,
    )
    if membership is not None:
        org_id = str(membership.organization_id)
        if (
            config.get("currentOrganizationId") != org_id
            or config.get("selected_organization_id") != org_id
        ):
            user.update_config(
                currentOrganizationId=org_id, selected_organization_id=org_id
            )
    return membership


def issue_password_login_tokens(
    user: User,
) -> tuple[dict[str, str], OrganizationMembership | None]:
    """Complete password sign-in after all required factors have been verified."""
    accept_pending_invites(user)
    with cooperative_pg_response_writer(), transaction.atomic():
        membership = _select_login_membership(user)
    return _create_token_pair(user), membership


def issue_tokens(user):
    """Accept pending invites and issue a new token pair."""
    accept_pending_invites(user)
    return _create_token_pair(user)


def _create_token_pair(user):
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
