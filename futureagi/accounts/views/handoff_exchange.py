"""Redeem a one-time sign-in handoff code for the session it carries (CR-07).

The Google, GitHub, Microsoft and SAML sign-in callbacks and the AWS
Marketplace launch redirect to the app with
``#handoff=<code>&kind=<sso|saml|aws_marketplace>`` in the URL fragment
(``login_handoff_redirect``), never with a token in the query. The app posts
that code here; the tokens come back only in this response body, which is
never cached and never sent as a referrer. Only the app's configured origins
(APP_BASE_URL, FRONTEND_BASE_URL, FRONTEND_URL and the loopback twins) may
redeem, and every failure (spent,
expired, unknown or wrong-kind code, wrong or missing Origin, malformed body)
is one categorical 400 that does not say which check failed.

An OAuth, SAML or AWS Marketplace code is redeemed only by the browser it was
issued to: its issuing response set a binder cookie, and a redeem without that
cookie, or with another one, is the same refusal. Over HTTPS the cookie is
named __Host-fai_handoff_b_<label> (Secure, Path=/, no Domain) and is read from
the raw Cookie header by that exact name, so a same-named cookie without the
prefix, which a sibling subdomain could set, is not a binder.
"""

from collections.abc import Mapping
from typing import cast
from urllib.parse import urlencode, urlsplit

import structlog
from django.conf import settings
from django.http import HttpResponseRedirect
from django.utils.http import urlsafe_base64_encode
from rest_framework import serializers
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import (
    AuthenticationFailed,
    ParseError,
    UnsupportedMediaType,
)
from rest_framework.parsers import JSONParser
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
    new_binder,
    redeem,
)
from tfc.settings.settings import default_error_next_url
from tfc.utils.api_contracts import validated_request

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


