"""Which gateway API keys and provider credentials a request reads.

A row with no workspace is organization-level: every member of the
organization reads it from any workspace. A row tagged with a workspace is
read only from that workspace. A request with no workspace reads every row of
the organization for an organization Admin or Owner, and none for anyone
else. Rows of another organization are never read, and a request whose
organization cannot be resolved reads nothing. Saved secrets stay masked in
every read.

The no-workspace rule is the base viewset mixin's
(``_no_workspace_read_allowed``). Each user here has a membership at the level
``_get`` records as ``request.organization_level``, so a rule that checks the
membership and one that checks the recorded level give the same results.
"""

import hashlib
import json
import uuid
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccAPIKey
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.serializers.provider_credential import MASKED_PLACEHOLDER
from agentcc.views.api_key import AgentccAPIKeyViewSet
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

API_KEYS = "/agentcc/api-keys/"
CREDENTIALS = "/agentcc/provider-credentials/"
FETCH_MODELS = f"{CREDENTIALS}fetch_models/"

# The outbound clients fetch_models lists with: the plain requests module
# when no base URL is saved, a checked session built for one otherwise.
_PLAIN_HTTP = "agentcc.views.provider_credential.http_requests"
_CHECKED_SESSION = "agentcc.views.provider_credential.build_ssrf_safe_session"
_PUSH = (
    "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
    "._push_config_to_gateway"
)
_AUTH_BRIDGE = "agentcc.views.api_key.auth_bridge"


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="scope",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    # ``_get`` records this as ``request.organization_level``: the membership
    # and the recorded level agree, whichever of them the read rule checks.
    assert user.get_membership_level(organization) == level
    return user


_MEMBERSHIP_LEVEL = object()


def _call(
    viewset,
    method,
    action,
    path,
    user,
    *,
    organization,
    workspace,
    data=None,
    organization_level=_MEMBERSHIP_LEVEL,
    **view_kwargs,
):
    """Call ``viewset`` as authentication left it: this organization and workspace.

    ``organization_level`` defaults to what authentication records: the user's
    membership level in ``organization``, or None with no organization.
    """
    if organization_level is _MEMBERSHIP_LEVEL:
        organization_level = (
            user.get_membership_level(organization) if organization else None
        )
    clear_workspace_context()
    factory = APIRequestFactory()
    if method == "get":
        request = factory.get(path)
    else:
        request = getattr(factory, method)(path, data or {}, format="json")
    request.organization = organization
    request.workspace = workspace
    request.organization_level = organization_level
    force_authenticate(request, user=user)
    return viewset.as_view({method: action})(request, **view_kwargs)


def _get(viewset, action, path, user, **kwargs):
    return _call(viewset, "get", action, path, user, **kwargs)


@pytest.fixture(autouse=True)
def _encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def two_workspaces(organization, user):
    workspace_a = Workspace.objects.create(
        name="Scope Workspace A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_b = Workspace.objects.create(
        name="Scope Workspace B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return workspace_a, workspace_b


@pytest.fixture
def other_organization():
    return Organization.objects.create(name="Scope Other Org")


@pytest.fixture
def member_of_a(organization, two_workspaces):
    workspace_a, _ = two_workspaces
    return _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace_a,)
    )


@pytest.fixture
def member_without_workspace(organization):
    return _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)


@pytest.fixture
def user_without_organization():
    """A signed-in user with no organization and no organization membership."""
    user = User.objects.create_user(
        email=f"scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="scope",
        organization=None,
    )
    assert not OrganizationMembership.no_workspace_objects.filter(user=user).exists()
    return user


@pytest.fixture
def admin_without_workspace(organization):
    return _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)


def _raw_key(label):
    return f"sk-agentcc-{label}-{uuid.uuid4().hex}"


def _key_hash(raw_key):
    return hashlib.sha256(raw_key.encode()).hexdigest()


