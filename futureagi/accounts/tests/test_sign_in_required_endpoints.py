"""Endpoints that add a way into an account, change how an organization signs
in, link an outside account, approve a connected app, or read or turn on
organization API keys answer the person's own sign-in only.

A user's API key pair, the organization's system key, or a request forced in
for the user with no sign-in (the way a connected app's call reaches the API)
is refused with ``api_key_not_allowed`` before the view runs, and changes
nothing; on the passkey and authenticator app routes an API key may be turned
away first by their own check, with ``api_key_session``. The same request
from the user's signed-in session gets past the check; the view may still
answer it with its own 400.
"""

from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.recovery_code import RecoveryCode
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import OrgApiKey
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.permissions import RequiresUserSignIn
from accounts.services.totp_service import confirm_totp_device, create_totp_device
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
MINTED_KEY_NAME = "synthetic-minted-key"
MCP_CLIENT_ID = "synthetic-connected-app"
MCP_REDIRECT_URI = "https://client.example.com/callback"
APPROVAL_REQUEST_ID = "synthetic-approval-request"
PASSKEY_REGISTER_OPTIONS_URL = "/accounts/passkey/register/options/"
PASSKEY_REGISTER_VERIFY_URL = "/accounts/passkey/register/verify/"
PASSKEY_REGISTER_BODY = {
    "credential": {"id": "synthetic", "type": "public-key"},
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


def _idps(account):
    rows = SAMLMetadataModel.all_objects.filter(organization=account.organization)
    return set(rows.values_list("id", "name", "is_enabled", "deleted", "meta"))


def _calls(name):
    return lambda account: getattr(account, name).call_count


def _system_keys(account):
    # The read creates the organization's system key when it has none.
    keys = OrgApiKey.all_objects.filter(
        organization=account.organization, type="system"
    )
    return set(keys.values_list("id", flat=True))


def _minted_keys(account):
    keys = OrgApiKey.all_objects.filter(name=MINTED_KEY_NAME)
    return set(keys.values_list("id", flat=True))


def _disabled_key_state(account):
    return OrgApiKey.all_objects.get(id=account.disabled_key.id).enabled


def _disabled_key_body(account):
    return {"key_id": str(account.disabled_key.id)}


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
    "totp-setup": Case("post", "/accounts/2fa/totp/setup/", None, _second_factor),
    "totp-confirm": Case(
        "post", "/accounts/2fa/totp/confirm/", _current_code, _second_factor
    ),
    "totp-disable": Case(
        "delete", "/accounts/2fa/totp/", _current_code, _second_factor
    ),
    "recovery-codes-regenerate": Case(
        "post",
        "/accounts/2fa/recovery-codes/regenerate/",
        _current_code,
        _recovery_codes,
    ),
    "passkey-register-options": Case(
        "post", PASSKEY_REGISTER_OPTIONS_URL, None, _registration_challenge
    ),
    "passkey-register-verify": Case(
        "post", PASSKEY_REGISTER_VERIFY_URL, PASSKEY_REGISTER_BODY, _passkeys
    ),
    "passkey-rename": Case(
        "patch", "/accounts/passkeys/{passkey}/", {"name": "Renamed"}, _passkeys
    ),
    "passkey-delete": Case("delete", "/accounts/passkeys/{passkey}/", None, _passkeys),
    "two-factor-policy-update": Case(
        "put",
        POLICY_URL,
        {"require_2fa": True, "require_2fa_grace_period_days": 10},
        _policy,
    ),
    "idp-upload": Case(
        "post",
        IDP_URL,
        {"name": "synthetic-idp", "identity_type": "2", "is_enabled": "true"},
        _idps,
        format="multipart",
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
    "organization-key-read": Case("get", "/accounts/keys/", None, _system_keys),
    "api-key-generate": Case(
        "post",
        "/accounts/key/generate_secret_key/",
        {"key_name": MINTED_KEY_NAME},
        _minted_keys,
    ),
    "api-key-enable": Case(
        "post", "/accounts/key/enable_key/", _disabled_key_body, _disabled_key_state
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
    assert confirm_totp_device(user, totp.now())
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
    disabled_key = OrgApiKey.no_workspace_objects.create(
        name="synthetic-disabled-key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
        enabled=False,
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
            disabled_key=disabled_key,
            slack_start=slack_start,
            github_start=github_start,
            github_complete=github_complete,
        )


@pytest.mark.parametrize("case", list(CASES.values()), ids=list(CASES))
def test_only_the_users_own_sign_in_gets_past_the_check(
    case, account, signed_in_client, auth_client, user, workspace
):
    if case.needs:
        pytest.importorskip(case.needs)
    if case.setup:
        case.setup(account)
    before = case.snapshot(account)

    _assert_refused(
        _send(_key_client(user, workspace), case, account), KEY_REFUSED_CODES
    )
    assert case.snapshot(account) == before

    # auth_client signs in with force_authenticate: no token, as a connected
    # app's call is forced in.
    _assert_refused(_send(auth_client, case, account))
    assert case.snapshot(account) == before

    # Made only now: reading the organization key would otherwise find it.
    system_key_client = _system_key_client(account)
    before = case.snapshot(account)

    _assert_refused(_send(system_key_client, case, account), KEY_REFUSED_CODES)
    assert case.snapshot(account) == before

    allowed = _send(signed_in_client, case, account)

    assert allowed.status_code not in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    ), allowed.content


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
