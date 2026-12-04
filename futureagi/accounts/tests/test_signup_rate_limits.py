"""Signup caps on accounts created per client IP, per IPv4 /24, per email
domain and per registered email domain.

Only signups that create an account count against the caps. A slot is taken
atomically before the account is created and given back when no account is
created, so typos and rejected addresses never lock out a real user and
concurrent signups cannot overrun a cap. OSS and local installs are never
capped.
"""

import os
import threading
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
    RecaptchaResult,
    _refund_signup_slots,
    _signup_email_domain,
    _signup_ip_bucket,
    _signup_ip_prefix,
    _signup_registered_domain,
    _take_signup_slot,
)

IP = "203.0.113.10"
OTHER_IPS = ("203.0.113.11", "203.0.113.12", "203.0.113.13", "203.0.113.14")
NET = "203.0.113.0/24"
OTHER_NET_IP = "198.51.100.7"
DOMAIN = "signup-cap-test.dev"
REGISTERED = "example.com"


def _ip_key(ip=IP):
    return f"signup_created_ip_{ip}"


def _domain_key(domain=DOMAIN):
    return f"signup_created_domain_{domain}"


def _net_key(net=NET):
    return f"signup_created_net_{net}"


def _regdomain_key(domain=REGISTERED):
    return f"signup_created_regdomain_{domain}"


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
        patch("accounts.views.signup.track_mixpanel_event"),
    ):
        yield mail


@pytest.fixture
def capped(no_outbound_email, settings):
    """A deployment where signup is capped: not OSS, not local, reCAPTCHA ok.

    The accounts conftest switches the caps off; this turns them all on, and
    a test's own ``override_settings`` still wins.
    """
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 3
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 5
    settings.SIGNUP_MAX_PER_IP_PREFIX_PER_DAY = 10
    settings.SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY = 10
    with (
        patch.dict(os.environ, {"ENV_TYPE": "test", "ALLOW_ANY_EMAIL": "true"}),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch(
            "accounts.views.signup.verify_recaptcha_result",
            return_value=RecaptchaResult(ok=True, score=0.9),
        ),
    ):
        yield


