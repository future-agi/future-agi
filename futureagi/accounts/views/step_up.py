"""Step-up re-authentication routes.

``POST /accounts/step-up/password/`` ``{"password": "..."}``
``POST /accounts/step-up/passkey/options/`` ``{}``, then
``POST /accounts/step-up/passkey/verify/`` ``{"credential": {...}, "session_id": "..."}``
``POST /accounts/step-up/sso/start/`` ``{}``: returns the IdP URL with a one-time ``state``.
``GET  /accounts/step-up/sso/callback/``: the IdP's redirect; stamps server-side and
redirects to a fixed in-app path that carries no token.
``GET  /accounts/step-up/status/``

A success stamps the request's own browser session and returns
``{"stepped_up_until": <ISO 8601>}``. A refusal is 400 with ``error_code`` one of
``step_up_invalid``, ``step_up_unavailable`` or ``step_up_rate_limited``. It is
not 401: the client treats a 401 as an expired session and would sign the
person out (or refresh and replay the wrong password) on a typo.
"""

import json
import secrets
from urllib.parse import urlencode, urlsplit

import requests
import structlog
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from drf_yasg import openapi
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RequiresIndependentAuth, RequiresUserSignIn
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    PasskeyOptionsResponseSerializer,
)
from accounts.services import step_up
from accounts.services.webauthn_service import (
    get_authentication_options,
    verify_authentication,
)
from accounts.webauthn_input import WebAuthnCredentialField
from saml2_auth.oauth_state import cookie_secure
from tfc.utils.api_contracts import validated_request

logger = structlog.get_logger(__name__)

# Where the SSO callback sends the browser back to. Fixed: nothing from the
# request chooses it, and only a status code is appended, never a token.
STEP_UP_RETURN_PATH = "/dashboard/step-up/complete"


class _ReasonSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(
        choices=step_up.REASONS,
        required=False,
        help_text="Why the person is re-proving themselves; written to the audit entry.",
    )


class StepUpPasswordRequestSerializer(_ReasonSerializer):
    password = serializers.CharField(
        max_length=1024, trim_whitespace=False, allow_blank=True
    )


class StepUpPasskeyOptionsRequestSerializer(_ReasonSerializer):
    pass


class StepUpPasskeyVerifyRequestSerializer(_ReasonSerializer):
    credential = WebAuthnCredentialField()
    session_id = serializers.CharField(max_length=64)


class StepUpSSOStartRequestSerializer(_ReasonSerializer):
    pass


class StepUpResponseSerializer(serializers.Serializer):
    stepped_up_until = serializers.DateTimeField()


class StepUpSSOStartResponseSerializer(serializers.Serializer):
    url = serializers.CharField()
    expires_in = serializers.IntegerField()


class StepUpMethodsSerializer(serializers.Serializer):
    password = serializers.BooleanField()
    passkey = serializers.BooleanField()
    sso = serializers.BooleanField()


class StepUpStatusResponseSerializer(serializers.Serializer):
    stepped_up = serializers.BooleanField()
    stepped_up_until = serializers.DateTimeField(allow_null=True)
    window_seconds = serializers.IntegerField()
    methods = StepUpMethodsSerializer()
    sign_in_provider = serializers.ChoiceField(
        choices=step_up.SIGN_IN_PROVIDERS,
        required=False,
        allow_null=True,
        help_text=(
            "The social provider this session was signed in with; null for any "
            "other sign-in."
        ),
    )


class StepUpErrorResponseSerializer(serializers.Serializer):
    error = serializers.CharField()
    error_code = serializers.ChoiceField(
        choices=[
            step_up.STEP_UP_INVALID,
            step_up.STEP_UP_UNAVAILABLE,
            step_up.STEP_UP_RATE_LIMITED,
        ]
    )


class StepUpSSOCallbackQuerySerializer(serializers.Serializer):
    code = serializers.CharField(required=False, allow_blank=True, max_length=4096)
    state = serializers.CharField(required=False, allow_blank=True, max_length=128)
    error = serializers.CharField(required=False, allow_blank=True, max_length=256)


STEP_UP_RESPONSES = {
    **ACCOUNTS_ERROR_RESPONSES,
    400: StepUpErrorResponseSerializer,
}


def _refusal(exc):
    response = Response(
        {"error": exc.message, "error_code": exc.code},
        status=status.HTTP_400_BAD_REQUEST,
    )
    response["Cache-Control"] = "no-store"
    return response


def _no_session():
    return _refusal(
        step_up.unavailable("Step-up needs your own signed-in browser session.")
    )


def _success(until):
    response = Response({"stepped_up_until": until.isoformat()})
    response["Cache-Control"] = "no-store"
    return response


class _StepUpView(APIView):
    permission_classes = [IsAuthenticated, RequiresIndependentAuth, RequiresUserSignIn]


