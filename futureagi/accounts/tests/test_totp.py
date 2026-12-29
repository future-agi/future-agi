from datetime import timedelta
from unittest.mock import patch

import pyotp
import pytest
from django.utils import timezone

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.recovery_code import RecoveryCode
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _confirm_with_previous_step(client, totp):
    setup_time = timezone.now() - timedelta(seconds=30)
    with patch("accounts.services.totp_service.timezone.now", return_value=setup_time):
        response = client.post(
            "/accounts/2fa/totp/confirm/", {"code": totp.at(setup_time)}
        )
    assert response.status_code == 200, response.content
    return totp.now()


def _create_workspace_viewer(organization, workspace, email):
    viewer = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="2FA Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        is_active=True,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=viewer,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=viewer,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=org_membership,
        is_active=True,
    )
    return viewer


@pytest.mark.django_db
class TestTOTPSetup:
    def test_totp_setup_returns_qr_and_secret(self, signed_in_client, user):
        """Setup endpoint returns QR code and base32 secret."""
        response = signed_in_client.post("/accounts/2fa/totp/setup/")
        assert response.status_code == 200
        data = response.json()
        assert "qr_code" in data
        assert "secret" in data
        assert "provisioning_uri" in data
        assert data["qr_code"].startswith("data:image/png;base64,")
        assert len(data["secret"]) == 32  # base32 secret length

    def test_workspace_viewer_can_begin_user_owned_totp_setup(
        self, api_client, organization, workspace
    ):
        """Workspace write restrictions must not block user-owned 2FA setup."""
        viewer = _create_workspace_viewer(
            organization,
            workspace,
            "totp-viewer@futureagi.com",
        )
        login = api_client.post(
            "/accounts/token/",
            {"email": viewer.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == 200

        response = api_client.post(
            "/accounts/2fa/totp/setup/",
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {login.json()['access']}",
            HTTP_X_ORGANIZATION_ID=str(organization.id),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 200
        assert UserTOTPDevice.objects.filter(user=viewer, confirmed=False).exists()

    def test_totp_setup_rejects_unknown_request_fields(self, signed_in_client, user):
        response = signed_in_client.post(
            "/accounts/2fa/totp/setup/",
            {"code": "123456"},
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json()["details"] == {
            "non_field_errors": ["This endpoint does not accept a request body."],
            "code": ["Unknown field."],
        }

    def test_totp_confirm_with_valid_code(self, signed_in_client, user):
        """Confirming with correct code activates TOTP and returns recovery codes."""
        # Setup
        response = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = response.json()["secret"]

        # Generate valid code
        totp = pyotp.TOTP(secret)
        code = totp.now()

        # Confirm
        response = signed_in_client.post("/accounts/2fa/totp/confirm/", {"code": code})
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert "recovery_codes" in data
        assert len(data["recovery_codes"]) == 10

        # Verify device is confirmed
        device = UserTOTPDevice.objects.get(user=user)
        assert device.confirmed is True

    def test_totp_confirm_with_invalid_code(self, signed_in_client, user):
        """Confirming with wrong code returns error."""
        signed_in_client.post("/accounts/2fa/totp/setup/")

        response = signed_in_client.post(
            "/accounts/2fa/totp/confirm/", {"code": "000000"}
        )
        assert response.status_code == 400

    def test_totp_confirm_rejects_unknown_request_fields(self, signed_in_client, user):
        response = signed_in_client.post(
            "/accounts/2fa/totp/confirm/",
            {"code": "000000", "totpCode": "000000"},
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json()["details"] == {"totpCode": ["Unknown field."]}

    def test_totp_confirm_replaces_unconfirmed_device(self, signed_in_client, user):
        """Starting setup again replaces unconfirmed device."""
        # First setup
        signed_in_client.post("/accounts/2fa/totp/setup/")
        first_device = UserTOTPDevice.objects.get(user=user)
        first_id = first_device.id

        # Second setup (should replace)
        signed_in_client.post("/accounts/2fa/totp/setup/")
        assert UserTOTPDevice.objects.filter(user=user).count() == 1
        second_device = UserTOTPDevice.objects.get(user=user)
        assert second_device.id != first_id

    def test_totp_disable_requires_valid_code(self, signed_in_client, user):
        """Disable requires current TOTP code."""
        # Setup and confirm TOTP
        response = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = response.json()["secret"]
        totp = pyotp.TOTP(secret)
        next_code = _confirm_with_previous_step(signed_in_client, totp)

        # Try disable with invalid code
        response = signed_in_client.delete(
            "/accounts/2fa/totp/",
            data={"code": "000000"},
            content_type="application/json",
        )
        assert response.status_code == 400

        # Disable with valid code
        response = signed_in_client.delete(
            "/accounts/2fa/totp/",
            data={"code": next_code},
            content_type="application/json",
        )
        assert response.status_code == 200
        assert not UserTOTPDevice.objects.filter(user=user).exists()

    def test_totp_disable_rejects_unknown_fields_before_consuming_recovery_code(
        self, signed_in_client, user
    ):
        """Strict request validation should run before recovery-code verification."""
        response = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = response.json()["secret"]
        totp = pyotp.TOTP(secret)
        confirm_response = signed_in_client.post(
            "/accounts/2fa/totp/confirm/", {"code": totp.now()}
        )
        recovery_code = confirm_response.json()["recovery_codes"][0]

        response = signed_in_client.delete(
            "/accounts/2fa/totp/",
            data={"code": recovery_code, "totpCode": recovery_code},
            content_type="application/json",
        )

        assert response.status_code == 400
        assert response.json()["details"] == {"totpCode": ["Unknown field."]}
        assert UserTOTPDevice.objects.filter(user=user, confirmed=True).exists()
        assert RecoveryCode.objects.filter(user=user, is_used=False).count() == 10

    def test_totp_disable_cleans_up_recovery_codes(self, signed_in_client, user):
        """If last 2FA method, recovery codes are deleted."""
        # Setup and confirm TOTP
        response = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = response.json()["secret"]
        totp = pyotp.TOTP(secret)
        next_code = _confirm_with_previous_step(signed_in_client, totp)

        # Verify recovery codes exist
        assert RecoveryCode.objects.filter(user=user).count() == 10

        # Disable TOTP (last 2FA method)
        signed_in_client.delete(
            "/accounts/2fa/totp/",
            data={"code": next_code},
            content_type="application/json",
        )

        # Recovery codes should be cleaned up
        assert RecoveryCode.objects.filter(user=user).count() == 0

    def test_totp_status_reflects_state(self, signed_in_client, user):
        """Status endpoint shows correct TOTP state."""
        # Initial state - no 2FA
        response = signed_in_client.get("/accounts/2fa/status/")
        assert response.status_code == 200
        data = response.json()
        assert data["two_factor_enabled"] is False
        assert data["methods"]["totp"]["enabled"] is False

        # After setup and confirm
        setup_resp = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = setup_resp.json()["secret"]
        totp = pyotp.TOTP(secret)
        signed_in_client.post("/accounts/2fa/totp/confirm/", {"code": totp.now()})

        response = signed_in_client.get("/accounts/2fa/status/")
        data = response.json()
        assert data["two_factor_enabled"] is True
        assert data["methods"]["totp"]["enabled"] is True
        assert data["recovery_codes_remaining"] == 10
