"""Which provider credentials a request reads, edits and lists models with.

A credential with no workspace is organization-level: every member of the
organization reads it from any workspace. A credential tagged with a
workspace is read only from that workspace. A request with no workspace reads
every credential of the organization for an organization Admin or Owner, and
none for anyone else. Credentials of another organization are never read.

The no-workspace rule is the base viewset mixin's
(``_no_workspace_read_allowed``). Each user here has a membership at the level
``_call`` records as ``request.organization_level``, so a rule that checks the
membership and one that checks the recorded level give the same results.
"""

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
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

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


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"cred-scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="cred-scope",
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
    assert user.get_membership_level(organization) == level
    return user


def _call(
    method, action, path, user, *, organization, workspace, data=None, **view_kwargs
):
    """Call the viewset as authentication left it: this organization and workspace."""
    clear_workspace_context()
    factory = APIRequestFactory()
    if method == "get":
        request = factory.get(path)
    else:
        request = getattr(factory, method)(path, data or {}, format="json")
    request.organization = organization
    request.workspace = workspace
    request.organization_level = user.get_membership_level(organization)
    force_authenticate(request, user=user)
    return AgentccProviderCredentialViewSet.as_view({method: action})(
        request, **view_kwargs
    )


def _get(action, path, user, **kwargs):
    return _call("get", action, path, user, **kwargs)


@pytest.fixture(autouse=True)
def _encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def two_workspaces(organization, user):
    workspace_a = Workspace.objects.create(
        name="Credential Scope A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_b = Workspace.objects.create(
        name="Credential Scope B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return workspace_a, workspace_b


@pytest.fixture
def other_organization():
    return Organization.objects.create(name="Credential Scope Other Org")


@pytest.fixture
def member_of_a(organization, two_workspaces):
    workspace_a, _ = two_workspaces
    return _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace_a,)
    )


@pytest.fixture
def admin_of_a(organization, two_workspaces):
    # Changing a provider credential is Owner or Admin only.
    workspace_a, _ = two_workspaces
    return _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN, (workspace_a,))


@pytest.fixture
def member_without_workspace(organization):
    return _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)


@pytest.fixture
def admin_without_workspace(organization):
    return _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)


def _raw_key(label):
    return f"sk-cred-scope-{label}-{uuid.uuid4().hex}"


