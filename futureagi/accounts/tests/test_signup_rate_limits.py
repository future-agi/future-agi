"""Signup caps on accounts created per client IP and per email domain.

Only signups that create an account count against the caps. A slot is taken
atomically before the account is created and given back when no account is
created, so typos and rejected addresses never lock out a real user and
concurrent signups cannot overrun a cap. OSS and local installs are never
capped.
"""

import os
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status
from structlog.testing import capture_logs

from accounts.views.signup import (
    SIGNUP_CAP_MESSAGES,
    _refund_signup_slots,
    _signup_email_domain,
    _signup_ip_bucket,
    _take_signup_slot,
    record_confirmed_signup_domain,
)

IP = "203.0.113.10"
OTHER_IPS = ("203.0.113.11", "203.0.113.12", "203.0.113.13", "203.0.113.14")
DOMAIN = "signup-cap-test.dev"


def _ip_key(ip=IP):
    return f"signup_created_ip_{ip}"


def _domain_key(domain=DOMAIN):
    return f"signup_created_domain_{domain}"


def _unconfirmed_domain_key(domain=DOMAIN):
    return f"signup_unconfirmed_domain_{domain}"


def _confirm_signup(email: str) -> None:
    from accounts.models import User

    user = User.objects.get(email=email.lower())
    record_confirmed_signup_domain(user)


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def no_outbound_email():
    """Signup fans out to third parties; keep these tests off the network."""
    with (
        patch("accounts.views.signup.email_helper") as mail,
        patch("accounts.utils.process_post_registration"),
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
    ):
        yield mail


@pytest.fixture
def capped(no_outbound_email, settings):
    """A deployment where signup is capped and reCAPTCHA is disabled.

    The accounts conftest switches the caps off; this turns on the defaults,
    and a test's own ``override_settings`` still wins.
    """
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 3
    settings.SIGNUP_VERIFIED_MAX_PER_IP_PER_DAY = 20
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 5
    settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY = 500
    from accounts.views import signup as signup_views

    with (
        patch.dict(os.environ, {"ENV_TYPE": "test", "ALLOW_ANY_EMAIL": "true"}),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.RECAPTCHA_ENABLED", False),
        patch(
            "accounts.views.signup.verify_recaptcha",
            wraps=signup_views.verify_recaptcha,
        ) as verified,
    ):
        yield verified


@pytest.fixture
def recaptcha_post(capped: None) -> Iterator[MagicMock]:
    with (
        patch("accounts.views.signup.RECAPTCHA_ENABLED", True),
        patch("accounts.views.signup.RECAPTCHA_SECRET_KEY", "test-key"),
        override_settings(RECAPTCHA_SIGNUP_MIN_SCORE=0.5, RECAPTCHA_HOSTNAMES=()),
        patch("accounts.views.signup.requests.post") as post,
    ):
        post.return_value.json.return_value = {
            "success": True,
            "action": "signup",
            "score": 0.9,
        }
        yield post


@pytest.fixture
def caps_of_one(settings):
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 1
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 1
    settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY = 1


def _signup(api_client, email, ip=IP):
    return api_client.post(
        "/accounts/signup/",
        {
            "email": email,
            "full_name": "Cap Test",
            "company_name": "",
            "recaptcha_response": "token",
            "allow_email": True,
        },
        format="json",
        REMOTE_ADDR=ip,
    )


def _user_exists(email):
    from accounts.models import User

    return User.objects.filter(email=email).exists()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped")
