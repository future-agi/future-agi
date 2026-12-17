"""Authentication for the Omega session exchange endpoint (OME-1846).

Accepts either an active FutureAGI browser access token (``Authorization: Bearer``)
or a personal/org API key pair (``X-Api-Key`` + ``X-Secret-Key``), never both.
"""

from __future__ import annotations

import hmac
import re
from datetime import timedelta
from uuid import UUID

from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, Throttled

from accounts.authentication import APIKeyAuthentication, decrypt_message
from accounts.models import OrgApiKey, User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    AuthToken,
    AuthTokenType,
)
from accounts.omega_throttles import OmegaApiKeyExchangeThrottle

SESSION = "session"
API_KEY = "api_key"
KEY_NOT_ADMITTED = "omega_key_not_admitted"
_MAX_KEY_LENGTH = 255


def _check_selection_headers(request):
    for header in ("X-Organization-Id", "X-Workspace-Id"):
        if header in request.headers:
            try:
                UUID(request.headers[header])
            except (ValueError, AttributeError) as exc:
                raise PermissionDenied(
                    "Invalid organization or workspace selection"
                ) from exc


_DISALLOWED_OMEGA_KEY_TYPES = frozenset(
    {"ingest", "platform_emit", "coding_agent", "rl_trainer"}
)


def _authenticate_org_api_key(api_key: str, secret_key: str) -> OrgApiKey:
    if "\x00" in api_key or "\x00" in secret_key:
        raise AuthenticationFailed("Invalid API key")
    key = (
        OrgApiKey.objects.select_related("organization", "workspace", "user")
        .filter(api_key=api_key, deleted=False)
        .first()
    )
    stored_secret = str(getattr(key, "secret_key", "") or "")
    matched = hmac.compare_digest(
        stored_secret.encode("utf-8"), secret_key.encode("utf-8")
    )
    if key is None or not stored_secret or not matched:
        raise AuthenticationFailed("Invalid API key")
    if not getattr(key, "enabled", True):
        raise AuthenticationFailed("API key is disabled")
    expires_at = getattr(key, "expires_at", None)
    if expires_at is not None and expires_at <= timezone.now():
        OrgApiKey.objects.filter(pk=key.pk, enabled=True).update(enabled=False)
        raise AuthenticationFailed("API key has expired")
    if getattr(key, "type", None) in _DISALLOWED_OMEGA_KEY_TYPES:
        raise AuthenticationFailed("This API key type cannot exchange Omega sessions")
    user = getattr(key, "user", None)
    if user is None or not getattr(user, "is_active", False):
        raise AuthenticationFailed("API key owner is inactive")
    return key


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

    def _authenticate_browser_token(self, request, authorization):
        match = re.fullmatch(r"Bearer ([A-Za-z0-9_=-]{1,8192})", authorization)
        if not match:
            raise AuthenticationFailed("A browser access token is required")
        _check_selection_headers(request)
        try:
            decoded = decrypt_message(match.group(1))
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
        self._bind_user_context(user)
        self._set_workspace_context(request, user)
        request.omega_auth_method = SESSION
        request.omega_credential_id = str(token.pk)
        request.omega_browser_token_id = token.pk
        return user, match.group(1)

    def _authenticate_api_key(self, request):
        api_key = request.headers.get("X-Api-Key", "")
        secret_key = request.headers.get("X-Secret-Key", "")
        if (
            not api_key
            or not secret_key
            or len(api_key) > _MAX_KEY_LENGTH
            or len(secret_key) > _MAX_KEY_LENGTH
        ):
            raise AuthenticationFailed("An API key pair is required")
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
        key = _authenticate_org_api_key(api_key, secret_key)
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
        return None