@pytest.fixture
def credentials(organization, other_organization, two_workspaces):
    """Provider credentials by label, with the raw provider key each one saves."""
    workspace_a, workspace_b = two_workspaces
    placements = {
        "cred-a": (organization, workspace_a, "openai"),
        "cred-b": (organization, workspace_b, "anthropic"),
        "cred-org": (organization, None, "groq"),
        "cred-other-org": (other_organization, None, "mistral"),
        # Tagged with this organization's workspace A but owned by another
        # organization: the organization filter still applies.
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


def _credential_names(response):
    return {row["display_name"] for row in response.data["result"]}


def _dumped(response):
    return json.dumps(response.data, default=str)


@pytest.mark.integration
@pytest.mark.api
class TestProviderCredentialReadsByWorkspace:
    def test_member_in_workspace_a_lists_a_and_organization_credentials(
        self, organization, two_workspaces, member_of_a, credentials
    ):
        workspace_a, _ = two_workspaces

        response = _get(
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
            "retrieve",
            f"{CREDENTIALS}{row.id}/",
            admin_without_workspace,
            organization=organization,
            workspace=None,
            pk=str(row.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_default_workspace_sees_default_and_null_rows_only(
        self, organization, workspace, two_workspaces
    ):
        workspace_a, _ = two_workspaces
        assert workspace.is_default is True
        clear_workspace_context()
        for ws, provider_name, display_name in (
            (workspace, "openai", "Default OpenAI"),
            (None, "google", "Legacy Google"),
            (workspace_a, "anthropic", "Workspace A Anthropic"),
        ):
            AgentccProviderCredential.no_workspace_objects.create(
                organization=organization,
                workspace=ws,
                provider_name=provider_name,
                display_name=display_name,
                encrypted_credentials=CredentialManager.encrypt(
                    {"api_key": _raw_key(provider_name)}
                ),
                api_format="openai",
            )
        default_member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace,)
        )

        list_resp = _get(
            "list",
            CREDENTIALS,
            default_member,
            organization=organization,
            workspace=workspace,
        )
        assert list_resp.status_code == status.HTTP_200_OK
        assert {r["provider_name"] for r in list_resp.data["result"]} == {
            "openai",
            "google",
        }


def _fetch_models(user, organization, workspace, provider_name):
    return _call(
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


def _credential_state(row):
    row.refresh_from_db()
    return (
        row.display_name,
        bytes(row.encrypted_credentials),
        row.last_rotated_at,
        row.is_active,
        row.deleted,
        row.updated_at,
    )


@pytest.mark.integration
@pytest.mark.api
class TestWritesOutsideTheWorkspace:
    @pytest.mark.parametrize(
        "method,action,suffix,data",
        [
            ("patch", "partial_update", "", {"display_name": "renamed"}),
            (
                "post",
                "rotate",
                "rotate/",
                {"credentials": {"api_key": "sk-cred-scope-replacement"}},
            ),
            ("delete", "destroy", "", None),
        ],
    )
    def test_admin_in_workspace_a_gets_404_writing_a_credential_of_b(
        self,
        organization,
        two_workspaces,
        admin_of_a,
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
                method,
                action,
                f"{CREDENTIALS}{row.id}/{suffix}",
                admin_of_a,
                organization=organization,
                workspace=workspace_a,
                data=data,
                pk=str(row.id),
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _credential_state(row) == before
        push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestCreateWithANameInUse:
    @pytest.mark.parametrize(
        "label,offers_update",
        [("cred-a", True), ("cred-org", True), ("cred-b", False)],
    )
    def test_the_update_hint_is_only_for_a_credential_the_request_reads(
        self,
        organization,
        two_workspaces,
        admin_of_a,
        credentials,
        label,
        offers_update,
    ):
        workspace_a, _ = two_workspaces
        row, _ = credentials[label]
        rows_before = AgentccProviderCredential.no_workspace_objects.count()

        with patch(_PUSH) as push:
            response = _call(
                "post",
                "create",
                CREDENTIALS,
                admin_of_a,
                organization=organization,
                workspace=workspace_a,
                data={
                    "provider_name": row.provider_name,
                    "credentials": {"api_key": "sk-cred-scope-new"},
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        text = _dumped(response)
        assert ("Use PATCH" in text) is offers_update
        assert ("already in use in this organization" in text) is not offers_update
        assert AgentccProviderCredential.no_workspace_objects.count() == rows_before
        push.assert_not_called()

    def test_create_binds_request_workspace_and_hides_from_other_workspace(
        self, organization, two_workspaces
    ):
        workspace_a, workspace_b = two_workspaces
        # Creating is Owner or Admin only; Members of each workspace read.
        admin_a = _org_user(
            organization, Level.ADMIN, OrganizationRoles.ADMIN, (workspace_a,)
        )
        member_a = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace_a,)
        )
        member_b = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace_b,)
        )

        with patch(_PUSH, return_value=True):
            create_resp = _call(
                "post",
                "create",
                CREDENTIALS,
                admin_a,
                organization=organization,
                workspace=workspace_a,
                data={
                    "provider_name": "openai",
                    "display_name": "Scoped OpenAI",
                    "credentials": {"api_key": "sk-scoped-fixture"},
                },
            )

        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=organization, provider_name="openai", deleted=False
        )
        assert cred.workspace_id == workspace_a.id

        list_a = _get(
            "list",
            CREDENTIALS,
            member_a,
            organization=organization,
            workspace=workspace_a,
        )
        list_b = _get(
            "list",
            CREDENTIALS,
            member_b,
            organization=organization,
            workspace=workspace_b,
        )
        assert [r["provider_name"] for r in list_a.data["result"]] == ["openai"]
        assert list_b.data["result"] == []
