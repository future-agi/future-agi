"""Redeem a one-time sign-in handoff code for the session it carries (CR-07).

The app posts the code it was redirected with; the tokens come back only in
this response body, which is never cached and never sent as a referrer. Only
the app's own origin may redeem, and every failure (spent, expired, unknown or
wrong-kind code, wrong or missing Origin, malformed body) is one categorical
400 that does not say which check failed.

An OAuth, SAML or AWS Marketplace code is redeemed only by the browser it was
issued to: its issuing response set a binder cookie, and a redeem without that
cookie, or with another one, is the same refusal. Over HTTPS the cookie is
named __Host-fai_handoff_b_<label> (Secure, Path=/, no Domain) and is read from
the raw Cookie header by that exact name, so a same-named cookie without the
prefix, which a sibling subdomain could set, is not a binder.
"""

from typing import cast
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.http import HttpRequest
from rest_framework import serializers
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import (
    AuthenticationFailed,
    ParseError,
    UnsupportedMediaType,
)
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import decode_token, decrypt_message
from accounts.services.handoff_exchange import (
    BINDER_COOKIE_PATH,
    HANDOFF_CODE_TTL_SECONDS,
    KIND_WS,
    LOGIN_HANDOFF_KINDS,
    HandoffPayload,
    HandoffRefused,
    binder_cookie_name,
    binder_cookie_secure,
    issue,
    redeem,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.drf_hardening import SafeJSONParser as JSONParser

logger = structlog.get_logger(__name__)

HANDOFF_REFUSED_STATUS = 400
HANDOFF_REFUSED_BODY = {
    "error": "handoff_refused",
    "message": "This sign-in link is invalid, already used or expired.",
}


class HandoffRedeemRequestSerializer(serializers.Serializer):
    code = serializers.CharField()
    kind = serializers.ChoiceField(choices=sorted(LOGIN_HANDOFF_KINDS))


class HandoffRedeemResponseSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField(allow_null=True)


class HandoffRefusedResponseSerializer(serializers.Serializer):
    error = serializers.CharField()
    message = serializers.CharField()


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1"})
_SELF_HOSTED_PROXY_PORTS = frozenset({3080})


def _normalize_origin(raw):
    """Return normalized ``scheme://host[:port]`` or None for malformed inputs."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    parts = urlsplit(text)
    if (
        parts.scheme not in ("http", "https")
        or not parts.netloc
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def _app_origin():
    """scheme://host[:port] of the configured app, or None when unset."""
    base = getattr(settings, "APP_BASE_URL", "") or ""
    parts = urlsplit(base.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def _allowed_ui_origins(request):
    """Return the exact set of trusted UI origins for handoff & WS endpoints.

    Always requires ``APP_BASE_URL`` to be configured. Includes ``APP_BASE_URL``
    and ``FRONTEND_URL`` (when set). On self-hosted loopback deployments
    (``APP_BASE_URL`` on ``localhost`` or ``127.0.0.1``), also permits the
    loopback twin (``localhost`` <-> ``127.0.0.1``), the documented self-hosted
    proxy origin (port ``3080`` on loopback), and an explicit proxy
    ``X-Forwarded-Host`` whose hostname is listed in ``ALLOWED_HOSTS``
    (non-wildcard) or loopback. Arbitrary origins are never allowed.
    """
    app_origin = _app_origin()
    if app_origin is None:
        return set()

    allowed = {app_origin}
    frontend_origin = _normalize_origin(getattr(settings, "FRONTEND_URL", ""))
    if frontend_origin:
        allowed.add(frontend_origin)

    app_parts = urlsplit(app_origin)
    app_host = (app_parts.hostname or "").lower()
    is_loopback_app = app_host in _LOOPBACK_HOSTS
    if is_loopback_app:
        port_suffix = f":{app_parts.port}" if app_parts.port else ""
        for host in _LOOPBACK_HOSTS:
            allowed.add(f"{app_parts.scheme}://{host}{port_suffix}")
        for proxy_port in _SELF_HOSTED_PROXY_PORTS:
            for host in _LOOPBACK_HOSTS:
                allowed.add(f"{app_parts.scheme}://{host}:{proxy_port}")

    raw_fwd_host = (
        (request.META.get("HTTP_X_FORWARDED_HOST") or "").split(",")[0].strip()
    )
    if raw_fwd_host:
        raw_proto = (
            (request.META.get("HTTP_X_FORWARDED_PROTO") or "")
            .split(",")[0]
            .strip()
            .lower()
        )
        if raw_proto not in ("http", "https"):
            raw_proto = "https" if request.is_secure() else "http"
        fwd_origin = _normalize_origin(f"{raw_proto}://{raw_fwd_host}")
        if fwd_origin:
            fwd_host = (urlsplit(fwd_origin).hostname or "").lower()
            explicit_hosts = {
                h.strip().lower().lstrip(".")
                for h in (getattr(settings, "ALLOWED_HOSTS", ()) or ())
                if isinstance(h, str) and h.strip() and "*" not in h
            }
            if fwd_host in explicit_hosts or (
                is_loopback_app and fwd_host in _LOOPBACK_HOSTS
            ):
                allowed.add(fwd_origin)

    return allowed


_allowed_ws_origins = _allowed_ui_origins


def _refused():
    return Response(dict(HANDOFF_REFUSED_BODY), status=HANDOFF_REFUSED_STATUS)


def presented_binders(request: HttpRequest, name: str) -> tuple[str, ...]:
    """The values the Cookie header carries under the binder's exact name.

    Only the space and tab a browser puts around a name are ignored:
    request.COOKIES strips Unicode whitespace from cookie names (str.strip),
    so a cookie whose name only becomes this one once stripped is not read.
    """
    values: list[str] = []
    header: str = request.META.get("HTTP_COOKIE", "")
    for pair in header.split(";"):
        key, sep, value = pair.partition("=")
        if sep and key.strip(" \t") == name:
            values.append(value.strip(" \t"))
    return tuple(values)


def set_binder_cookie(
    response, code, binder, *, max_age: int = HANDOFF_CODE_TTL_SECONDS
):
    """Bind ``code`` to the browser that receives ``response``.

    Only a response the starting browser alone receives may carry it: an OAuth
    callback, which already matched that browser's state cookie, the SAML
    completion, which already checked that browser's SAML binder, the SSO
    two-factor challenge redirect, which comes only after one of those two
    checks, or the AWS Marketplace launch that issues the code. The cookie is
    HttpOnly, lives no longer than ``max_age`` (the code's or challenge's
    lifetime) and, over HTTPS, is a host-only __Host- cookie.
    """
    response.set_cookie(
        binder_cookie_name(code),
        binder,
        max_age=max_age,
        path=BINDER_COOKIE_PATH,
        secure=binder_cookie_secure(),
        httponly=True,
        samesite="Lax",
    )
    return response


def delete_binder_cookie(response, code):
    """Delete ``code``'s binder once it is spent. A __Host- name makes the
    deletion Secure, as the cookie was set."""
    response.delete_cookie(
        binder_cookie_name(code), path=BINDER_COOKIE_PATH, samesite="Lax"
    )
    return response


class HandoffRedeemView(APIView):
    # The code is the credential: no cookie or bearer may stand in for it, and
    # a stale Authorization header must not turn a redeem into a 401.
    authentication_classes: list[type[BaseAuthentication]] = []
    permission_classes: list[type[BasePermission]] = [AllowAny]
    parser_classes = [JSONParser]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        response["Referrer-Policy"] = "no-referrer"
        return response

    def handle_exception(self, exc):
        if isinstance(exc, (ParseError, UnsupportedMediaType)):
            return _refused()
        return super().handle_exception(exc)

    @validated_request(
        HandoffRedeemRequestSerializer,
        responses={
            200: HandoffRedeemResponseSerializer,
            400: HandoffRefusedResponseSerializer,
        },
        validation_error_response=lambda _errors: _refused(),
        security=[],
        operation_description=(
            "Redeem the one-time code a sign-in redirect carried (OAuth SSO, SAML "
            "SOS or AWS Marketplace) for that session. JSON POST from the app's own origin only; "
            "a code lives at most 60 seconds and redeems once. The tokens are "
            "returned only in this no-store body. Any refusal is one categorical "
            "400."
        ),
    )
    def post(self, request):
        allowed_origins = _allowed_ui_origins(request)
        raw_origin = request.headers.get("Origin")
        origin = _normalize_origin(raw_origin) if isinstance(raw_origin, str) else None
        if not allowed_origins or origin is None or origin not in allowed_origins:
            return _refused()
        data = request.validated_data
        kind = data.get("kind")
        # Socket identity and onboarding capabilities have separate consumers;
        # neither may be redeemed into a login response here.
        if not isinstance(kind, str) or kind not in LOGIN_HANDOFF_KINDS:
            return _refused()
        code = data.get("code")
        cookie_name = binder_cookie_name(code) if isinstance(code, str) else None
        binders = presented_binders(request, cookie_name) if cookie_name else ()
        try:
            payload = cast(HandoffPayload, redeem(code, kind, binder=binders or None))
        except HandoffRefused:
            response = _refused()
        else:
            response = Response(
                {"access": payload["access"], "refresh": payload["refresh"]}
            )
        if binders:
            # The binder is single use with its code, whatever the outcome.
            delete_binder_cookie(response, code)
        return response


class WebSocketSessionAuthentication(BaseAuthentication):
    """Only an explicit header-authenticated interactive access session.

    A session the check refuses answers 401. When the database cannot be
    reached, or raises while the session is looked up, the call is a server
    error, as on every other request, and the error is logged once by its
    class name.
    """

    def authenticate_header(self, request):
        return "Bearer"

    def authenticate(self, request):
        # The header is held only under a name the app's error reports redact.
        token_parts = request.headers.get("Authorization", "").split()
        if len(token_parts) != 2 or token_parts[0].lower() != "bearer":
            raise AuthenticationFailed("Socket ticket refused.")
        try:
            user, _, _ = decode_token(
                token_parts[1], transport="websocket", touch=False
            )
            identity = decrypt_message(token_parts[1])
            if not user.is_active or str(identity.get("user_id")) != str(user.pk):
                raise AuthenticationFailed("Socket ticket refused.")
            return user, {"user_id": str(user.pk), "session_id": str(identity["id"])}
        except AuthenticationFailed as exc:
            # Never include the header or decoder exception in the response.
            raise AuthenticationFailed("Socket ticket refused.") from exc
        except Exception as exc:
            # Logged by its class name only.
            logger.warning(
                "ws_ticket_session_check_failed", error_class=type(exc).__name__
            )
            raise


class WebSocketTicketRequestSerializer(serializers.Serializer):
    path = serializers.CharField()
    query = serializers.DictField(child=serializers.CharField(), required=False)


class WebSocketTicketResponseSerializer(serializers.Serializer):
    ticket = serializers.CharField()


class WebSocketTicketView(HandoffRedeemView):
    authentication_classes = [WebSocketSessionAuthentication]
    permission_classes = [IsAuthenticated]

    @validated_request(
        WebSocketTicketRequestSerializer,
        responses={
            200: WebSocketTicketResponseSerializer,
            400: HandoffRefusedResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=lambda _errors: _refused(),
        operation_description="Mint a single-use socket ticket, valid for at most 60 seconds, using a Bearer header.",
    )
    def post(self, request):
        allowed_origins = _allowed_ws_origins(request)
        raw_origin = request.headers.get("Origin")
        origin = _normalize_origin(raw_origin) if isinstance(raw_origin, str) else None
        if not allowed_origins or origin is None or origin not in allowed_origins:
            return _refused()
        data = request.validated_data
        try:
            ticket = issue(
                KIND_WS,
                {
                    **request.auth,
                    "path": data.get("path"),
                    "query": data.get("query", {}),
                },
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on cache/storage errors without leaking diagnostics
            # Storage failure must also be categorical and no-store, never an
            # uncaught cache exception containing request-adjacent diagnostics.
            logger.warning("ws_ticket_issue_failed", error_class=type(exc).__name__)
            return _refused()
        return Response({"ticket": ticket})
