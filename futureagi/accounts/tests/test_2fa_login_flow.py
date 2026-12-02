import pyotp
import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from accounts.models.totp_device import UserTOTPDevice
from accounts.services.recovery_service import (
    generate_recovery_codes,
    get_remaining_count,
)
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.services.two_factor_challenge import create_challenge, validate_challenge


@pytest.mark.django_db
class TestLoginWithout2FA:
    def test_login_without_2fa_unchanged(self, user):
        """Users without 2FA get tokens directly."""
        client = APIClient()
        response = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()
        assert "access" in data
        assert "refresh" in data
        assert "requires_two_factor" not in data


@pytest.mark.django_db
class TestLoginWith2FA:
    def _setup_totp_for_user(self, user):
        """Helper: set up and confirm TOTP for a user, return secret."""
        device, uri, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        confirm_totp_device(user, totp.now())
        return secret

    def test_login_with_2fa_returns_challenge(self, user):
        """Users with 2FA get challenge token, not JWT."""
        self._setup_totp_for_user(user)

        client = APIClient()
        response = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["requires_two_factor"] is True
        assert "challenge_token" in data
        assert "totp" in data["methods"]
        assert "recovery" in data["methods"]
        # Should NOT contain JWT tokens
        assert "access" not in data

    def test_2fa_challenge_expires(self, user):
        """Challenge token expires after TTL."""
        methods = ["totp", "recovery"]
        challenge_id = create_challenge(user, methods)

        # Delete from cache to simulate expiry
        cache.delete(f"2fa_challenge:{challenge_id}")

        result = validate_challenge(challenge_id)
        assert result is None

    def test_2fa_challenge_single_use(self, user):
        """Challenge token can't be reused after consumption."""
        secret = self._setup_totp_for_user(user)

        client = APIClient()
        login_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        challenge_token = login_resp.json()["challenge_token"]

        # First verification should succeed
        totp = pyotp.TOTP(secret)
        verify_resp = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": challenge_token, "code": totp.now()},
            format="json",
        )
        assert verify_resp.status_code == 200

        # Second attempt with same challenge should fail
        verify_resp2 = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": challenge_token, "code": totp.now()},
            format="json",
        )
        assert verify_resp2.status_code == 400

    def test_2fa_challenge_rate_limit(self, user):
        """Max 5 attempts per challenge."""
        methods = ["totp", "recovery"]
        challenge_id = create_challenge(user, methods)

        # Use up all attempts
        for _ in range(5):
            validate_challenge(challenge_id)

        # 6th attempt should return None (rate limited)
        result = validate_challenge(challenge_id)
        assert result is None

    def test_full_login_with_totp(self, user):
        """Full login flow: email+password -> challenge -> TOTP -> tokens."""
        secret = self._setup_totp_for_user(user)

        client = APIClient()

        # Phase 1: credentials
        login_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert login_resp.status_code == 200
        challenge_token = login_resp.json()["challenge_token"]

        # Phase 2: TOTP verification
        totp = pyotp.TOTP(secret)
        verify_resp = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": challenge_token, "code": totp.now()},
            format="json",
        )
        assert verify_resp.status_code == 200
        tokens = verify_resp.json()
        assert "access" in tokens
        assert "refresh" in tokens

    def test_full_login_with_recovery(self, user, signed_in_client):
        """Full login flow: email+password -> challenge -> recovery -> tokens."""
        # Setup TOTP via API to get recovery codes
        setup_resp = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = setup_resp.json()["secret"]
        totp = pyotp.TOTP(secret)
        confirm_resp = signed_in_client.post(
            "/accounts/2fa/totp/confirm/", {"code": totp.now()}
        )
        recovery_codes = confirm_resp.json()["recovery_codes"]

        # Login
        client = APIClient()
        login_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        challenge_token = login_resp.json()["challenge_token"]

        # Verify with recovery code
        verify_resp = client.post(
            "/accounts/2fa/verify/recovery/",
            {"challenge_token": challenge_token, "code": recovery_codes[0]},
            format="json",
        )
        assert verify_resp.status_code == 200
        assert "access" in verify_resp.json()

    def test_verify_totp_invalid_code(self, user):
        """Wrong TOTP code during login verify is rejected."""
        self._setup_totp_for_user(user)
        client = APIClient()
        login_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert login_resp.status_code == 200
        challenge_token = login_resp.json()["challenge_token"]

        verify_resp = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": challenge_token, "code": "000001"},
            format="json",
        )
        assert verify_resp.status_code == 400
        body = verify_resp.json()
        assert body["status"] is False
        assert body["code"] == "invalid"
        assert body["message"] == "Invalid code. Please try again."
        assert "access" not in body

    def test_verify_totp_missing_challenge(self, user):
        """Missing/invalid challenge token is rejected."""
        self._setup_totp_for_user(user)
        client = APIClient()
        verify_resp = client.post(
            "/accounts/2fa/verify/totp/",
            {
                "challenge_token": "00000000-0000-0000-0000-000000000000",
                "code": "123456",
            },
            format="json",
        )
        assert verify_resp.status_code == 400
        body = verify_resp.json()
        assert body["status"] is False
        assert body["code"] == "invalid"
        assert body["message"] == "Invalid or expired verification session."
        assert "access" not in body

    def test_verify_recovery_invalid_code(self, user, signed_in_client):
        """Wrong recovery code during login verify is rejected."""
        setup_resp = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = setup_resp.json()["secret"]
        totp = pyotp.TOTP(secret)
        signed_in_client.post("/accounts/2fa/totp/confirm/", {"code": totp.now()})

        client = APIClient()
        login_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        challenge_token = login_resp.json()["challenge_token"]
        verify_resp = client.post(
            "/accounts/2fa/verify/recovery/",
            {"challenge_token": challenge_token, "code": "WRONGCODE1"},
            format="json",
        )
        assert verify_resp.status_code == 400
        body = verify_resp.json()
        assert "access" not in body
        assert body["status"] is False
        assert body["code"] == "invalid"
        assert body["message"] == "Invalid or already used recovery code."

    def test_verify_totp_refuses_a_deactivated_account(self, user):
        """An account deactivated after the password step gets no tokens, and
        the session is refused before the code is checked."""
        secret = self._setup_totp_for_user(user)
        challenge_token = str(create_challenge(user, ["totp", "recovery"]))
        user.is_active = False
        user.save(update_fields=["is_active"])

        verify_resp = APIClient().post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": challenge_token, "code": pyotp.TOTP(secret).now()},
            format="json",
        )

        assert verify_resp.status_code == 400
        body = verify_resp.json()
        assert body["status"] is False
        assert body["message"] == "Invalid verification session."
        assert "access" not in body
        assert "refresh" not in body
        # A checked code would have stamped the device; it stays untouched.
        assert UserTOTPDevice.objects.get(user=user).last_used_at is None

    def test_verify_recovery_refuses_a_deactivated_account(self, user):
        """An account deactivated after the password step gets no tokens, and
        its recovery code is not spent."""
        self._setup_totp_for_user(user)
        recovery_codes = generate_recovery_codes(user)
        remaining = get_remaining_count(user)
        assert remaining == len(recovery_codes)
        challenge_token = str(create_challenge(user, ["totp", "recovery"]))
        user.is_active = False
        user.save(update_fields=["is_active"])
        client = APIClient()

        verify_resp = client.post(
            "/accounts/2fa/verify/recovery/",
            {"challenge_token": challenge_token, "code": recovery_codes[0]},
            format="json",
        )

        assert verify_resp.status_code == 400
        body = verify_resp.json()
        assert body["status"] is False
        assert body["message"] == "Invalid verification session."
        assert "access" not in body
        assert "refresh" not in body
        assert get_remaining_count(user) == remaining

        # The same code still works once the account is active again.
        user.is_active = True
        user.save(update_fields=["is_active"])
        retry = client.post(
            "/accounts/2fa/verify/recovery/",
            {"challenge_token": challenge_token, "code": recovery_codes[0]},
            format="json",
        )
        assert retry.status_code == 200, retry.content
        assert "access" in retry.json()
        assert get_remaining_count(user) == remaining - 1


