"""Explicit Django-admin SSO using an operator-pinned identity provider."""

import hashlib

from django.conf import settings
from django.contrib.auth import login
from django.http import HttpResponseNotFound
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from accounts.admin_second_factor import SAML
from saml2_auth.models import SAMLMetadataModel
from saml2_auth.services import SamlDenied, require_active_membership


def admin_idp_matches(idp):
    return (
        settings.SAML_LOGIN_ENABLED
        and idp.pk == settings.DJANGO_ADMIN_SAML_IDP
        and bool(settings.DJANGO_ADMIN_SAML_METADATA_SHA256)
        and hashlib.sha256(idp.meta.encode()).hexdigest()
        == settings.DJANGO_ADMIN_SAML_METADATA_SHA256
    )


def get_admin_idp():
    idp = SAMLMetadataModel.no_workspace_objects.filter(
        pk=settings.DJANGO_ADMIN_SAML_IDP,
        deleted=False,
        is_enabled=True,
    ).first()
    if idp is None or not admin_idp_matches(idp):
        raise SamlDenied("idp_unavailable")
    return idp


def admin_saml_verified(request):
    grant = request.session[SAML]
    user = request.user
    if (
        not isinstance(grant, dict)
        or not user.is_authenticated
        or not user.is_active
        or not user.is_staff
        or grant.get("user_id") != str(user.pk)
        or not isinstance(grant.get("expires_at"), (int, float))
        or grant["expires_at"] <= timezone.now().timestamp()
    ):
        return False
    try:
        idp = get_admin_idp()
        if (idp.pk, idp.security_generation, str(idp.organization_id)) != (
            grant.get("idp"),
            grant.get("generation"),
            grant.get("organization"),
        ):
            return False
        require_active_membership(user, idp.organization)
    except SamlDenied:
        return False
    return True


def establish_admin_saml(request, user, idp, expires_at):
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session.cycle_key()
    request.session[SAML] = {
        "user_id": str(user.pk),
        "idp": idp.pk,
        "generation": idp.security_generation,
        "organization": str(idp.organization_id),
        "expires_at": expires_at.timestamp(),
    }
    return redirect("admin:index")


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
def admin_saml_login(request):
    from saml2_auth.views import IDPLoginView

    if not (
        settings.SAML_LOGIN_ENABLED
        and settings.DJANGO_ADMIN_SAML_IDP
        and settings.DJANGO_ADMIN_SAML_METADATA_SHA256
    ):
        return HttpResponseNotFound()
    if request.method == "POST":
        return IDPLoginView().start(request, request.POST.get("email", ""), admin=True)
    return render(request, "admin/saml_login.html", {"title": "Admin SSO"})
