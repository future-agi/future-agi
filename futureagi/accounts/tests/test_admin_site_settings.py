"""The admin site settings: ADMIN_ENABLED and ADMIN_REQUIRE_2FA.

Users and authenticator secrets are created per test and are synthetic.
"""

import importlib
import time
import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pyotp
import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.auth import SESSION_KEY, get_user
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import OperationalError, ProgrammingError, connection
from django.http import HttpRequest
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, clear_url_caches, resolve, reverse
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.admin import (
    BlockedKeyProxy,
    CustomUserAdmin,
    SOSLoginAdmin,
    SOSLoginProxy,
)
from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.services.two_factor_challenge import MAX_ATTEMPTS, validate_challenge
from model_hub.apps import guarded_management_command
from tfc.admin_site import (
    PENDING_SESSION_KEY,
    PENDING_TTL_SECONDS,
    SETUP_MESSAGE,
    VERIFIED_SESSION_KEY,
    TfcAdminSite,
    install_default_site,
    staff_without_confirmed_totp,
)

PASSWORD = "synthetic-admin-pass-1"
INDEX_URL = "/admin/"
LOGIN_URL = "/admin/login/"
LOGOUT_URL = "/admin/logout/"
VERIFY_URL = "/admin/verify-code/"
SOS_URL = "/admin/accounts/sosloginproxy/"
CANDIDATE_CODES = tuple(str(digit) * 6 for digit in range(10))
LISTING_COMMAND = "admin_staff_without_authenticator"


@pytest.fixture
def admin_disabled():
    """Serve the URLconf as built with ADMIN_ENABLED=False, then rebuild it."""
    import tfc.urls

    try:
        with override_settings(ADMIN_ENABLED=False):
            clear_url_caches()
            importlib.reload(tfc.urls)
            yield
    finally:
        # The setting is back to its value here, so the rebuilt URLconf
        # serves the admin again for the tests that follow.
        clear_url_caches()
        importlib.reload(tfc.urls)


@pytest.fixture
def require_2fa(settings):
    settings.ADMIN_REQUIRE_2FA = True


def _make_user(organization, label, **flags):
    return User.objects.create_user(
        email=f"{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=label.title(),
        organization=organization,
        **flags,
    )


def _confirm_authenticator(user):
    """Give ``user`` a confirmed authenticator app; returns its secret."""
    _device, _uri, secret = create_totp_device(user)
    totp = pyotp.TOTP(secret)
    setup_time = timezone.now() - timedelta(seconds=30)
    with patch("accounts.services.totp_service.timezone.now", return_value=setup_time):
        assert confirm_totp_device(user, totp.at(setup_time))
    return secret


@pytest.fixture
def staff(db, organization):
    return _make_user(organization, "admin-staff", is_staff=True)


@pytest.fixture
def staff_secret(staff):
    return _confirm_authenticator(staff)


@pytest.fixture
def customer(db, organization):
    return _make_user(organization, "customer", is_staff=False)


def _password_login(client, user):
    return client.post(
        LOGIN_URL, {"username": user.email, "password": PASSWORD, "next": INDEX_URL}
    )


def _location(response):
    """(path, next) of a redirect."""
    parts = urlsplit(response["Location"])
    return parts.path, parse_qs(parts.query).get("next", [None])[0]


def _session_user(client):
    """The user a session-authenticated view, in the admin or not, would see."""
    request = HttpRequest()
    request.session = client.session
    return get_user(request)


def _wrong_code(secret):
    """A code that no nearby time step of ``secret`` produces."""
    totp = pyotp.TOTP(secret)
    now = time.time()
    nearby = {totp.at(now + step * 30) for step in range(-2, 3)}
    return next(code for code in CANDIDATE_CODES if code not in nearby)


def _verify(client, secret, next_url=INDEX_URL):
    return client.post(VERIFY_URL, {"code": pyotp.TOTP(secret).now(), "next": next_url})


def _listing():
    """The listing command's account lines, and its closing count line."""
    out = StringIO()
    call_command(LISTING_COMMAND, stdout=out)
    *lines, count_line = out.getvalue().splitlines()
    return lines, count_line


def _startup_check():
    apps.get_app_config("tfc")._check_admin_second_factor_setting()


