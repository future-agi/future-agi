from datetime import timedelta

import pyotp
import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from django.utils import timezone

from accounts.middleware.require_2fa import Require2FAMiddleware
from accounts.services.totp_service import confirm_totp_device, create_totp_device


@pytest.mark.django_db
class TestOrgTwoFactorEnforcement:
    def test_org_2fa_policy_default_off(self, auth_client):
        """Org doesn't require 2FA by default."""
        response = auth_client.get("/accounts/organization/2fa-policy/")
        assert response.status_code == 200
        data = response.json()
        assert data["require_2fa"] is False

    def test_enable_2fa_policy(self, signed_in_client, user, organization):
        """Admin with 2FA enabled can enable 2FA requirement."""
        # Admin must have 2FA on their own account first. ``signed_in_client``
        # signed in before this, and the session loads the user afresh, so it
        # sees the confirmed device.
        device, _, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        confirm_totp_device(user, totp.now())

        response = signed_in_client.put(
            "/accounts/organization/2fa-policy/",
            {"require_2fa": True, "require_2fa_grace_period_days": 14},
            content_type="application/json",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["require_2fa"] is True
        assert data["require_2fa_grace_period_days"] == 14
        assert data["require_2fa_enforced_at"] is not None

    def test_enable_2fa_policy_requires_actor_2fa_envelope(self, signed_in_client):
        response = signed_in_client.put(
            "/accounts/organization/2fa-policy/",
            {"require_2fa": True, "require_2fa_grace_period_days": 14},
            content_type="application/json",
        )

        assert response.status_code == 400
        data = response.json()
        assert data["status"] is False
        assert data["type"] == "validation_error"
        assert data["code"] == "invalid"
        assert (
            data["detail"]
            == "You must enable two-factor authentication on your own account before requiring it for the organization."
        )
        assert data["message"] == data["detail"]
        assert data["error"] == data["detail"]
        assert data["result"] == data["detail"]

    def test_2fa_policy_rejects_camel_case_request_fields(self, signed_in_client):
        response = signed_in_client.put(
            "/accounts/organization/2fa-policy/",
            {"require2fa": True, "gracePeriodDays": 14},
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json()["details"] == {
            "require_2fa": ["This field is required."],
            "gracePeriodDays": ["Unknown field."],
            "require2fa": ["Unknown field."],
        }

    def test_2fa_policy_rejects_out_of_range_grace_period_before_state_change(
        self, signed_in_client, organization
    ):
        organization.require_2fa = False
        organization.require_2fa_grace_period_days = 7
        organization.require_2fa_enforced_at = None
        organization.save()

        response = signed_in_client.put(
            "/accounts/organization/2fa-policy/",
            {"require_2fa": False, "require_2fa_grace_period_days": 31},
            content_type="application/json",
        )

        assert response.status_code == 400
        assert "require_2fa_grace_period_days" in response.json()["details"]
        organization.refresh_from_db()
        assert organization.require_2fa is False
        assert organization.require_2fa_grace_period_days == 7
        assert organization.require_2fa_enforced_at is None

    def test_disable_2fa_policy_clears_enforcement_timestamp(
        self, signed_in_client, organization
    ):
        organization.require_2fa = True
        organization.require_2fa_grace_period_days = 14
        organization.require_2fa_enforced_at = timezone.now() - timedelta(days=1)
        organization.save()

        response = signed_in_client.put(
            "/accounts/organization/2fa-policy/",
            {"require_2fa": False, "require_2fa_grace_period_days": 6},
            content_type="application/json",
        )

        assert response.status_code == 200
        data = response.json()
        assert data["require_2fa"] is False
        assert data["require_2fa_grace_period_days"] == 6
        assert data["require_2fa_enforced_at"] is None
        organization.refresh_from_db()
        assert organization.require_2fa is False
        assert organization.require_2fa_grace_period_days == 6
        assert organization.require_2fa_enforced_at is None

    def test_2fa_policy_grace_period(self, user, organization):
        """Access allowed during grace period with headers."""
        organization.require_2fa = True
        organization.require_2fa_enforced_at = timezone.now()
        organization.require_2fa_grace_period_days = 7
        organization.save()

        factory = RequestFactory()
        request = factory.get("/accounts/first-checks/")
        request.user = user
        request.organization = organization

        dummy_response = HttpResponse("OK")
        middleware = Require2FAMiddleware(lambda req: dummy_response)
        response = middleware(request)

        # Within grace period — allowed but with header
        assert response.status_code == 200
        assert response.get("X-2FA-Required") == "grace-period"

    def test_2fa_policy_blocks_after_grace(self, user, organization):
        """Access restricted after grace period."""
        organization.require_2fa = True
        organization.require_2fa_enforced_at = timezone.now() - timedelta(days=30)
        organization.require_2fa_grace_period_days = 7
        organization.save()

        factory = RequestFactory()
        request = factory.get("/accounts/first-checks/")
        request.user = user
        request.organization = organization

        middleware = Require2FAMiddleware(lambda req: HttpResponse("OK"))
        response = middleware(request)

        assert response.status_code == 403
        import json

        data = json.loads(response.content)
        assert data["code"] == "2fa_required"

    def test_2fa_compliant_user_not_blocked(self, user, organization):
        """Users with 2FA are never blocked."""
        # Setup 2FA for user
        device, uri, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        confirm_totp_device(user, totp.now())

        # Enable 2FA with expired grace period
        organization.require_2fa = True
        organization.require_2fa_enforced_at = timezone.now() - timedelta(days=30)
        organization.require_2fa_grace_period_days = 7
        organization.save()

        factory = RequestFactory()
        request = factory.get("/accounts/first-checks/")
        request.user = user
        request.organization = organization

        dummy_response = HttpResponse("OK")
        middleware = Require2FAMiddleware(lambda req: dummy_response)
        response = middleware(request)

        # Should NOT be blocked
        assert response.status_code == 200

    def test_2fa_setup_endpoints_always_accessible(
        self, signed_in_client, organization, user
    ):
        """2FA setup endpoints exempt from enforcement."""
        # Enable 2FA with expired grace period
        organization.require_2fa = True
        organization.require_2fa_enforced_at = timezone.now() - timedelta(days=30)
        organization.require_2fa_grace_period_days = 7
        organization.save()

        # 2FA setup endpoints should still work
        response = signed_in_client.get("/accounts/2fa/status/")
        assert response.status_code == 200

        response = signed_in_client.post("/accounts/2fa/totp/setup/")
        assert response.status_code == 200

    def test_member_list_shows_2fa_status(self, auth_client, user):
        """User-info includes 2FA status."""
        response = auth_client.get("/accounts/user-info/")
        assert response.status_code == 200
        data = response.json()
        assert "has_2fa_enabled" in data
        assert data["has_2fa_enabled"] is False

    def test_drf_jwt_blocked_after_grace_and_unblocked_after_enrollment(
        self, signed_in_client, user, organization
    ):
        """JWT-authenticated member without 2FA is blocked on regular endpoints
        after grace expiry, allowed on exempt endpoints, and unblocked once 2FA
        is confirmed.
        """
        organization.require_2fa = True
        organization.require_2fa_enforced_at = timezone.now() - timedelta(days=30)
        organization.require_2fa_grace_period_days = 7
        organization.save()

        # Regular endpoint is blocked with 403 2fa_required
        blocked = signed_in_client.get("/accounts/first-checks/")
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "2fa_required"

        # Exempt auth/2FA-enrollment endpoints remain accessible
        assert signed_in_client.get("/accounts/user-info/").status_code == 200
        assert signed_in_client.get("/accounts/2fa/status/").status_code == 200
        assert signed_in_client.get("/accounts/passkeys/").status_code == 200

        # Enroll and confirm TOTP -> regular endpoint works immediately
        _device, _uri, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        confirm_totp_device(user, totp.now())

        allowed = signed_in_client.get("/accounts/first-checks/")
        assert allowed.status_code == 200
        assert "X-2FA-Required" not in allowed

    def test_drf_api_key_blocked_after_grace_and_unblocked_after_enrollment(
        self, user, organization
    ):
        """API-key-authenticated requests are also enforced when org requires 2FA."""
        from rest_framework.test import APIClient

        from accounts.models import OrgApiKey

        key = OrgApiKey.objects.create(
            organization=organization,
            user=user,
            name="2fa-enforcement-test-key",
            enabled=True,
        )
        client = APIClient()
        client.credentials(
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
        )

        organization.require_2fa = True
        organization.require_2fa_enforced_at = timezone.now() - timedelta(days=30)
        organization.require_2fa_grace_period_days = 7
        organization.save()

        blocked = client.get("/accounts/first-checks/")
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "2fa_required"

        _device, _uri, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        confirm_totp_device(user, totp.now())

        allowed = client.get("/accounts/first-checks/")
        assert allowed.status_code == 200

    def test_drf_jwt_grace_period_sets_headers(
        self, signed_in_client, organization, settings
    ):
        """During active grace period, DRF responses succeed with X-2FA-Required headers."""
        from rest_framework.test import APIClient

        middleware = list(settings.MIDDLEWARE)
        if "accounts.middleware.require_2fa.Require2FAMiddleware" not in middleware:
            middleware.append("accounts.middleware.require_2fa.Require2FAMiddleware")
        settings.MIDDLEWARE = middleware

        organization.require_2fa = True
        organization.require_2fa_enforced_at = timezone.now()
        organization.require_2fa_grace_period_days = 7
        organization.save()

        client = APIClient()
        auth_header = signed_in_client._credentials.get("HTTP_AUTHORIZATION")
        if auth_header:
            client.credentials(HTTP_AUTHORIZATION=auth_header)
        response = client.get("/accounts/first-checks/")
        assert response.status_code == 200
        assert response.get("X-2FA-Required") == "grace-period"
        assert response.get("X-2FA-Grace-Ends")

    def test_drf_non_require_2fa_org_unaffected(
        self, signed_in_client, organization
    ):
        """Members in orgs without Require-2FA are never blocked or warned."""
        organization.require_2fa = False
        organization.require_2fa_enforced_at = None
        organization.save()

        response = signed_in_client.get("/accounts/first-checks/")
        assert response.status_code == 200
        assert "X-2FA-Required" not in response
