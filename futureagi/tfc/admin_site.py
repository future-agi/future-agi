"""The Django admin site the project serves at ``admin/``.

``install_default_site`` makes ``admin.site``, Django's default site, an
instance of this class. ``TfcConfig.ready()`` (``tfc/apps.py``) and
``tfc/urls.py`` call it, so the URLconf serves this site and every
``admin.site.register`` / ``@admin.register`` call in the apps' ``admin.py``
files lands on it unchanged.

With ``ADMIN_REQUIRE_2FA`` off, the site behaves exactly as Django's default.
With it on, signing in to the admin takes two steps. The password step only
records a pending sign-in in the session; the session is signed in after the
staff user enters a code from the authenticator app confirmed for their
account in the product. Until then the session is anonymous to every view,
inside the admin or not. The code is checked by the same functions as the
app's own two-factor login: ``verify_totp_code`` against a challenge from
``two_factor_challenge``, with that challenge's attempt limits.
"""

import time
from functools import cache, update_wrapper
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect

# Session keys. The pending entry is written by the password step and read by
# the code step; it holds the user id, the authentication backend, its
# creation time and the challenge id. The verified entry holds the id of the
# user who entered a code; logging out clears the session, and both with it.
PENDING_SESSION_KEY = "admin_second_factor_pending"
VERIFIED_SESSION_KEY = "admin_second_factor_user"

# How long the code step stays open after the password step, in seconds.
PENDING_TTL_SECONDS = 300

SETUP_MESSAGE = (
    "The admin requires two-factor authentication. Set up an authenticator "
    "app for your account in the app first, then sign in here again."
)
INVALID_CODE_MESSAGE = "Invalid code. Please try again."
RESTART_MESSAGE = (
    "The verification step expired or had too many attempts. Sign in again."
)
SIGN_IN_AGAIN_MESSAGE = (
    "The admin now asks for a code from your authenticator app. Sign in again."
)

VERIFY_TEMPLATE = "admin/second_factor_verify.html"
SETUP_TEMPLATE = "admin/second_factor_setup.html"


def second_factor_required() -> bool:
    """Whether staff must enter a code before the admin signs them in.

    Read on every request, so a settings override applies immediately.
    """
    return bool(getattr(settings, "ADMIN_REQUIRE_2FA", False))


def second_factor_verified(request) -> bool:
    """Whether this session was signed in through the code step."""
    user = getattr(request, "user", None)
    session = getattr(request, "session", None)
    if user is None or session is None or not user.is_authenticated:
        return False
    return bool(session.get(VERIFIED_SESSION_KEY) == str(user.pk))


def _has_confirmed_totp(user) -> bool:
    from accounts.models.totp_device import UserTOTPDevice

    return UserTOTPDevice.objects.filter(user=user, confirmed=True).exists()


def staff_without_confirmed_totp():
    """Active staff users with no confirmed authenticator app, by email.

    The accounts the code step refuses with ``SETUP_MESSAGE``; "confirmed"
    means what it means to ``_has_confirmed_totp``.
    """
    from django.db.models import Exists, OuterRef

    from accounts.models.totp_device import UserTOTPDevice
    from accounts.models.user import User

    confirmed = UserTOTPDevice.objects.filter(user=OuterRef("pk"), confirmed=True)
    return (
        User.objects.filter(is_active=True, is_staff=True)
        .filter(~Exists(confirmed))
        .order_by("email")
    )


def report_staff_without_authenticator(logger) -> int | None:
    """Log, once at startup, how many active staff have no confirmed app.

    Only with ``ADMIN_REQUIRE_2FA`` on, and the count only. Returns the count,
    or None when the setting is off (no query runs) or the database cannot be
    read yet, as before ``migrate`` or with no database at all. It never
    raises: the process starts either way.
    """
    if not second_factor_required():
        return None
    from django.db import DatabaseError, connection

    try:
        count: int = staff_without_confirmed_totp().count()
    except DatabaseError as error:
        logger.debug(
            "admin_staff_without_authenticator_unchecked",
            setting="ADMIN_REQUIRE_2FA",
            error_type=type(error).__name__,
        )
        return None
    finally:
        if not connection.in_atomic_block:
            connection.close()
    log_fn = logger.warning if count > 0 else logger.info
    log_fn(
        "admin_staff_without_authenticator",
        setting="ADMIN_REQUIRE_2FA",
        count=count,
        detail=(
            "active staff accounts without a confirmed authenticator app cannot "
            "open the admin; manage.py admin_staff_without_authenticator lists them"
        ),
    )
    return count


@cache
def _pending_login_view() -> Any:
    """Django's LoginView, starting the code step instead of signing in.

    Built on first use: importing ``django.contrib.auth.views`` loads the user
    model, as Django's own ``AdminSite.login`` notes.
    """
    from django.contrib.auth.views import LoginView

    class PendingSecondFactorLoginView(LoginView):
        admin_site: Any = None

        def form_valid(self, form):
            return self.admin_site._begin_second_factor(
                self.request, form.get_user(), self.get_success_url()
            )

    return PendingSecondFactorLoginView