@pytest.mark.django_db
class TestAdminEnabled:
    def test_admin_login_is_served_by_default(self):
        assert Client().get(LOGIN_URL).status_code == 200

    def test_the_served_site_holds_the_apps_registrations(self):
        registry = admin.site._registry

        assert isinstance(admin.site, TfcAdminSite)
        assert isinstance(registry[User], CustomUserAdmin)
        assert isinstance(registry[SOSLoginProxy], SOSLoginAdmin)
        for model in (Organization, AuthToken, BlockedKeyProxy):
            assert model in registry
        sites = {id(model_admin.admin_site) for model_admin in registry.values()}
        assert len(sites) == 1
        assert isinstance(registry[User].admin_site, TfcAdminSite)

    def test_the_admin_urls_serve_that_site(self):
        # The stock admin app stays in INSTALLED_APPS; the site it builds is
        # the one served, and installing it again changes nothing.
        install_default_site()

        served = resolve(INDEX_URL).func.admin_site
        assert isinstance(served, TfcAdminSite)
        assert served is admin.site._registry[User].admin_site
        assert resolve(VERIFY_URL).url_name == "verify_code"

    def test_install_default_site_refuses_custom_admin_site_subclass(self):
        class UnexpectedAdminSite(admin.AdminSite):
            pass

        with (
            patch.object(admin, "site", UnexpectedAdminSite(name="unexpected")),
            pytest.raises(ImproperlyConfigured, match="UnexpectedAdminSite"),
        ):
            install_default_site()

    def test_disabled_admin_answers_404_and_other_urls_still_resolve(
        self, admin_disabled
    ):
        client = Client()

        assert client.get(INDEX_URL).status_code == 404
        assert client.get(LOGIN_URL).status_code == 404
        with pytest.raises(NoReverseMatch):
            reverse("admin:index")
        assert resolve("/health/").url_name == "health-check"
        assert reverse("health-check") == "/health/"


@pytest.mark.django_db
class TestSecondFactorOff:
    def test_staff_reach_the_index_with_a_password_only(self, staff):
        client = Client()

        response = _password_login(client, staff)

        assert response.status_code == 302
        assert _location(response)[0] == INDEX_URL
        assert client.session[SESSION_KEY] == str(staff.pk)
        assert client.get(INDEX_URL).status_code == 200
        assert client.get(SOS_URL).status_code == 200

    def test_staff_with_an_authenticator_are_not_asked_for_a_code(
        self, staff, staff_secret
    ):
        client = Client()

        _password_login(client, staff)

        assert client.get(INDEX_URL).status_code == 200

    def test_the_verify_step_sends_staff_to_the_index(self, staff):
        client = Client()
        client.force_login(staff)

        response = client.get(VERIFY_URL)

        assert response.status_code == 302
        assert _location(response)[0] == INDEX_URL


