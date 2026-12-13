import base64
import uuid
from datetime import timedelta

import pyotp
import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from accounts.middleware.require_2fa import Require2FAMiddleware
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.tests.personal_keys import personal_key_for
from model_hub.models.api_key import mask_key
from simulate.tests.test_coding_agent_key import _job, _versioned
from tfc.constants.levels import Level
from tfc.permissions.rbac import IsOrganizationAdmin
from tfc.tests.sign_in import sign_in

FIRST_CHECKS_URL = "/accounts/first-checks/"
AFFECTED_KEYS_URL = "/accounts/organization/2fa-policy/affected-keys/"
# A Langfuse-compatible route that accepts HTTP Basic key credentials.
LANGFUSE_HEALTH_URL = "/api/public/health"
RL_LIST_ENVIRONMENTS_URL = "/simulate/api/rl/v1/list_environments"
REQUIRE_2FA_MIDDLEWARE = "accounts.middleware.require_2fa.Require2FAMiddleware"


def _require_2fa(organization, *, started_ago=timedelta(days=30), grace_days=7):
    """Turn the organization's Require-2FA policy on, ``started_ago`` ago."""
    organization.require_2fa = True
    organization.require_2fa_enforced_at = timezone.now() - started_ago
    organization.require_2fa_grace_period_days = grace_days
    organization.save()
    organization.refresh_from_db()


def _with_2fa_middleware(settings):
    """Run Require2FAMiddleware, which adds the grace headers to responses."""
    middleware = list(settings.MIDDLEWARE)
    if REQUIRE_2FA_MIDDLEWARE not in middleware:
        middleware.append(REQUIRE_2FA_MIDDLEWARE)
    settings.MIDDLEWARE = middleware


def _hosted_harness(settings):
    """The hosted harness settings the RL front door and coding agent routes use."""
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"


def _enroll_totp(user):
    _device, _uri, secret = create_totp_device(user)
    confirm_totp_device(user, pyotp.TOTP(secret).now())