@pytest.fixture
def keys(organization, other_organization, two_workspaces):
    """API keys by label, with the raw key each one was made from."""
    workspace_a, workspace_b = two_workspaces
    placements = {
        "key-a": (organization, workspace_a),
        "key-b": (organization, workspace_b),
        "key-org": (organization, None),
        "key-other-org": (other_organization, None),
        # Tagged with this organization's workspace A but owned by another
        # organization: the organization filter still applies.
        "key-other-org-in-a": (other_organization, workspace_a),
    }
    clear_workspace_context()
    rows = {}
    for label, (owner, workspace) in placements.items():
        raw = _raw_key(label)
        row = AgentccAPIKey.no_workspace_objects.create(
            organization=owner,
            workspace=workspace,
            gateway_key_id=f"gw-{label}-{uuid.uuid4().hex[:8]}",
            key_prefix=raw[:12],
            key_hash=_key_hash(raw),
            name=label,
            status=AgentccAPIKey.ACTIVE,
        )
        assert row.workspace_id == (workspace.id if workspace else None)
        rows[label] = (row, raw)
    return rows


@pytest.fixture
def credentials(organization, other_organization, two_workspaces):
    """Provider credentials by label, with the raw provider key each one saves."""
    workspace_a, workspace_b = two_workspaces
    placements = {
        "cred-a": (organization, workspace_a, "openai"),
        "cred-b": (organization, workspace_b, "anthropic"),
        "cred-org": (organization, None, "groq"),
        "cred-other-org": (other_organization, None, "mistral"),
        "cred-other-org-in-a": (other_organization, workspace_a, "cohere"),
    }
    clear_workspace_context()
    rows = {}
    for label, (owner, workspace, provider_name) in placements.items():
        raw = _raw_key(label)
        row = AgentccProviderCredential.no_workspace_objects.create(
            organization=owner,
            workspace=workspace,
            provider_name=provider_name,
            display_name=label,
            encrypted_credentials=CredentialManager.encrypt({"api_key": raw}),
            api_format="openai",
        )
        assert row.workspace_id == (workspace.id if workspace else None)
        rows[label] = (row, raw)
    return rows


def _key_names(response):
    return {row["name"] for row in response.data["result"]}


def _credential_names(response):
    return {row["display_name"] for row in response.data["result"]}


def _dumped(response):
    return json.dumps(response.data, default=str)


