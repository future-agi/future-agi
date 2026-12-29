"""Tests for OSS signup closed-by-default and open-mode response parity."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import User


@pytest.mark.django_db
def test_oss_signup_closed_by_default_and_open_mode_responses_match(api_client, user):
    """Self-hosted OSS returns 403 SIGNUP_CLOSED after first owner unless
    SIGNUP_MODE=open or OSS_ALLOW_PUBLIC_SIGNUP=true; in open mode, known and
    unknown emails receive identical status and body."""
    payload_existing = {
        "email": user.email,
        "full_name": "Existing User",
        "company_name": "Org A",
        "password": "StrongPassword!2026",
        "recaptcha_response": "",
    }
    payload_fresh = {
        "email": "fresh-open-mode@futureagi.test",
        "full_name": "Fresh User",
        "company_name": "Org B",
        "password": "StrongPassword!2026",
        "recaptcha_response": "",
    }

    # Closed by default once any user exists (checked before email lookup)
    with (
        patch("accounts.views.signup.is_oss", return_value=True),
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "test", "SIGNUP_MODE": "", "OSS_ALLOW_PUBLIC_SIGNUP": ""},
            clear=False,
        ),
    ):
        closed_known = api_client.post(
            "/accounts/signup/", payload_existing, format="json"
        )
        closed_unknown = api_client.post(
            "/accounts/signup/", payload_fresh, format="json"
        )

    assert closed_known.status_code == status.HTTP_403_FORBIDDEN
    assert closed_unknown.status_code == status.HTTP_403_FORBIDDEN
    assert closed_known.json()["result"]["error_code"] == "SIGNUP_CLOSED"
    assert closed_unknown.json()["result"]["error_code"] == "SIGNUP_CLOSED"

    # Open mode via SIGNUP_MODE=open returns identical 200 status & body
    with (
        patch("accounts.views.signup.is_oss", return_value=True),
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "test", "SIGNUP_MODE": "open"},
            clear=False,
        ),
    ):
        open_known = api_client.post(
            "/accounts/signup/", payload_existing, format="json"
        )
        open_unknown = api_client.post(
            "/accounts/signup/", payload_fresh, format="json"
        )

    assert open_known.status_code == status.HTTP_200_OK, open_known.content
    assert open_unknown.status_code == status.HTTP_200_OK, open_unknown.content
    assert open_known.json() == open_unknown.json()
    assert User.objects.filter(email="fresh-open-mode@futureagi.test").exists()


def _post_signup_as(api_client, email, *, oss, environment, values):
    payload = {
        "email": email,
        "full_name": "Sample Person",
        "company_name": "",
        "recaptcha_response": "",
        **values,
    }
    # ENV_TYPE=local keeps the daily sign-up caps out of these comparisons.
    with (
        patch("accounts.views.signup.is_oss", return_value=oss),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "local", "SIGNUP_MODE": "open", **environment},
            clear=False,
        ),
    ):
        return api_client.post("/accounts/signup/", payload, format="json")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("oss", "allow_any_email", "domain", "values", "field"),
    [
        (True, "true", "acme-corp.example", {"password": "12345678"}, "password"),
        (True, "true", "acme-corp.example", {"password": "Qz7!" * 40}, "password"),
        (True, "true", "acme-corp.example", {"full_name": "N" * 256}, "full_name"),
        (False, "true", "acme-corp.example", {"full_name": "N" * 256}, "full_name"),
        (False, "false", "gmail.com", {}, "email"),
        (False, "true", "blocked-signup.example", {}, "email"),
    ],
)
def test_refused_values_get_the_same_answer_for_every_address(
    api_client, oss, allow_any_email, domain, values, field
):
    from accounts.models import BlockedEmailDomain

    BlockedEmailDomain.objects.create(domain="blocked-signup.example")
    User.objects.create_user(email=f"taken@{domain}", name="Taken Person")
    account_count = User.objects.count()

    known, unknown = (
        _post_signup_as(
            api_client,
            f"{name}@{domain}",
            oss=oss,
            environment={"ALLOW_ANY_EMAIL": allow_any_email},
            values=values,
        )
        for name in ("taken", "fresh")
    )

    assert known.status_code == status.HTTP_400_BAD_REQUEST, known.content
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST, unknown.content
    assert known.json() == unknown.json()
    assert field in known.json()["result"]["field_errors"]
    assert User.objects.count() == account_count


@pytest.mark.django_db
def test_domain_spelling_that_folds_to_ascii_gets_the_same_answer(api_client):
    User.objects.create_user(email="taken@sample-corp.example", name="Taken Person")
    account_count = User.objects.count()

    known, unknown = (
        _post_signup_as(
            api_client,
            f"{name}@\N{LATIN SMALL LETTER LONG S}ample-corp.example",
            oss=True,
            environment={"ALLOW_ANY_EMAIL": "true"},
            values={"password": "StrongPassword!2026"},
        )
        for name in ("taken", "fresh")
    )

    assert known.status_code == status.HTTP_400_BAD_REQUEST, known.content
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST, unknown.content
    assert known.json() == unknown.json()
    assert User.objects.count() == account_count


@pytest.mark.django_db
def test_both_spellings_of_an_internationalized_domain_get_the_same_answer(api_client):
    User.objects.create_user(email="taken@bücher.example", name="Taken Person")
    assert User.objects.filter(email="taken@xn--bcher-kva.example").exists()

    known, unknown = (
        _post_signup_as(
            api_client,
            f"{name}@bücher.example",
            oss=True,
            environment={"ALLOW_ANY_EMAIL": "true"},
            values={"password": "StrongPassword!2026"},
        )
        for name in ("taken", "fresh")
    )

    assert known.status_code == status.HTTP_200_OK, known.content
    assert unknown.status_code == status.HTTP_200_OK, unknown.content
    assert known.json() == unknown.json()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("allow_any_email", "domain", "expected_status"),
    [
        ("false", "sample-corp.example", status.HTTP_200_OK),
        ("false", "gmail.com", status.HTTP_400_BAD_REQUEST),
        ("true", "gmail.com", status.HTTP_200_OK),
    ],
)
def test_saml_member_and_unused_address_get_the_same_answer(
    api_client, allow_any_email, domain, expected_status
):
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.utils import is_work_email
    from saml2_auth.models import SAMLMetadataModel
    from tfc.constants.roles import OrganizationRoles

    organization = Organization.objects.create(name="Sample SAML Organization")
    member = User.objects.create_user(
        email=f"taken@{domain}", name="Taken Person", organization=organization
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={"role": OrganizationRoles.MEMBER, "is_active": True},
    )
    SAMLMetadataModel.objects.create(
        organization=organization,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state="signup-values-relay",
        is_enabled=True,
    )
    # This member is one whom the SAML requirement applies to.
    with pytest.raises(Exception, match="SAML authentication is required"):
        is_work_email(member.email)

    known, unknown = (
        _post_signup_as(
            api_client,
            f"{name}@{domain}",
            oss=True,
            environment={"ALLOW_ANY_EMAIL": allow_any_email},
            values={"password": "StrongPassword!2026"},
        )
        for name in ("taken", "fresh")
    )

    assert known.status_code == expected_status, known.content
    assert unknown.status_code == expected_status, unknown.content
    assert known.json() == unknown.json()


@pytest.mark.django_db
def test_taken_address_hashes_the_password_once(api_client):
    User.objects.create_user(email="taken@sample-corp.example", name="Taken Person")

    with patch("accounts.views.signup.make_password") as hashed:
        response = _post_signup_as(
            api_client,
            "taken@sample-corp.example",
            oss=True,
            environment={"ALLOW_ANY_EMAIL": "true"},
            values={"password": "StrongPassword!2026"},
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    hashed.assert_called_once_with("StrongPassword!2026")


@pytest.mark.django_db
def test_deployment_info_exposes_public_signup_open_for_oss_modes(api_client):
    """GET /api/deployment-info/ exposes public_signup_open so login/register UI
    can stay in sync with SIGNUP_MODE / OSS_ALLOW_PUBLIC_SIGNUP."""
    with patch.dict(
        "os.environ",
        {
            "CLOUD_DEPLOYMENT": "",
            "EE_LICENSE_KEY": "",
            "SIGNUP_MODE": "",
            "OSS_ALLOW_PUBLIC_SIGNUP": "",
        },
        clear=False,
    ):
        resp_closed = api_client.get("/api/deployment-info/")
    assert resp_closed.status_code == status.HTTP_200_OK, resp_closed.content
    assert resp_closed.json()["result"]["public_signup_open"] is False

    with patch.dict(
        "os.environ",
        {
            "CLOUD_DEPLOYMENT": "",
            "EE_LICENSE_KEY": "",
            "SIGNUP_MODE": "open",
            "OSS_ALLOW_PUBLIC_SIGNUP": "",
        },
        clear=False,
    ):
        resp_open = api_client.get("/api/deployment-info/")
    assert resp_open.status_code == status.HTTP_200_OK, resp_open.content
    assert resp_open.json()["result"]["public_signup_open"] is True

    with patch.dict(
        "os.environ",
        {
            "CLOUD_DEPLOYMENT": "",
            "EE_LICENSE_KEY": "",
            "SIGNUP_MODE": "",
            "OSS_ALLOW_PUBLIC_SIGNUP": "true",
        },
        clear=False,
    ):
        resp_legacy = api_client.get("/api/deployment-info/")
    assert resp_legacy.status_code == status.HTTP_200_OK, resp_legacy.content
    assert resp_legacy.json()["result"]["public_signup_open"] is True


@pytest.mark.django_db
def test_oss_open_signup_enforces_per_ip_daily_rate_cap(api_client, user, settings):
    """Real OSS IP-cap test: when SIGNUP_MODE=open outside ENV_TYPE=local/test,
    repeated public-IP sign-ups hit SIGNUP_MAX_PER_IP_PER_DAY with 403
    SIGNUP_IP_RATE_LIMITED."""
    from django.core.cache import caches

    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "oss-signup-ip-cap-test",
        }
    }
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 2
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 10
    settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY = 10
    caches["default"].clear()

    public_ip = "198.51.100.77"
    with (
        patch("accounts.views.signup.is_oss", return_value=True),
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "production", "SIGNUP_MODE": "open"},
            clear=False,
        ),
    ):
        r1 = api_client.post(
            "/accounts/signup/",
            {
                "email": "ipcap1@alpha-org.test",
                "full_name": "Cap One",
                "company_name": "Alpha Org",
                "password": "StrongPassword!2026",
                "recaptcha_response": "",
            },
            format="json",
            REMOTE_ADDR=public_ip,
        )
        r2 = api_client.post(
            "/accounts/signup/",
            {
                "email": "ipcap2@beta-org.test",
                "full_name": "Cap Two",
                "company_name": "Beta Org",
                "password": "StrongPassword!2026",
                "recaptcha_response": "",
            },
            format="json",
            REMOTE_ADDR=public_ip,
        )
        r3 = api_client.post(
            "/accounts/signup/",
            {
                "email": "ipcap3@gamma-org.test",
                "full_name": "Cap Three",
                "company_name": "Gamma Org",
                "password": "StrongPassword!2026",
                "recaptcha_response": "",
            },
            format="json",
            REMOTE_ADDR=public_ip,
        )

    assert r1.status_code == status.HTTP_200_OK, r1.content
    assert r2.status_code == status.HTTP_200_OK, r2.content
    assert r3.status_code == status.HTTP_403_FORBIDDEN, r3.content
    assert r3.json()["result"]["error_code"] == "SIGNUP_IP_RATE_LIMITED"
    assert User.objects.filter(email="ipcap1@alpha-org.test").exists()
    assert User.objects.filter(email="ipcap2@beta-org.test").exists()
    assert not User.objects.filter(email="ipcap3@gamma-org.test").exists()
