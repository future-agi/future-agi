"""Email domains blocked from Django admin, checked on every new account."""

from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.admin.sites import site as admin_site
from django.core.exceptions import ValidationError
from django.test import RequestFactory
from rest_framework import status

PASSWORD = "Quartz-Sparrow-9867!"


@pytest.fixture
def no_outbound_email():
    with (
        patch("accounts.views.signup.email_helper") as mail,
        patch("accounts.utils.process_post_registration"),
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
    ):
        yield mail


def _payload(email):
    return {
        "email": email,
        "full_name": "Probe Account",
        "company_name": "",
        "password": PASSWORD,
    }


def _deployment(monkeypatch, *, cloud=False):
    monkeypatch.setattr(settings, "CLOUD_DEPLOYMENT", "US" if cloud else "")


def _block(domain, **fields):
    from accounts.models import BlockedEmailDomain

    return BlockedEmailDomain.objects.create(domain=domain, **fields)


@pytest.mark.django_db
class TestDomainLookup:
    def test_a_blocked_domain_is_blocked(self):
        from accounts.utils import is_blocked_email_domain

        _block("spam-domain.example")

        assert is_blocked_email_domain("spam-domain.example")
        assert is_blocked_email_domain("someone@spam-domain.example")

    def test_subdomains_of_a_blocked_domain_are_blocked(self):
        from accounts.utils import is_blocked_email_domain

        _block("spam-domain.example")

        assert is_blocked_email_domain("mail.spam-domain.example")
        assert is_blocked_email_domain("deep.nested.spam-domain.example")

    def test_a_blocked_subdomain_does_not_block_its_parent(self):
        from accounts.utils import is_blocked_email_domain

        _block("spam.my.id")

        assert not is_blocked_email_domain("acme.my.id")
        assert not is_blocked_email_domain("my.id")

    def test_an_unlisted_domain_is_not_blocked(self):
        from accounts.utils import is_blocked_email_domain

        _block("spam-domain.example")

        assert not is_blocked_email_domain("acmecorp.example")
        assert not is_blocked_email_domain("notspam-domain.example")
        assert not is_blocked_email_domain("")

    def test_a_bare_tld_row_never_matches(self):
        """Only a row created outside the admin form can be a bare TLD; even
        then it must not block every address under it."""
        from accounts.utils import is_blocked_email_domain

        _block("com")

        assert not is_blocked_email_domain("acmecorp.com")
        assert not is_blocked_email_domain("com")

    def test_the_domain_is_stored_normalized(self):
        from accounts.utils import is_blocked_email_domain

        row = _block("  @Spam-Domain.Example. ")

        assert row.domain == "spam-domain.example"
        assert is_blocked_email_domain("SOMEONE@SPAM-DOMAIN.EXAMPLE")

    def test_an_internationalized_domain_matches_the_signup_lookup(self):
        """Stored as the same punycode the sign-up lookup compares against."""
        from accounts.utils import is_blocked_email_domain

        row = _block("bücher.example")

        assert row.domain == "xn--bcher-kva.example"
        assert is_blocked_email_domain("someone@BÜCHER.example")
        assert is_blocked_email_domain("someone@xn--bcher-kva.example")

    @pytest.mark.parametrize(
        "value", ["someone@spam-domain.example", "com", "spam domain.example", "@"]
    )
    def test_admin_validation_rejects_what_is_not_a_domain(self, value):
        from accounts.models import BlockedEmailDomain

        with pytest.raises(ValidationError):
            BlockedEmailDomain(domain=value).full_clean()

    def test_admin_validation_rejects_a_duplicate_after_normalizing(self):
        from accounts.models import BlockedEmailDomain

        _block("spam-domain.example")

        with pytest.raises(ValidationError):
            BlockedEmailDomain(domain="@SPAM-DOMAIN.example.").full_clean()


