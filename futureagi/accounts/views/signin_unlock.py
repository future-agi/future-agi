"""Redeem the one-time link emailed to the owner of a temporarily blocked account.

The app's ``/auth/jwt/unlock-account`` page posts the token of the link here
once its reader selects Unlock. Opening the link spends nothing: only this POST
does. The peer that redeems it may then sign in once
(``accounts.services.signin_unlock``), while the account-wide block keeps
applying to every other peer.

The answer never names the account. A success is a fixed body, and an unknown,
used, expired or malformed token is one refusal that does not say which it was.
"""

import structlog
from rest_framework import status
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import ParseError, UnsupportedMediaType
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.views import APIView

from accounts.authentication import (
    INFRASTRUCTURE_ERRORS,
    login_service_unavailable_result,
)
from accounts.services.signin_unlock import consume_signin_unlock_token
from tfc.utils.client_ip import get_auth_peer
from tfc.utils.drf_hardening import SafeJSONParser
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

UNLOCKED_MESSAGE = "Sign-in is unlocked."
REFUSED_MESSAGE = "This unlock link is invalid, already used or expired."


class SigninUnlockRedeemView(APIView):
    """POST ``{"token": ...}`` from the app's unlock page."""

    # The token is the credential: no cookie or bearer may stand in for it, and
    # a stale Authorization header must not turn a redeem into a 401.
    authentication_classes: list[type[BaseAuthentication]] = []
    permission_classes: list[type[BasePermission]] = [AllowAny]
    parser_classes = [SafeJSONParser]
    # Only the app's own page posts here; kept out of the public schema.
    swagger_schema = None
    _gm = GeneralMethods()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def handle_exception(self, exc):
        if isinstance(exc, (ParseError, UnsupportedMediaType)):
            return self._refused()
        return super().handle_exception(exc)

    def _refused(self):
        return self._gm.bad_request(REFUSED_MESSAGE)

    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        token = data.get("token")
        # Tokens are URL-safe ASCII; other text cannot name one.
        if not isinstance(token, str) or not token.isascii():
            return self._refused()
        try:
            redeemed, _ = consume_signin_unlock_token(
                token,
                # The peer the sign-in view reads, so the pass granted here is
                # the one that peer's next sign-in finds.
                client_ip=get_auth_peer(request),
                keep_account_block=True,
            )
        except INFRASTRUCTURE_ERRORS as exc:
            logger.warning(
                "signin_unlock_redeem_unavailable", error_type=type(exc).__name__
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                login_service_unavailable_result(),
            )
        if not redeemed:
            return self._refused()
        return self._gm.success_response({"message": UNLOCKED_MESSAGE})