def _member(organization, *, level=Level.MEMBER, active=True):
    """A user of ``organization`` with an active membership at ``level``."""
    role = Level.LEVEL_TO_ORG_STRING[level]
    member = User.objects.create_user(
        email=f"synthetic-{uuid.uuid4().hex[:12]}@example.invalid",
        name="Synthetic Member",
        organization=organization,
        organization_role=role,
        is_active=active,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    return member


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _basic_client(key):
    """A client sending the key pair as HTTP Basic credentials, as the Langfuse
    SDK does."""
    pair = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Basic {pair}")
    return client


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
        """A personal API key is checked against its user's second factor when the
        org requires 2FA."""
        key = OrgApiKey.objects.create(
            organization=organization,
            user=user,
            type="user",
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

    def test_drf_non_require_2fa_org_unaffected(self, signed_in_client, organization):
        """Members in orgs without Require-2FA are never blocked or warned."""
        organization.require_2fa = False
        organization.require_2fa_enforced_at = None
        organization.save()

        response = signed_in_client.get("/accounts/first-checks/")
        assert response.status_code == 200
        assert "X-2FA-Required" not in response

    def test_system_key_is_exempt_after_grace(self, user, organization, settings):
        """A system key is a machine key: the missing second factor of the user it
        acts as neither stops it nor adds the grace headers."""
        _with_2fa_middleware(settings)
        key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic system key", organization=organization, type="system"
        )
        _require_2fa(organization)

        response = _key_client(key).get(FIRST_CHECKS_URL)

        assert response.status_code == 200, response.content
        assert "X-2FA-Required" not in response

    def test_rl_trainer_key_is_exempt_after_grace(self, user, organization, settings):
        """An RL trainer key acts as its minter, who has no second factor, and is
        served on the RL front door; a person's key there is checked."""
        _hosted_harness(settings)
        trainer_key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic trainer key",
            organization=organization,
            type="rl_trainer",
            minted_by=user,
        )
        person_key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic person key",
            organization=organization,
            type="user",
            user=user,
        )
        _require_2fa(organization)

        served = APIClient().get(
            RL_LIST_ENVIRONMENTS_URL,
            HTTP_X_API_KEY=f"{trainer_key.api_key}:{trainer_key.secret_key}",
        )
        assert served.status_code == 200, served.content
        assert "X-2FA-Required" not in served

        stopped = APIClient().get(
            RL_LIST_ENVIRONMENTS_URL,
            HTTP_X_API_KEY=f"{person_key.api_key}:{person_key.secret_key}",
        )
        assert stopped.status_code == 403
        assert stopped.json()["code"] == "2fa_required"

    def test_coding_agent_key_is_exempt_after_grace(
        self, user, organization, workspace, settings
    ):
        """A coding agent key acts as its minter, who has no second factor, and is
        served on its environment; a person's key on the same route is checked."""
        _hosted_harness(settings)
        settings.HARNESS_VERSIONING_ENABLED = True
        environment = _versioned(_job(workspace))
        coding_key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic coding agent key",
            organization=organization,
            workspace=workspace,
            type="coding_agent",
            minted_by=user,
            simulation_environment_id=environment.id,
        )
        person_key = personal_key_for(
            user, organization, workspace=workspace, name="Synthetic person key"
        )
        _require_2fa(organization)
        path = f"/simulate/api/harness-environments/{environment.id}/"

        served = _key_client(coding_key).get(path)
        assert served.status_code == 200, served.content
        assert "X-2FA-Required" not in served

        stopped = _key_client(person_key).get(path)
        assert stopped.status_code == 403
        assert stopped.json()["code"] == "2fa_required"

    def test_personal_key_during_grace_gets_grace_headers(
        self, user, organization, settings
    ):
        _with_2fa_middleware(settings)
        key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic person key",
            organization=organization,
            type="user",
            user=user,
        )
        _require_2fa(organization, started_ago=timedelta(0))

        response = _key_client(key).get(FIRST_CHECKS_URL)

        assert response.status_code == 200, response.content
        assert response.get("X-2FA-Required") == "grace-period"
        assert response.get("X-2FA-Grace-Ends")

    def test_personal_key_over_basic_auth_is_checked_after_grace(
        self, user, organization
    ):
        """Langfuse Basic credentials get the same check as the X-Api-Key headers,
        and the same machine key exemption."""
        person_key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic person key",
            organization=organization,
            type="user",
            user=user,
        )
        system_key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic system key", organization=organization, type="system"
        )
        _require_2fa(organization)

        stopped = _basic_client(person_key).get(LANGFUSE_HEALTH_URL)
        assert stopped.status_code == 403
        assert stopped.json()["code"] == "2fa_required"

        served = _basic_client(system_key).get(LANGFUSE_HEALTH_URL)
        assert served.status_code == 200, served.content

    def test_affected_keys_list_personal_keys_of_users_without_2fa(
        self, signed_in_client, user, organization, workspace
    ):
        """An admin with 2FA sees each usable personal key whose user has no
        second factor, with that user; never a machine key, a key of a user with a
        second factor, or a key that cannot be used."""
        _enroll_totp(user)
        member = _member(organization)
        listed = personal_key_for(
            member, organization, workspace=workspace, name="Synthetic member key"
        )

        def other_key(**fields):
            return OrgApiKey.no_workspace_objects.create(
                organization=organization, workspace=workspace, **fields
            )

        other_key(name="Disabled", type="user", user=member, enabled=False)
        other_key(name="Deleted", type="user", user=member, deleted=True)
        other_key(
            name="Expired",
            type="user",
            user=member,
            expires_at=timezone.now() - timedelta(days=1),
        )
        other_key(name="System", type="system")
        other_key(
            name="Coding agent",
            type="coding_agent",
            minted_by=member,
            simulation_environment_id=uuid.uuid4(),
        )
        other_key(name="Trainer", type="rl_trainer", minted_by=member)
        # The admin has an authenticator app.
        other_key(name="Admin", type="user", user=user)
        # A member with a passkey.
        with_passkey = _member(organization)
        WebAuthnCredential.objects.create(
            user=with_passkey,
            credential_id=f"synthetic-{uuid.uuid4().hex}",
            public_key="synthetic-public-key",
        )
        other_key(name="Passkey member", type="mcp", user=with_passkey)
        # A deactivated member.
        deactivated = _member(organization, active=False)
        other_key(name="Deactivated member", type="user", user=deactivated)
        # A member of another organization.
        elsewhere = Organization.objects.create(name="Synthetic other organization")
        OrgApiKey.no_workspace_objects.create(
            name="Elsewhere",
            organization=elsewhere,
            type="user",
            user=_member(elsewhere),
        )
        _require_2fa(organization)

        response = signed_in_client.get(AFFECTED_KEYS_URL)

        assert response.status_code == 200, response.content
        data = response.json()
        assert data["require_2fa"] is True
        assert data["status"] == "enforced"
        grace_end = organization.require_2fa_enforced_at + timedelta(days=7)
        ends_at = parse_datetime(data["grace_ends_at"])
        assert abs(ends_at - grace_end) < timedelta(seconds=1)
        assert [row["id"] for row in data["keys"]] == [str(listed.id)]
        row = data["keys"][0]
        assert row["api_key"] == mask_key(listed.api_key)
        assert row["api_key"] != listed.api_key
        assert "secret_key" not in row
        assert row["name"] == "Synthetic member key"
        assert row["type"] == "user"
        assert row["workspace_id"] == str(workspace.id)
        assert row["workspace_name"] == workspace.name
        assert row["user_id"] == str(member.id)
        assert row["user_name"] == member.name
        assert row["user_email"] == member.email

    @pytest.mark.parametrize("policy", ["off", "grace"])
    def test_affected_keys_are_listed_before_enforcement(
        self, signed_in_client, user, organization, workspace, policy
    ):
        """Admins can preview the keys while the policy is off or in its grace
        period."""
        _enroll_totp(user)
        member = _member(organization)
        listed = personal_key_for(
            member, organization, workspace=workspace, name="Synthetic member key"
        )
        if policy == "grace":
            _require_2fa(organization, started_ago=timedelta(0))

        response = signed_in_client.get(AFFECTED_KEYS_URL)

        assert response.status_code == 200, response.content
        data = response.json()
        assert data["status"] == policy
        assert data["require_2fa"] is (policy == "grace")
        if policy == "off":
            assert data["grace_ends_at"] is None
        else:
            grace_end = organization.require_2fa_enforced_at + timedelta(days=7)
            ends_at = parse_datetime(data["grace_ends_at"])
            assert abs(ends_at - grace_end) < timedelta(seconds=1)
        assert [row["id"] for row in data["keys"]] == [str(listed.id)]

    def test_affected_keys_need_an_organization_admin(self, organization, workspace):
        member = _member(organization)
        personal_key_for(
            member, organization, workspace=workspace, name="Synthetic member key"
        )

        response = sign_in(member, workspace=workspace).get(AFFECTED_KEYS_URL)

        assert response.status_code == 403
        assert response.json()["detail"] == IsOrganizationAdmin.message
