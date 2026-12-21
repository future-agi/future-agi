"""Tests for email domain normalization, trailing dots, test-domain subdomains,
and GCP Marketplace disposable-domain normalization."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from accounts.gcp_marketplace_utils import process_signup
from tfc.constants.email import (
    EmailDomainKind,
    classify_email_domain,
    default_organization_name,
    is_disposable_email_domain,
    normalize_email_domain,
)


class TestEmailDomainNormalization:
    @pytest.mark.parametrize(
        "domain",
        [
            "mailinator.com.",
            "sub.mailinator.com.",
            "MAILINATOR.COM.",
            "mailinator.com\u3002",
        ],
    )
    def test_trailing_dot_domain_is_normalized_before_disposable_suffix_walk(
        self, domain
    ):
        assert normalize_email_domain(domain).endswith("mailinator.com")
        assert is_disposable_email_domain(domain) is True
        assert classify_email_domain(domain) is EmailDomainKind.DISPOSABLE

    def test_never_disposable_exception_survives_trailing_dot(self):
        assert is_disposable_email_domain("agent.qq.com.") is False

    @pytest.mark.parametrize(
        "domain",
        [
            "example.com",
            "sub.example.com",
            "deep.sub.example.com.",
            "team.github.com",
            "users.noreply.github.com",
        ],
    )
    def test_test_domains_and_their_subdomains_do_not_count_as_company_domains(
        self, domain
    ):
        assert classify_email_domain(domain) is EmailDomainKind.TEST
        assert default_organization_name(f"alice@{domain}") == ""

    def test_similar_non_subdomain_remains_company_domain(self):
        assert classify_email_domain("notexample.com") is EmailDomainKind.COMPANY
        assert default_organization_name("alice@notexample.com") == "notexample"

    @pytest.mark.parametrize(
        "email",
        [
            "tester@mailinator.com.",
            "tester@sub.mailinator.com.",
            "tester@mailinator\uff0ecom",
        ],
    )
    def test_gcp_marketplace_disposable_check_normalizes_domain(self, email):
        with (
            patch(
                "accounts.gcp_marketplace_utils.read_onboarding_token",
                return_value={"procurement_account_id": "proc-norm"},
            ),
            pytest.raises(
                ValueError, match="Disposable email addresses are not accepted"
            ),
        ):
            process_signup(
                onboarding_token="tok-norm",
                email=email,
                full_name="Test User",
            )