@pytest.mark.django_db
@pytest.mark.usefixtures("require_2fa")
class TestSecondFactorOn:
    def test_the_password_step_does_not_sign_the_session_in(self, staff, staff_secret):
        client = Client()

        response = _password_login(client, staff)

        assert response.status_code == 302
        assert _location(response) == (VERIFY_URL, INDEX_URL)
        assert SESSION_KEY not in client.session
        assert not _session_user(client).is_authenticated
        assert client.session[PENDING_SESSION_KEY]["user_id"] == str(staff.pk)

    def test_the_password_step_gives_the_session_a_new_key(self, staff, staff_secret):
        client = Client()
        session = client.session
        session["earlier_value"] = "kept"
        session.save()
        key_before = session.session_key

        _password_login(client, staff)

        current = client.session
        assert current.session_key != key_before
        assert current[PENDING_SESSION_KEY]["user_id"] == str(staff.pk)
        assert current["earlier_value"] == "kept"
        assert not type(session)().exists(key_before)

    def test_index_and_sos_page_wait_for_the_code(self, staff, staff_secret):
        client = Client()
        _password_login(client, staff)

        for url in (INDEX_URL, SOS_URL):
            response = client.get(url)
            assert response.status_code == 302
            assert _location(response) == (VERIFY_URL, url)
        assert SESSION_KEY not in client.session

    def test_wrong_code_is_refused_and_the_right_code_signs_in(
        self, staff, staff_secret
    ):
        client = Client()
        _password_login(client, staff)

        page = client.get(VERIFY_URL, {"next": SOS_URL})
        assert page.status_code == 200
        assert 'name="code"' in page.content.decode()

        refused = client.post(
            VERIFY_URL, {"code": _wrong_code(staff_secret), "next": SOS_URL}
        )
        assert refused.status_code == 200
        assert "Invalid code" in refused.content.decode()
        assert SESSION_KEY not in client.session
        assert VERIFIED_SESSION_KEY not in client.session
        assert not _session_user(client).is_authenticated
        assert _location(client.get(INDEX_URL)) == (VERIFY_URL, INDEX_URL)

        key_before = client.session.session_key
        accepted = _verify(client, staff_secret, next_url=SOS_URL)
        assert accepted.status_code == 302
        assert accepted["Location"] == SOS_URL
        session = client.session
        assert session.session_key != key_before
        assert session[SESSION_KEY] == str(staff.pk)
        assert session[VERIFIED_SESSION_KEY] == str(staff.pk)
        assert PENDING_SESSION_KEY not in session
        assert _session_user(client) == staff
        assert client.get(INDEX_URL).status_code == 200
        assert client.get(SOS_URL).status_code == 200

    @pytest.mark.parametrize(
        "next_url",
        ["//evil.example/", "https://evil.example/", "/\\evil.example", VERIFY_URL],
    )
    def test_the_code_step_only_follows_a_local_next(
        self, staff, staff_secret, next_url
    ):
        client = Client()
        _password_login(client, staff)

        page = client.get(VERIFY_URL, {"next": next_url})
        assert f'name="next" value="{INDEX_URL}"' in page.content.decode()

        response = _verify(client, staff_secret, next_url=next_url)

        assert response.status_code == 302
        assert response["Location"] == INDEX_URL

    def test_the_pending_sign_in_expires(self, staff, staff_secret):
        client = Client()
        _password_login(client, staff)
        session = client.session
        pending = session[PENDING_SESSION_KEY]
        pending["created_at"] = time.time() - PENDING_TTL_SECONDS - 1
        session[PENDING_SESSION_KEY] = pending
        session.save()

        assert _location(client.get(INDEX_URL)) == (LOGIN_URL, INDEX_URL)
        response = _verify(client, staff_secret)

        assert _location(response) == (LOGIN_URL, INDEX_URL)
        assert SESSION_KEY not in client.session
        assert PENDING_SESSION_KEY not in client.session
        assert not _session_user(client).is_authenticated

    @pytest.mark.parametrize(
        "change",
        ["unknown_backend", "no_longer_staff", "no_longer_active"],
    )
    def test_a_pending_sign_in_that_no_longer_holds_is_refused(
        self, staff, staff_secret, change
    ):
        client = Client()
        _password_login(client, staff)
        if change == "unknown_backend":
            session = client.session
            pending = session[PENDING_SESSION_KEY]
            pending["backend"] = "accounts.tests.no_such_module.Backend"
            session[PENDING_SESSION_KEY] = pending
            session.save()
        elif change == "no_longer_staff":
            User.objects.filter(pk=staff.pk).update(is_staff=False)
        else:
            User.objects.filter(pk=staff.pk).update(is_active=False)

        response = _verify(client, staff_secret)

        assert _location(response) == (LOGIN_URL, INDEX_URL)
        assert SESSION_KEY not in client.session
        assert PENDING_SESSION_KEY not in client.session
        assert not _session_user(client).is_authenticated

    @pytest.mark.parametrize("step", ["open", "code"])
    def test_a_pending_sign_in_with_an_older_password_restarts_the_sign_in(
        self, staff, staff_secret, step
    ):
        """Also when the cache was not told to end the open sign-ins."""
        client = Client()
        _password_login(client, staff)
        challenge_id = client.session[PENDING_SESSION_KEY]["challenge_id"]
        User.objects.filter(pk=staff.pk).update(password=make_password("Other-pass-2"))
        assert validate_challenge(challenge_id, count_attempt=False) is not None

        response = (
            client.get(VERIFY_URL, {"next": INDEX_URL})
            if step == "open"
            else _verify(client, staff_secret)
        )

        assert _location(response) == (LOGIN_URL, INDEX_URL)
        assert PENDING_SESSION_KEY not in client.session
        assert not _session_user(client).is_authenticated

    @pytest.mark.parametrize(
        "change",
        [
            "another_staff",
            "integer_id",
            "unknown_user",
            "malformed_id",
            "no_user_id",
            "dict_user_id",
            "pending_not_a_dict",
        ],
    )
    def test_a_pending_sign_in_whose_user_id_changed_restarts_the_sign_in(
        self, organization, staff, staff_secret, change
    ):
        client = Client()
        _password_login(client, staff)
        session = client.session
        pending = session[PENDING_SESSION_KEY]
        challenge_id = pending["challenge_id"]
        secret = staff_secret
        if change == "pending_not_a_dict":
            session[PENDING_SESSION_KEY] = ["not", "a", "dict"]
        else:
            if change == "another_staff":
                # Active staff with a confirmed app, entering their own valid code:
                # the challenge belongs to the account that gave the password.
                other = _make_user(organization, "other-staff", is_staff=True)
                secret = _confirm_authenticator(other)
                pending["user_id"] = str(other.pk)
            elif change == "integer_id":
                # The same account's id as a number, which the UUID primary key
                # would read as that account: only a string id is read.
                pending["user_id"] = staff.pk.int
            elif change == "unknown_user":
                pending["user_id"] = str(uuid.uuid4())
            elif change == "malformed_id":
                pending["user_id"] = "not-a-user-id"
            elif change == "dict_user_id":
                pending["user_id"] = {"id": str(staff.pk)}
            else:
                del pending["user_id"]
            session[PENDING_SESSION_KEY] = pending
        session.save()

        response = _verify(client, secret)

        assert _location(response) == (LOGIN_URL, INDEX_URL)
        assert SESSION_KEY not in client.session
        assert PENDING_SESSION_KEY not in client.session
        assert VERIFIED_SESSION_KEY not in client.session
        assert not _session_user(client).is_authenticated
        if change != "pending_not_a_dict":
            assert validate_challenge(challenge_id, count_attempt=False) is None

    def test_logout_clears_the_sign_in(self, staff, staff_secret):
        client = Client()
        _password_login(client, staff)
        assert _verify(client, staff_secret).status_code == 302
        assert client.get(INDEX_URL).status_code == 200

        client.post(LOGOUT_URL)

        assert SESSION_KEY not in client.session
        assert VERIFIED_SESSION_KEY not in client.session
        assert _location(client.get(INDEX_URL)) == (LOGIN_URL, INDEX_URL)
        _password_login(client, staff)
        assert _location(client.get(INDEX_URL)) == (VERIFY_URL, INDEX_URL)

    def test_a_marker_for_another_user_signs_the_session_out(self, staff, staff_secret):
        client = Client()
        _password_login(client, staff)
        assert _verify(client, staff_secret).status_code == 302

        session = client.session
        session[VERIFIED_SESSION_KEY] = str(uuid.uuid4())
        session.save()

        assert _location(client.get(INDEX_URL)) == (LOGIN_URL, INDEX_URL)
        assert SESSION_KEY not in client.session

    def test_a_session_signed_in_without_the_code_is_signed_out(
        self, staff, staff_secret
    ):
        # A session signed in while the setting was off.
        client = Client()
        client.force_login(staff)

        response = client.get(INDEX_URL)

        assert _location(response) == (LOGIN_URL, INDEX_URL)
        assert SESSION_KEY not in client.session

    def test_staff_can_leave_the_code_step(self, staff, staff_secret):
        client = Client()
        _password_login(client, staff)
        assert PENDING_SESSION_KEY in client.session

        response = client.post(LOGOUT_URL)

        assert _location(response)[0] == LOGIN_URL
        assert PENDING_SESSION_KEY not in client.session
        assert _location(client.get(VERIFY_URL))[0] == LOGIN_URL

    def test_too_many_wrong_codes_end_the_code_step(self, staff, staff_secret):
        client = Client()
        _password_login(client, staff)
        assert client.get(VERIFY_URL).status_code == 200
        wrong = _wrong_code(staff_secret)

        for _ in range(MAX_ATTEMPTS):
            assert client.post(VERIFY_URL, {"code": wrong}).status_code == 200
        response = _verify(client, staff_secret)

        assert _location(response) == (LOGIN_URL, INDEX_URL)
        assert SESSION_KEY not in client.session
        assert PENDING_SESSION_KEY not in client.session
        assert VERIFIED_SESSION_KEY not in client.session

    def test_staff_without_an_authenticator_get_the_setup_message(self, staff):
        client = Client()

        response = _password_login(client, staff)

        assert response.status_code == 403
        assert SETUP_MESSAGE in response.content.decode()
        assert SESSION_KEY not in client.session
        assert PENDING_SESSION_KEY not in client.session
        assert not _session_user(client).is_authenticated
        for url in (INDEX_URL, SOS_URL, VERIFY_URL):
            assert _location(client.get(url))[0] == LOGIN_URL

    def test_an_unconfirmed_authenticator_does_not_count(self, staff):
        create_totp_device(staff)
        client = Client()

        response = _password_login(client, staff)

        assert response.status_code == 403
        assert SETUP_MESSAGE in response.content.decode()
        assert SESSION_KEY not in client.session


