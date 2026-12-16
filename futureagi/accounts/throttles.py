"""Rate limits for the access-token refresh endpoint."""

import uuid
from collections.abc import Mapping
from typing import Any

from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from rest_framework.throttling import BaseThrottle, SimpleRateThrottle
from rest_framework.views import APIView

from accounts.authentication import decrypt_message
from accounts.middleware.refresh_cookie import cookie_refresh_token
from accounts.models.auth_token import AuthToken, AuthTokenType

DEFAULT_TOKEN_REFRESH_THROTTLE_RATE = "20/min"
DEFAULT_TOKEN_REFRESH_USER_THROTTLE_RATE = "60/min"


def refresh_token_claims(request: Request) -> dict[str, Any] | None:
    """Return the decrypted claims of the submitted refresh token.

    Returns None when the body has no usable refresh value or it does not
    decrypt, so the view's own validation answers the request.
    """
    data = getattr(request, "data", None)
    if not isinstance(data, Mapping):
        return None
    # The web app's refresh token comes from its cookie instead of the body.
    value = data.get("refresh") or cookie_refresh_token(request)
    # Same types the request serializer's CharField accepts; anything else
    # is answered by the view's 400.
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    encrypted = str(value).strip()
    if not encrypted:
        return None
    try:
        return decrypt_message(encrypted)
    except AuthenticationFailed:
        return None


def is_active_refresh_token(claims: Mapping[str, Any]) -> bool:
    """Return True when the claims name an active refresh token of their user.

    Retired refresh tokens and access tokens share the claim shape, so they
    must not count toward a user's shared refresh budget.
    """
    try:
        token_id = uuid.UUID(str(claims.get("id")))
        user_id = uuid.UUID(str(claims.get("user_id")))
    except ValueError:
        return False
    return AuthToken.objects.filter(
        id=token_id,
        user_id=user_id,
        auth_type=AuthTokenType.REFRESH.value,
        is_active=True,
    ).exists()


class RefreshTokenClaimThrottle(SimpleRateThrottle):
    """Count refresh requests per claim of the decrypted refresh token."""

    claim: str = ""
    rate_setting: str = ""
    default_rate: str = ""
    requires_active_refresh_token: bool = False

    def get_rate(self) -> str | None:
        rate: str | None = getattr(settings, self.rate_setting, self.default_rate)
        return rate

    def get_cache_key(self, request: Request, view: object) -> str | None:
        claims = refresh_token_claims(request)
        if not claims:
            return None
        value = claims.get(self.claim)
        ident = str(value).strip() if value is not None else ""
        if not ident:
            return None
        if self.requires_active_refresh_token and not is_active_refresh_token(claims):
            return None
        return self.cache_format % {"scope": self.scope, "ident": ident}


class TokenRefreshThrottle(RefreshTokenClaimThrottle):
    """Limit refreshes made with one refresh token."""

    scope = "token_refresh"
    claim = "id"
    rate_setting = "TOKEN_REFRESH_THROTTLE_RATE"
    default_rate = DEFAULT_TOKEN_REFRESH_THROTTLE_RATE


class TokenRefreshUserThrottle(RefreshTokenClaimThrottle):
    """Limit refreshes across all refresh tokens of one user."""

    scope = "token_refresh_user"
    claim = "user_id"
    rate_setting = "TOKEN_REFRESH_USER_THROTTLE_RATE"
    default_rate = DEFAULT_TOKEN_REFRESH_USER_THROTTLE_RATE
    requires_active_refresh_token = True


class TokenRefreshRateThrottle(BaseThrottle):
    """Apply the per-token limit, then the per-user limit, to one refresh.

    DRF asks every throttle listed on a view and each one records the
    request it admits, so listing both limits there would let requests the
    per-token limit refuses still use up the user's shared budget. Here a
    limit is only checked, and only records the request, once every earlier
    limit has admitted it. The wait comes from the limit that refused.

    Cache errors are not caught here: the API exception handler answers a
    cache outage with 503, so refreshes fail closed while the limits cannot
    be read.
    """

    throttle_classes: tuple[type[RefreshTokenClaimThrottle], ...] = (
        TokenRefreshThrottle,
        TokenRefreshUserThrottle,
    )

    def __init__(self) -> None:
        self._wait: float | None = None

    def allow_request(self, request: Request, view: APIView) -> bool:
        for throttle_class in self.throttle_classes:
            throttle = throttle_class()
            if not throttle.allow_request(request, view):
                self._wait = throttle.wait()
                return False
        self._wait = None
        return True

    def wait(self) -> float | None:
        return self._wait
