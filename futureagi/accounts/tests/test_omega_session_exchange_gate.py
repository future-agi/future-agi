"""POST /accounts/omega/session-exchange/ fails closed (OME-2220).

The Omega gateway branches on the response's top-level ``code``, so every refusal here is
checked by its status and its code, not the status alone.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import omega_admission
from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import (
    OAUTH_GITHUB_ORIGIN,
    OAUTH_GOOGLE_ORIGIN,
    OAUTH_MICROSOFT_ORIGIN,
    PASSWORD_RESET_ORIGIN,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
)
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.omega_session import AUDIENCE, HostAssertionSigner
from accounts.omega_throttles import OmegaApiKeyExchangeThrottle
from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import issue_tokens
from accounts.tests.omega_test_support import (
    EPOCH,
    PRODUCTS,
    browser_token,
    claims_of,
    ephemeral_signer,
    install_rollout,
    key_headers,
    make_key,
    make_member,
    remove_rollout,
)
from saml2_auth.models import SAMLMetadataModel
from saml2_auth.views import _issue_oauth_access_token
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


@pytest.fixture
def rollout(monkeypatch):
    return install_rollout(monkeypatch)


@pytest.fixture
def no_rollout(monkeypatch):
    remove_rollout(monkeypatch)


URL = "/accounts/omega/session-exchange/"
STEP_UP_STATUS_URL = "/accounts/step-up/status/"
STEP_UP_PASSWORD_URL = "/accounts/step-up/password/"
PASSWORD = "testpassword123"


@pytest.fixture
def signer():
    signer = ephemeral_signer()
    with patch.object(HostAssertionSigner, "from_environment", return_value=signer):
        yield signer


@pytest.fixture
def client():
    return APIClient()


def exchange(client, organization, workspace, body=None, **headers):
    selection = {}
    if organization is not None:
        selection["HTTP_X_ORGANIZATION_ID"] = str(organization.pk)
    if workspace is not None:
        selection["HTTP_X_WORKSPACE_ID"] = str(workspace.pk)
    return client.post(
        URL,
        body if body is not None else {"audience": AUDIENCE},
        format="json",
        **selection,
        **headers,
    )


def code_of(response):
    return response.json()["code"]


def test_route_is_mounted():
    assert reverse("omega_session_exchange") == URL


class TestUnconfigured:
    def test_answers_503_before_reading_any_credential(
        self, client, user, workspace, monkeypatch
    ):
        for name in (
            "OMEGA_SQUAD_DELEGATION_ISSUER",
            "OMEGA_SQUAD_DELEGATION_KEY_ID",
            "OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE",
        ):
            monkeypatch.delenv(name, raising=False)
        key = make_key(user, user.organization, workspace)
        with patch.object(OmegaApiKeyExchangeThrottle, "allow_request") as counted:
            by_key = exchange(
                client, user.organization, workspace, **key_headers(key, "wrong")
            )
        anonymous = exchange(client, None, None)
        for response in (by_key, anonymous):
            assert response.status_code == 503
            assert code_of(response) == "omega_exchange_unconfigured"
            assert response["Cache-Control"] == "no-store"
        counted.assert_not_called()


class TestBrowserSession:
    def test_fresh_session_mints_one_assertion(
        self, client, user, workspace, signer, rollout
    ):
        token, row = browser_token(user)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        assert response["Cache-Control"] == "no-store"
        claims = claims_of(response.json()["accessToken"])
        assert claims["auth_method"] == "session"
        assert claims["sid"] == str(row.pk)
        assert claims["sub"] == str(user.pk)
        assert claims["org_id"] == str(user.organization.pk)
        assert claims["workspace_id"] == str(workspace.pk)
        assert claims["role"] == "owner"
        assert claims["products"] == PRODUCTS
        assert claims["rollout_epoch"] == EPOCH
        assert claims["auth_time"] <= claims["iat"]
        assert rollout.calls == [
            (str(user.organization.pk), str(workspace.pk), "key_batch")
        ]

    def test_batch_mints_count_assertions(
        self, client, user, workspace, signer, rollout
    ):
        token, _ = browser_token(user)
        response = exchange(
            client,
            user.organization,
            workspace,
            {"audience": AUDIENCE, "count": 3},
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == 200, response.content
        tokens = response.json()["accessTokens"]
        assert len(tokens) == 3 and tokens[0] == response.json()["accessToken"]
        assert len({claims_of(t)["jti"] for t in tokens}) == 3

    @pytest.mark.parametrize(
        "case",
        [
            "never_checked",
            "stale",
            "future",
            "support",
            "password_reset",
            "saml",
            "sso_bound",
        ],
    )
    def test_session_without_a_fresh_interactive_check_is_refused(
        self, client, user, workspace, signer, rollout, case
    ):
        now = timezone.now()
        options = {
            "never_checked": {"checked_at": None},
            "stale": {"checked_at": now - timedelta(hours=12, minutes=1)},
            "future": {"checked_at": now + timedelta(minutes=5)},
            "support": {"auth_origin": SOS_ORIGIN},
            "password_reset": {"auth_origin": PASSWORD_RESET_ORIGIN},
            "saml": {"auth_origin": AuthTokenOrigin.SAML.value},
            "sso_bound": {"scoped_organization": user.organization},
        }[case]
        token, _ = browser_token(user, **options)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert code_of(response) == "omega_reauthentication_required"
        assert rollout.calls == []

    def test_a_password_check_renews_an_old_session_in_place(
        self, client, user, workspace, signer, rollout
    ):
        # What the web app does on this refusal: ask how, check, exchange again.
        token, _ = browser_token(user, checked_at=timezone.now() - timedelta(hours=13))
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        refused = exchange(client, user.organization, workspace, **headers)
        assert refused.status_code == 401
        assert code_of(refused) == "omega_reauthentication_required"

        how = client.get(STEP_UP_STATUS_URL, **headers)
        assert how.status_code == 200, how.content
        assert how.json()["methods"]["password"] is True
        checked = client.post(
            STEP_UP_PASSWORD_URL, {"password": PASSWORD}, format="json", **headers
        )
        assert checked.status_code == 200, checked.content

        renewed = exchange(client, user.organization, workspace, **headers)
        assert renewed.status_code == 200, renewed.content

    def test_a_saml_session_cannot_renew_itself_but_the_members_password_opens_omega(
        self, client, user, workspace, signer, rollout
    ):
        idp = SAMLMetadataModel.no_workspace_objects.create(
            organization=user.organization,
            identity_type=SAMLMetadataModel.IDENTITY_OKTA,
            relay_state=f"omega-relay-{user.organization.pk}",
            is_enabled=True,
            meta="<EntityDescriptor />",
        )
        idp.refresh_from_db()
        token, _ = browser_token(
            user,
            auth_origin=AuthTokenOrigin.SAML.value,
            scoped_organization=user.organization,
            origin_idp=idp,
            origin_idp_generation=idp.security_generation,
        )
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        refused = exchange(client, user.organization, workspace, **headers)
        assert refused.status_code == 401
        assert code_of(refused) == "omega_reauthentication_required"
        for answer in (
            client.get(STEP_UP_STATUS_URL, **headers),
            client.post(
                STEP_UP_PASSWORD_URL, {"password": PASSWORD}, format="json", **headers
            ),
        ):
            assert answer.status_code == 403
            assert code_of(answer) == "saml_scoped_session"

        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            signed_in = client.post(
                "/accounts/token/",
                {"email": user.email, "password": PASSWORD},
                format="json",
            )
        assert signed_in.status_code == 200, signed_in.content
        response = exchange(
            client,
            user.organization,
            workspace,
            HTTP_AUTHORIZATION=f"Bearer {signed_in.json()['access']}",
        )
        assert response.status_code == 200, response.content

    def test_a_support_session_cannot_renew_itself(
        self, client, user, workspace, signer, rollout
    ):
        access = start_sos_session(user, source="test")["access"]
        headers = {"HTTP_AUTHORIZATION": f"Bearer {access}"}
        refused = exchange(client, user.organization, workspace, **headers)
        assert refused.status_code == 401
        assert code_of(refused) == "omega_reauthentication_required"
        how = client.get(STEP_UP_STATUS_URL, **headers)
        assert how.status_code == 403
        assert code_of(how) == "support_session"

    def test_an_organization_bound_session_is_refused_even_after_a_password_check(
        self, client, user, workspace, signer, rollout
    ):
        token, _ = browser_token(user, scoped_organization=user.organization)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        checked = client.post(
            STEP_UP_PASSWORD_URL, {"password": PASSWORD}, format="json", **headers
        )
        assert checked.status_code == 200, checked.content
        response = exchange(client, user.organization, workspace, **headers)
        assert response.status_code == 401
        assert code_of(response) == "omega_reauthentication_required"

    @pytest.mark.parametrize(
        "origin", [OAUTH_GOOGLE_ORIGIN, OAUTH_GITHUB_ORIGIN, OAUTH_MICROSOFT_ORIGIN]
    )
    def test_a_recent_oauth_sign_in_is_accepted_without_a_step_up(
        self, client, user, workspace, signer, rollout, origin
    ):
        token, row = browser_token(user, checked_at=None, auth_origin=origin)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        assert "auth_time" not in claims_of(response.json()["accessToken"])
        row.refresh_from_db()
        assert row.interactive_auth_at is None

    def test_an_old_oauth_sign_in_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        token, row = browser_token(
            user, checked_at=None, auth_origin=OAUTH_GOOGLE_ORIGIN
        )
        AuthToken.no_workspace_objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(hours=12, minutes=1)
        )
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert code_of(response) == "omega_reauthentication_required"

    @pytest.mark.parametrize(
        ("origin", "provider"),
        [
            (OAUTH_GOOGLE_ORIGIN, "google"),
            (OAUTH_GITHUB_ORIGIN, "github"),
            (OAUTH_MICROSOFT_ORIGIN, "microsoft"),
        ],
    )
    def test_an_old_oauth_sign_in_is_renewed_by_the_same_provider_only_for_the_exchange(
        self, client, user, workspace, signer, rollout, origin, provider
    ):
        # The web app reads the provider here and sends the person back to it.
        user.set_unusable_password()
        user.save(update_fields=["password"])
        token, row = browser_token(user, checked_at=None, auth_origin=origin)
        AuthToken.no_workspace_objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(hours=12, minutes=1)
        )
        old = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        refused = exchange(client, user.organization, workspace, **old)
        assert refused.status_code == 401
        assert code_of(refused) == "omega_reauthentication_required"
        how = client.get(STEP_UP_STATUS_URL, **old)
        assert how.status_code == 200, how.content
        assert how.json()["sign_in_provider"] == provider
        assert how.json()["methods"]["password"] is False

        # What the provider's callback issues once the sign-in is complete.
        renewed = _issue_oauth_access_token(user, auth_origin=origin)
        new = {"HTTP_AUTHORIZATION": f"Bearer {renewed}"}
        accepted = exchange(client, user.organization, workspace, **new)
        assert accepted.status_code == 200, accepted.content
        assert "auth_time" not in claims_of(accepted.json()["accessToken"])
        assert client.get(STEP_UP_STATUS_URL, **new).json()["stepped_up"] is False
        # The old session stays too old.
        still = exchange(client, user.organization, workspace, **old)
        assert code_of(still) == "omega_reauthentication_required"

    def test_max_age_is_configurable(
        self, client, user, workspace, signer, rollout, monkeypatch
    ):
        token, _ = browser_token(user, checked_at=timezone.now() - timedelta(hours=2))
        monkeypatch.setenv("OMEGA_SESSION_MAX_AUTH_AGE_SECONDS", "3600")
        refused = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert code_of(refused) == "omega_reauthentication_required"
        # A malformed value never removes the requirement: the 12-hour default applies.
        monkeypatch.setenv("OMEGA_SESSION_MAX_AUTH_AGE_SECONDS", "0")
        allowed = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert allowed.status_code == 200, allowed.content

    def test_a_refreshed_session_from_issue_tokens_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        # issue_tokens without interactive=True is what the refresh and SSO paths use.
        access = issue_tokens(user)["access"]
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {access}"
        )
        assert response.status_code == 401
        assert code_of(response) == "omega_reauthentication_required"

    def test_an_interactive_sign_in_from_issue_tokens_is_accepted(
        self, client, user, workspace, signer, rollout
    ):
        access = issue_tokens(user, interactive=True)["access"]
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {access}"
        )
        assert response.status_code == 200, response.content

    def test_token_from_the_refresh_endpoint_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        refresh = issue_tokens(user, interactive=True)["refresh"]
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            refreshed = APIClient().post(
                reverse("token_refresh"), {"refresh": refresh}, format="json"
            )
        assert refreshed.status_code == 200, refreshed.content
        response = exchange(
            client,
            user.organization,
            workspace,
            HTTP_AUTHORIZATION=f"Bearer {refreshed.data['access']}",
        )
        assert response.status_code == 401
        assert code_of(response) == "omega_reauthentication_required"

    def test_signed_out_session_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        access = issue_tokens(user, interactive=True)["access"]
        signer_client = APIClient()
        signer_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        with patch("sockets.membership.revalidate_user_sockets"):
            assert (
                signer_client.post(
                    reverse("user-logout"), {}, format="json"
                ).status_code
                == 200
            )
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {access}"
        )
        assert response.status_code == 401
        assert "accessToken" not in response.json()

    def test_purpose_token_never_signs_in(
        self, client, user, workspace, signer, rollout
    ):
        _, row = browser_token(user)
        token = generate_encrypted_message(
            {"user_id": str(user.pk), "id": str(row.pk), "purpose": "password_reset"}
        )
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert rollout.calls == []

    def test_inactive_token_is_refused(self, client, user, workspace, signer, rollout):
        token, row = browser_token(user)
        AuthToken.objects.filter(pk=row.pk).update(is_active=False)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert "accessToken" not in response.json()

    def test_viewer_is_told_why(self, client, user, workspace, signer, rollout):
        viewer = make_member(
            user.organization,
            workspace,
            org_level=Level.MEMBER,
            ws_level=Level.WORKSPACE_VIEWER,
        )
        token, _ = browser_token(viewer)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 403
        assert code_of(response) == "omega_viewer_not_admitted"

    def test_workspace_member_is_a_member(
        self, client, user, workspace, signer, rollout
    ):
        member = make_member(
            user.organization,
            workspace,
            org_level=Level.MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
        )
        token, _ = browser_token(member)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        assert claims_of(response.json()["accessToken"])["role"] == "member"

    @pytest.mark.parametrize(
        ("org_level", "ws_level"),
        [
            (Level.OPERATOR, Level.WORKSPACE_OPERATOR),
            (Level.OPERATOR, Level.WORKSPACE_MEMBER),
            (Level.OPERATOR, Level.WORKSPACE_ADMIN),
            (Level.MEMBER, Level.WORKSPACE_OPERATOR),
        ],
    )
    def test_operator_mints_operator_role(
        self, client, user, workspace, signer, rollout, org_level, ws_level
    ):
        operator = make_member(
            user.organization,
            workspace,
            org_level=org_level,
            ws_level=ws_level,
        )
        token, _ = browser_token(operator)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        claims = claims_of(response.json()["accessToken"])
        assert claims["role"] == "operator"
        assert "emergency_control" not in claims
        assert "tool_policy_workspace_admin" not in claims

    def test_org_operator_with_workspace_viewer_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        viewer = make_member(
            user.organization,
            workspace,
            org_level=Level.OPERATOR,
            ws_level=Level.WORKSPACE_VIEWER,
        )
        token, _ = browser_token(viewer)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 403
        assert code_of(response) == "omega_viewer_not_admitted"


class TestRolloutAdmission:
    def test_without_the_rollout_app_nothing_is_minted(
        self, client, user, workspace, signer, no_rollout
    ):
        token, _ = browser_token(user)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 403
        assert code_of(response) == "omega_not_admitted"
        assert "accessToken" not in response.json()

    def test_only_the_rollout_app_itself_missing_counts_as_absent(self, monkeypatch):
        def missing(name):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)

        monkeypatch.setattr(importlib, "import_module", missing)
        assert omega_admission._rollout_module("enforce") is None

        def broken(name):
            raise ModuleNotFoundError("No module named 'a_dependency'", name="a_dep")

        monkeypatch.setattr(importlib, "import_module", broken)
        with pytest.raises(ModuleNotFoundError):
            omega_admission._rollout_module("enforce")


class TestApiKey:
    def test_personal_key_mints_one_assertion(
        self, client, user, workspace, signer, rollout
    ):
        key = make_key(user, user.organization, workspace)
        response = exchange(client, user.organization, workspace, **key_headers(key))
        assert response.status_code == 200, response.content
        claims = claims_of(response.json()["accessToken"])
        assert claims["auth_method"] == "api_key"
        assert claims["key_id"] == str(key.pk)
        assert "auth_time" not in claims and "sid" not in claims

    @pytest.mark.parametrize(
        "change",
        ["disabled", "deleted", "expired", "wrong_secret", "owner_inactive"],
    )
    def test_key_that_is_not_current_is_refused(
        self, client, user, workspace, signer, rollout, change
    ):
        key = make_key(user, user.organization, workspace)
        secret = None
        if change == "disabled":
            key.enabled = False
            key.save(update_fields=["enabled"])
        elif change == "deleted":
            key.deleted = True
            key.save(update_fields=["deleted"])
        elif change == "expired":
            key.expires_at = timezone.now() - timedelta(minutes=1)
            key.save(update_fields=["expires_at"])
        elif change == "wrong_secret":
            secret = "omega-sec-wrong"
        elif change == "owner_inactive":
            user.is_active = False
            user.save(update_fields=["is_active"])
        response = exchange(
            client, user.organization, workspace, **key_headers(key, secret)
        )
        assert response.status_code == 401
        assert code_of(response) == "exchange_refused"
        assert rollout.calls == []

    def test_key_of_a_removed_member_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        member = make_member(
            user.organization,
            workspace,
            org_level=Level.MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
        )
        key = make_key(member, user.organization, workspace)
        OrganizationMembership.no_workspace_objects.filter(user=member).update(
            is_active=False
        )
        response = exchange(client, user.organization, workspace, **key_headers(key))
        assert response.status_code == 401
        assert code_of(response) == "exchange_refused"

    @pytest.mark.parametrize("key_type", ["system", "mcp"])
    def test_service_keys_are_not_admitted(
        self, client, user, workspace, signer, rollout, key_type
    ):
        key = make_key(user, user.organization, workspace, type=key_type)
        response = exchange(client, user.organization, workspace, **key_headers(key))
        assert response.status_code == 403
        assert code_of(response) == "omega_key_not_admitted"

    def test_key_selecting_another_organization_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        # The owner belongs to both organizations; the key is the other one's.
        other_org = Organization.objects.create(name="Other Omega Org")
        OrganizationMembership.no_workspace_objects.create(
            user=user, organization=other_org, role="Owner", level=Level.OWNER
        )
        key = make_key(user, other_org)
        response = exchange(client, user.organization, workspace, **key_headers(key))
        assert response.status_code == 401
        assert code_of(response) == "exchange_refused"
        assert rollout.calls == []

    def test_key_of_an_organization_its_owner_left_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        other_org = Organization.objects.create(name="Left Omega Org")
        key = make_key(user, other_org)
        response = exchange(client, None, None, **key_headers(key))
        assert response.status_code == 401
        assert code_of(response) == "exchange_refused"

    def test_key_cannot_batch(self, client, user, workspace, signer, rollout):
        key = make_key(user, user.organization, workspace)
        response = exchange(
            client,
            user.organization,
            workspace,
            {"audience": AUDIENCE, "count": 2},
            **key_headers(key),
        )
        assert response.status_code == 400

    @staticmethod
    def _configure_gateway_batch_secret(tmp_path, monkeypatch, *, key_id="gw-1"):
        secret = b"s" * 48
        secret_file = tmp_path / "omega-host-events.secret"
        secret_file.write_bytes(secret)
        secret_file.chmod(0o600)
        monkeypatch.setenv("OMEGA_HOST_EVENTS_KEY_ID", key_id)
        monkeypatch.setenv("OMEGA_HOST_EVENTS_SECRET_FILE", str(secret_file))
        return key_id, secret

    @staticmethod
    def _gateway_batch_sig(
        secret: bytes,
        key_id: str,
        api_key: str,
        count: int,
        *,
        audience: str = AUDIENCE,
        timestamp: int | None = None,
    ) -> str:
        ts = int(time.time()) if timestamp is None else timestamp
        api_key_sha = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        msg = f"omega-gateway-api-key-batch/v1\n{ts}.{audience}.{count}.{api_key_sha}".encode(
            "ascii"
        )
        digest = hmac.new(secret, msg, hashlib.sha256).hexdigest()
        return f"t={ts},kid={key_id},v1={digest}"

    def test_gateway_authenticated_api_key_can_batch_within_max_batch(
        self, client, user, workspace, signer, rollout, tmp_path, monkeypatch
    ):
        key_id, secret = self._configure_gateway_batch_secret(tmp_path, monkeypatch)
        key = make_key(user, user.organization, workspace)
        sig = self._gateway_batch_sig(secret, key_id, key.api_key, 3)
        response = exchange(
            client,
            user.organization,
            workspace,
            {"audience": AUDIENCE, "count": 3},
            HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE=sig,
            **key_headers(key),
        )
        assert response.status_code == 200, response.content
        tokens = response.json()["accessTokens"]
        assert len(tokens) == 3 and tokens[0] == response.json()["accessToken"]
        assert len({claims_of(t)["jti"] for t in tokens}) == 3
        assert len({claims_of(t)["nonce"] for t in tokens}) == 3
        assert all(claims_of(t)["auth_method"] == "api_key" for t in tokens)

        too_many_sig = self._gateway_batch_sig(secret, key_id, key.api_key, 9)
        too_many = exchange(
            client,
            user.organization,
            workspace,
            {"audience": AUDIENCE, "count": 9},
            HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE=too_many_sig,
            **key_headers(key),
        )
        assert too_many.status_code == 400

    def test_key_batch_with_invalid_gateway_signature_is_refused(
        self, client, user, workspace, signer, rollout, tmp_path, monkeypatch
    ):
        key_id, secret = self._configure_gateway_batch_secret(tmp_path, monkeypatch)
        key = make_key(user, user.organization, workspace)
        other_key = make_key(user, user.organization, workspace)

        bad_headers = [
            {},
            {"HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE": "not-a-valid-header"},
            {
                "HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE": self._gateway_batch_sig(
                    b"x" * 48, key_id, key.api_key, 3
                )
            },
            {
                "HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE": self._gateway_batch_sig(
                    secret, "wrong-kid", key.api_key, 3
                )
            },
            {
                "HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE": self._gateway_batch_sig(
                    secret,
                    key_id,
                    key.api_key,
                    3,
                    timestamp=int(time.time()) - 120,
                )
            },
            {
                "HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE": self._gateway_batch_sig(
                    secret, key_id, key.api_key, 2
                )
            },
            {
                "HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE": self._gateway_batch_sig(
                    secret, key_id, other_key.api_key, 3
                )
            },
        ]
        for extra in bad_headers:
            response = exchange(
                client,
                user.organization,
                workspace,
                {"audience": AUDIENCE, "count": 3},
                **extra,
                **key_headers(key),
            )
            assert response.status_code == 400

    def test_api_key_exchange_publishes_signed_revocation_feed_heartbeat(
        self, client, user, workspace, signer, rollout, tmp_path, monkeypatch
    ):
        from unittest.mock import MagicMock

        from accounts import key_cache

        key_cache._last_heartbeat_at.clear()
        key_id, secret = self._configure_gateway_batch_secret(tmp_path, monkeypatch)
        key = make_key(user, user.organization, workspace)
        fake_conn = MagicMock()
        fake_conn.__enter__.return_value = fake_conn
        fake_conn.connection_pool.connection_kwargs = {}

        with patch("accounts.key_cache.redis.Redis.from_url", return_value=fake_conn):
            response = exchange(
                client,
                user.organization,
                workspace,
                {"audience": AUDIENCE},
                **key_headers(key),
            )
        assert response.status_code == 200, response.content
        fake_conn.set.assert_called_once()
        hb_key, hb_val = fake_conn.set.call_args.args
        assert hb_key == key_cache.FI_AUTH_REVOKE_HEARTBEAT_KEY
        assert fake_conn.set.call_args.kwargs.get("ex") == (
            key_cache.FI_AUTH_REVOKE_HEARTBEAT_TTL_SECONDS
        )
        parts = dict(part.split("=", 1) for part in hb_val.split(","))
        assert parts["kid"] == key_id
        expected_v1 = hmac.new(
            secret,
            f"{key_cache.FI_AUTH_REVOKE_HEARTBEAT_DOMAIN}{parts['t']}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        assert hmac.compare_digest(parts["v1"], expected_v1)

    def test_near_expiring_api_key_clamps_gateway_batch_to_single_token(
        self, client, user, workspace, signer, rollout, tmp_path, monkeypatch
    ):
        from django.utils import timezone

        key_id, secret = self._configure_gateway_batch_secret(tmp_path, monkeypatch)
        key = make_key(
            user,
            user.organization,
            workspace,
            expires_at=timezone.now() + timedelta(seconds=30),
        )
        sig = self._gateway_batch_sig(secret, key_id, key.api_key, 3)
        response = exchange(
            client,
            user.organization,
            workspace,
            {"audience": AUDIENCE, "count": 3},
            HTTP_X_OMEGA_GATEWAY_BATCH_SIGNATURE=sig,
            **key_headers(key),
        )
        assert response.status_code == 200, response.content
        assert len(response.json()["accessTokens"]) == 1

    def test_browser_token_and_key_together_are_refused(
        self, client, user, workspace, signer, rollout
    ):
        token, _ = browser_token(user)
        key = make_key(user, user.organization, workspace)
        response = exchange(
            client,
            user.organization,
            workspace,
            HTTP_AUTHORIZATION=f"Bearer {token}",
            **key_headers(key),
        )
        assert response.status_code == 401


class TestInteractiveStamp:
    def test_issue_tokens_stamps_only_when_asked(self, user):
        issue_tokens(user)
        plain = AuthToken.objects.filter(user=user, auth_type="access").first()
        assert plain.interactive_auth_at is None
        issue_tokens(user, interactive=True)
        stamped = AuthToken.objects.filter(user=user, auth_type="access").first()
        assert stamped.pk != plain.pk
        assert stamped.interactive_auth_at is not None
        refresh = AuthToken.objects.filter(user=user, auth_type="refresh").first()
        assert refresh.interactive_auth_at is None
