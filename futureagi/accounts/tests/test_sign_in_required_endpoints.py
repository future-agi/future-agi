"""Endpoints that add a way into an account, change how an organization signs
in, link an outside account, or approve a connected app answer the person's
own sign-in only.

A user's API key pair, the organization's system key, or a request forced in
for the user with no sign-in (the way a connected app's call reaches the API)
is refused with ``api_key_not_allowed`` before the view runs, and changes
nothing; on the passkey and authenticator app routes an API key is turned
away first by their own check, with ``api_key_session``. The same request
from the user's signed-in session reaches the view, which answers with the
status each case names.

The two-factor status, the count of unused recovery codes and the passkey
list are read-only metadata and stay outside the sign-in check on purpose.

A session support started for the user signs in as the user but is not the
user's own sign-in: the routes that add a sign-in factor, mint a key or
approve a connected app turn it away with ``support_session``.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.recovery_code import RecoveryCode
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import OrgApiKey
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.permissions import RequiresUserSignIn
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.tests.test_webauthn_input import credential_envelope
from accounts.views.two_factor_views import (
    TwoFactorVerifyPasskeyOptionsView,
    TwoFactorVerifyPasskeyView,
    TwoFactorVerifyRecoveryView,
    TwoFactorVerifyTOTPView,
)
from accounts.views.webauthn_views import (
    PasskeyAuthenticateOptionsView,
    PasskeyAuthenticateVerifyView,
)
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_utils import hash_client_secret
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

REFUSED_CODE = "api_key_not_allowed"
# The passkey and authenticator app routes also turn away an organization API
# key with their own check, which answers first.
KEY_REFUSED_CODES = (REFUSED_CODE, "api_key_session")
POLICY_URL = "/accounts/organization/2fa-policy/"
IDP_URL = "/saml2_auth/idp-uploads/"
SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize?state=synthetic-state"
GITHUB_INSTALL_URL = "https://github.com/apps/synthetic-app/installations/new?state=s"
MCP_CLIENT_ID = "synthetic-connected-app"
MCP_REDIRECT_URI = "https://client.example.com/callback"
APPROVAL_REQUEST_ID = "synthetic-approval-request"
PASSKEY_REGISTER_OPTIONS_URL = "/accounts/passkey/register/options/"
PASSKEY_REGISTER_VERIFY_URL = "/accounts/passkey/register/verify/"
PASSKEY_REGISTER_BODY = {
    "credential": credential_envelope(registration=True),
    "name": "Spare",
}


@dataclass(frozen=True)
class Case:
    method: str
    # Formatted with the account's ``passkey`` and ``idp`` ids.
    path: str
    # A dict, a callable taking the account, or None for no body.
    body: object
    # What the request must leave as it was when it is refused.
    snapshot: Callable
    format: str = "json"
    # Run first with the account, to put in place what the request acts on.
    setup: Callable | None = None
    # A module the endpoint needs; the case is skipped without it.
    needs: str | None = None
    # What the view answers the user's own signed-in session.
    allowed: int = status.HTTP_200_OK
    # A passkey or authenticator app route, where an API key is turned away
    # first with ``api_key_session``.
    factor: bool = False
    # The one code an API key must get, when the route answers it with a
    # single known check; otherwise the codes above apply.
    key_code: str | None = None


def _key_client(user, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        name="synthetic-user-key",
        organization=user.organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _system_key_client(account):
    """The organization's system key (one per organization), which acts as its
    earliest member: here the fixture user, an owner."""
    keys = OrgApiKey.no_workspace_objects.filter(
        organization=account.organization, type="system"
    )
    key = keys.first()
    if key is None:
        key = OrgApiKey.no_workspace_objects.create(
            name="synthetic-system-key",
            organization=account.organization,
            type="system",
        )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _send(client, case, account):
    path = case.path.format(passkey=account.passkey.id, idp=account.idp.id)
    body = case.body(account) if callable(case.body) else case.body
    if body is None:
        return getattr(client, case.method)(path)
    return getattr(client, case.method)(path, body, format=case.format)


def _assert_refused(response, codes=(REFUSED_CODE,)):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] in codes


def _recovery_codes(account):
    codes = RecoveryCode.objects.filter(user=account.user)
    return set(codes.values_list("id", flat=True))


def _second_factor(account):
    devices = UserTOTPDevice.objects.filter(user=account.user)
    return set(devices.values_list("id", "confirmed")), _recovery_codes(account)


def _registration_challenge(account):
    return cache.get(f"webauthn_reg_challenge:{account.user.id}")


def _passkeys(account):
    passkeys = WebAuthnCredential.objects.filter(user=account.user)
    return set(passkeys.values_list("id", "name"))


def _policy(account):
    account.organization.refresh_from_db()
    return (
        account.organization.require_2fa,
        account.organization.require_2fa_grace_period_days,
        account.organization.require_2fa_enforced_at,
    )


def _allow_saml_sso(monkeypatch):
    monkeypatch.setattr("saml2_auth.views._saml_sso_entitled", lambda: True)


def _idps(account):
    rows = SAMLMetadataModel.all_objects.filter(organization=account.organization)
    return set(rows.values_list("id", "name", "is_enabled", "deleted", "meta"))


def _calls(name):
    return lambda account: getattr(account, name).call_count


def _current_code(account):
    return {"code": account.totp.now()}


def _register_connected_app(account):
    MCPOAuthClient.objects.create(
        client_id=MCP_CLIENT_ID,
        client_secret_hash=hash_client_secret("synthetic-secret"),
        name="Synthetic connected app",
        redirect_uris=[MCP_REDIRECT_URI],
    )


def _authorization_codes(account):
    codes = MCPOAuthCode._base_manager.filter(user=account.user)
    return set(codes.values_list("id", flat=True))


def _approval_key():
    from mcp_server.oauth_provider import APPROVE_PREFIX

    return f"{APPROVE_PREFIX}{APPROVAL_REQUEST_ID}"


def _seed_approval(account):
    from mcp_server.oauth_provider import APPROVE_TTL

    cache.set(
        _approval_key(),
        {
            "client_id": MCP_CLIENT_ID,
            "client_name": "Synthetic connected app",
            "scopes": [],
            "code_challenge": "c" * 43,
            "redirect_uri": MCP_REDIRECT_URI,
            "redirect_uri_provided_explicitly": True,
            "resource": None,
            "state": "synthetic-state",
        },
        APPROVE_TTL,
    )


def _approval_pending(account):
    return cache.get(_approval_key()) is not None


CASES = {
    # The account already has a confirmed authenticator app.
    "totp-setup": Case(
        "post",
        "/accounts/2fa/totp/setup/",
        None,
        _second_factor,
        allowed=status.HTTP_400_BAD_REQUEST,
        factor=True,
    ),
    "totp-confirm": Case(
        "post",
        "/accounts/2fa/totp/confirm/",
        _current_code,
        _second_factor,
        allowed=status.HTTP_400_BAD_REQUEST,
        factor=True,
    ),
    "totp-disable": Case(
        "delete", "/accounts/2fa/totp/", _current_code, _second_factor, factor=True
    ),
    "recovery-codes-regenerate": Case(
        "post",
        "/accounts/2fa/recovery-codes/regenerate/",
        _current_code,
        _recovery_codes,
        factor=True,
    ),
    "passkey-register-options": Case(
        "post",
        PASSKEY_REGISTER_OPTIONS_URL,
        None,
        _registration_challenge,
        factor=True,
    ),
    # No registration challenge is on file for this request.
    "passkey-register-verify": Case(
        "post",
        PASSKEY_REGISTER_VERIFY_URL,
        PASSKEY_REGISTER_BODY,
        _passkeys,
        allowed=status.HTTP_400_BAD_REQUEST,
        factor=True,
    ),
    "passkey-rename": Case(
        "patch",
        "/accounts/passkeys/{passkey}/",
        {"name": "Renamed"},
        _passkeys,
        factor=True,
    ),
    "passkey-delete": Case(
        "delete",
        "/accounts/passkeys/{passkey}/",
        None,
        _passkeys,
        allowed=status.HTTP_204_NO_CONTENT,
        factor=True,
    ),
    # Changing the policy checks the admin's personal sign-in before the
    # user sign-in check, so an API key is refused with ``api_key_session``.
    "two-factor-policy-update": Case(
        "put",
        POLICY_URL,
        {"require_2fa": True, "require_2fa_grace_period_days": 10},
        _policy,
        key_code="api_key_session",
    ),
    # The organization already has its one identity provider.
    "idp-upload": Case(
        "post",
        IDP_URL,
        {"name": "synthetic-idp", "identity_type": "2", "is_enabled": "true"},
        _idps,
        format="multipart",
        allowed=status.HTTP_400_BAD_REQUEST,
    ),
    "idp-update": Case(
        "put",
        IDP_URL + "{idp}/",
        {"name": "renamed-idp", "identity_type": "2", "is_enabled": "false"},
        _idps,
        format="multipart",
    ),
    "idp-delete": Case("delete", IDP_URL + "{idp}/", None, _idps),
    "slack-install": Case(
        "post", "/integrations/slack/install/", {}, _calls("slack_start")
    ),
    "github-install": Case(
        "post", "/integrations/github/install/", {}, _calls("github_start")
    ),
    "github-install-complete": Case(
        "post",
        "/integrations/github/install/complete/",
        {"state": "synthetic-state"},
        _calls("github_complete"),
    ),
    "connected-app-consent": Case(
        "post",
        "/mcp/oauth/consent/",
        {
            "client_id": MCP_CLIENT_ID,
            "redirect_uri": MCP_REDIRECT_URI,
            "state": "synthetic-state",
            "approved": True,
            "selected_groups": [],
        },
        _authorization_codes,
        setup=_register_connected_app,
    ),
    "connected-app-approve": Case(
        "post",
        "/mcp/oauth/approve/",
        {"request_id": APPROVAL_REQUEST_ID, "approved": True},
        _approval_pending,
        setup=_seed_approval,
        needs="mcp",
    ),
}


@pytest.fixture
def account(signed_in_client, user, organization, workspace):
    """The fixture user with an authenticator app, a passkey, an IdP and a
    turned-off API key.

    ``signed_in_client`` comes first on purpose: with a second factor on file,
    a password sign-in answers with a challenge instead of a token.
    """
    _, _, secret = create_totp_device(user)
    totp = pyotp.TOTP(secret)
    assert confirm_totp_device(user, totp.at(timezone.now() - timedelta(seconds=30)))
    passkey = WebAuthnCredential.objects.create(
        user=user,
        name="Synthetic Key",
        credential_id="c3ludGhldGljLWNyZWRlbnRpYWwtaWQ",
        public_key="c3ludGhldGljLXB1YmxpYy1rZXk",
        sign_count=0,
    )
    organization.require_2fa = False
    organization.require_2fa_grace_period_days = 7
    organization.require_2fa_enforced_at = None
    organization.save()
    idp = SAMLMetadataModel.no_workspace_objects.create(
        organization=organization,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"synthetic-relay-{organization.id}",
        is_enabled=True,
        meta="<EntityDescriptor />",
    )
    with (
        patch(
            "integrations.views.slack.start_slack_install",
            return_value={"authorization_url": SLACK_AUTHORIZE_URL},
        ) as slack_start,
        patch(
            "integrations.views.github.start_github_install",
            return_value=GITHUB_INSTALL_URL,
        ) as github_start,
        patch(
            "integrations.views.github.complete_github_install",
            return_value=SimpleNamespace(outcome="connected"),
        ) as github_complete,
    ):
        yield SimpleNamespace(
            user=user,
            organization=organization,
            workspace=workspace,
            totp=totp,
            passkey=passkey,
            idp=idp,
            slack_start=slack_start,
            github_start=github_start,
            github_complete=github_complete,
        )


SUPPORT_REFUSED_CODE = "support_session"
# The routes that also turn away a session support started for the user: it
# signs in as the user, but it is not the user's own sign-in.
OWN_SIGN_IN_ONLY = (
    "totp-setup",
    "totp-confirm",
    "totp-disable",
    "recovery-codes-regenerate",
    "passkey-register-options",
    "passkey-register-verify",
    "passkey-rename",
    "passkey-delete",
    "connected-app-consent",
    "connected-app-approve",
    "two-factor-policy-update",
    "idp-upload",
    "idp-update",
    "idp-delete",
    "slack-install",
)


def _support_client(account):
    """A client carrying a session support started for the account's user, as
    the support handoff page hands it to the web app."""
    from accounts.services.sos_service import start_sos_session
    from tfc.tests.sign_in import SignedInClient

    access = start_sos_session(account.user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(account.workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(account.workspace.id),
    )
    return client


@pytest.mark.parametrize("name", OWN_SIGN_IN_ONLY)
def test_a_support_session_is_turned_away(name, account):
    """A support session cannot change the user's sign-in factors or approve a
    connected app, and changes nothing. The user's own sign-in gets through
    on each of these routes in the parametrized test below."""
    case = CASES[name]
    if case.needs:
        pytest.importorskip(case.needs)
    if case.setup:
        case.setup(account)
    before = case.snapshot(account)

    response = _send(_support_client(account), case, account)

    _assert_refused(response, (SUPPORT_REFUSED_CODE,))
    assert case.snapshot(account) == before


def test_a_support_session_cannot_mint_a_key(account, signed_in_client):
    """Minting a key for the user answers only the user's own sign-in."""
    path = "/accounts/key/generate_secret_key/"

    refused = _support_client(account).post(
        path, {"key_name": "support-must-not-mint"}, format="json"
    )

    keys = OrgApiKey.no_workspace_objects
    _assert_refused(refused, (SUPPORT_REFUSED_CODE,))
    assert not keys.filter(name="support-must-not-mint").exists()

    allowed = signed_in_client.post(
        path, {"key_name": "own-sign-in-mints"}, format="json"
    )

    assert allowed.status_code == status.HTTP_200_OK, allowed.content
    assert keys.filter(name="own-sign-in-mints").exists()