def _configured_app_origins():
    """The app's own origins, taken from settings alone.

    Always requires ``APP_BASE_URL`` to be configured. Includes
    ``APP_BASE_URL`` and ``FRONTEND_URL`` (when set). On self-hosted loopback
    deployments (``APP_BASE_URL`` on ``localhost`` or ``127.0.0.1``), also
    permits the loopback twin (``localhost`` <-> ``127.0.0.1``) and the
    documented self-hosted proxy origin (port ``3080`` on loopback). Nothing
    in the request adds to this set.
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
    if app_host in _LOOPBACK_HOSTS:
        port_suffix = f":{app_parts.port}" if app_parts.port else ""
        for host in _LOOPBACK_HOSTS:
            allowed.add(f"{app_parts.scheme}://{host}{port_suffix}")
        for proxy_port in _SELF_HOSTED_PROXY_PORTS:
            for host in _LOOPBACK_HOSTS:
                allowed.add(f"{app_parts.scheme}://{host}:{proxy_port}")
    return allowed


def _redeem_origins():
    """The origins a sign-in handoff code may be redeemed from.

    The configured app origins, plus ``FRONTEND_BASE_URL``: the UI that
    settings take from the ``FRONTEND_URL`` environment variable, or
    ``APP_BASE_URL``. Empty when ``APP_BASE_URL`` is unset.
    """
    allowed = _configured_app_origins()
    if not allowed:
        return allowed
    frontend_base = _normalize_origin(getattr(settings, "FRONTEND_BASE_URL", ""))
    if frontend_base:
        allowed.add(frontend_base)
    return allowed


def _allowed_ws_origins(request):
    """Return the exact set of trusted UI origins permitted to mint WS tickets.

    The configured app origins (``_configured_app_origins``), plus an explicit
    proxy ``X-Forwarded-Host`` whose hostname is listed in ``ALLOWED_HOSTS``
    (non-wildcard) or, on a loopback app, is loopback. Arbitrary origins are
    never allowed.
    """
    allowed = _configured_app_origins()
    if not allowed:
        return allowed

    app_host = (urlsplit(_app_origin()).hostname or "").lower()
    is_loopback_app = app_host in _LOOPBACK_HOSTS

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


def _refused():
    return Response(dict(HANDOFF_REFUSED_BODY), status=HANDOFF_REFUSED_STATUS)


def _presented_binders(request, name):
    """The values the Cookie header carries under the binder's exact name.

    Only the space and tab a browser puts around a name are ignored:
    request.COOKIES strips Unicode whitespace from cookie names (str.strip),
    so a cookie whose name only becomes this one once stripped is not read.
    """
    values = []
    for pair in request.META.get("HTTP_COOKIE", "").split(";"):
        key, sep, value = pair.partition("=")
        if sep and key.strip(" \t") == name:
            values.append(value.strip(" \t"))
    return tuple(values)


def set_binder_cookie(response, code, binder):
    """Bind ``code`` to the browser that receives ``response``.

    Only a response the starting browser alone receives may carry it: an OAuth
    callback, which already matched that browser's state cookie, the SAML
    completion, which already checked that browser's SAML binder, or the AWS
    Marketplace launch that issues the code. The cookie is HttpOnly, lives no
    longer than the code and, over HTTPS, is a host-only __Host- cookie.
    """
    response.set_cookie(
        binder_cookie_name(code),
        binder,
        max_age=HANDOFF_CODE_TTL_SECONDS,
        path=BINDER_COOKIE_PATH,
        secure=binder_cookie_secure(),
        httponly=True,
        samesite="Lax",
    )
    return response


LOGIN_HANDOFF_FAILED_MESSAGE = b"Unable to complete sign-in. Please try again."


def login_handoff_redirect(
    base_url: str,
    kind: str,
    access: str,
    refresh: str | None = None,
    *,
    extra: Mapping[str, str | None] | None = None,
) -> HttpResponseRedirect:
    """Send the browser to ``base_url`` with a one-time code for its session.

    The code travels only in the URL fragment, which browsers never send to a
    server: ``#handoff=<code>&kind=<kind>``, then each ``extra`` field
    (``next``, ``is_new_user``, ``auth``, ``new_org``) whose value is not
    None, all URL-encoded. The app removes the fragment before any other
    script reads the URL and redeems the code with a POST to
    ``handoff-redeem``.

    ``kind`` is a browser-bound kind (``KIND_SSO``, ``KIND_SAML`` or
    ``KIND_AWS_MARKETPLACE``). The
    response sets the binder cookie, so only this browser can redeem the code,
    for at most ``HANDOFF_CODE_TTL_SECONDS``. The caller adds its own headers
    and cookie changes to the returned response.

    When the code cannot be stored (``issue`` raises RuntimeError), the
    browser goes to the sign-in page with a generic error and no code. Any
    other cache error reaches the caller's own error handling.
    """
    binder = new_binder()
    try:
        code = issue(kind, {"access": access, "refresh": refresh}, binder=binder)
    except RuntimeError as exc:
        logger.warning(
            "login_handoff_issue_failed", kind=kind, error_class=type(exc).__name__
        )
        reason = urlsafe_base64_encode(LOGIN_HANDOFF_FAILED_MESSAGE)
        return HttpResponseRedirect(f"{default_error_next_url}&reason={reason}")
    fields: dict[str, str] = {"handoff": code, "kind": kind}
    for key, value in (extra or {}).items():
        if value is not None and key not in fields:
            fields[key] = value
    response = HttpResponseRedirect(f"{base_url}#{urlencode(fields)}")
    set_binder_cookie(response, code, binder)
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
            "SSO or AWS Marketplace) for that session. JSON POST from the "
            "app's own origin only; "
            "a code lives at most 60 seconds and redeems once. The tokens are "
            "returned only in this no-store body. Any refusal is one categorical "
            "400."
        ),
    )
    def post(self, request):
        # Only origins from settings: APP_BASE_URL, FRONTEND_BASE_URL,
        # FRONTEND_URL and, on loopback, their twins. A forwarded host never
        # widens this set.
        allowed_origins = _redeem_origins()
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
        binders = _presented_binders(request, cookie_name) if cookie_name else ()
        try:
            payload = cast(HandoffPayload, redeem(code, kind, binder=binders or None))
        except HandoffRefused:
            response = _refused()
        else:
            response = Response(
                {"access": payload["access"], "refresh": payload["refresh"]}
            )
        if binders:
            # The binder is single use with its code, whatever the outcome. A
            # __Host- name makes the deletion Secure, as the cookie was set.
            response.delete_cookie(cookie_name, path=BINDER_COOKIE_PATH, samesite="Lax")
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