@pytest.mark.django_db
@pytest.mark.parametrize("required", [False, True])
def test_non_staff_are_refused_in_both_modes(settings, customer, required):
    settings.ADMIN_REQUIRE_2FA = required
    _confirm_authenticator(customer)
    client = Client()

    response = _password_login(client, customer)

    # The login form again, with its error.
    assert response.status_code == 200
    assert SESSION_KEY not in client.session
    assert PENDING_SESSION_KEY not in client.session

    client.force_login(customer)
    assert _location(client.get(INDEX_URL)) == (LOGIN_URL, INDEX_URL)
    assert _location(client.get(SOS_URL)) == (LOGIN_URL, SOS_URL)
    assert client.get(LOGIN_URL).status_code == 200
    expected = LOGIN_URL if required else INDEX_URL
    assert _location(client.get(VERIFY_URL))[0] == expected


@pytest.mark.django_db
class TestStaffWithoutAuthenticatorCommand:
    def test_lists_the_active_staff_without_a_confirmed_app(self, organization):
        # Rows other tests left behind are listed before and after alike.
        listed_before, _ = _listing()
        with_app = _make_user(organization, "staff-with-app", is_staff=True)
        _confirm_authenticator(with_app)
        unconfirmed = _make_user(organization, "staff-unconfirmed", is_staff=True)
        create_totp_device(unconfirmed)
        no_app = _make_user(organization, "staff-no-app", is_staff=True)
        inactive = _make_user(
            organization, "staff-inactive", is_staff=True, is_active=False
        )
        non_staff = _make_user(organization, "customer", is_staff=False)

        listed, count_line = _listing()

        added = set(listed) - set(listed_before)
        assert added == {
            f"{unconfirmed.pk} {unconfirmed.email}",
            f"{no_app.pk} {no_app.email}",
        }
        assert len(listed) == len(listed_before) + len(added)
        for user in (with_app, inactive, non_staff):
            assert not any(str(user.pk) in line for line in listed)
        assert count_line == (
            f"Active staff without a confirmed authenticator app: {len(listed)}"
        )