@pytest.fixture
def caps_of_one(settings):
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 1
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 1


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
        # The client IP is not logged.
        assert "ip" not in events[0]
        assert IP not in events[0].values()

    @override_settings(SIGNUP_MAX_PER_IP_PER_DAY=3)
    def test_refused_at_cap_leaves_the_counter_unchanged(self, db, api_client):
        cache.set(_ip_key(), 3, 60)

        response = _signup(api_client, f"over@{DOMAIN}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_IP_RATE_LIMITED"
        assert not _user_exists(f"over@{DOMAIN}")
        assert cache.get(_ip_key()) == 3
        # A refused IP takes no domain slot either.
        assert cache.get(_domain_key()) is None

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
            second = _signup(api_client, f"b@{DOMAIN}")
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
    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=1, SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=2
    )
    def test_cap_holds_across_addresses(self, db, api_client):
        assert _signup(api_client, f"a@{DOMAIN}", ip=OTHER_IPS[0]).status_code == 200
        assert _signup(api_client, f"b@{DOMAIN}", ip=OTHER_IPS[1]).status_code == 200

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
@pytest.mark.usefixtures("capped")
class TestSignupIpPrefixCap:
    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=1,
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=2,
        SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=0,
        SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=0,
    )
    def test_cap_refuses_the_next_address_in_one_24(self, db, api_client):
        assert _signup(api_client, f"a@{DOMAIN}", ip=OTHER_IPS[0]).status_code == 200
        assert _signup(api_client, f"b@{DOMAIN}", ip=OTHER_IPS[1]).status_code == 200

        with capture_logs() as logs:
            response = _signup(api_client, f"c@{DOMAIN}", ip=OTHER_IPS[2])

        assert response.status_code == status.HTTP_403_FORBIDDEN
        body = response.json()
        assert body["result"]["error_code"] == "SIGNUP_IP_RATE_LIMITED"
        assert body["result"]["error"] == SIGNUP_CAP_MESSAGES["SIGNUP_IP_RATE_LIMITED"]
        assert not _user_exists(f"c@{DOMAIN}")
        # The refused attempt does not count.
        assert cache.get(_net_key()) == 2
        # The per-IP slot taken before the /24 refusal is given back.
        assert cache.get(_ip_key(OTHER_IPS[2])) == 0

        events = [e for e in logs if e["event"] == "signup_rate_limited"]
        assert [e["reason"] for e in events] == ["ip_prefix"]

    @override_settings(SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=2)
    def test_another_24_is_unaffected(self, db, api_client):
        cache.set(_net_key(), 2, 60)

        refused = _signup(api_client, f"a@{DOMAIN}", ip=IP)
        elsewhere = _signup(api_client, f"b@{DOMAIN}", ip=OTHER_NET_IP)

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.json()["code"] == "SIGNUP_IP_RATE_LIMITED"
        assert not _user_exists(f"a@{DOMAIN}")
        assert elsewhere.status_code == 200
        assert _user_exists(f"b@{DOMAIN}")
        assert cache.get(_net_key()) == 2
        assert cache.get(_net_key("198.51.100.0/24")) == 1

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=2,
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=1,
        SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=0,
        SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=0,
    )
    def test_ipv6_is_not_counted_by_the_24_cap(self, db, api_client):
        addresses = ("2001:db8:1:2::1", "2001:db8:1:2::2", "2001:db8:1:3::1")

        with patch(
            "accounts.views.signup._take_signup_slot", wraps=_take_signup_slot
        ) as take:
            for number, address in enumerate(addresses):
                response = _signup(api_client, f"v6-{number}@{DOMAIN}", ip=address)
                assert response.status_code == 200

        keys = [call.args[0] for call in take.call_args_list]
        # Only the per-IP cap counts an IPv6 client, per /64.
        assert keys == [
            _ip_key("2001:db8:1:2::/64"),
            _ip_key("2001:db8:1:2::/64"),
            _ip_key("2001:db8:1:3::/64"),
        ]
        assert not any(key.startswith("signup_created_net_") for key in keys)

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=0,
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=1,
        SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=0,
        SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=0,
    )
    def test_private_address_skips_the_24_cap(self, db, api_client):
        with capture_logs() as logs:
            first = _signup(api_client, f"a@{DOMAIN}", ip="10.4.0.17")
            second = _signup(api_client, f"b@{DOMAIN}", ip="10.4.0.18")

        assert first.status_code == 200
        assert second.status_code == 200
        assert cache.get(_net_key("10.4.0.0/24")) is None
        skipped = [e for e in logs if e["event"] == "signup_ip_cap_skipped"]
        assert [e["reason"] for e in skipped] == ["non_public_client_ip"] * 2

    @override_settings(SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=0)
    def test_zero_disables_the_24_cap(self, db, api_client):
        cache.set(_net_key(), 100, 60)

        response = _signup(api_client, f"uncapped@{DOMAIN}")

        assert response.status_code == 200
        assert _user_exists(f"uncapped@{DOMAIN}")
        assert cache.get(_net_key()) == 100


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped")
class TestSignupRegisteredDomainCap:
    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=0,
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=0,
        SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=5,
        SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=2,
    )
    def test_subdomains_share_one_count(self, db, api_client):
        assert _signup(api_client, f"a@a.{REGISTERED}").status_code == 200
        assert _signup(api_client, f"b@b.{REGISTERED}").status_code == 200

        with capture_logs() as logs:
            response = _signup(api_client, f"c@{REGISTERED}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        body = response.json()
        assert body["result"]["error_code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert (
            body["result"]["error"] == SIGNUP_CAP_MESSAGES["SIGNUP_DOMAIN_RATE_LIMITED"]
        )
        assert not _user_exists(f"c@{REGISTERED}")
        assert cache.get(_regdomain_key()) == 2
        # Each exact domain counted once; the refused one is given back.
        assert cache.get(_domain_key(f"a.{REGISTERED}")) == 1
        assert cache.get(_domain_key(f"b.{REGISTERED}")) == 1
        assert cache.get(_domain_key(REGISTERED)) == 0

        events = [e for e in logs if e["event"] == "signup_rate_limited"]
        assert [e["reason"] for e in events] == ["registered_domain"]

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=3,
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=10,
        SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY=5,
        SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=1,
    )
    def test_refusal_gives_back_the_ip_and_24_slots(self, db, api_client):
        cache.set(_regdomain_key(), 1, 60)

        with capture_logs() as logs:
            response = _signup(api_client, f"late@b.{REGISTERED}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert not _user_exists(f"late@b.{REGISTERED}")
        assert cache.get(_regdomain_key()) == 1
        # Every slot taken before the registered-domain refusal is given back.
        assert cache.get(_ip_key()) == 0
        assert cache.get(_net_key()) == 0
        assert cache.get(_domain_key(f"b.{REGISTERED}")) == 0

        events = [e for e in logs if e["event"] == "signup_rate_limited"]
        assert [e["reason"] for e in events] == ["registered_domain"]

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=0,
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=0,
        SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=1,
    )
    def test_a_multi_label_suffix_counts_per_domain_under_it(self, db, api_client):
        first = _signup(api_client, "a@mail.example.co.uk")
        refused = _signup(api_client, "b@hr.example.co.uk")
        other = _signup(api_client, "c@mail.example-two.co.uk")

        assert first.status_code == 200
        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.json()["code"] == "SIGNUP_DOMAIN_RATE_LIMITED"
        assert not _user_exists("b@hr.example.co.uk")
        assert other.status_code == 200
        assert cache.get(_regdomain_key("example.co.uk")) == 1
        assert cache.get(_regdomain_key("example-two.co.uk")) == 1
        assert cache.get(_regdomain_key("co.uk")) is None

    @override_settings(
        SIGNUP_MAX_PER_IP_PER_DAY=0,
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=0,
        SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=1,
    )
    def test_domains_under_an_unknown_suffix_count_apart(self, db, api_client):
        first = _signup(api_client, "a@example-one.com.pl")
        other = _signup(api_client, "b@example-two.com.pl")

        assert first.status_code == 200
        assert other.status_code == 200
        assert cache.get(_regdomain_key("example-one.com.pl")) == 1
        assert cache.get(_regdomain_key("example-two.com.pl")) == 1
        assert cache.get(_regdomain_key("com.pl")) is None

    @override_settings(SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=0)
    def test_zero_disables_the_registered_domain_cap(self, db, api_client):
        cache.set(_regdomain_key(), 100, 60)

        response = _signup(api_client, f"uncapped@a.{REGISTERED}")

        assert response.status_code == 200
        assert _user_exists(f"uncapped@a.{REGISTERED}")
        assert cache.get(_regdomain_key()) == 100

    def test_cap_keys_carry_the_bucket_and_domains_never_the_address(
        self, db, api_client
    ):
        with patch(
            "accounts.views.signup._take_signup_slot", wraps=_take_signup_slot
        ) as take:
            response = _signup(api_client, f"someone@a.{REGISTERED}")

        assert response.status_code == 200
        keys = [call.args[0] for call in take.call_args_list]
        assert keys == [
            _ip_key(),
            _net_key(),
            _domain_key(f"a.{REGISTERED}"),
            _regdomain_key(),
        ]
        assert not any("someone" in key or "@" in key for key in keys)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped")
