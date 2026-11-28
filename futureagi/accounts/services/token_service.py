import structlog
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.authentication import APIKeyAuthentication, generate_encrypted_message
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
    AuthToken,
    AuthTokenType,
)
from accounts.models.workspace import Workspace

logger = structlog.get_logger(__name__)

_SESSION_ORG = object()


def _login_workspace_id(user, org):
    """Validate the saved selection without provisioning a fallback workspace."""
    if not org or not isinstance(user.config, dict):
        return None
    preferences = user.config.get("orgWorkspaceMap")
    if not isinstance(preferences, dict):
        return None
    selected = preferences.get(str(org.id))
    if not isinstance(selected, str) or not selected:
        return None
    try:
        workspace = Workspace.objects.get(pk=selected, organization=org, is_active=True)
    except (ValidationError, Workspace.DoesNotExist):
        return None
    return workspace.id if user.can_access_workspace(workspace) else None


def identify_login_user(user, *, org=_SESSION_ORG):
    """Identify at interactive token issue, never at refresh or impersonation."""
    try:
        from analytics.posthog_util import IDENTITY_CACHE_TIMEOUT, posthog_tracker

        if not posthog_tracker.is_enabled:
            return
        key = f"posthog:identified:{user.id}"
        if not cache.add(key, True, timeout=IDENTITY_CACHE_TIMEOUT):
            # A snapshot installed after the profile update may now verify this pair.
            posthog_tracker.alias_legacy_email(user)
            return
        identified = False
        try:
            if org is _SESSION_ORG:
                org = APIKeyAuthentication.resolve_session_organization(user)
            identified = posthog_tracker.identify_user(
                user, org=org, workspace_id=_login_workspace_id(user, org)
            )
        finally:
            if not identified:
                cache.delete(key)  # Retry synchronous failures at the next login.
    except Exception:
        logger.warning("posthog_login_identification_failed", exc_info=True)


def issue_login_access_token(user, *, org=_SESSION_ORG):
    """Mint the interactive access token shared by password and OAuth logins."""
    access_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        last_used_at=timezone.now(),
        is_active=True,
    )
    encrypted = generate_encrypted_message(
        {"user_id": str(user.id), "id": str(access_token.id)}
    )
    cache.set(
        f"access_token_{access_token.id}",
        {"token": encrypted, "user": user},
        timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
    )
    identify_login_user(user, org=org)
    return encrypted


def issue_tokens(user, *, org=_SESSION_ORG):
    """Create access + refresh tokens for the user."""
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

    return {
        "access": issue_login_access_token(user, org=org),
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
