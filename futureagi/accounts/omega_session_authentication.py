"""Who may exchange for an Omega assertion: a signed-in person, or a person's API key.

Two credentials, never combined in one request:

- A browser access token (``Authorization: Bearer``) of any session Future AGI itself still
  accepts: an active ACCESS row of an active user, used within
  ``AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES``. How the person signed in (password, passkey,
  Google, GitHub, Microsoft, SAML, an accepted invite) and how long ago, or whether the token
  came from a refresh, makes no difference: Omega opens like every other page. A SAML session
  passes the same live checks as everywhere else (``accounts.saml_credential``) and stays
  bound to its organization. Two kinds of row are not the person's own sign-in and are always
  refused: a session support started (``403 support_session``; not a 401, on which the app ends
  a session that still works everywhere else) and the row behind a password reset link (a plain
  ``401``, like a revoked, expired or malformed token).
- A personal API key (``X-Api-Key`` and ``X-Secret-Key``), admitted by
  ``accounts.omega_api_key``. An ``X-Organization-Id`` that is not the key's organization is
  refused ``401 exchange_refused``.

Every key attempt counts before the secret is checked, against the key it names from the
caller's source and against the key's ceiling across all sources (``omega_throttles``).
"""

from __future__ import annotations

import re
from datetime import timedelta
from uuid import UUID

from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, Throttled

from accounts.authentication import (
    APIKeyAuthentication,
    _touch_live_token,
    decrypt_message,
    security_logger,
)
from accounts.models import User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    PASSWORD_RESET_ORIGIN,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.omega_api_key import authenticate_api_key, refused
from accounts.omega_throttles import OmegaApiKeyExchangeThrottle
from accounts.saml_credential import SamlCredentialInvalid, validate_saml_credential
from tfc.routers import primary_required

SESSION = "session"
API_KEY = "api_key"
# The code ``accounts.permissions.RequiresIndependentAuth`` gives the same session.
SUPPORT_SESSION = "support_session"


def is_own_session(token) -> bool:
    """Whether ``token`` (an ACCESS row) is the person's own sign-in, however they made it.

    Never a session support started for them, nor the row behind a password reset link.
    """
    return token is not None and token.auth_origin not in (
        SOS_ORIGIN,
        PASSWORD_RESET_ORIGIN,
    )


def read_browser_session(token_id, user_id):
    """The live access row ``token_id`` of ``user_id`` and, for SAML, its credential.

    Raises ``PermissionDenied`` for a session support started, and ``AuthenticationFailed``
    for any other row that signs nobody in now. Read from the database each time, so a
    sign-out or a revocation counts at once.
    """
    now = timezone.now()
    token = AuthToken.no_workspace_objects.filter(
        pk=token_id,
        user_id=user_id,
        user__is_active=True,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at__gte=now
        - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES),
    ).first()
    if token is None:
        raise AuthenticationFailed("Invalid browser access token")
    if token.auth_origin == SOS_ORIGIN:
        raise PermissionDenied(
            "A session started by support cannot use Omega.", code=SUPPORT_SESSION
        )
    if not is_own_session(token):
        raise AuthenticationFailed("Invalid browser access token")
    # An organization-bound row without a complete SAML binding fails these checks too.
    if (
        token.auth_origin != AuthTokenOrigin.SAML.value
        and token.scoped_organization_id is None
    ):
        return token, None
    credential = validate_saml_credential(
        {
            "id": token.pk,
            "user_id": token.user_id,
            "auth_type": token.auth_type,
            "is_active": token.is_active,
            "last_used_at": token.last_used_at,
            "scoped_organization_id": token.scoped_organization_id,
            "origin_idp_id": token.origin_idp_id,
            "origin_idp_generation": token.origin_idp_generation,
        },
        user_id,
        now=now,
        transport="http",
    )
    return token, credential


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
            token, credential = read_browser_session(
                UUID(decoded.get("id")), UUID(decoded.get("user_id"))
            )
            user = (
                User.objects.select_related("organization")
                .filter(pk=token.user_id, is_active=True)
                .first()
            )
            if user is None:
                raise AuthenticationFailed("Invalid browser access token")
        except SamlCredentialInvalid as exc:
            security_logger.warning(
                "saml_credential_denied", reason=exc.reason, transport="http"
            )
            raise
        except (TypeError, ValueError, AttributeError) as exc:
            raise AuthenticationFailed("Invalid browser access token") from exc
        # Using Omega keeps the session in use, like any other page. The cached decode path
        # is avoided: it moves last_used_at before revocation is checked.
        if not _touch_live_token(
            AuthToken.no_workspace_objects.filter(pk=token.pk, is_active=True),
            timezone.now(),
            throttle=True,
        ):
            raise AuthenticationFailed("Invalid browser access token")
        # Reuse the native organization and workspace resolution with the fresh user.
        request.auth_scope = credential
        self._bind_user_context(user, credential)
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