@pytest.mark.django_db
class TestFirstSignup:
    def test_cloud_rejects_a_blocked_domain_and_creates_nothing(
        self, no_outbound_email, monkeypatch
    ):
        from accounts.models import Organization, User
        from accounts.utils import EmailDomainBlocked, first_signup

        _block("spam-domain.example")
        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        _deployment(monkeypatch, cloud=True)
        orgs = Organization.objects.count()

        with pytest.raises(EmailDomainBlocked):
            first_signup(_payload("probe77@spam-domain.example"))

        assert not User.objects.filter(email="probe77@spam-domain.example").exists()
        assert Organization.objects.count() == orgs

    def test_the_block_applies_when_any_email_is_allowed(
        self, no_outbound_email, monkeypatch
    ):
        """Self-hosted installs accept any address by default; a domain the
        operator blocked on purpose stays blocked."""
        from accounts.utils import EmailDomainBlocked, first_signup

        _block("spam-domain.example")
        monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
        _deployment(monkeypatch)

        with pytest.raises(EmailDomainBlocked):
            first_signup(_payload("Probe77@Mail.Spam-Domain.example"))

    def test_an_unblocked_domain_still_signs_up(self, no_outbound_email, monkeypatch):
        from accounts.utils import first_signup

        _block("spam-domain.example")
        monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
        _deployment(monkeypatch)

        user = first_signup(_payload("solo.dev@acmecorp.example"))

        assert user.email == "solo.dev@acmecorp.example"

    def test_self_hosted_still_accepts_a_disposable_list_domain(
        self, no_outbound_email, monkeypatch
    ):
        """The in-code disposable list only applies where a work email is
        required; the admin table does not change that."""
        from accounts.utils import first_signup

        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        _deployment(monkeypatch)

        user = first_signup(_payload("solo.dev@mailinator.com"))

        assert user.email == "solo.dev@mailinator.com"


@pytest.mark.django_db
@patch.dict("os.environ", {"ENV_TYPE": "local"})
def test_signup_endpoint_returns_a_field_error_for_a_blocked_domain(
    api_client, no_outbound_email
):
    from accounts.models import User
    from accounts.utils import SIGNUP_DOMAIN_BLOCKED_MESSAGE

    _block("spam-domain.example")

    response = api_client.post(
        "/accounts/signup/",
        {
            "email": "probe77@spam-domain.example",
            "password": "SecurePass123!",
            "full_name": "Probe Account",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.json()
    assert SIGNUP_DOMAIN_BLOCKED_MESSAGE in str(body)
    assert not User.objects.filter(email="probe77@spam-domain.example").exists()


@pytest.mark.django_db
def test_marketplace_signups_refuse_a_blocked_domain():
    from accounts.aws_marketplace_utils import (
        AWSMarketplaceUserError,
        _reject_disposable_email,
    )
    from accounts.utils import SIGNUP_DOMAIN_BLOCKED_MESSAGE

    _block("spam-domain.example")

    with pytest.raises(AWSMarketplaceUserError) as refusal:
        _reject_disposable_email("buyer@spam-domain.example")
    assert refusal.value.user_message == SIGNUP_DOMAIN_BLOCKED_MESSAGE
    _reject_disposable_email("buyer@acmecorp.example")


@pytest.mark.django_db
def test_gcp_marketplace_signup_refuses_a_blocked_domain():
    from accounts.gcp_marketplace_utils import process_signup
    from accounts.utils import SIGNUP_DOMAIN_BLOCKED_MESSAGE

    _block("spam-domain.example")

    with (
        patch(
            "accounts.gcp_marketplace_utils.read_onboarding_token",
            return_value={"procurement_account_id": "acct-1"},
        ),
        pytest.raises(ValueError, match=SIGNUP_DOMAIN_BLOCKED_MESSAGE),
    ):
        process_signup("token", "buyer@spam-domain.example", "Buyer")


@pytest.mark.django_db
class TestAdmin:
    def _admin(self):
        from accounts.models import BlockedEmailDomain

        return admin_site._registry[BlockedEmailDomain]

    def test_the_admin_records_who_added_a_domain(self, user):
        from accounts.models import BlockedEmailDomain

        request = RequestFactory().post("/admin/")
        request.user = user
        row = BlockedEmailDomain(domain="spam-domain.example")

        self._admin().save_model(request, row, form=None, change=False)

        row.refresh_from_db()
        assert row.added_by == user.email

    def test_existing_users_links_to_accounts_on_the_domain(self, user):
        from accounts.models import User

        domain = user.email.rsplit("@", 1)[-1]
        row = _block(domain)
        expected = User.objects.filter(email__iendswith=f"@{domain}").count()

        shown = str(self._admin().existing_users(row))

        assert f">{expected}<" in shown
        assert f"?q={domain}" in shown

    def test_existing_users_is_not_on_the_list_page(self):
        assert "existing_users" not in self._admin().list_display