def test_the_startup_guard_admits_the_listing_command():
    # manage.py runs every app's ready() first, the startup guard included.
    assert guarded_management_command(["manage.py", LISTING_COMMAND]) is None


@pytest.mark.django_db
class TestStartupCount:
    def test_logs_the_count_when_the_code_step_is_on(self, settings, organization):
        settings.ADMIN_REQUIRE_2FA = True
        baseline = staff_without_confirmed_totp().count()
        no_app = _make_user(organization, "staff-no-app", is_staff=True)
        unconfirmed = _make_user(organization, "staff-unconfirmed", is_staff=True)
        create_totp_device(unconfirmed)
        with_app = _make_user(organization, "staff-with-app", is_staff=True)
        _confirm_authenticator(with_app)
        _make_user(organization, "staff-inactive", is_staff=True, is_active=False)
        _make_user(organization, "customer", is_staff=False)

        with capture_logs() as records:
            _startup_check()

        (record,) = [r for r in records if r["log_level"] == "warning"]
        assert record["event"] == "admin_staff_without_authenticator"
        assert record["count"] == baseline + 2
        # The count only: the line names no account.
        assert set(record) == {"event", "log_level", "setting", "count", "detail"}
        for user in (no_app, unconfirmed):
            assert user.email not in str(record)
            assert str(user.pk) not in str(record)

    def test_logs_nothing_and_runs_no_query_when_off(self, settings, organization):
        settings.ADMIN_REQUIRE_2FA = False
        _make_user(organization, "staff-no-app", is_staff=True)

        with CaptureQueriesContext(connection) as queries, capture_logs() as records:
            _startup_check()

        assert records == []
        assert len(queries) == 0

    @pytest.mark.parametrize("error", [ProgrammingError, OperationalError])
    def test_an_unreadable_database_is_skipped_without_raising(self, settings, error):
        settings.ADMIN_REQUIRE_2FA = True

        with (
            patch(
                "django.db.models.query.QuerySet.count",
                side_effect=error("the database cannot be read"),
            ),
            capture_logs() as records,
        ):
            _startup_check()

        assert [(r["event"], r["log_level"]) for r in records] == [
            ("admin_staff_without_authenticator_unchecked", "debug")
        ]
        assert records[0]["error_type"] == error.__name__

    def test_logs_at_info_when_zero_and_closes_connection_outside_atomic_block(
        self, settings
    ):
        from django.db import connections

        settings.ADMIN_REQUIRE_2FA = True
        default_conn = connections["default"]

        with (
            patch("django.db.models.query.QuerySet.count", return_value=0),
            patch.object(default_conn, "close") as mock_close,
            patch.object(default_conn, "in_atomic_block", False),
            capture_logs() as records,
        ):
            _startup_check()

        assert [(r["event"], r["log_level"]) for r in records] == [
            ("admin_staff_without_authenticator", "info")
        ]
        assert records[0]["count"] == 0
        mock_close.assert_called_once()
