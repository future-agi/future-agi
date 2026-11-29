from urllib.parse import urlencode

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import logout
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse

from accounts.admin_second_factor import (
    SAML,
    SETUP_REQUIRED,
    factor_methods,
    factor_verified,
)


class AdminSecondFactorMiddleware:
    """Require a session-bound factor for the resolved Django admin site."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if SAML in request.session:
            from saml2_auth.admin_login import admin_saml_verified

            try:
                match = resolve(
                    request.path_info, urlconf=getattr(request, "urlconf", None)
                )
                on_admin = admin.site.name in match.namespaces
            except Resolver404:
                on_admin = False
            if not on_admin:
                # An admin SAML session is not a product authentication method.
                request.user = request._cached_user = request._acached_user = (
                    AnonymousUser()
                )
            elif admin_saml_verified(request):
                request.admin_saml_verified = True
            else:
                logout(request)
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        if admin.site.name not in match.namespaces or match.url_name in {
            "login",
            "logout",
        }:
            return None
        if (
            not admin.site.has_permission(request)
            or not settings.DJANGO_ADMIN_REQUIRE_2FA
            or getattr(request, "admin_saml_verified", False)
            or factor_verified(request)
        ):
            return None
        if not factor_methods(request.user):
            return HttpResponseForbidden(SETUP_REQUIRED)
        query = urlencode({"next": request.get_full_path()})
        return redirect(f"{reverse('admin-verify-second-factor')}?{query}")
