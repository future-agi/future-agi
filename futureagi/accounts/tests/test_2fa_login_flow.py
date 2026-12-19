import pyotp
import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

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


@pytest.mark.django_db
class TestTwoFactorPasswordStepUniformity:
    """Password step on a two-factor account stays uniform until 2FA finishes."""

    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        cache.clear()
        yield
        cache.clear()

    def _setup_totp(self, user):
        device, _uri, secret = create_totp_device(user)
        totp = pyotp.TOTP(secret)
        confirm_totp_device(user, totp.now())
        return secret

    def test_wrong_and_right_password_return_same_challenge_shape(self, user):
        self._setup_totp(user)
        client = APIClient()

        wrong_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR="198.51.100.61",
        )
        right_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
            REMOTE_ADDR="198.51.100.62",
        )

        assert wrong_resp.status_code == 200
        assert right_resp.status_code == 200
        wrong_data = wrong_resp.json()
        right_data = right_resp.json()
        assert set(wrong_data.keys()) == set(right_data.keys())
        assert wrong_data["requires_two_factor"] is True
        assert right_data["requires_two_factor"] is True
        assert wrong_data["methods"] == right_data["methods"]
        assert wrong_data["challenge_token"] != right_data["challenge_token"]
        assert "access" not in wrong_data
        assert "refresh" not in wrong_data

    def test_wrong_password_challenge_rejects_valid_totp_code(self, user):
        secret = self._setup_totp(user)
        client = APIClient()

        login_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR="198.51.100.63",
        )
        assert login_resp.status_code == 200
        challenge_token = login_resp.json()["challenge_token"]

        verify_resp = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": challenge_token, "code": pyotp.TOTP(secret).now()},
            format="json",
            REMOTE_ADDR="198.51.100.63",
        )
        assert verify_resp.status_code == 400
        body = verify_resp.json()
        assert body["status"] is False
        assert body["message"] == "Invalid code. Please try again."
        assert "access" not in body

    def test_wrong_password_challenge_rejects_valid_recovery_without_consuming(
        self, user, signed_in_client
    ):
        setup_resp = signed_in_client.post("/accounts/2fa/totp/setup/")
        secret = setup_resp.json()["secret"]
        confirm_resp = signed_in_client.post(
            "/accounts/2fa/totp/confirm/",
            {"code": pyotp.TOTP(secret).now()},
        )
        recovery_code = confirm_resp.json()["recovery_codes"][0]

        client = APIClient()
        wrong_login = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR="198.51.100.64",
        )
        assert wrong_login.status_code == 200
        wrong_verify = client.post(
            "/accounts/2fa/verify/recovery/",
            {
                "challenge_token": wrong_login.json()["challenge_token"],
                "code": recovery_code,
            },
            format="json",
            REMOTE_ADDR="198.51.100.64",
        )
        assert wrong_verify.status_code == 400
        assert (
            wrong_verify.json()["message"] == "Invalid or already used recovery code."
        )
        assert "access" not in wrong_verify.json()

        # The recovery code was not consumed and still works with the right password.
        right_login = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
            REMOTE_ADDR="198.51.100.64",
        )
        assert right_login.status_code == 200
        right_verify = client.post(
            "/accounts/2fa/verify/recovery/",
            {
                "challenge_token": right_login.json()["challenge_token"],
                "code": recovery_code,
            },
            format="json",
            REMOTE_ADDR="198.51.100.64",
        )
        assert right_verify.status_code == 200
        assert "access" in right_verify.json()

    def test_wrong_password_challenge_rejects_valid_passkey(self, user):
        import json
        from unittest.mock import patch

        self._setup_totp(user)
        client = APIClient()

        wrong_login = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR="198.51.100.65",
        )
        assert wrong_login.status_code == 200
        challenge_token = wrong_login.json()["challenge_token"]

        session_id = "test-passkey-session-1"
        cache.set(
            f"webauthn_auth_challenge:{session_id}",
            json.dumps({"challenge": "dGVzdC1jaGFsbGVuZ2U"}),
            timeout=300,
        )
        with patch(
            "accounts.views.two_factor_views.verify_authentication",
            return_value=None,
        ) as mock_verify:
            verify_resp = client.post(
                "/accounts/2fa/verify/passkey/",
                {
                    "challenge_token": challenge_token,
                    "session_id": session_id,
                    "credential": {"id": "cred-1"},
                },
                format="json",
                REMOTE_ADDR="198.51.100.65",
            )
        assert verify_resp.status_code == 400
        assert verify_resp.json()["message"] == "Passkey verification failed."
        assert "access" not in verify_resp.json()
        mock_verify.assert_not_called()

    def test_wrong_password_does_not_save_remember_me_and_still_locks_out(self, user):
        from django.conf import settings as django_settings

        self._setup_totp(user)
        client = APIClient()
        peer = "198.51.100.66"

        for _ in range(django_settings.MAX_LOGIN_ATTEMPTS - 1):
            resp = client.post(
                "/accounts/token/",
                {
                    "email": user.email,
                    "password": "wrong-password-1",
                    "remember_me": True,
                },
                format="json",
                REMOTE_ADDR=peer,
            )
            assert resp.status_code == 200
            assert resp.json()["requires_two_factor"] is True

        user.refresh_from_db()
        assert not (user.config or {}).get("remember_me")

        # Final failed attempt reaches the lockout threshold.
        blocked_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR=peer,
        )
        assert blocked_resp.status_code == 400
        result = blocked_resp.json().get("result", blocked_resp.json())
        assert result["error_code"] == "LOGIN_TOO_MANY_ATTEMPTS"

    def test_failure_counter_clears_only_after_2fa_completion(self, user):
        from accounts.services.auth_security_rate import login_attempt_keys

        secret = self._setup_totp(user)
        client = APIClient()
        peer = "198.51.100.67"
        attempts_key, _ = login_attempt_keys(user.email.lower(), peer)

        # One wrong password increments the failure count.
        wrong_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR=peer,
        )
        assert wrong_resp.status_code == 200
        assert cache.get(attempts_key) == 1

        # Right password at step 1 does not clear the counter yet.
        right_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
            REMOTE_ADDR=peer,
        )
        assert right_resp.status_code == 200
        assert cache.get(attempts_key) == 1

        # Completing 2FA clears the failure counter.
        verify_resp = client.post(
            "/accounts/2fa/verify/totp/",
            {
                "challenge_token": right_resp.json()["challenge_token"],
                "code": pyotp.TOTP(secret).now(),
            },
            format="json",
            REMOTE_ADDR=peer,
        )
        assert verify_resp.status_code == 200
        assert cache.get(attempts_key) is None

    def test_deactivated_2fa_account_still_returns_invalid_credentials_on_wrong_password(
        self, user
    ):
        self._setup_totp(user)
        user.is_active = False
        user.save(update_fields=["is_active"])

        client = APIClient()
        resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR="198.51.100.68",
        )
        assert resp.status_code == 400
        result = resp.json().get("result", resp.json())
        assert result["error_code"] == "LOGIN_INVALID_CREDENTIALS"

    def test_wrong_password_challenge_uses_separate_cache_prefix(self, user):
        self._setup_totp(user)
        client = APIClient()

        wrong_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrong-password-1"},
            format="json",
            REMOTE_ADDR="198.51.100.69",
        )
        assert wrong_resp.status_code == 200
        wrong_id = wrong_resp.json()["challenge_token"]
        assert cache.get(f"2fa_challenge:{wrong_id}") is None
        assert cache.get(f"2fa_unverified_challenge:{wrong_id}") is not None

        right_resp = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
            REMOTE_ADDR="198.51.100.70",
        )
        assert right_resp.status_code == 200
        right_id = right_resp.json()["challenge_token"]
        assert cache.get(f"2fa_challenge:{right_id}") is not None
        assert cache.get(f"2fa_unverified_challenge:{right_id}") is None
