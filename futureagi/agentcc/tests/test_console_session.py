"""The Console's model list and run permissions with real sign-ins of two organizations.

Nothing here sets who the caller is by hand: every request goes through the app's own
authentication, with the token that a sign-in gave.
"""

import base64
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.auth_token import (
    OAUTH_GOOGLE_ORIGIN,
    PASSWORD_RESET_ORIGIN,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
)
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.service_grant import ServiceGrant
from accounts.models.workspace import Workspace
from accounts.omega_session import HostAssertionSigner
from accounts.services.token_service import issue_tokens
from accounts.tests.omega_test_support import (
    browser_token,
    ephemeral_signer,
    key_headers,
    make_key,
    make_member,
)
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.console_models_attestation import models_sha256
from agentcc.services.console_run_signer_keys import add_key
from agentcc.services.credential_manager import CredentialManager
from agentcc.services.gateway_client import GatewayClientError
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

LIST = "/agentcc/console-models/"
AUTHORIZE = "/agentcc/console-run/authorizations/"
PASSWORD = "omega-test-pass-1"


class _Gateway:
    """A gateway without Future AGI credits: only the organizations' own keys."""

    def get_org_credits(self, org_id):
        raise GatewayClientError(
            "off", status_code=404, error_code="managed_models_disabled"
        )


@pytest.fixture(autouse=True)
def deployment():
    key = Ed25519PrivateKey.generate().public_key()
    raw = key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    add_key(
        deployment="ee-test",
        kid="run-key-1",
        public_key=base64.urlsafe_b64encode(raw).rstrip(b"=").decode(),
        operator="ops@test",
    )
    with (
        override_settings(
            API_SECRET_PEPPER="test-only-console-session-pepper-000000",
            AGENTCC_ADMIN_TOKEN="test-only-console-session-admin-000000",
            SERVICE_ENVELOPE_KID="k1",
        ),
        patch.object(
            HostAssertionSigner, "from_environment", return_value=ephemeral_signer()
        ),
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=_Gateway(),
        ),
    ):
        yield


def _company(name, model):
    organization = Organization.objects.create(name=name)
    workspace = Workspace.no_workspace_objects.create(
        name=f"{name} workspace", organization=organization, is_active=True
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt({"api_key": f"key-{model}"}),
        api_format="openai",
        models_list=[model],
        is_active=True,
    )
    return organization, workspace


@pytest.fixture
def ours():
    return _company("Ours", "ours-model")


@pytest.fixture
def theirs():
    return _company("Theirs", "theirs-model")


def _person(company, *, org_level=Level.MEMBER, ws_level=Level.WORKSPACE_MEMBER):
    return make_member(*company, org_level=org_level, ws_level=ws_level)


def _saml_binding(organization):
    """The fields of a row that ``organization``'s single sign-on started."""
    idp = SAMLMetadataModel.no_workspace_objects.create(
        organization=organization,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"console-relay-{organization.pk}",
        is_enabled=True,
        meta="<EntityDescriptor />",
    )
    idp.refresh_from_db()
    return {
        "auth_origin": AuthTokenOrigin.SAML.value,
        "scoped_organization": organization,
        "origin_idp": idp,
        "origin_idp_generation": idp.security_generation,
    }


