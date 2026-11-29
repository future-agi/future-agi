"""Django admin step-up authentication for staff sessions."""

import json
from urllib.parse import urlsplit
from uuid import uuid4

import structlog
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.signals import user_logged_in
from django.core.cache import cache
from django.db import transaction
from django.dispatch import receiver
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods
from webauthn.helpers import base64url_to_bytes

from accounts.models.totp_device import UserTOTPDevice
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.services.totp_service import verify_totp_code
from accounts.services.two_factor_challenge import (
    consume_challenge,
    create_challenge,
    validate_challenge,
)
from accounts.services.webauthn_service import (
    WEBAUTHN_CHALLENGE_TTL,
    get_authentication_options,
    verify_authentication,
)

FACTOR = "admin_second_factor_verified"
SAML = "admin_saml_grant"
CHALLENGE = "admin_second_factor_challenge"
PASSKEY = "admin_passkey_challenge"
SETUP_REQUIRED = "Set up a second factor first before using the Django admin."

logger = structlog.get_logger(__name__)


def _return_to(request):
    default = reverse("admin:index")
    value = request.POST.get("next") or request.GET.get("next") or ""
    if not value.startswith("/") or not url_has_allowed_host_and_scheme(
        value, allowed_hosts=set(), require_https=request.is_secure()
    ):
        return default
    try:
        match = resolve(urlsplit(value).path)
    except (Resolver404, ValueError):
        return default
    return (
        value
        if match.namespace == "admin" and match.url_name not in {"login", "logout"}
        else default
    )


def factor_methods(user):
    methods = []
    if UserTOTPDevice.objects.filter(user=user, confirmed=True).exists():
        methods.append("totp")
    if WebAuthnCredential.objects.filter(user=user).exists():
        methods.append("passkey")
    return methods


def factor_verified(request):
    return request.session.get(FACTOR) == str(request.user.pk)


@receiver(user_logged_in, dispatch_uid="accounts.clear_admin_auth_proof")
def clear_admin_proof(sender, request, **kwargs):
    if request is not None:
        for key in (FACTOR, SAML, CHALLENGE, PASSKEY):
            request.session.pop(key, None)


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
def verify_admin_second_factor(request):
    if not admin.site.has_permission(request):
        return redirect("admin:login")
    next_url = _return_to(request)
    if not settings.DJANGO_ADMIN_REQUIRE_2FA or factor_verified(request):
        return redirect(next_url)
    methods = factor_methods(request.user)
    if not methods:
        return HttpResponse(SETUP_REQUIRED, status=403)

    def page(error=None, status=200):
        return render(
            request,
            "admin/verify_second_factor.html",
            {
                "title": "Verify your second factor",
                "next": next_url,
                "totp": "totp" in methods,
                "passkey": "passkey" in methods,
                "error": error,
            },
            status=status,
        )

    if request.method == "GET":
        return page()

    method = request.POST.get("method", "totp")
    challenge_id = request.session.get(CHALLENGE)
    if not challenge_id or not validate_challenge(challenge_id, count_attempt=False):
        challenge_id = create_challenge(request.user, methods)
        request.session[CHALLENGE] = challenge_id
    challenge = validate_challenge(challenge_id)
    if not challenge or challenge["user_id"] != str(request.user.pk):
        if method.startswith("passkey"):
            return JsonResponse(
                {"error": "Too many attempts. Try again later."}, status=429
            )
        return page("Too many attempts. Try again later.", status=429)

    if method == "passkey-options" and "passkey" in methods:
        options, _ = get_authentication_options(
            user=request.user, store_challenge=False
        )
        nonce = uuid4().hex
        cache.set(
            f"admin_passkey:{nonce}", options["challenge"], WEBAUTHN_CHALLENGE_TTL
        )
        request.session[PASSKEY] = nonce
        return JsonResponse(options)
    if method == "passkey" and "passkey" in methods:
        try:
            credential = json.loads(request.POST.get("credential", ""))
            nonce = request.session.pop(PASSKEY, None)
            expected = cache.get(f"admin_passkey:{nonce}") if nonce else None
            if not expected or not cache.add(
                f"admin_passkey_used:{nonce}", 1, WEBAUTHN_CHALLENGE_TTL
            ):
                raise ValueError("Missing or used challenge")
            cache.delete(f"admin_passkey:{nonce}")
            verify_authentication(
                credential,
                base64url_to_bytes(expected),
                user=request.user,
                expected_origin=settings.DJANGO_ADMIN_WEBAUTHN_ORIGIN,
            )
        except Exception:
            logger.warning("admin_passkey_verification_failed", exc_info=True)
            return page("Passkey verification failed.", status=400)
    elif method == "totp" and "totp" in methods:
        code = request.POST.get("code", "")
        with transaction.atomic():
            device = (
                UserTOTPDevice.objects.select_for_update()
                .filter(user=request.user, confirmed=True)
                .first()
            )
            ok = (
                device is not None
                and len(code) == 6
                and code.isascii()
                and code.isdigit()
                and verify_totp_code(request.user, code)
            )
        if not ok:
            return page("Invalid code. Please try again.", status=400)
    else:
        return page("Choose an enrolled verification method.", status=400)

    consume_challenge(challenge_id)
    request.session.pop(CHALLENGE, None)
    request.session.pop(PASSKEY, None)
    request.session.cycle_key()
    request.session[FACTOR] = str(request.user.pk)
    return redirect(next_url)
