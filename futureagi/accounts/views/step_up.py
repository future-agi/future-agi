"""Step-up: re-check the signed-in person's credential and stamp THEIR current session.

`POST /accounts/step-up/password/` `{"password": "..."}`
`POST /accounts/step-up/passkey/options/` `{}` then `POST /accounts/step-up/passkey/`
`{"credential": {...}, "session_id": "..."}`

Each success sets `AuthToken.interactive_auth_at` on the session named by the request's own
browser access token (the host assertion's `sid`) to the server clock, and only that session. No
client value is read as a time. An API key, a refresh token or another person's token never
reaches it.

`POST /accounts/step-up/sso/` `{"provider": "google"}` starts an SSO step-up: it records the start on
the session and returns Google's URL with prompt=login and max_age=0. Google's callback
(saml2_auth Auth0CallbackView) stamps that session only for an IdP `auth_time` at or after the
start. GitHub and Microsoft send no `auth_time` the callback can check, so their step-up is
refused rather than trusted. Every endpoint takes an optional closed-choice `reason`, written
to the audit entry.
"""

import json
import re
import secrets
from urllib.parse import urlencode

import structlog
from django.contrib.auth.hashers import check_password
from django.core.cache import cache
from django.urls import reverse
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, Throttled
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import allows_no_workspace, decrypt_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.permissions import RequiresIndependentAuth
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    PasskeyOptionsResponseSerializer,
)
from accounts.services.step_up import (
    REASONS,
    SSO_BINDING_COOKIE,
    SSO_PENDING_TTL_SECONDS,
    SSO_PROVIDERS,
    auth_time_of,
    begin_sso,
    record_step_up,
    stamp_interactive,
)
from accounts.services.webauthn_service import (
    get_authentication_options,
    verify_authentication,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 600


class _ReasonSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(
        choices=REASONS,
        required=False,
        help_text="Why the person is re-proving themselves; written to the audit entry.",
    )


class StepUpPasswordRequestSerializer(_ReasonSerializer):
    password = serializers.CharField(max_length=1024, trim_whitespace=False)


class StepUpPasskeyOptionsRequestSerializer(_ReasonSerializer):
    pass


class StepUpPasskeyRequestSerializer(_ReasonSerializer):
    credential = serializers.JSONField()
    session_id = serializers.CharField(max_length=64)


class StepUpSSORequestSerializer(_ReasonSerializer):
    provider = serializers.CharField(max_length=32)


class StepUpSSOResponseSerializer(serializers.Serializer):
    url = serializers.CharField()


class StepUpResponseSerializer(serializers.Serializer):
    auth_time = serializers.IntegerField()


def _current_session_token_id(request):
    """The id of the browser ACCESS token this request carries, or AuthenticationFailed."""
    match = re.fullmatch(
        r"Bearer ([A-Za-z0-9_=-]{1,8192})", request.META.get("HTTP_AUTHORIZATION", "")
    )
    if not match:
        raise AuthenticationFailed("A browser session is required")
    try:
        token_id = decrypt_message(match.group(1)).get("id")
    except Exception as exc:  # any undecodable bearer is not a session
        raise AuthenticationFailed("A browser session is required") from exc
    if (
        not token_id
        or not AuthToken.no_workspace_objects.filter(
            pk=token_id,
            user=request.user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        ).exists()
    ):
        raise AuthenticationFailed("A browser session is required")
    return token_id


def _failures_key(user_id):
    return f"step_up_failures:{user_id}"


def _check_not_locked(user_id):
    if cache.get(_failures_key(user_id), 0) >= MAX_FAILURES:
        raise Throttled(wait=FAILURE_WINDOW_SECONDS)


def _record_failure(user_id):
    key = _failures_key(user_id)
    try:
        cache.add(key, 0, FAILURE_WINDOW_SECONDS)
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, FAILURE_WINDOW_SECONDS)


def _stamped(request, token_id, method):
    cache.delete(_failures_key(request.user.pk))
    stamp_interactive(token_id, request.user.pk)
    record_step_up(request.user, token_id, method, request.validated_data.get("reason"))
    token = AuthToken.no_workspace_objects.get(pk=token_id)
    response = Response({"auth_time": auth_time_of(token)})
    response["Cache-Control"] = "no-store"
    return response