class TestSignupIpCap:
    def test_verification_uses_the_same_ip_count(self, db, api_client, recaptcha_post):
        cache.set(_ip_key(), 2, 60)
        with patch("accounts.views.signup.RECAPTCHA_ENABLED", False):
            assert _signup(api_client, "third@example.invalid").status_code == 200
            refused = _signup(api_client, "fourth@example.invalid")

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.json()["code"] == "SIGNUP_IP_RATE_LIMITED"
        assert not _user_exists("fourth@example.invalid")
        assert cache.get(_ip_key()) == 3
        recaptcha_post.assert_not_called()

        assert _signup(api_client, "fourth@example.invalid").status_code == 200
        recaptcha_post.assert_called_once()
        assert _user_exists("fourth@example.invalid")
        assert cache.get(_ip_key()) == 4

    @pytest.mark.parametrize("limit", [20, 7])
    def test_verified_ip_limit(self, db, api_client, recaptcha_post, settings, limit):
        settings.SIGNUP_VERIFIED_MAX_PER_IP_PER_DAY = limit
        cache.set(_ip_key(), limit - 1, 60)

        assert _signup(api_client, "last@example.invalid").status_code == 200
        refused = _signup(api_client, "next@example.invalid")

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.json()["code"] == "SIGNUP_IP_RATE_LIMITED"
        assert not _user_exists("next@example.invalid")
        assert cache.get(_ip_key()) == limit

    @pytest.mark.parametrize("base, verified", [(0, 20), (3, 0)])
    def test_zero_ip_limit_after_verification(
        self, db, api_client, recaptcha_post, settings, base, verified
    ):
        settings.SIGNUP_MAX_PER_IP_PER_DAY = base
        settings.SIGNUP_VERIFIED_MAX_PER_IP_PER_DAY = verified
        cache.set(_ip_key(), 20, 60)

        assert _signup(api_client, "member@example.invalid").status_code == 200
        assert cache.get(_ip_key()) == 20
        assert cache.get(_unconfirmed_domain_key("example.invalid")) == 1
        assert cache.get(_domain_key("example.invalid")) is None

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=2, SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=0
    )
    def test_cap_counts_successful_signups_then_refuses(self, db, api_client):
        assert _signup(api_client, f"a@{DOMAIN}").status_code == 200
        assert _signup(api_client, f"b@{DOMAIN}").status_code == 200

        with capture_logs() as logs:
            response = _signup(api_client, f"c@{DOMAIN}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        body = response.json()
        assert body["code"] == "SIGNUP_IP_RATE_LIMITED"
        assert body["result"]["error_code"] == "SIGNUP_IP_RATE_LIMITED"
        assert body["result"]["error"] == SIGNUP_CAP_MESSAGES["SIGNUP_IP_RATE_LIMITED"]
        assert not _user_exists(f"c@{DOMAIN}")
        # The refused attempt does not count.
        assert cache.get(_ip_key()) == 2

        events = [e for e in logs if e["event"] == "signup_rate_limited"]
        assert len(events) == 1
        assert events[0]["reason"] == "ip"
        assert events[0]["domain"] == DOMAIN
        assert events[0]["ip"] == IP

    @pytest.mark.parametrize("domain", [DOMAIN, "gmail.com"])
    @override_settings(SIGNUP_MAX_PER_IP_PER_DAY=3)
    def test_refused_at_cap_leaves_the_counter_unchanged(self, db, api_client, domain):
        cache.set(_ip_key(), 3, 60)

        response = _signup(api_client, f"over@{domain}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_IP_RATE_LIMITED"
        assert not _user_exists(f"over@{domain}")
        assert cache.get(_ip_key()) == 3
        # A refused IP takes no domain slot either.
        assert cache.get(_domain_key(domain)) is None

    @override_settings(SIGNUP_MAX_PER_IP_PER_DAY=1)
    def test_other_addresses_are_unaffected(self, db, api_client):
        cache.set(_ip_key(), 1, 60)

        response = _signup(api_client, f"elsewhere@{DOMAIN}", ip=OTHER_IPS[0])

        assert response.status_code == 200
        assert _user_exists(f"elsewhere@{DOMAIN}")

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=1, SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=0
    )
    def test_ipv6_counts_per_64_block(self, db, api_client):
        first = _signup(api_client, f"a@{DOMAIN}", ip="2001:db8:1:2::1")
        refused = _signup(api_client, f"b@{DOMAIN}", ip="2001:DB8:1:2::ffff")
        other_block = _signup(api_client, f"c@{DOMAIN}", ip="2001:db8:1:3::1")

        assert first.status_code == 200
        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.json()["code"] == "SIGNUP_IP_RATE_LIMITED"
        assert not _user_exists(f"b@{DOMAIN}")
        assert other_block.status_code == 200
        assert cache.get(_ip_key("2001:db8:1:2::/64")) == 1

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=1, SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=2
    )
    def test_unreadable_address_skips_only_the_ip_cap(self, db, api_client):
        with (
            patch(
                "accounts.views.signup.get_client_ip", return_value=("unknown", False)
            ),
            capture_logs() as logs,
        ):
            first = _signup(api_client, f"a@{DOMAIN}")
            _confirm_signup(f"a@{DOMAIN}")
            second = _signup(api_client, f"b@{DOMAIN}")
            _confirm_signup(f"b@{DOMAIN}")
            third = _signup(api_client, f"c@{DOMAIN}")

        assert first.status_code == 200
        assert second.status_code == 200
        assert third.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert cache.get(_ip_key("unknown")) is None
        assert cache.get(_ip_key("None")) is None
        skipped = [e for e in logs if e["event"] == "signup_ip_cap_skipped"]
        assert len(skipped) == 3
        assert skipped[0]["reason"] == "unreadable_client_ip"

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=1, SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=0
    )
    @pytest.mark.parametrize("address", ["10.4.0.17", "192.168.1.1", "127.0.0.1"])
    def test_private_or_internal_address_skips_the_ip_cap(
        self, db, api_client, address
    ):
        """Resolution that ends on a proxy inside the deployment (the ingress
        pod's private address) must not put every sign-up in one bucket."""
        with capture_logs() as logs:
            first = _signup(api_client, f"a@{DOMAIN}", ip=address)
            second = _signup(api_client, f"b@{DOMAIN}", ip=address)

        assert first.status_code == 200
        assert second.status_code == 200
        assert cache.get(_ip_key(address)) is None
        skipped = [e for e in logs if e["event"] == "signup_ip_cap_skipped"]
        assert [e["reason"] for e in skipped] == ["non_public_client_ip"] * 2

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=0, SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=0
    )
    def test_zero_disables_the_caps(self, db, api_client):
        cache.set(_ip_key(), 100, 60)
        cache.set(_domain_key(), 100, 60)

        response = _signup(api_client, f"uncapped@{DOMAIN}")

        assert response.status_code == 200
        assert _user_exists(f"uncapped@{DOMAIN}")
        assert cache.get(_ip_key()) == 100
        assert cache.get(_domain_key()) == 100


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped")
class TestSignupDomainCap:
    def test_verified_signup_refunds_ip_slot_at_domain_cap(
        self, db, api_client, recaptcha_post
    ):
        cache.set(_ip_key(), 3, 60)
        cache.set(_domain_key("example.invalid"), 5, 60)

        refused = _signup(api_client, "member@example.invalid")

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert not _user_exists("member@example.invalid")
        assert cache.get(_ip_key()) == 3
        assert cache.get(_domain_key("example.invalid")) == 5

    def test_six_free_mail_signups_are_allowed(self, db, api_client):
        for i in range(6):
            email = f"member{i}@gmail.com"
            response = _signup(api_client, email, ip=OTHER_IPS[i % 2])
            assert response.status_code == status.HTTP_200_OK
            assert _user_exists(email)
            _confirm_signup(email)
        assert cache.get(_domain_key("gmail.com")) == 6

    @pytest.mark.usefixtures("listed_example_provider")
    @pytest.mark.parametrize(
        "domain",
        ["icloud.com", "proton.me", "provider.example.invalid"],
    )
    def test_other_shared_providers_use_the_free_mail_cap(self, db, api_client, domain):
        cache.set(_domain_key(domain), 5, 60)

        response = _signup(api_client, f"sixth@{domain}", ip=OTHER_IPS[0])

        assert response.status_code == status.HTTP_200_OK
        _confirm_signup(f"sixth@{domain}")
        assert cache.get(_domain_key(domain)) == 6

    @pytest.mark.parametrize(
        "domain",
        ["mailinator.com", "inbox.mailinator.com", "example.com"],
    )
    def test_disposable_and_test_domains_keep_the_general_cap(
        self, db, api_client, capped, monkeypatch, domain
    ):
        from tfc.constants import email

        monkeypatch.setattr(
            email,
            "SHARED_MAIL_PROVIDER_DOMAINS",
            email.SHARED_MAIL_PROVIDER_DOMAINS | {domain},
        )
        cache.set(_domain_key(domain), 5, 60)
        address = f"sixth@{domain}"

        response = _signup(api_client, address, ip=OTHER_IPS[0])

        capped.assert_called_once_with("token", action="signup")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert cache.get(_domain_key(domain)) == 5
        assert not _user_exists(address)

    # A look-alike of a shared provider is a different domain: IDNA keeps a
    # Cyrillic letter as punycode (xn--gmil-63d.com), which is not in
    # SHARED_MAIL_PROVIDER_DOMAINS, so it gets the general cap, never the
    # shared-provider one.
    @pytest.mark.parametrize(
        "domain",
        ["gm\N{CYRILLIC SMALL LETTER A}il.com", "xn--gmil-63d.com"],
        ids=["cyrillic", "punycode"],
    )
    def test_look_alike_of_a_shared_provider_keeps_the_general_cap(
        self, db, api_client, domain
    ):
        cache.set(_domain_key("xn--gmil-63d.com"), 5, 60)

        response = _signup(api_client, f"sixth@{domain}", ip=OTHER_IPS[0])

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert cache.get(_domain_key("xn--gmil-63d.com")) == 5

    @pytest.mark.parametrize("domain", [DOMAIN, "team.icloud.com", "zoho.com"])
    def test_general_cap_refuses_sixth_signup(self, db, api_client, domain):
        cache.set(_domain_key(domain), 4, 60)
        assert _signup(api_client, f"fifth@{domain}").status_code == status.HTTP_200_OK
        _confirm_signup(f"fifth@{domain}")

        response = _signup(api_client, f"sixth@{domain}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert not _user_exists(f"sixth@{domain}")
        assert cache.get(_domain_key(domain)) == 5

    def test_company_cap_counts_idna_label_separators(self, db, api_client):
        key = _domain_key("xn--caf-dma.example.invalid")
        cache.set(key, 5, 60)
        address = "sixth@café\N{IDEOGRAPHIC FULL STOP}example.invalid"

        response = _signup(api_client, address)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert cache.get(key) == 5
        assert not _user_exists(address)

    @pytest.mark.parametrize(
        "domain",
        ["gmail.com", "\N{FULLWIDTH LATIN SMALL LETTER G}mail.com"],
        ids=["ascii", "idna"],
    )
    @override_settings(SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY=1)
    def test_free_mail_cap_counts_per_normalized_domain(self, db, api_client, domain):
        assert _signup(api_client, "first@Gmail.COM").status_code == status.HTTP_200_OK
        _confirm_signup("first@Gmail.COM")

        response = _signup(api_client, f"second@{domain}", ip=OTHER_IPS[0])

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert cache.get(_domain_key("gmail.com")) == 1
        assert cache.get(_ip_key(OTHER_IPS[0])) == 0
        other = _signup(api_client, "other@outlook.com")
        assert other.status_code == status.HTTP_200_OK

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=1, SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=2
    )
    def test_cap_holds_across_addresses(self, db, api_client):
        assert _signup(api_client, f"a@{DOMAIN}", ip=OTHER_IPS[0]).status_code == 200
        _confirm_signup(f"a@{DOMAIN}")
        assert _signup(api_client, f"b@{DOMAIN}", ip=OTHER_IPS[1]).status_code == 200
        _confirm_signup(f"b@{DOMAIN}")

        with capture_logs() as logs:
            response = _signup(api_client, f"c@{DOMAIN}", ip=OTHER_IPS[2])

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["result"]["error_code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert not _user_exists(f"c@{DOMAIN}")
        assert cache.get(_domain_key()) == 2
        # The IP slot taken before the domain refusal is given back.
        assert cache.get(_ip_key(OTHER_IPS[2])) == 0

        events = [e for e in logs if e["event"] == "signup_rate_limited"]
        assert [e["reason"] for e in events] == ["domain"]

    @override_settings(SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=1)
    def test_domain_is_case_insensitive(self, db, api_client):
        assert _signup(api_client, f"a@{DOMAIN.upper()}").status_code == 200
        _confirm_signup(f"a@{DOMAIN.upper()}")

        response = _signup(api_client, f"b@{DOMAIN}", ip=OTHER_IPS[0])

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"

    @override_settings(SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=1)
    def test_other_domains_are_unaffected(self, db, api_client):
        cache.set(_domain_key(), 1, 60)

        response = _signup(api_client, "a@another-cap-test.dev")

        assert response.status_code == 200


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped", "caps_of_one")
class TestFailedSignupsDoNotCount:
    def test_recaptcha_refusal_takes_no_slot(self, db, api_client, recaptcha_post):
        recaptcha_post.return_value.json.return_value = {"success": False}

        refused = _signup(api_client, "member@example.invalid")

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        recaptcha_post.assert_called_once()
        assert not _user_exists("member@example.invalid")
        assert cache.get(_ip_key()) is None
        assert cache.get(_domain_key("example.invalid")) is None

    def test_existing_email(self, db, api_client):
        from accounts.models import User

        User.objects.create_user(
            email=f"taken@{DOMAIN}", password="testpassword123", name="Taken"
        )

        response = _signup(api_client, f"taken@{DOMAIN}")

        assert response.status_code == status.HTTP_200_OK
        assert cache.get(_ip_key()) == 1
        assert cache.get(_unconfirmed_domain_key()) == 1
        assert cache.get(_domain_key()) is None
        assert (
            _signup(api_client, f"taken@{DOMAIN}").status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            _signup(api_client, f"fresh@{DOMAIN}").status_code
            == status.HTTP_403_FORBIDDEN
        )

    def test_rejected_address(self, db, api_client):
        """A personal address is refused inside account creation, after the
        slots are taken; they are given back."""
        with patch.dict(os.environ, {"ALLOW_ANY_EMAIL": "false"}):
            response = _signup(api_client, "someone@gmail.com")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"]["error_code"] == "SIGNUP_VALIDATION_FAILED"
        assert cache.get(_ip_key()) == 0
        assert cache.get(_unconfirmed_domain_key("gmail.com")) == 0
        assert cache.get(_domain_key("gmail.com")) is None
        assert _signup(api_client, f"fresh@{DOMAIN}").status_code == 200

    def test_full_width_free_mail_address_is_rejected(self, db, api_client):
        """A compatibility spelling of a free provider is that provider: it is
        refused where a work address is required, and gets no domain slot."""
        email = "someone@\N{FULLWIDTH LATIN SMALL LETTER G}mail.com"
        with patch.dict(os.environ, {"ALLOW_ANY_EMAIL": "false"}):
            response = _signup(api_client, email)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"]["error_code"] == "SIGNUP_VALIDATION_FAILED"
        assert cache.get(_ip_key()) == 0
        assert cache.get(_unconfirmed_domain_key("gmail.com")) == 0
        assert cache.get(_domain_key("gmail.com")) is None

    def test_unexpected_error(self, db, api_client):
        with patch(
            "accounts.views.signup.first_signup", side_effect=RuntimeError("boom")
        ):
            response = _signup(api_client, f"broken@{DOMAIN}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert cache.get(_ip_key()) == 0
        assert cache.get(_unconfirmed_domain_key()) == 0
        assert cache.get(_domain_key()) is None

    def test_unexpected_error_log_names_the_error_type_only(self, db, api_client):
        """The catch-all logs no traceback or message: a database error from
        account creation can quote the submitted address."""
        from django.db import IntegrityError

        email = f"quoted-in-error@{DOMAIN}"
        error = IntegrityError(f"duplicate key value (email)=({email})")
        with (
            patch("accounts.views.signup.first_signup", side_effect=error),
            capture_logs() as logs,
        ):
            response = _signup(api_client, email)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        (record,) = [e for e in logs if e["event"] == "Error during signup"]
        assert record["log_level"] == "error"
        assert record["error_type"] == "IntegrityError"
        assert record["reason"] == "unexpected_error"
        assert "exc_info" not in record
        assert email not in str(record)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("caps_of_one")
class TestUncappedInstalls:
    def test_oss_is_not_capped(self, db, api_client, no_outbound_email):
        cache.set(_ip_key(), 1, 60)
        cache.set(_domain_key(), 1, 60)
        email = f"oss-owner@{DOMAIN}"

        with (
            patch.dict(os.environ, {"ENV_TYPE": "test"}),
            patch("accounts.views.signup.is_oss", return_value=True),
        ):
            response = api_client.post(
                "/accounts/signup/",
                {
                    "email": email,
                    "full_name": "OSS Owner",
                    "company_name": "",
                    "recaptcha_response": "",
                    "password": "Futureagi@45xyz",
                },
                format="json",
                REMOTE_ADDR=IP,
            )

        assert response.status_code == 200
        assert _user_exists(email)
        assert cache.get(_ip_key()) == 1
        assert cache.get(_domain_key()) == 1

    def test_local_is_not_capped(self, db, api_client, no_outbound_email):
        cache.set(_ip_key(), 1, 60)
        cache.set(_domain_key(), 1, 60)
        email = f"local-user@{DOMAIN}"

        with (
            patch.dict(os.environ, {"ENV_TYPE": "local", "ALLOW_ANY_EMAIL": "true"}),
            patch("accounts.views.signup.is_oss", return_value=False),
        ):
            response = _signup(api_client, email)

        assert response.status_code == 200
        assert _user_exists(email)
        assert cache.get(_ip_key()) == 1
        assert cache.get(_domain_key()) == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped")
class TestCacheUnavailable:
    def test_signup_is_refused_while_the_cache_is_down(self, db, api_client):
        broken = MagicMock()
        broken.add.side_effect = RedisConnectionError("unreachable")

        with (
            patch("accounts.views.signup.cache", broken),
            capture_logs() as logs,
        ):
            response = _signup(api_client, f"nocache@{DOMAIN}")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["result"]["error_code"] == "LOGIN_SERVICE_UNAVAILABLE"
        assert not _user_exists(f"nocache@{DOMAIN}")
        events = [e for e in logs if e["event"] == "auth_rate_limit_cache_unavailable"]
        assert len(events) == 1
        assert events[0]["component"] == "signup_rate_limit"
        assert events[0]["fallback"] == "service_unavailable"

    def test_outage_after_the_ip_slot_reports_the_slot_kept(self, db, api_client):
        broken = MagicMock()
        broken.add.side_effect = [True, RedisConnectionError("unreachable")]
        broken.incr.return_value = 1
        broken.decr.side_effect = RedisConnectionError("unreachable")

        with (
            patch("accounts.views.signup.cache", broken),
            capture_logs() as logs,
        ):
            response = _signup(api_client, f"halfway@{DOMAIN}")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert not _user_exists(f"halfway@{DOMAIN}")
        events = [e for e in logs if e["event"] == "auth_rate_limit_cache_unavailable"]
        assert [e["fallback"] for e in events] == [
            "service_unavailable",
            "not_refunded",
        ]

    def test_other_cache_error_gives_the_ip_slot_back(self, db, api_client):
        def take(key):
            if key.startswith(("signup_created_domain_", "signup_unconfirmed_domain_")):
                raise ConnectionInterrupted(connection=None)
            return _take_signup_slot(key)

        with patch("accounts.views.signup._take_signup_slot", side_effect=take):
            response = _signup(api_client, f"cmd-error@{DOMAIN}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not _user_exists(f"cmd-error@{DOMAIN}")
        assert cache.get(_ip_key()) == 0
        assert cache.get(_domain_key()) is None


@pytest.mark.unit
class TestCapKeys:
    def test_ipv4_is_kept(self):
        assert _signup_ip_bucket("203.0.113.10") == "203.0.113.10"

    def test_ipv4_mapped_counts_as_ipv4(self):
        assert _signup_ip_bucket("::ffff:203.0.113.10") == "203.0.113.10"

    def test_ipv6_counts_per_64_whatever_the_case(self):
        assert _signup_ip_bucket("2001:DB8::1") == "2001:db8::/64"
        assert _signup_ip_bucket("2001:db8::ffff:1") == "2001:db8::/64"
        assert _signup_ip_bucket("2001:db8:0:1::1") == "2001:db8:0:1::/64"

    def test_unreadable_address_has_no_bucket(self):
        assert _signup_ip_bucket("unknown") is None
        assert _signup_ip_bucket("") is None

    @pytest.mark.parametrize(
        "address",
        ["127.0.0.1", "::1", "169.254.1.1", "fe80::1", "0.0.0.0", "::ffff:127.0.0.1"],
    )
    def test_deployment_internal_address_has_no_bucket(self, address):
        assert _signup_ip_bucket(address) is None

    def test_domain_is_lowercased(self):
        assert _signup_email_domain('"a@b"@Example.COM') == "example.com"

    def test_internationalised_domain_matches_its_punycode(self):
        assert _signup_email_domain("a@Bücher.de") == "xn--bcher-kva.de"
        assert _signup_email_domain("a@xn--bcher-kva.de") == "xn--bcher-kva.de"


@pytest.mark.unit
class TestSlotHelpers:
    def test_take_counts_up_from_one(self):
        assert _take_signup_slot("signup_created_ip_test") == 1
        assert _take_signup_slot("signup_created_ip_test") == 2

    def test_refund_gives_slots_back(self):
        _take_signup_slot("signup_created_ip_test")
        _take_signup_slot("signup_created_domain_test")

        _refund_signup_slots(["signup_created_ip_test", "signup_created_domain_test"])

        assert cache.get("signup_created_ip_test") == 0
        assert cache.get("signup_created_domain_test") == 0

    def test_refund_of_an_expired_window_is_a_no_op(self):
        _refund_signup_slots(["signup_created_ip_gone"])

        assert cache.get("signup_created_ip_gone") is None

    def test_refund_survives_the_cache_being_down(self):
        broken = MagicMock()
        broken.decr.side_effect = RedisConnectionError("unreachable")

        with patch("accounts.views.signup.cache", broken), capture_logs() as logs:
            _refund_signup_slots(["signup_created_ip_test"])

        events = [e for e in logs if e["event"] == "auth_rate_limit_cache_unavailable"]
        assert [e["fallback"] for e in events] == ["not_refunded"]
        assert events[0]["component"] == "signup_rate_limit"

    def test_concurrent_takes_get_distinct_counts(self):
        counts = []
        lock = threading.Lock()
        start = threading.Barrier(20)

        def take():
            start.wait()
            count = _take_signup_slot("signup_created_ip_race")
            with lock:
                counts.append(count)

        threads = [threading.Thread(target=take) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(counts) == list(range(1, 21))
        assert cache.get("signup_created_ip_race") == 20