@pytest.mark.parametrize(
    ("action", "method", "start_enabled", "after"),
    [
        ("enable_key", "post", False, {"enabled": True, "deleted": False}),
        ("disable_key", "post", True, {"enabled": False, "deleted": False}),
        ("delete_secret_key", "delete", True, {"enabled": True, "deleted": True}),
    ],
)
def test_a_support_session_cannot_switch_or_delete_a_key(
    account, signed_in_client, action, method, start_enabled, after
):
    """Turning a key on or off, or deleting it, answers only the user's own
    sign-in, as minting one does."""
    path = f"/accounts/key/{action}/"
    key = OrgApiKey.no_workspace_objects.create(
        name=f"synthetic-{action}",
        organization=account.organization,
        workspace=account.workspace,
        type="user",
        user=account.user,
        enabled=start_enabled,
    )
    body = {"key_id": str(key.id)}
    before = {"enabled": start_enabled, "deleted": False}

    refused = getattr(_support_client(account), method)(path, body, format="json")

    _assert_refused(refused, (SUPPORT_REFUSED_CODE,))
    key.refresh_from_db()
    assert {"enabled": key.enabled, "deleted": key.deleted} == before

    allowed = getattr(signed_in_client, method)(path, body, format="json")

    assert allowed.status_code == status.HTTP_200_OK, allowed.content
    key.refresh_from_db()
    assert {"enabled": key.enabled, "deleted": key.deleted} == after