class StepUpPasswordView(_StepUpView):
    @validated_request(
        request_serializer=StepUpPasswordRequestSerializer,
        responses={200: StepUpResponseSerializer, **STEP_UP_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        token_id = step_up.session_token_id(request)
        if token_id is None:
            return _no_session()
        user = request.user
        try:
            if not step_up.has_password(user):
                raise step_up.unavailable(
                    "This account has no password. Use another method."
                )
            # The attempt holds its slot before the password is checked; a
            # wrong password keeps it, a right one clears the count.
            step_up.reserve_attempt(user.pk)
            step_up.check_password(user, request.validated_data["password"])
        except step_up.StepUpError as exc:
            return _refusal(exc)
        until = step_up.stamp(
            token_id,
            user,
            "password",
            reason=request.validated_data.get("reason"),
        )
        return _success(until) if until else _no_session()


class StepUpPasskeyOptionsView(_StepUpView):
    @validated_request(
        request_serializer=StepUpPasskeyOptionsRequestSerializer,
        responses={200: PasskeyOptionsResponseSerializer, **STEP_UP_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        token_id = step_up.session_token_id(request)
        if token_id is None:
            return _no_session()
        try:
            step_up.check_not_rate_limited(request.user.pk)
            if not step_up.has_passkey(request.user):
                raise step_up.unavailable(
                    "This account has no passkey. Use another method."
                )
        except step_up.StepUpError as exc:
            return _refusal(exc)
        # Step-up stands alone as proof of presence, so the authenticator
        # must verify the person (PIN or biometric), as for passwordless.
        options_json, _ = get_authentication_options(
            user=request.user,
            require_user_verification=True,
            session_token_id=token_id,
        )
        response = Response(options_json)
        response["Cache-Control"] = "no-store"
        return response


class StepUpPasskeyVerifyView(_StepUpView):
    @validated_request(
        request_serializer=StepUpPasskeyVerifyRequestSerializer,
        responses={200: StepUpResponseSerializer, **STEP_UP_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        token_id = step_up.session_token_id(request)
        if token_id is None:
            return _no_session()
        user = request.user
        try:
            if not step_up.has_passkey(user):
                raise step_up.unavailable(
                    "This account has no passkey. Use another method."
                )
            step_up.reserve_attempt(user.pk)
        except step_up.StepUpError as exc:
            return _refusal(exc)

        challenge_key = (
            f"webauthn_auth_challenge:{request.validated_data['session_id']}"
        )
        raw = cache.get(challenge_key)
        # One use, whatever the outcome: only the request that actually removes
        # the challenge key may proceed with verification.
        consumed = bool(raw) and bool(cache.delete(challenge_key))
        try:
            data = json.loads(raw) if consumed else None
        except (TypeError, ValueError):
            data = None
        credential = request.validated_data["credential"]
        if isinstance(credential, str):
            try:
                credential = json.loads(credential)
            except (TypeError, ValueError):
                credential = None
        verified = False
        # The challenge must have been issued to this person and this session.
        if (
            isinstance(data, dict)
            and data.get("user_id") == str(user.pk)
            and data.get("token_id") == str(token_id)
            and isinstance(credential, dict)
        ):
            try:
                from webauthn.helpers import base64url_to_bytes

                verify_authentication(
                    credential,
                    base64url_to_bytes(data["challenge"]),
                    user=user,
                    require_user_verification=True,
                )
                verified = True
            except Exception as exc:  # noqa: BLE001 - webauthn verifier raises many types; fail closed
                logger.info("step_up_passkey_rejected", error_class=type(exc).__name__)
        if not verified:
            # The reserved slot stays counted as a failure.
            return _refusal(step_up.invalid())
        until = step_up.stamp(
            token_id,
            user,
            "passkey",
            reason=request.validated_data.get("reason"),
        )
        return _success(until) if until else _no_session()


class StepUpSSOStartView(_StepUpView):
    """Start an SSO step-up for the person's own session. Nothing is stamped
    here: the callback stamps only after the IdP proves a fresh sign-in."""

    @validated_request(
        request_serializer=StepUpSSOStartRequestSerializer,
        responses={200: StepUpSSOStartResponseSerializer, **STEP_UP_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        token_id = step_up.session_token_id(request)
        if token_id is None:
            return _no_session()
        try:
            step_up.check_not_rate_limited(request.user.pk)
            if not step_up.sso_configured():
                raise step_up.unavailable("SSO step-up is not configured here.")
        except step_up.StepUpError as exc:
            return _refusal(exc)

        binding = secrets.token_urlsafe(32)
        nonce = step_up.begin_sso(
            token_id,
            request.user,
            binding,
            reason=request.validated_data.get("reason"),
        )
        params = {
            "response_type": "code",
            "client_id": settings.AUTH0_CLIENT_ID,
            "redirect_uri": settings.STEP_UP_SSO_CALLBACK_URL,
            "scope": "openid email",
            # Ask the IdP for a fresh credential check, not a silent sign-in:
            # max_age=0 forces re-authentication and makes the ID token carry
            # auth_time, which the callback checks against the start.
            "max_age": "0",
            "login_hint": request.user.email,
            "state": nonce,
        }
        url = f"https://{settings.AUTH0_DOMAIN}/auth?" + urlencode(params)
        response = Response({"url": url, "expires_in": step_up.SSO_STATE_TTL_SECONDS})
        response["Cache-Control"] = "no-store"
        # The callback redeems the state only in the browser that started it.
        response.set_cookie(
            step_up.SSO_BINDING_COOKIE,
            binding,
            max_age=step_up.SSO_STATE_TTL_SECONDS,
            path=_binding_cookie_path(),
            secure=cookie_secure(),
            httponly=True,
            samesite="Lax",
        )
        return response


def _binding_cookie_path():
    """The callback's public path, from STEP_UP_SSO_CALLBACK_URL, so the cookie
    reaches the callback when the API is served under a path prefix."""
    path = urlsplit(settings.STEP_UP_SSO_CALLBACK_URL or "").path
    return path or reverse("step_up_sso_callback")


def _exchange_code(code):
    """The IdP's verified ID-token claims for ``code``, or None."""
    import jwt

    from saml2_auth.google_oauth import verify_google_id_token

    try:
        response = requests.post(
            f"https://{settings.AUTH0_DOMAIN}/token",
            json={
                "grant_type": "authorization_code",
                "client_id": settings.AUTH0_CLIENT_ID,
                "client_secret": settings.AUTH0_CLIENT_SECRET,
                "code": code,
                "audience": settings.AUTH0_CLIENT_ID,
                "redirect_uri": settings.STEP_UP_SSO_CALLBACK_URL,
            },
            timeout=10,
        )
    except requests.RequestException as exc:
        logger.warning("step_up_sso_exchange_failed", error_class=type(exc).__name__)
        return None
    if response.status_code != 200:
        logger.warning("step_up_sso_exchange_refused", status_code=response.status_code)
        return None
    try:
        tokens = response.json()
    except ValueError:
        return None
    id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
    if not id_token:
        return None
    try:
        return verify_google_id_token(
            id_token, settings.AUTH0_CLIENT_ID, tokens.get("access_token")
        )
    except (
        jwt.InvalidTokenError,
        requests.RequestException,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:  # a key fetch or claim failure is a refusal, never a 500
        logger.warning("step_up_sso_identity_rejected", error_class=type(exc).__name__)
        return None


def _return_redirect(outcome, code=None):
    params = {"status": outcome}
    if code:
        params["code"] = code
    base = getattr(settings, "FRONTEND_BASE_URL", "") or getattr(
        settings, "APP_BASE_URL", ""
    )
    response = HttpResponseRedirect(f"{base}{STEP_UP_RETURN_PATH}?{urlencode(params)}")
    response["Cache-Control"] = "no-store"
    response.delete_cookie(step_up.SSO_BINDING_COOKIE, path=_binding_cookie_path())
    return response


class StepUpSSOCallbackView(APIView):
    """The IdP redirect. It carries no bearer, so it is authenticated by the
    one-time state plus the starting browser's binding cookie."""

    permission_classes = (AllowAny,)
    authentication_classes = []

    @validated_request(
        query_serializer=StepUpSSOCallbackQuerySerializer,
        responses={
            302: openapi.Response(
                description="Redirects to the fixed in-app step-up page."
            ),
            400: StepUpErrorResponseSerializer,
        },
    )
    def get(self, request):
        data = request.validated_query_data
        row = step_up.consume_sso_state(
            data.get("state"), request.COOKIES.get(step_up.SSO_BINDING_COOKIE)
        )
        if row is None:
            return _return_redirect("failed", step_up.STEP_UP_INVALID)
        code = data.get("code")
        try:
            step_up.check_not_rate_limited(row.user_id)
        except step_up.StepUpError as exc:
            return _return_redirect("failed", exc.code)
        claims = _exchange_code(code) if code and not data.get("error") else None
        until = step_up.complete_sso(row, claims) if claims else None
        if until is None:
            step_up.record_failure(row.user_id)
            return _return_redirect("failed", step_up.STEP_UP_INVALID)
        return _return_redirect("verified")


class StepUpStatusView(_StepUpView):
    @validated_request(
        responses={200: StepUpStatusResponseSerializer, **STEP_UP_RESPONSES},
    )
    def get(self, request):
        token_id = step_up.session_token_id(request)
        if token_id is None:
            return _no_session()
        until = step_up.stepped_up_until(token_id, request.user.pk)
        response = Response(
            {
                "stepped_up": until is not None and until > timezone.now(),
                "stepped_up_until": until.isoformat() if until else None,
                "window_seconds": step_up.window_seconds(),
                "methods": step_up.available_methods(request.user),
                "sign_in_provider": step_up.sign_in_provider(token_id, request.user.pk),
            }
        )
        response["Cache-Control"] = "no-store"
        return response