@pytest.mark.integration
@pytest.mark.api
class TestAPIKeyReadsByWorkspace:
    def test_member_in_workspace_a_lists_a_and_organization_keys(
        self, organization, two_workspaces, member_of_a, keys
    ):
        workspace_a, _ = two_workspaces

        response = _get(
            AgentccAPIKeyViewSet,
            "list",
            API_KEYS,
            member_of_a,
            organization=organization,
            workspace=workspace_a,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _key_names(response) == {"key-a", "key-org"}

    @pytest.mark.parametrize("label", ["key-a", "key-org"])
    def test_member_in_workspace_a_opens_a_and_organization_keys(
        self, organization, two_workspaces, member_of_a, keys, label
    ):
        workspace_a, _ = two_workspaces
        row, _ = keys[label]

        response = _get(
            AgentccAPIKeyViewSet,
            "retrieve",
            f"{API_KEYS}{row.id}/",
            member_of_a,
            organization=organization,
            workspace=workspace_a,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["id"] == str(row.id)

    @pytest.mark.parametrize("label", ["key-b", "key-other-org", "key-other-org-in-a"])
    def test_member_in_workspace_a_gets_404_for_keys_outside_a(
        self, organization, two_workspaces, member_of_a, keys, label
    ):
        workspace_a, _ = two_workspaces
        row, _ = keys[label]

        response = _get(
            AgentccAPIKeyViewSet,
            "retrieve",
            f"{API_KEYS}{row.id}/",
            member_of_a,
            organization=organization,
            workspace=workspace_a,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_member_without_workspace_lists_no_keys(
        self, organization, member_without_workspace, keys
    ):
        response = _get(
            AgentccAPIKeyViewSet,
            "list",
            API_KEYS,
            member_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == []

    def test_member_without_workspace_gets_404_for_an_organization_key(
        self, organization, member_without_workspace, keys
    ):
        row, _ = keys["key-org"]

        response = _get(
            AgentccAPIKeyViewSet,
            "retrieve",
            f"{API_KEYS}{row.id}/",
            member_without_workspace,
            organization=organization,
            workspace=None,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_admin_without_workspace_lists_every_key_of_the_organization(
        self, organization, admin_without_workspace, keys
    ):
        response = _get(
            AgentccAPIKeyViewSet,
            "list",
            API_KEYS,
            admin_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _key_names(response) == {"key-a", "key-b", "key-org"}

    @pytest.mark.parametrize("label", ["key-other-org", "key-other-org-in-a"])
    def test_admin_without_workspace_gets_404_for_another_organizations_key(
        self, organization, admin_without_workspace, keys, label
    ):
        row, _ = keys[label]

        response = _get(
            AgentccAPIKeyViewSet,
            "retrieve",
            f"{API_KEYS}{row.id}/",
            admin_without_workspace,
            organization=organization,
            workspace=None,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("in_workspace_a", [False, True])
    def test_user_without_organization_lists_no_keys(
        self, two_workspaces, user_without_organization, keys, in_workspace_a
    ):
        workspace_a, _ = two_workspaces

        response = _get(
            AgentccAPIKeyViewSet,
            "list",
            API_KEYS,
            user_without_organization,
            organization=None,
            workspace=workspace_a if in_workspace_a else None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == []

    @pytest.mark.parametrize("in_workspace_a", [False, True])
    @pytest.mark.parametrize("label", ["key-a", "key-org", "key-other-org"])
    def test_user_without_organization_gets_404_for_any_key(
        self, two_workspaces, user_without_organization, keys, in_workspace_a, label
    ):
        workspace_a, _ = two_workspaces
        row, _ = keys[label]

        response = _get(
            AgentccAPIKeyViewSet,
            "retrieve",
            f"{API_KEYS}{row.id}/",
            user_without_organization,
            organization=None,
            workspace=workspace_a if in_workspace_a else None,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_listed_and_opened_keys_show_only_the_prefix(
        self, organization, admin_without_workspace, keys
    ):
        listed = _get(
            AgentccAPIKeyViewSet,
            "list",
            API_KEYS,
            admin_without_workspace,
            organization=organization,
            workspace=None,
        )
        row, raw = keys["key-org"]
        opened = _get(
            AgentccAPIKeyViewSet,
            "retrieve",
            f"{API_KEYS}{row.id}/",
            admin_without_workspace,
            organization=organization,
            workspace=None,
            pk=str(row.id),
        )

        assert listed.status_code == status.HTTP_200_OK
        assert opened.status_code == status.HTTP_200_OK
        shown = [*listed.data["result"], opened.data["result"]]
        assert len(shown) == 4
        for entry in shown:
            assert "key" not in entry
            assert "key_hash" not in entry
            assert entry["key_prefix"] == keys[entry["name"]][0].key_prefix
        assert opened.data["result"]["key_prefix"] == raw[:12]
        for response in (listed, opened):
            text = _dumped(response)
            for stored, stored_raw in keys.values():
                assert stored_raw not in text
                assert stored.key_hash not in text


@pytest.mark.integration
@pytest.mark.api
class TestProviderCredentialReadsByWorkspace:
    def test_member_in_workspace_a_lists_a_and_organization_credentials(
        self, organization, two_workspaces, member_of_a, credentials
    ):
        workspace_a, _ = two_workspaces

        response = _get(
            AgentccProviderCredentialViewSet,
            "list",
            CREDENTIALS,
            member_of_a,
            organization=organization,
            workspace=workspace_a,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _credential_names(response) == {"cred-a", "cred-org"}

    @pytest.mark.parametrize("label", ["cred-a", "cred-org"])
    def test_member_in_workspace_a_opens_a_and_organization_credentials(
        self, organization, two_workspaces, member_of_a, credentials, label
    ):
        workspace_a, _ = two_workspaces
        row, _ = credentials[label]

        response = _get(
            AgentccProviderCredentialViewSet,
            "retrieve",
            f"{CREDENTIALS}{row.id}/",
            member_of_a,
            organization=organization,
            workspace=workspace_a,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["id"] == str(row.id)

    @pytest.mark.parametrize(
        "label", ["cred-b", "cred-other-org", "cred-other-org-in-a"]
    )
    def test_member_in_workspace_a_gets_404_for_credentials_outside_a(
        self, organization, two_workspaces, member_of_a, credentials, label
    ):
        workspace_a, _ = two_workspaces
        row, _ = credentials[label]

        response = _get(
            AgentccProviderCredentialViewSet,
            "retrieve",
            f"{CREDENTIALS}{row.id}/",
            member_of_a,
            organization=organization,
            workspace=workspace_a,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_member_without_workspace_lists_no_credentials(
        self, organization, member_without_workspace, credentials
    ):
        response = _get(
            AgentccProviderCredentialViewSet,
            "list",
            CREDENTIALS,
            member_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == []

    def test_member_without_workspace_gets_404_for_an_organization_credential(
        self, organization, member_without_workspace, credentials
    ):
        row, _ = credentials["cred-org"]

        response = _get(
            AgentccProviderCredentialViewSet,
            "retrieve",
            f"{CREDENTIALS}{row.id}/",
            member_without_workspace,
            organization=organization,
            workspace=None,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_admin_without_workspace_lists_every_credential_of_the_organization(
        self, organization, admin_without_workspace, credentials
    ):
        response = _get(
            AgentccProviderCredentialViewSet,
            "list",
            CREDENTIALS,
            admin_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _credential_names(response) == {"cred-a", "cred-b", "cred-org"}

    @pytest.mark.parametrize("label", ["cred-other-org", "cred-other-org-in-a"])
    def test_admin_without_workspace_gets_404_for_another_organizations_credential(
        self, organization, admin_without_workspace, credentials, label
    ):
        row, _ = credentials[label]

        response = _get(
            AgentccProviderCredentialViewSet,
            "retrieve",
            f"{CREDENTIALS}{row.id}/",
            admin_without_workspace,
            organization=organization,
            workspace=None,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_listed_and_opened_credentials_show_the_placeholder(
        self, organization, two_workspaces, member_of_a, credentials
    ):
        workspace_a, _ = two_workspaces
        listed = _get(
            AgentccProviderCredentialViewSet,
            "list",
            CREDENTIALS,
            member_of_a,
            organization=organization,
            workspace=workspace_a,
        )
        row, _ = credentials["cred-a"]
        opened = _get(
            AgentccProviderCredentialViewSet,
            "retrieve",
            f"{CREDENTIALS}{row.id}/",
            member_of_a,
            organization=organization,
            workspace=workspace_a,
            pk=str(row.id),
        )

        assert listed.status_code == status.HTTP_200_OK
        assert opened.status_code == status.HTTP_200_OK
        shown = [*listed.data["result"], opened.data["result"]]
        assert len(shown) == 3
        for entry in shown:
            assert entry["credentials"] == {"api_key": MASKED_PLACEHOLDER}
            assert "encrypted_credentials" not in entry
        for response in (listed, opened):
            text = _dumped(response)
            for _, stored_raw in credentials.values():
                assert stored_raw not in text


def _fetch_models(user, organization, workspace, provider_name):
    return _call(
        AgentccProviderCredentialViewSet,
        "post",
        "fetch_models",
        FETCH_MODELS,
        user,
        organization=organization,
        workspace=workspace,
        data={"provider_name": provider_name},
    )


@pytest.mark.integration
@pytest.mark.api
class TestFetchModelsByWorkspace:
    def test_a_credential_of_workspace_b_answers_as_none_saved_from_a(
        self, organization, two_workspaces, member_of_a, credentials
    ):
        workspace_a, _ = two_workspaces
        row, raw = credentials["cred-b"]
        AgentccProviderCredential.no_workspace_objects.filter(pk=row.pk).update(
            base_url="https://b-only.example/v1",
            models_list=["b-only-model"],
        )

        with patch(_PLAIN_HTTP) as plain_http, patch(_CHECKED_SESSION) as session:
            response = _fetch_models(
                member_of_a, organization, workspace_a, row.provider_name
            )
        # The same request once nothing of that name is saved at all.
        AgentccProviderCredential.no_workspace_objects.filter(pk=row.pk).update(
            deleted=True
        )
        with patch(_PLAIN_HTTP), patch(_CHECKED_SESSION):
            none_saved = _fetch_models(
                member_of_a, organization, workspace_a, row.provider_name
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert none_saved.status_code == response.status_code
        assert response.data == none_saved.data
        plain_http.get.assert_not_called()
        session.assert_not_called()
        session.return_value.get.assert_not_called()
        text = _dumped(response)
        assert raw not in text
        assert "b-only-model" not in text
        assert "b-only.example" not in text

    @pytest.mark.parametrize("label", ["cred-a", "cred-org"])
    def test_a_credential_of_workspace_a_or_the_organization_is_used_from_a(
        self, organization, two_workspaces, member_of_a, credentials, label
    ):
        workspace_a, _ = two_workspaces
        row, raw = credentials[label]

        with patch(_PLAIN_HTTP) as plain_http, patch(_CHECKED_SESSION) as session:
            plain_http.get.return_value.json.return_value = {
                "data": [{"id": "listed-model"}]
            }
            response = _fetch_models(
                member_of_a, organization, workspace_a, row.provider_name
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == {"models": ["listed-model"]}
        plain_http.get.assert_called_once()
        assert plain_http.get.call_args.kwargs["headers"] == {
            "Authorization": f"Bearer {raw}"
        }
        session.assert_not_called()


def _key_state(row):
    row.refresh_from_db()
    return (row.name, row.status, row.metadata, row.updated_at)


def _credential_state(row):
    row.refresh_from_db()
    return (
        row.display_name,
        bytes(row.encrypted_credentials),
        row.last_rotated_at,
        row.is_active,
        row.updated_at,
    )


@pytest.mark.integration
@pytest.mark.api
class TestWritesOutsideTheWorkspace:
    @pytest.mark.parametrize(
        "method,action,suffix,data",
        [
            ("patch", "partial_update", "", {"name": "renamed"}),
            ("post", "revoke", "revoke/", {}),
        ],
    )
    def test_member_in_workspace_a_gets_404_writing_a_key_of_b(
        self,
        organization,
        two_workspaces,
        member_of_a,
        keys,
        method,
        action,
        suffix,
        data,
    ):
        workspace_a, _ = two_workspaces
        row, _ = keys["key-b"]
        before = _key_state(row)

        with patch(_AUTH_BRIDGE) as bridge:
            response = _call(
                AgentccAPIKeyViewSet,
                method,
                action,
                f"{API_KEYS}{row.id}/{suffix}",
                member_of_a,
                organization=organization,
                workspace=workspace_a,
                data=data,
                pk=str(row.id),
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _key_state(row) == before
        bridge.update_key.assert_not_called()
        bridge.revoke_key.assert_not_called()

    @pytest.mark.parametrize(
        "method,action,suffix,data",
        [
            ("patch", "partial_update", "", {"display_name": "renamed"}),
            (
                "post",
                "rotate",
                "rotate/",
                {"credentials": {"api_key": "sk-agentcc-replacement"}},
            ),
        ],
    )
    def test_member_in_workspace_a_gets_404_writing_a_credential_of_b(
        self,
        organization,
        two_workspaces,
        member_of_a,
        credentials,
        method,
        action,
        suffix,
        data,
    ):
        workspace_a, _ = two_workspaces
        row, _ = credentials["cred-b"]
        before = _credential_state(row)

        with patch(_PUSH) as push:
            response = _call(
                AgentccProviderCredentialViewSet,
                method,
                action,
                f"{CREDENTIALS}{row.id}/{suffix}",
                member_of_a,
                organization=organization,
                workspace=workspace_a,
                data=data,
                pk=str(row.id),
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _credential_state(row) == before
        push.assert_not_called()