@pytest.mark.django_db
def test_totp_completion_accepts_pending_invite_from_another_org(user):
    """2FA completion must accept a pending invite, not only password login.

    A user with TOTP never reaches the password-login accept loop. The
    session is issued by issue_tokens after /accounts/2fa/verify/totp/.
    """
    from accounts.models.organization import Organization
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    secret = TestLoginWith2FA()._setup_totp_for_user(user)
    other = Organization.objects.create(name="Inviting Org")
    other_ws = Workspace.objects.create(
        name="Inviting Default",
        organization=other,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=other_ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=other,
        target_email=user.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(other_ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
    )

    client = APIClient()
    login_resp = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login_resp.status_code == 200
    assert login_resp.json()["requires_two_factor"] is True
    membership.refresh_from_db()
    assert membership.is_active is False

    verify_resp = client.post(
        "/accounts/2fa/verify/totp/",
        {
            "challenge_token": login_resp.json()["challenge_token"],
            "code": pyotp.TOTP(secret).now(),
        },
        format="json",
    )
    assert verify_resp.status_code == 200
    assert "access" in verify_resp.json()

    membership.refresh_from_db()
    invite.refresh_from_db()
    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
        user=user, workspace=other_ws
    )
    assert membership.is_active is True
    assert workspace_membership.is_active is True
    assert invite.status == InviteStatus.ACCEPTED