class TestFailedSignupsGiveBackNetworkAndRegisteredDomainSlots:
    @override_settings(
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=1, SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=1
    )
    def test_unexpected_error(self, db, api_client):
        with patch(
            "accounts.views.signup.first_signup", side_effect=RuntimeError("boom")
        ):
            response = _signup(api_client, f"broken@a.{REGISTERED}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not _user_exists(f"broken@a.{REGISTERED}")
        assert cache.get(_net_key()) == 0
        assert cache.get(_regdomain_key()) == 0
        # With the slots back, the same /24 and registered domain sign up again.
        fresh = _signup(api_client, f"fresh@b.{REGISTERED}", ip=OTHER_IPS[0])
        assert fresh.status_code == 200

    @override_settings(
        SIGNUP_MAX_PER_IP_PREFIX_PER_DAY=1, SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY=1
    )
    def test_existing_email(self, db, api_client):
        from accounts.models import User

        User.objects.create_user(
            email=f"taken@a.{REGISTERED}", password="testpassword123", name="Taken"
        )

        response = _signup(api_client, f"taken@a.{REGISTERED}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert cache.get(_net_key()) is None
        assert cache.get(_regdomain_key()) is None


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped")
class TestSignupRecaptchaScore:
    def test_score_is_kept_on_the_request(self, db, api_client):
        seen = []

        def reserve(request, email):
            seen.append(request.recaptcha_score)
            return None, []

        with patch("accounts.views.signup._reserve_signup_slots", side_effect=reserve):
            response = _signup(api_client, f"scored@{DOMAIN}")

        assert response.status_code == 200
        assert seen == [0.9]

    def test_refused_token_creates_no_account_and_takes_no_slot(self, db, api_client):
        refused = RecaptchaResult(ok=False, score=0.1, reason="score")

        with (
            patch(
                "accounts.views.signup.verify_recaptcha_result", return_value=refused
            ),
            capture_logs() as logs,
        ):
            response = _signup(api_client, f"low-score@{DOMAIN}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not _user_exists(f"low-score@{DOMAIN}")
        assert cache.get(_ip_key()) is None
        assert cache.get(_net_key()) is None
        (failed,) = [e for e in logs if e["event"] == "recaptcha verification failed"]
        assert failed["reason"] == "score"
        # Neither the client IP nor the address goes in that event.
        assert set(failed) <= {"event", "log_level", "reason"}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("capped", "caps_of_one")
class TestFailedSignupsDoNotCount:
    def test_existing_email(self, db, api_client):
        from accounts.models import User

        User.objects.create_user(
            email=f"taken@{DOMAIN}", password="testpassword123", name="Taken"
        )

        response = _signup(api_client, f"taken@{DOMAIN}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert cache.get(_ip_key()) is None
        assert cache.get(_domain_key()) is None
        assert _signup(api_client, f"fresh@{DOMAIN}").status_code == 200

    def test_rejected_address(self, db, api_client):
        """A personal address is refused inside account creation, after the
        slots are taken; they are given back."""
        with patch.dict(os.environ, {"ALLOW_ANY_EMAIL": "false"}):
            response = _signup(api_client, "someone@gmail.com")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"]["error_code"] == "SIGNUP_VALIDATION_FAILED"
        assert cache.get(_ip_key()) == 0
        assert cache.get(_domain_key("gmail.com")) == 0
        assert _signup(api_client, f"fresh@{DOMAIN}").status_code == 200

    def test_unexpected_error(self, db, api_client):
        with patch(
            "accounts.views.signup.first_signup", side_effect=RuntimeError("boom")
        ):
            response = _signup(api_client, f"broken@{DOMAIN}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert cache.get(_ip_key()) == 0
        assert cache.get(_domain_key()) == 0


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
            if key.startswith("signup_created_domain_"):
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

    def test_ipv4_counts_in_its_24(self):
        assert _signup_ip_prefix("203.0.113.10") == "203.0.113.0/24"
        assert _signup_ip_prefix("203.0.113.255") == "203.0.113.0/24"
        assert _signup_ip_prefix("198.51.100.7") == "198.51.100.0/24"

    def test_ipv4_mapped_counts_in_the_ipv4_24(self):
        bucket = _signup_ip_bucket("::ffff:192.0.2.33")
        assert _signup_ip_prefix(bucket) == "192.0.2.0/24"

    def test_ipv6_and_missing_buckets_have_no_24(self):
        assert _signup_ip_prefix(_signup_ip_bucket("2001:db8::1")) is None
        assert _signup_ip_prefix("2001:db8::/64") is None
        assert _signup_ip_prefix(None) is None

    @pytest.mark.parametrize(
        ("domain", "expected"),
        [
            ("example.com", "example.com"),
            ("a.example.com", "example.com"),
            ("b.mail.example.com", "example.com"),
            ("example.co.uk", "example.co.uk"),
            ("mail.example.co.uk", "example.co.uk"),
            ("hr.mail.example.co.uk", "example.co.uk"),
            ("co.uk", "co.uk"),
            ("a.example.org.uk", "example.org.uk"),
            ("a.example.com.au", "example.com.au"),
            ("a.example.co.jp", "example.co.jp"),
            ("a.example.edu.au", "example.edu.au"),
            ("a.example.ac.nz", "example.ac.nz"),
            ("a.example.ac.jp", "example.ac.jp"),
            ("a.example.ne.jp", "example.ne.jp"),
            ("a.example.com.ar", "example.com.ar"),
            ("a.example.com.hk", "example.com.hk"),
            ("a.example.co.il", "example.co.il"),
            ("a.xn--bcher-kva.example", "xn--bcher-kva.example"),
            ("a.example.com.", "example.com"),
            ("localhost", "localhost"),
            ("example.de", "example.de"),
            # A country code whose last two labels are not in the built-in set:
            # the whole domain, so that no unknown suffix is one shared count.
            ("a.example.com.uy", "a.example.com.uy"),
            ("a.example.com.uy.", "a.example.com.uy"),
            ("example.com.pl", "example.com.pl"),
            ("hr.example.com.pl", "hr.example.com.pl"),
            ("a.example.net.ua", "a.example.net.ua"),
            ("a.example.sch.uk", "a.example.sch.uk"),
            ("a.example.de", "a.example.de"),
            # Country codes used like generic top-level domains group as .com.
            ("a.example.io", "example.io"),
            ("b.mail.example.ai", "example.ai"),
            # ...unless the second level is a common public one.
            ("a.example.com.io", "a.example.com.io"),
            ("a.example.org.ai", "a.example.org.ai"),
            # A shared parent counts each tenant on its own.
            ("contoso.onmicrosoft.com", "contoso.onmicrosoft.com"),
            ("onmicrosoft.com", "onmicrosoft.com"),
            ("team-one.github.io", "team-one.github.io"),
            ("app-one.herokuapp.com", "app-one.herokuapp.com"),
            ("a.site-one.vercel.app", "a.site-one.vercel.app"),
        ],
    )
    def test_registered_domain(self, domain, expected):
        assert _signup_registered_domain(domain) == expected

    def test_registered_domain_of_an_address(self):
        domain = _signup_email_domain("someone@Mail.Example.CO.UK")
        assert _signup_registered_domain(domain) == "example.co.uk"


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
