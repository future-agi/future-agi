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
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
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
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.omega_session import AUDIENCE, HostAssertionSigner
from accounts.omega_session_authentication import (
    OmegaSessionAuthentication,
    read_browser_session,
)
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


def saml_session(user):
    """``(token, row, idp)`` of a session the organization's single sign-on started."""
    idp = SAMLMetadataModel.no_workspace_objects.create(
        organization=user.organization,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"omega-relay-{user.organization.pk}",
        is_enabled=True,
        meta="<EntityDescriptor />",
    )
    idp.refresh_from_db()
    token, row = browser_token(
        user,
        checked_at=None,
        auth_origin=AuthTokenOrigin.SAML.value,
        scoped_organization=user.organization,
        origin_idp=idp,
        origin_idp_generation=idp.security_generation,
    )
    return token, row, idp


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
        "origin",
        [None, OAUTH_GOOGLE_ORIGIN, OAUTH_GITHUB_ORIGIN, OAUTH_MICROSOFT_ORIGIN],
    )
    @pytest.mark.parametrize("age", [timedelta(0), timedelta(hours=13), timedelta(40)])
    def test_an_active_session_opens_omega_however_old_its_sign_in_is(
        self, client, user, workspace, signer, rollout, origin, age
    ):
        # No password, passkey or second-factor check is on record for any of these.
        token, row = browser_token(user, checked_at=None, auth_origin=origin)
        AuthToken.no_workspace_objects.filter(pk=row.pk).update(
            created_at=timezone.now() - age
        )
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        claims = claims_of(response.json()["accessToken"])
        assert claims["auth_method"] == "session"
        assert claims["sid"] == str(row.pk)
        # Future AGI checked no credential itself, so the assertion does not say it did.
        assert "auth_time" not in claims
        assert "amr" not in claims
        row.refresh_from_db()
        assert row.interactive_auth_at is None

    @pytest.mark.parametrize("hours", [1, 13, 24 * 20])
    def test_a_password_session_opens_omega_and_tells_its_real_check_time(
        self, client, user, workspace, signer, rollout, hours
    ):
        checked_at = timezone.now() - timedelta(hours=hours)
        token, _ = browser_token(user, checked_at=checked_at)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        claims = claims_of(response.json()["accessToken"])
        assert claims["auth_time"] == int(checked_at.timestamp())

    def test_a_check_dated_in_the_future_is_never_told(
        self, client, user, workspace, signer, rollout
    ):
        token, row = browser_token(user, interactive_amr=["pwd"])

        def claims_when_check_is(ahead):
            checked_at = timezone.now() + ahead
            AuthToken.no_workspace_objects.filter(pk=row.pk).update(
                interactive_auth_at=checked_at
            )
            response = exchange(
                client,
                user.organization,
                workspace,
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            # The session itself is good and still opens Omega.
            assert response.status_code == 200, response.content
            return claims_of(response.json()["accessToken"]), checked_at

        # As that time comes nearer, no exchange passes it off as a check made just now.
        for ahead in (timedelta(minutes=5), timedelta(minutes=2)):
            claims, _ = claims_when_check_is(ahead)
            assert "auth_time" not in claims
            assert "amr" not in claims
        claims, checked_at = claims_when_check_is(-timedelta(minutes=1))
        assert claims["auth_time"] == int(checked_at.timestamp())
        assert claims["amr"] == ["pwd"]

    def test_the_old_maximum_age_setting_no_longer_closes_omega(
        self, client, user, workspace, signer, rollout, monkeypatch
    ):
        monkeypatch.setenv("OMEGA_SESSION_MAX_AUTH_AGE_SECONDS", "60")
        token, _ = browser_token(user, checked_at=timezone.now() - timedelta(hours=2))
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content

    def test_a_session_from_a_providers_callback_opens_omega(
        self, client, user, workspace, signer, rollout
    ):
        user.set_unusable_password()
        user.save(update_fields=["password"])
        token = _issue_oauth_access_token(user, auth_origin=OAUTH_GOOGLE_ORIGIN)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        response = exchange(client, user.organization, workspace, **headers)
        assert response.status_code == 200, response.content
        # Opening Omega is not a step-up: what needs one still asks for it.
        assert client.get(STEP_UP_STATUS_URL, **headers).json()["stepped_up"] is False

    def test_a_saml_session_opens_omega(self, client, user, workspace, signer, rollout):
        token, row, _ = saml_session(user)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        claims = claims_of(response.json()["accessToken"])
        assert claims["sid"] == str(row.pk)
        assert claims["org_id"] == str(user.organization.pk)
        assert "auth_time" not in claims

    @pytest.mark.parametrize("case", ["disabled", "rotated", "left", "incomplete"])
    def test_a_saml_session_its_organization_ended_is_refused(
        self, client, user, workspace, signer, rollout, case
    ):
        token, row, idp = saml_session(user)
        idps = SAMLMetadataModel.no_workspace_objects.filter(pk=idp.pk)
        rows = AuthToken.no_workspace_objects.filter(pk=row.pk)
        if case == "disabled":
            idps.update(is_enabled=False)
        elif case == "rotated":
            rows.update(origin_idp_generation=idp.security_generation + 1)
        elif case == "left":
            OrganizationMembership.no_workspace_objects.filter(user=user).update(
                is_active=False
            )
        else:
            rows.update(origin_idp=None)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401, response.content
        assert "accessToken" not in response.json()
        assert rollout.calls == []

    def test_a_saml_session_stays_in_its_own_organization(
        self, client, user, workspace, signer, rollout
    ):
        other = Organization.objects.create(name="Elsewhere")
        elsewhere = Workspace.no_workspace_objects.create(
            name="Elsewhere", organization=other, is_active=True
        )
        OrganizationMembership.no_workspace_objects.create(
            user=user, organization=other, role="Owner", level=Level.OWNER
        )
        token, _, _ = saml_session(user)
        response = exchange(
            client, other, elsewhere, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 403, response.content
        assert code_of(response) == "saml_scope_conflict"
        assert rollout.calls == []

    def test_an_organization_bound_row_without_its_idp_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        token, _ = browser_token(user, scoped_organization=user.organization)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert rollout.calls == []

    def test_a_support_session_is_refused_by_name(
        self, client, user, workspace, signer, rollout
    ):
        access = start_sos_session(user, source="test")["access"]
        headers = {"HTTP_AUTHORIZATION": f"Bearer {access}"}
        refused = exchange(client, user.organization, workspace, **headers)
        # Not a 401: an open tab of an older app ends the whole session on one.
        assert refused.status_code == 403
        assert code_of(refused) == "support_session"
        assert "accessToken" not in refused.json()
        assert rollout.calls == []
        how = client.get(STEP_UP_STATUS_URL, **headers)
        assert how.status_code == 403
        assert code_of(how) == "support_session"

    def test_a_support_session_with_a_recent_check_is_still_refused(
        self, client, user, workspace, signer, rollout
    ):
        token, _ = browser_token(user, auth_origin=SOS_ORIGIN)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 403
        assert code_of(response) == "support_session"

    def test_the_row_behind_a_reset_link_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        # Even under a payload that leaves the purpose out.
        token, _ = browser_token(user, auth_origin=PASSWORD_RESET_ORIGIN)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert "accessToken" not in response.json()
        assert rollout.calls == []

    def test_a_session_unused_for_too_long_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        token, row = browser_token(user)
        AuthToken.no_workspace_objects.filter(pk=row.pk).update(
            last_used_at=timezone.now()
            - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES + 1)
        )
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert "accessToken" not in response.json()
        assert rollout.calls == []

    def test_using_omega_keeps_the_session_in_use(
        self, client, user, workspace, signer, rollout
    ):
        token, row = browser_token(user)
        before = timezone.now() - timedelta(days=1)
        AuthToken.no_workspace_objects.filter(pk=row.pk).update(last_used_at=before)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 200, response.content
        row.refresh_from_db()
        assert row.last_used_at > before + timedelta(hours=23)

    def test_a_malformed_token_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION="Bearer nonsense"
        )
        assert response.status_code == 401
        assert rollout.calls == []

    def test_a_refresh_token_is_not_an_access_token(
        self, client, user, workspace, signer, rollout
    ):
        refresh = issue_tokens(user, interactive=True)["refresh"]
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {refresh}"
        )
        assert response.status_code == 401
        assert "accessToken" not in response.json()

    @pytest.mark.parametrize("interactive", [True, False])
    def test_a_session_from_issue_tokens_opens_omega(
        self, client, user, workspace, signer, rollout, interactive
    ):
        access = issue_tokens(user, interactive=interactive)["access"]
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {access}"
        )
        assert response.status_code == 200, response.content
        claims = claims_of(response.json()["accessToken"])
        assert ("auth_time" in claims) is interactive

    def test_token_from_the_refresh_endpoint_opens_omega(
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
        assert response.status_code == 200, response.content
        # The refresh checked nobody, and the assertion does not claim it did.
        assert "auth_time" not in claims_of(response.json()["accessToken"])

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

    def test_a_session_of_an_inactive_user_is_refused(
        self, client, user, workspace, signer, rollout
    ):
        token, row = browser_token(user)
        User.objects.filter(pk=user.pk).update(is_active=False)
        response = exchange(
            client, user.organization, workspace, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code == 401
        assert "accessToken" not in response.json()
        assert rollout.calls == []
        # The row alone would still pass: it is the person who may not sign in.
        row.refresh_from_db()
        assert row.is_active

    def test_a_session_revoked_after_sign_in_mints_nothing(
        self, client, user, workspace, signer, rollout
    ):
        token, row = browser_token(user)
        resolve = OmegaSessionAuthentication._set_workspace_context

        def resolve_then_revoke(self, *args, **kwargs):
            resolve(self, *args, **kwargs)
            AuthToken.no_workspace_objects.filter(pk=row.pk).update(is_active=False)

        # The last step of authentication: only the read before minting can see it.
        with patch.object(
            OmegaSessionAuthentication, "_set_workspace_context", resolve_then_revoke
        ):
            response = exchange(
                client,
                user.organization,
                workspace,
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        assert response.status_code == 401
        assert "accessToken" not in response.json()
        assert rollout.calls == []

    @pytest.mark.parametrize("unused", [timedelta(0), timedelta(days=1)])
    def test_a_session_revoked_before_its_use_is_recorded_signs_nobody_in(
        self, client, user, workspace, signer, rollout, unused
    ):
        token, row = browser_token(user)
        rows = AuthToken.no_workspace_objects.filter(pk=row.pk)
        last_used_at = timezone.now() - unused
        rows.update(last_used_at=last_used_at)

        def read_then_revoke(*args):
            session = read_browser_session(*args)
            rows.update(is_active=False)
            return session

        with (
            patch(
                "accounts.omega_session_authentication.read_browser_session",
                read_then_revoke,
            ),
            patch("accounts.views.omega_session.read_browser_session") as before_mint,
        ):
            response = exchange(
                client,
                user.organization,
                workspace,
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        assert response.status_code == 401
        assert "accessToken" not in response.json()
        # Authentication itself refused it, and did not bring the row back.
        before_mint.assert_not_called()
        row.refresh_from_db()
        assert (row.is_active, row.last_used_at) == (False, last_used_at)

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