def test_a_support_session_cannot_read_the_organization_key_pair(
    account, signed_in_client
):
    """The organization's system key pair is shown only to the user's own
    sign-in."""
    path = "/accounts/keys/"

    refused = _support_client(account).get(path)

    _assert_refused(refused, (SUPPORT_REFUSED_CODE,))
    assert "secret_key" not in refused.content.decode()

    allowed = signed_in_client.get(path)

    assert allowed.status_code == status.HTTP_200_OK, allowed.content


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/accounts/organization/invite/",
            {
                "emails": ["invited-by-support@futureagi.com"],
                "org_level": Level.MEMBER,
            },
        ),
        (
            "/accounts/organization/members/role/",
            {"user_id": "00000000-0000-0000-0000-000000000000"},
        ),
    ],
    ids=["invite", "role-change"],
)
def test_a_support_session_cannot_invite_or_change_a_role(
    account, signed_in_client, path, body
):
    """Inviting someone and changing a role answer only the user's own sign-in."""
    from accounts.models.organization_invite import OrganizationInvite

    refused = _support_client(account).post(path, body, format="json")

    _assert_refused(refused, (SUPPORT_REFUSED_CODE,))
    assert not OrganizationInvite.objects.filter(
        target_email="invited-by-support@futureagi.com"
    ).exists()

    # The user's own sign-in is not turned away: the view answers it.
    allowed = signed_in_client.post(path, body, format="json")

    if path.endswith("/invite/"):
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert OrganizationInvite.objects.filter(
            target_email="invited-by-support@futureagi.com"
        ).exists()
    else:
        assert allowed.json().get("code") != SUPPORT_REFUSED_CODE, allowed.content
        assert allowed.json().get("code") != REFUSED_CODE, allowed.content