class StepUpPasswordView(APIView):
    permission_classes = [IsAuthenticated, RequiresIndependentAuth]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=StepUpPasswordRequestSerializer,
        responses={200: StepUpResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    def post(self, request):
        token_id = _current_session_token_id(request)
        _check_not_locked(request.user.pk)
        password = request.validated_data["password"]
        if (
            not password
            or not request.user.has_usable_password()
            or not check_password(password, request.user.password)
        ):
            _record_failure(request.user.pk)
            return self._gm.bad_request(
                {"error": "Invalid credentials", "error_code": "STEP_UP_INVALID"}
            )
        return _stamped(request, token_id, "password")


class StepUpPasskeyOptionsView(APIView):
    permission_classes = [IsAuthenticated, RequiresIndependentAuth]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=StepUpPasskeyOptionsRequestSerializer,
        responses={200: PasskeyOptionsResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    def post(self, request):
        _current_session_token_id(request)
        _check_not_locked(request.user.pk)
        options_json, _ = get_authentication_options(user=request.user)
        return Response(options_json)


class StepUpPasskeyView(APIView):
    permission_classes = [IsAuthenticated, RequiresIndependentAuth]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=StepUpPasskeyRequestSerializer,
        responses={200: StepUpResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    def post(self, request):
        token_id = _current_session_token_id(request)
        _check_not_locked(request.user.pk)
        credential = request.validated_data["credential"]
        if isinstance(credential, str):
            try:
                credential = json.loads(credential)
            except (TypeError, ValueError):
                return self._gm.bad_request("Invalid credential data.")
        challenge_key = (
            f"webauthn_auth_challenge:{request.validated_data['session_id']}"
        )
        raw = cache.get(challenge_key)
        try:
            data = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            data = None
        # One use, and only for the person who asked for it.
        cache.delete(challenge_key)
        if not data or data.get("user_id") != str(request.user.pk):
            _record_failure(request.user.pk)
            return self._gm.bad_request(
                {"error": "Invalid credentials", "error_code": "STEP_UP_INVALID"}
            )
        try:
            from webauthn.helpers import base64url_to_bytes

            verify_authentication(
                credential,
                base64url_to_bytes(data["challenge"]),
                user=request.user,
            )
        except Exception:
            _record_failure(request.user.pk)
            return self._gm.bad_request(
                {"error": "Invalid credentials", "error_code": "STEP_UP_INVALID"}
            )
        return _stamped(request, token_id, "passkey")


class StepUpSSOView(APIView):
    """Start an SSO step-up for the person's own session. Nothing is stamped here: the start
    time is recorded on the session and Google is asked for a fresh sign-in."""

    permission_classes = [IsAuthenticated, RequiresIndependentAuth]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=StepUpSSORequestSerializer,
        responses={200: StepUpSSOResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    def post(self, request):
        token_id = _current_session_token_id(request)
        provider = request.validated_data["provider"]
        if provider not in SSO_PROVIDERS:
            # GitHub and Microsoft send no auth_time the callback can check, and Microsoft
            # does not read state back: fail closed rather than trust a silent sign-in.
            return self._gm.bad_request(
                {
                    "error": "This sign-in provider cannot re-check you.",
                    "error_code": "STEP_UP_UNSUPPORTED",
                }
            )
        # The browser that starts holds the binding; the callback redeems the state only for it.
        binding = secrets.token_urlsafe(32)
        state = begin_sso(
            token_id,
            request.user,
            provider,
            request.validated_data.get("reason"),
            binding=binding,
        )
        if state is None:
            raise AuthenticationFailed("A browser session is required")
        from saml2_auth import views as saml_views

        params = {
            "response_type": "code",
            "client_id": saml_views.AUTH0_CLIENT_ID,
            "redirect_uri": saml_views.AUTH0_CALLBACK_URL,
            "scope": "openid profile email",
            "prompt": "login",
            "max_age": "0",
            "login_hint": request.user.email,
            "state": state,
        }
        url = f"https://{saml_views.AUTH0_DOMAIN}/auth?" + urlencode(params)
        response = Response({"url": url})
        response["Cache-Control"] = "no-store"
        response.set_cookie(
            SSO_BINDING_COOKIE,
            binding,
            max_age=SSO_PENDING_TTL_SECONDS,
            path=reverse("auth0_callback"),
            secure=True,
            httponly=True,
            samesite="Lax",
        )
        return response
