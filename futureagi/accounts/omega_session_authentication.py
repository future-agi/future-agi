"""Who may exchange for an Omega assertion: a fresh browser session, or a person's API key.

Two credentials, never combined in one request:

- A browser access token (``Authorization: Bearer``). It must be an active ACCESS row of an
  active user whose ``interactive_auth_at`` (the last password, passkey or second-factor
  check in that session, or the password set as it began) is at most
  ``OMEGA_SESSION_MAX_AUTH_AGE_SECONDS`` old (default 12 hours). A Google, GitHub or Microsoft
  sign-in counts from the moment its callback created the row. A session with no such check
  (a refresh, an SSO sign-in, an invite accepted by an account already in use, a support
  session, a reset link) or an older one is refused ``401 omega_reauthentication_required``:
  the person signs in again. A refresh leaves the check behind on purpose: it proves that the
  browser still holds its refresh token, not that the person is there. A social sign-in has
  no refresh token, so only its age can make it too old.
- A personal API key (``X-Api-Key`` and ``X-Secret-Key``), admitted by
  ``accounts.omega_api_key``. An ``X-Organization-Id`` that is not the key's organization is
  refused ``401 exchange_refused``.

Every key attempt counts before the secret is checked, against the key it names from the
caller's source and against the key's ceiling across all sources (``omega_throttles``).
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from uuid import UUID

from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, Throttled

from accounts.authentication import APIKeyAuthentication, decrypt_message
from accounts.models import User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    OAUTH_GITHUB_ORIGIN,
    OAUTH_GOOGLE_ORIGIN,
    OAUTH_MICROSOFT_ORIGIN,
    PASSWORD_RESET_ORIGIN,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.omega_api_key import authenticate_api_key, refused
from accounts.omega_throttles import OmegaApiKeyExchangeThrottle
from tfc.routers import primary_required

SESSION = "session"
API_KEY = "api_key"
REAUTHENTICATION_REQUIRED = "omega_reauthentication_required"
MAX_AUTH_AGE_ENV = "OMEGA_SESSION_MAX_AUTH_AGE_SECONDS"
DEFAULT_MAX_AUTH_AGE_SECONDS = 12 * 60 * 60
# Sessions that are never the person's own sign-in, whatever else they carry.
_NEVER_INTERACTIVE_ORIGINS = (
    SOS_ORIGIN,
    PASSWORD_RESET_ORIGIN,
    AuthTokenOrigin.SAML.value,
)
# Rows only a state-bound, single-use OAuth callback creates. They have no refresh sibling,
# so ``created_at`` is the time of that sign-in and never moves.
_OAUTH_SIGN_IN_ORIGINS = (
    OAUTH_GOOGLE_ORIGIN,
    OAUTH_GITHUB_ORIGIN,
    OAUTH_MICROSOFT_ORIGIN,
)


def max_auth_age_seconds() -> int:
    """The oldest interactive check a browser exchange accepts, in seconds.

    A missing, malformed or non-positive value falls back to the default: a mistake in this
    setting never removes the freshness requirement.
    """
    raw = os.environ.get(MAX_AUTH_AGE_ENV, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_AUTH_AGE_SECONDS
    return value if value > 0 else DEFAULT_MAX_AUTH_AGE_SECONDS


def signed_in_at(token):
    """When the person last signed in or was checked in this session, or None.

    An OAuth sign-in is not written to ``interactive_auth_at``: that column also opens the
    step-up window, and a provider may answer from a session it already had.
    """
    if token.interactive_auth_at is not None:
        return token.interactive_auth_at
    if token.auth_origin in _OAUTH_SIGN_IN_ORIGINS:
        return token.created_at
    return None


def is_fresh(token) -> bool:
    """Whether ``token`` (an ACCESS row) was interactively checked recently enough.

    Never for a support session, a reset link or an SSO (SAML or organization-bound)
    session, whatever they carry: those are not the person's own interactive sign-in here.
    """
    if (
        token is None
        or token.auth_origin in _NEVER_INTERACTIVE_ORIGINS
        or token.scoped_organization_id is not None
    ):
        return False
    checked_at = signed_in_at(token)
    if checked_at is None:
        return False
    now = timezone.now()
    # A check dated in the future is a clock problem, never a pass.
    return bool(now - timedelta(seconds=max_auth_age_seconds()) <= checked_at <= now)


def reauthentication_required():
    return AuthenticationFailed(
        "Sign in again to use Omega.", code=REAUTHENTICATION_REQUIRED
    )


def _check_selection_headers(request):
    for header in ("X-Organization-Id", "X-Workspace-Id"):
        if header in request.headers:
            try:
                UUID(request.headers[header])
            except (ValueError, AttributeError) as exc:
                raise PermissionDenied(
                    "Invalid organization or workspace selection"
                ) from exc


class OmegaSessionAuthentication(APIKeyAuthentication):
    def authenticate(self, request):
        has_key = "X-Api-Key" in request.headers or "X-Secret-Key" in request.headers
        authorization = request.META.get("HTTP_AUTHORIZATION", "")
        if has_key and authorization:
            raise AuthenticationFailed(
                "Send a browser access token or an API key, not both"
            )
        if has_key:
            return self._authenticate_api_key(request)
        if not authorization:
            return None
        return self._authenticate_browser_token(request, authorization)

    @primary_required
    def _authenticate_browser_token(self, request, authorization):
        match = re.fullmatch(r"Bearer ([A-Za-z0-9_=-]{1,8192})", authorization)
        if not match:
            raise AuthenticationFailed("A browser access token is required")
        _check_selection_headers(request)
        try:
            decoded = decrypt_message(match.group(1))
            # A token minted for a purpose, such as a password reset link, never signs in.
            if decoded.get("purpose") is not None:
                raise AuthenticationFailed("Invalid browser access token")
            token = AuthToken.no_workspace_objects.filter(
                pk=UUID(decoded.get("id")),
                user_id=UUID(decoded.get("user_id")),
                auth_type=AuthTokenType.ACCESS.value,
                is_active=True,
                last_used_at__gte=timezone.now()
                - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES),
            ).first()
            if token is None:
                raise AuthenticationFailed("Invalid browser access token")
            user = (
                User.objects.select_related("organization")
                .filter(pk=token.user_id, is_active=True)
                .first()
            )
            if user is None:
                raise AuthenticationFailed("Invalid browser access token")
        except (TypeError, ValueError, AttributeError) as exc:
            raise AuthenticationFailed("Invalid browser access token") from exc
        if not is_fresh(token):
            raise reauthentication_required()
        # Reuse the native organization and workspace resolution with the fresh user. The
        # cached decode path is avoided: it moves last_used_at before revocation is checked.
        self._bind_user_context(user)
        self._set_workspace_context(request, user)
        request.omega_auth_method = SESSION
        request.omega_credential_id = str(token.pk)
        request.omega_browser_token_id = token.pk
        return user, match.group(1)

    def _authenticate_api_key(self, request):
        api_key = request.headers.get("X-Api-Key", "")
        secret_key = request.headers.get("X-Secret-Key", "")
        if not api_key or not secret_key:
            raise refused("An API key pair is required.")
        throttle = OmegaApiKeyExchangeThrottle()
        if not throttle.allow_request(request, None):
            raise Throttled(
                wait=throttle.wait(),
                detail=(
                    "Too many Omega key requests for this API key from this address. Try again shortly."
                    if throttle.refused_by == 0
                    else "Too many Omega key requests for this API key. Try again shortly."
                ),
            )
        _check_selection_headers(request)
        key = authenticate_api_key(api_key, secret_key)
        # A key acts in its own organization only. A different selection is refused here,
        # before the native resolution could answer it with its own 403.
        selected = request.headers.get("X-Organization-Id")
        if selected is not None and UUID(selected) != key.organization_id:
            raise refused()
        user = key.user
        request.org_api_key = key
        self._bind_user_context(user)
        self._set_workspace_context(request, user)
        request.omega_auth_method = API_KEY
        request.omega_credential_id = str(key.pk)
        request.omega_api_key_id = key.pk
        return user, None

    def _get_or_create_default_workspace(
        self, user, organization, *, locked_membership=None
    ):
        # Minting an assertion never creates or reactivates host access as a side effect.
        return None