def test_a_support_session_still_reads_the_users_account(account):
    """Only the routes above turn it away: it still signs in as the user."""
    client = _support_client(account)

    status_response = client.get("/accounts/2fa/status/")
    list_response = client.get("/accounts/passkeys/")

    assert status_response.status_code == status.HTTP_200_OK, status_response.content
    assert list_response.status_code == status.HTTP_200_OK, list_response.content
    assert [row["id"] for row in list_response.json()] == [str(account.passkey.id)]


@pytest.mark.parametrize("case", list(CASES.values()), ids=list(CASES))
def test_only_the_users_own_sign_in_gets_past_the_check(
    case, account, signed_in_client, auth_client, user, workspace, monkeypatch
):
    if case.path.startswith(IDP_URL):
        _allow_saml_sso(monkeypatch)
    if case.needs:
        pytest.importorskip(case.needs)
    if case.setup:
        case.setup(account)
    before = case.snapshot(account)
    if case.key_code:
        key_codes = (case.key_code,)
    else:
        key_codes = KEY_REFUSED_CODES if case.factor else (REFUSED_CODE,)

    _assert_refused(_send(_key_client(user, workspace), case, account), key_codes)
    assert case.snapshot(account) == before

    # auth_client signs in with force_authenticate: no token, as a connected
    # app's call is forced in.
    _assert_refused(_send(auth_client, case, account))
    assert case.snapshot(account) == before

    system_key_client = _system_key_client(account)
    before = case.snapshot(account)

    _assert_refused(_send(system_key_client, case, account), key_codes)
    assert case.snapshot(account) == before

    allowed = _send(signed_in_client, case, account)

    assert allowed.status_code == case.allowed, allowed.content
    if case.allowed == status.HTTP_400_BAD_REQUEST:
        # The view's own check answered, and nothing changed.
        assert case.snapshot(account) == before
    else:
        # The view ran and did its work: a stub installer was called, a row
        # or a challenge changed.
        assert case.snapshot(account) != before