def _headers(company, token=None):
    organization, workspace = company
    return {
        "HTTP_X_ORGANIZATION_ID": str(organization.pk),
        "HTTP_X_WORKSPACE_ID": str(workspace.pk),
        **({"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}),
    }


def _list(headers):
    return APIClient().get(LIST, **headers)


def _authorize(headers, model):
    return APIClient().post(AUTHORIZE, {"models": [model]}, format="json", **headers)


def _claims(attestation):
    part = attestation.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def _refused_both(headers, model="ours-model"):
    listed = _list(headers)
    assert listed.status_code != 200 or listed.json()["result"]["attestation"] is None
    assert _authorize(headers, model).status_code in (401, 403)
    assert not ServiceGrant.objects.filter(kind="console-run-auth").exists()


def test_a_password_sign_in_lists_and_may_run_the_models_of_its_own_organization(
    ours, theirs
):
    person = _person(ours)
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        signed_in = APIClient().post(
            reverse("token_obtain_pair"),
            {"email": person.email, "password": PASSWORD},
            format="json",
        )
    assert signed_in.status_code == 200, signed_in.content
    headers = _headers(ours, signed_in.json()["access"])

    result = _list(headers).json()["result"]
    assert [row["model"] for row in result["models"]] == ["ours-model"]
    claims = _claims(result["attestation"])
    assert claims["sub"] == str(person.pk)
    assert claims["org_id"] == str(ours[0].pk)
    assert claims["workspace_id"] == str(ours[1].pk)
    assert claims["models_sha256"] == models_sha256(result["models"])

    allowed = _authorize(headers, "ours-model")
    assert allowed.status_code == 200, allowed.content
    row = ServiceGrant.objects.get(kind="console-run-auth")
    assert (str(row.org), str(row.user)) == (str(ours[0].pk), str(person.pk))
    assert row.model_ids == "ours-model"

    # The other organization's model is not in the list, so it cannot be run either.
    other = _authorize(headers, "theirs-model")
    assert other.status_code == 403
    assert other.json()["code"] == "model_not_in_list"
    assert ServiceGrant.objects.filter(kind="console-run-auth").count() == 1


def test_a_person_of_another_organization_gets_nothing_of_this_one(ours, theirs):
    token, _ = browser_token(_person(theirs))
    _refused_both(_headers(ours, token))
    # Their organization with our workspace is not a way in.
    _refused_both(_headers((theirs[0], ours[1]), token))
    assert [
        row["model"]
        for row in _list(_headers(theirs, token)).json()["result"]["models"]
    ] == ["theirs-model"]


@pytest.mark.parametrize(
    ("org_level", "ws_level", "may"),
    [
        (Level.OWNER, None, True),
        (Level.ADMIN, None, True),
        (Level.MEMBER, Level.WORKSPACE_ADMIN, True),
        (Level.MEMBER, Level.WORKSPACE_MEMBER, True),
        # May change this workspace in the app. The Console itself still turns them away.
        (Level.VIEWER, Level.WORKSPACE_MEMBER, True),
        (Level.MEMBER, Level.WORKSPACE_VIEWER, False),
        (Level.OPERATOR, Level.WORKSPACE_OPERATOR, False),
        (Level.OPERATOR, Level.WORKSPACE_VIEWER, False),
        (Level.VIEWER, Level.WORKSPACE_VIEWER, False),
    ],
)
def test_only_a_role_that_may_change_the_workspace(ours, org_level, ws_level, may):
    token, _ = browser_token(_person(ours, org_level=org_level, ws_level=ws_level))
    headers = _headers(ours, token)
    if may:
        assert _list(headers).json()["result"]["attestation"]
        assert _authorize(headers, "ours-model").status_code == 200
    else:
        _refused_both(headers)


@pytest.mark.parametrize("case", ["never", "stale", "google", "saml"])
def test_any_session_of_the_persons_own_may_run_the_models(ours, case):
    """The Console opens for each of these, so its models have to work there too."""
    organization, _ = ours
    options = {
        "never": {"checked_at": None},
        "stale": {"checked_at": timezone.now() - timedelta(hours=13)},
        "google": {"checked_at": None, "auth_origin": OAUTH_GOOGLE_ORIGIN},
        "saml": {"checked_at": None},
    }[case]
    if case == "saml":
        options |= _saml_binding(organization)
    token, _ = browser_token(_person(ours), **options)
    headers = _headers(ours, token)
    assert _list(headers).json()["result"]["attestation"]
    assert _authorize(headers, "ours-model").status_code == 200


@pytest.mark.parametrize("case", ["support", "password_reset", "broken_saml"])
def test_a_session_that_does_not_open_the_console(ours, case):
    origin = {
        "support": SOS_ORIGIN,
        "password_reset": PASSWORD_RESET_ORIGIN,
        "broken_saml": AuthTokenOrigin.SAML.value,
    }[case]
    token, _ = browser_token(_person(ours), auth_origin=origin)
    _refused_both(_headers(ours, token))


def _owner_of_both(ours, theirs):
    """Owner in both organizations; without a selection, requests act in ``theirs``."""
    person = _person(theirs, org_level=Level.OWNER, ws_level=None)
    OrganizationMembership.no_workspace_objects.create(
        user=person, organization=ours[0], role="Owner", level=Level.OWNER
    )
    # As after a switch in the app: without it, either membership may come first.
    person.config = {
        **(person.config or {}),
        "currentOrganizationId": str(theirs[0].pk),
    }
    person.save(update_fields=["config"])
    return person


@pytest.mark.parametrize("selection", ["explicit", "default"])
@pytest.mark.parametrize("binding", ["no_idp", "no_generation", "no_origin"])
def test_a_session_bound_to_one_organization_runs_nothing_in_another(
    ours, theirs, binding, selection
):
    """A bound row whose binding is not whole is no session of its own anywhere."""
    fields = _saml_binding(ours[0]) | {"auth_origin": None}
    if binding == "no_idp":
        fields |= {"origin_idp": None, "origin_idp_generation": None}
    elif binding == "no_generation":
        fields |= {"origin_idp_generation": None}
    token, _ = browser_token(_owner_of_both(ours, theirs), **fields)
    headers = (
        _headers(theirs, token)
        if selection == "explicit"
        else {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    )
    # The rest of the app does act in the other organization here.
    listed = _list(headers)
    assert listed.status_code == 200, listed.content
    result = listed.json()["result"]
    assert [row["model"] for row in result["models"]] == ["theirs-model"]
    assert result["attestation"] is None
    refused = _authorize(headers, "theirs-model")
    assert refused.status_code == 403, refused.content
    assert refused.json()["code"] == "console_run_session_required"
    assert not ServiceGrant.objects.filter(kind="console-run-auth").exists()
    # Nor in its own, as the Console's sign-in decides too.
    _refused_both(_headers(ours, token))


def test_a_saml_session_runs_models_in_its_own_organization_only(ours, theirs):
    token, _ = browser_token(
        _owner_of_both(ours, theirs), checked_at=None, **_saml_binding(ours[0])
    )
    _refused_both(_headers(theirs, token), "theirs-model")
    headers = _headers(ours, token)
    claims = _claims(_list(headers).json()["result"]["attestation"])
    assert claims["org_id"] == str(ours[0].pk)
    assert _authorize(headers, "ours-model").status_code == 200
    grant = ServiceGrant.objects.get(kind="console-run-auth")
    assert str(grant.org) == str(ours[0].pk)


def test_a_signed_out_session_and_a_refreshed_one(ours):
    person = _person(ours)
    token, row = browser_token(person)
    headers = _headers(ours, token)
    assert _authorize(headers, "ours-model").status_code == 200
    ServiceGrant.objects.all().delete()
    AuthToken.objects.filter(pk=row.pk).update(is_active=False)
    _refused_both(headers)
    # What a refresh gives is the person's own session, here as for the Console.
    refreshed = _headers(ours, issue_tokens(person)["access"])
    assert _authorize(refreshed, "ours-model").status_code == 200


def test_an_api_key_is_not_a_person_at_the_console(ours):
    organization, workspace = ours
    owner = _person(ours, org_level=Level.OWNER, ws_level=None)
    key = make_key(owner, organization, workspace)
    _refused_both({**_headers(ours), **key_headers(key)})
