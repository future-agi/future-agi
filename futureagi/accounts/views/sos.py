"""Redeem an SOS link's one-time code for a support session.

The app's ``/sos`` page posts the code from its link here, from the browser,
with the browser's cookies. The code names the operator who issued it in the
Django admin. It is redeemed only by that operator, proved by either:

* their Django admin session on this API host. ``admin.site.has_permission``
  decides, so with ``ADMIN_REQUIRE_2FA`` on, the session must have passed the
  admin's second step; or
* their own sign-in to the app (``operator_token`` in the body, or an
  ``Authorization: Bearer`` header). A support session's token is not one.

The request must come from the app's own origin (``APP_BASE_URL``), and only
that origin may read the answer. Anyone else, a code already used, or a code
past ``SOS_CODE_TTL_SECONDS`` is refused with an empty body, and a caller who is
not the operator leaves the code for the operator. Every redeem and refusal is
logged.

A successful redeem answers ``{"access": ...}``: a support session with no
refresh token (``accounts.services.sos_service``).
"""

from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.contrib import admin
from django.http import HttpResponse, JsonResponse
from django.utils.cache import patch_vary_headers
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from accounts.authentication import bearer_is_support_session, decode_token
from accounts.services.sos_service import (
    claim_sos_link,
    peek_sos_link,
    start_sos_session_from_link,
)

logger = structlog.get_logger(__name__)

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_of(url) -> str | None:
    """``scheme://host[:port]`` of ``url`` in canonical form, or None."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _bearer_from(request) -> str | None:
    data = request.data if hasattr(request.data, "get") else {}
    token: object = data.get("operator_token")
    if isinstance(token, str) and token:
        return token
    header: object = request.headers.get("Authorization", "")
    if not isinstance(header, str):
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return None


def _admin_session_user(django_request):
    """The staff user this request's Django admin session signs in, or None."""
    user = getattr(django_request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    if not admin.site.has_permission(django_request):
        return None
    return user


def _app_sign_in_user(token):
    """The active staff user ``token`` signs in as their own sign-in, or None."""
    if not token:
        return None
    try:
        user, token, _ = decode_token(token)
    except AuthenticationFailed:
        return None
    if not (user.is_active and user.is_staff):
        return None
    if bearer_is_support_session(user, token):
        return None
    return user


def _refusal(status, origin=None):
    response = HttpResponse(status=status)
    response["Cache-Control"] = "no-store"
    if origin is not None:
        _allow(response, origin)
    return response


def _allow(response, origin):
    """Let the app's page, and only it, read this answer with its cookies."""
    response["Access-Control-Allow-Origin"] = origin
    response["Access-Control-Allow-Credentials"] = "true"
    patch_vary_headers(response, ("Origin",))


class SosRedeemView(APIView):
    """POST ``{"code": ...}`` from the app's ``/sos`` page."""

    # The operator is proved below, from the admin session or the app sign-in
    # the request carries; DRF's own authentication would refuse a bearer that
    # is not the operator's before the code could say whose it is.
    authentication_classes = []
    permission_classes = [AllowAny]
    # The /sos page posts a form-encoded body, a simple request that needs no
    # preflight; read it whatever the API's default parsers are.
    parser_classes = [FormParser, MultiPartParser, JSONParser]

    def initial(self, request, *args, **kwargs):
        # Read the admin session's user before DRF authenticates: with no
        # authentication classes, DRF sets the Django request's user to an
        # anonymous one.
        self.admin_session_user = _admin_session_user(request._request)
        super().initial(request, *args, **kwargs)

    @swagger_auto_schema(auto_schema=None)
    def post(self, request):
        django_request = request._request
        # The answer is for the app's page only; django-cors-headers must not
        # widen it to another origin (or to "*") on the way out.
        django_request._cors_enabled = False

        raw_origin = request.headers.get("Origin")
        origin = _origin_of(raw_origin)
        app_origin = _origin_of(settings.APP_BASE_URL)
        if origin is None or app_origin is None or origin != app_origin:
            logger.warning(
                "sos_redeem_refused",
                reason="origin",
                origin=(raw_origin or "")[:200],
            )
            return _refusal(403)

        data = request.data if hasattr(request.data, "get") else {}
        raw_code: object = data.get("code")
        code = raw_code if isinstance(raw_code, str) else ""
        link = peek_sos_link(code)
        if link is None:
            logger.warning("sos_redeem_refused", reason="unknown_used_or_expired")
            return _refusal(410, origin)

        session_user = self.admin_session_user
        operator = None
        if session_user is not None and str(session_user.pk) == link["operator_id"]:
            operator = session_user
        bearer_user = None
        if operator is None:
            bearer_user = _app_sign_in_user(_bearer_from(request))
            if bearer_user is not None and str(bearer_user.pk) == link["operator_id"]:
                operator = bearer_user
        if operator is None:
            caller = session_user or bearer_user
            logger.warning(
                "sos_redeem_refused",
                reason="not_issuer" if caller is not None else "unauthenticated",
                operator_id=link["operator_id"],
                target_user_id=link["target_user_id"],
                caller_id=str(caller.pk) if caller is not None else None,
                source=link["source"],
            )
            return _refusal(403, origin)

        if not claim_sos_link(code):
            logger.warning(
                "sos_redeem_refused",
                reason="already_used",
                operator_id=link["operator_id"],
                target_user_id=link["target_user_id"],
                source=link["source"],
            )
            return _refusal(410, origin)

        session, refusal = start_sos_session_from_link(link, operator=operator)
        if session is None:
            logger.warning(
                "sos_redeem_refused",
                reason=refusal,
                operator_id=link["operator_id"],
                target_user_id=link["target_user_id"],
                source=link["source"],
            )
            return _refusal(410, origin)

        logger.warning(
            "sos_link_redeemed",
            operator_id=str(operator.pk),
            target_user_id=link["target_user_id"],
            source=link["source"],
            proved_by="admin_session" if operator is session_user else "app_sign_in",
        )
        response = JsonResponse({"access": session["access"]})
        response["Cache-Control"] = "no-store"
        _allow(response, origin)
        return response