def test_the_read_routes_answer_a_request_with_no_sign_in(account, auth_client):
    """The two-factor status, the recovery code count and the passkey list are
    read-only metadata: a request forced in for the user, with no sign-in and
    no API key, reads them, while every write on the same resources is turned
    away."""
    status_response = auth_client.get("/accounts/2fa/status/")
    count_response = auth_client.get("/accounts/2fa/recovery-codes/")
    list_response = auth_client.get("/accounts/passkeys/")

    assert status_response.status_code == status.HTTP_200_OK, status_response.content
    assert count_response.status_code == status.HTTP_200_OK, count_response.content
    assert list_response.status_code == status.HTTP_200_OK, list_response.content
    assert [row["id"] for row in list_response.json()] == [str(account.passkey.id)]

    for case in CASES.values():
        if not case.factor:
            continue
        before = case.snapshot(account)
        _assert_refused(_send(auth_client, case, account))
        assert case.snapshot(account) == before


def test_a_member_reads_identity_providers_with_an_api_key(
    account, user, workspace, monkeypatch
):
    """Reading the identity providers stays outside the sign-in check, unlike
    the upload, update and delete above."""
    _allow_saml_sso(monkeypatch)
    response = _key_client(user, workspace).get(IDP_URL)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert str(account.idp.id) in response.content.decode()


def test_an_api_key_cannot_register_a_passkey(account, user, workspace):
    """Neither step of adding a passkey answers an API key, even with a
    registration challenge already on file for the user."""
    client = _key_client(user, workspace)
    passkeys_before = _passkeys(account)

    options = client.post(PASSKEY_REGISTER_OPTIONS_URL)

    _assert_refused(options, KEY_REFUSED_CODES)
    assert _registration_challenge(account) is None

    cache.set(
        f"webauthn_reg_challenge:{user.id}",
        "c3ludGhldGljLWNoYWxsZW5nZQ",
        timeout=120,
    )
    with patch("accounts.views.webauthn_views.verify_registration") as verify:
        finished = client.post(
            PASSKEY_REGISTER_VERIFY_URL, PASSKEY_REGISTER_BODY, format="json"
        )

    _assert_refused(finished, KEY_REFUSED_CODES)
    verify.assert_not_called()
    assert _passkeys(account) == passkeys_before


@pytest.mark.parametrize(
    "view",
    [
        PasskeyAuthenticateOptionsView,
        PasskeyAuthenticateVerifyView,
        TwoFactorVerifyTOTPView,
        TwoFactorVerifyRecoveryView,
        TwoFactorVerifyPasskeyOptionsView,
        TwoFactorVerifyPasskeyView,
    ],
)
def test_the_sign_in_steps_themselves_stay_open(view):
    """These run before a session exists, so they cannot ask for one."""
    assert RequiresUserSignIn not in view.permission_classes


def test_an_admin_still_reads_the_two_factor_policy_with_an_api_key(
    user, organization, workspace
):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.ADMIN, level=Level.ADMIN)
    organization.require_2fa_grace_period_days = 9
    organization.save(update_fields=["require_2fa_grace_period_days"])

    response = _key_client(user, workspace).get(POLICY_URL)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["require_2fa"] is False
    assert response.json()["require_2fa_grace_period_days"] == 9