class TfcAdminSite(admin.AdminSite):
    """Django's admin site plus the optional code step for staff."""

    def has_permission(self, request):
        if not self._is_active_staff(request):
            return False
        if not second_factor_required():
            return True
        return second_factor_verified(request)

    def admin_view(self, view, cacheable=False):
        guarded = super().admin_view(view, cacheable)

        def inner(request, *args, **kwargs):
            if second_factor_required():
                step = self._second_factor_gate(request)
                if step is not None:
                    return step
            return guarded(request, *args, **kwargs)

        return update_wrapper(inner, view)

    def get_urls(self):
        return [
            path("verify-code/", self.verify_code, name="verify_code"),
            *super().get_urls(),
        ]

    @method_decorator(never_cache)
    @login_not_required
    def login(self, request, extra_context=None):
        if not second_factor_required():
            return super().login(request, extra_context)

        if self._awaits_second_factor(request):
            # Signed in before the code step applied to this session.
            auth_logout(request)
        if request.method == "GET" and self.has_permission(request):
            return HttpResponseRedirect(reverse("admin:index", current_app=self.name))

        from django.contrib.admin.forms import AdminAuthenticationForm

        # The same context and form as Django's AdminSite.login.
        context = {
            **self.each_context(request),
            "title": _("Log in"),
            "subtitle": None,
            "app_path": request.get_full_path(),
            "username": request.user.get_username(),
        }
        if (
            REDIRECT_FIELD_NAME not in request.GET
            and REDIRECT_FIELD_NAME not in request.POST
        ):
            context[REDIRECT_FIELD_NAME] = reverse("admin:index", current_app=self.name)
        context.update(extra_context or {})
        request.current_app = self.name
        return _pending_login_view().as_view(
            admin_site=self,
            extra_context=context,
            authentication_form=self.login_form or AdminAuthenticationForm,
            template_name=self.login_template or "admin/login.html",
        )(request)

    @method_decorator(never_cache)
    @method_decorator(csrf_protect)
    @login_not_required
    def verify_code(self, request):
        """Ask for an authenticator-app code, then sign the session in."""
        from accounts.services.totp_service import verify_totp_code
        from accounts.services.two_factor_challenge import (
            begun_with_current_password,
            consume_challenge,
            validate_challenge,
        )

        next_url = self._next_url(request)
        if not second_factor_required():
            return HttpResponseRedirect(reverse("admin:index", current_app=self.name))
        if self.has_permission(request):
            return HttpResponseRedirect(next_url)
        if self._awaits_second_factor(request):
            return self._sign_in_again(request, next_url)

        had_pending = PENDING_SESSION_KEY in request.session
        user = self._pending_user(request)
        if user is None:
            if had_pending:
                return self._restart_sign_in(request, next_url)
            return self._redirect_with_next("admin:login", next_url)
        if not _has_confirmed_totp(user):
            self._clear_pending(request)
            return self._setup_refusal(request)

        pending = request.session[PENDING_SESSION_KEY]
        challenge_id = pending.get("challenge_id")
        error = None
        if request.method == "POST":
            # Counts one attempt against the challenge and the account, as the
            # app's own two-factor login does.
            challenge = validate_challenge(challenge_id) if challenge_id else None
            if (
                challenge is None
                or challenge.get("user_id") != str(user.pk)
                or not begun_with_current_password(challenge, user)
            ):
                return self._restart_sign_in(request, next_url)
            code = request.POST.get("code", "").strip()
            if code and verify_totp_code(user, code):
                consume_challenge(challenge_id)
                request.session.pop(PENDING_SESSION_KEY, None)
                # Signs the session in and gives it a new key.
                auth_login(request, user, backend=pending["backend"])
                request.session[VERIFIED_SESSION_KEY] = str(user.pk)
                return HttpResponseRedirect(next_url)
            error = INVALID_CODE_MESSAGE
        else:
            challenge = (
                validate_challenge(challenge_id, count_attempt=False)
                if challenge_id
                else None
            )
            if (
                challenge is None
                or challenge.get("user_id") != str(user.pk)
                or not begun_with_current_password(challenge, user)
            ):
                return self._restart_sign_in(request, next_url)

        context = {
            **self._step_context(request),
            "title": "Two-factor authentication",
            "next": next_url,
            "error": error,
        }
        request.current_app = self.name
        return TemplateResponse(request, VERIFY_TEMPLATE, context)

    def _begin_second_factor(self, request, user, next_url):
        """The password was accepted: open the code step, still signed out."""
        from accounts.services.two_factor_challenge import create_challenge

        self._clear_pending(request)
        if request.user.is_authenticated:
            # Ends the earlier sign-in; the session gets a new key.
            auth_logout(request)
        else:
            request.session.cycle_key()
        if not _has_confirmed_totp(user):
            return self._setup_refusal(request)
        request.session[PENDING_SESSION_KEY] = {
            "user_id": str(user.pk),
            "backend": getattr(user, "backend", None),
            "created_at": time.time(),
            "challenge_id": create_challenge(user, ["totp"]),
        }
        return self._redirect_with_next("admin:verify_code", next_url)

    def _pending_user(self, request):
        """The staff user of a current pending sign-in, else None."""
        from django.core.exceptions import ValidationError

        from accounts.models.user import User

        pending = request.session.get(PENDING_SESSION_KEY)
        if not isinstance(pending, dict):
            return None
        created_at = pending.get("created_at")
        if not isinstance(created_at, int | float):
            return None
        if not 0 <= time.time() - created_at <= PENDING_TTL_SECONDS:
            return None
        if pending.get("backend") not in settings.AUTHENTICATION_BACKENDS:
            return None
        user_id = pending.get("user_id")
        if not isinstance(user_id, str):
            return None
        try:
            user = User.objects.filter(pk=user_id).first()
        except (ValidationError, ValueError):
            return None
        if user is None or not (user.is_active and user.is_staff):
            return None
        return user

    def _second_factor_gate(self, request):
        """What an admin page answers before the code step, else None."""
        if getattr(request, "session", None) is None:
            return None
        signing_out = request.path == reverse("admin:logout", current_app=self.name)
        if self._awaits_second_factor(request):
            if signing_out:
                auth_logout(request)
                return self._redirect_with_next("admin:login", None)
            return self._sign_in_again(request, request.get_full_path())
        if request.user.is_authenticated or PENDING_SESSION_KEY not in request.session:
            return None
        if signing_out:
            # Leaves the code step: the pending sign-in goes with the session.
            self._clear_pending(request)
            auth_logout(request)
            return self._redirect_with_next("admin:login", None)
        if self._pending_user(request) is not None:
            return self._redirect_with_next(
                "admin:verify_code", request.get_full_path()
            )
        return None

    def _is_active_staff(self, request):
        """Django's own admin check: an active staff account."""
        return super().has_permission(request)

    def _awaits_second_factor(self, request):
        """Signed-in active staff whose session skipped the code step.

        Only sessions signed in before ``ADMIN_REQUIRE_2FA`` was turned on;
        the code step itself signs a session in.
        """
        return (
            second_factor_required()
            and self._is_active_staff(request)
            and not second_factor_verified(request)
        )

    def _setup_refusal(self, request):
        context = {
            **self._step_context(request),
            "title": "Two-factor authentication required",
            "message": SETUP_MESSAGE,
        }
        request.current_app = self.name
        response = TemplateResponse(request, SETUP_TEMPLATE, context, status=403)
        add_never_cache_headers(response)
        return response

    def _step_context(self, request):
        # The model list stays hidden until the session is signed in.
        return {
            **self.each_context(request),
            "available_apps": [],
            "is_nav_sidebar_enabled": False,
        }

    def _clear_pending(self, request):
        from accounts.services.two_factor_challenge import consume_challenge

        pending = request.session.pop(PENDING_SESSION_KEY, None)
        if isinstance(pending, dict) and pending.get("challenge_id"):
            consume_challenge(pending["challenge_id"])

    def _restart_sign_in(self, request, next_url):
        """End the code step: it expired or ran out of attempts.

        As in the app's own two-factor login, a new step needs the password
        again.
        """
        self._clear_pending(request)
        auth_logout(request)
        messages.error(request, RESTART_MESSAGE, fail_silently=True)
        return self._redirect_with_next("admin:login", next_url)

    def _sign_in_again(self, request, next_url):
        """Sign out a session that was signed in without the code step."""
        auth_logout(request)
        messages.info(request, SIGN_IN_AGAIN_MESSAGE, fail_silently=True)
        return self._redirect_with_next("admin:login", next_url)

    def _redirect_with_next(self, url_name, next_url):
        target = reverse(url_name, current_app=self.name)
        if next_url is None:
            response = HttpResponseRedirect(target)
        else:
            from django.contrib.auth.views import redirect_to_login

            response = redirect_to_login(next_url, target)
        add_never_cache_headers(response)
        return response

    def _next_url(self, request):
        """The ``next`` target when it is a local page, else the admin index."""
        index_path = reverse("admin:index", current_app=self.name)
        verify_path = reverse("admin:verify_code", current_app=self.name)
        candidate = request.POST.get("next") or request.GET.get("next") or ""
        allowed = url_has_allowed_host_and_scheme(
            candidate,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
        if not allowed or urlsplit(candidate).path == verify_path:
            return index_path
        return candidate


def install_default_site():
    """Make ``admin.site``, Django's default admin site, a ``TfcAdminSite``.

    ``admin.site`` is one object: ``admin.site.register``, ``@admin.register``,
    the admin app's autodiscovery and ``tfc/urls.py`` all use it. Its class is
    changed in place, so the registrations made on it before this call and
    those made after it are on the same site, whichever app's ``ready()`` runs
    first. Calling it again changes nothing.
    """
    site_class = admin.site.__class__
    if issubclass(site_class, TfcAdminSite):
        return
    if site_class is not admin.AdminSite:
        raise ImproperlyConfigured(
            f"admin.site is a {site_class.__name__}; tfc.admin_site expects "
            "Django's AdminSite there, to serve it as a TfcAdminSite."
        )
    admin.site.__class__ = TfcAdminSite
