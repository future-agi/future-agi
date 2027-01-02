"""Workspace scoping for AgentccAPIKeyViewSet and guardrail-policy key checks."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer
from agentcc.services.api_key_scope import scope_api_keys_for_request
from agentcc.views.api_key import AgentccAPIKeyViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

pytestmark = pytest.mark.django_db

API_KEYS_URL = "/agentcc/api-keys/"
GUARDRAIL_POLICIES_URL = "/agentcc/guardrail-policies/"
KEY_OF_A_WORKSPACE = (
    "This gateway API key belongs to a workspace. Switch to that workspace to "
    "change or revoke it."
)


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"apikey-scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="apikey-scope",
        organization=organization,
        organization_role=role,
    )
    if organization is not None:
        membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
            user=user,
            organization=organization,
            defaults={"role": role, "level": level, "is_active": True},
        )
        for ws in workspaces:
            WorkspaceMembership.no_workspace_objects.update_or_create(
                user=user,
                workspace=ws,
                defaults={
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                    "level": Level.WORKSPACE_MEMBER,
                    "organization_membership": membership,
                    "is_active": True,
                },
            )
    return user


def _call(
    method,
    action,
    path,
    user,
    *,
    organization,
    workspace,
    data=None,
    no_workspace_access=False,
    **view_kwargs,
):
    """Invoke AgentccAPIKeyViewSet as authentication leaves the request."""
    clear_workspace_context()
    factory = APIRequestFactory()
    if method == "get":
        request = factory.get(path)
    elif method == "delete":
        request = factory.delete(path)
    else:
        request = getattr(factory, method)(path, data or {}, format="json")
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        setattr(request, NO_WORKSPACE_ACCESS, True)
    force_authenticate(request, user=user)
    return AgentccAPIKeyViewSet.as_view({method: action})(request, **view_kwargs)


def _gateway_ids(response):
    return {row["gateway_key_id"] for row in response.data["result"]}


# Every way to change a key: method, viewset action, path suffix and body. The
# order lets all of them succeed one after the other on one key.
KEY_CHANGES = {
    "patch": ("patch", "partial_update", "", {"name": "renamed"}),
    "put": ("put", "update", "", {"name": "renamed"}),
    "rotate secret": (
        "post",
        "rotate_secret",
        "rotate-secret/",
        {"grace_period": "24h"},
    ),
    "end grace period": ("post", "end_grace_period", "end-grace-period/", None),
    "revoke": ("post", "revoke", "revoke/", None),
    "delete": ("delete", "destroy", "", None),
}
CHANGED = {
    **dict.fromkeys(KEY_CHANGES, status.HTTP_200_OK),
    "delete": status.HTTP_204_NO_CONTENT,
}


def _change(user, key, *, organization, workspace):
    """The responses to every change of ``key``, by the names in KEY_CHANGES."""
    return {
        name: _call(
            method,
            action,
            f"{API_KEYS_URL}{key.id}/{suffix}",
            user,
            organization=organization,
            workspace=workspace,
            data=data,
            pk=str(key.id),
        )
        for name, (method, action, suffix, data) in KEY_CHANGES.items()
    }


def _statuses(responses):
    return {name: response.status_code for name, response in responses.items()}


def _replace(user, key, *, organization, workspace, **given):
    """The response to a new key that takes the place of ``key``."""
    return _call(
        "post",
        "create",
        API_KEYS_URL,
        user,
        organization=organization,
        workspace=workspace,
        data={
            "name": key.name,
            "rotates_key_id": str(key.id),
            "revoke_rotated_key": True,
            **given,
        },
    )


def _as_found(workspace, found):
    """``workspace`` as a request holds it when it is inactive or deleted, or no
    workspace at all."""
    if found == "none":
        return None
    workspace.is_active = found != "inactive"
    workspace.deleted = found == "deleted"
    return workspace


@pytest.fixture
def key_gateway():
    """The gateway behind the key service: it makes one key and takes changes."""
    with patch("agentcc.services.auth_bridge.get_gateway_client") as get_client:
        client = get_client.return_value
        client.create_key.return_value = {
            "id": "gw-made",
            "key": "sk-agentcc-made-secret",
            "key_prefix": "sk-agentcc-m",
            "models": [],
            "providers": [],
        }
        yield client


def _policy_payload(name, key_ids):
    return {
        "name": name,
        "scope": "key",
        "mode": "monitor",
        "applied_keys": [str(key_id) for key_id in key_ids],
        "checks": [
            {"name": "secret-detection", "enabled": True, "action": "block"},
        ],
    }


@pytest.fixture
def two_workspaces(organization, user):
    workspace_a = Workspace.no_workspace_objects.create(
        name="API Key Scope A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_b = Workspace.no_workspace_objects.create(
        name="API Key Scope B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return workspace_a, workspace_b


@pytest.fixture
def scoped_keys(organization, workspace, two_workspaces):
    # The workspace fixture depends on user, which leaves the default workspace
    # bound in thread-local context; clear it so workspace=None test keys stay
    # organization-level instead of being auto-assigned by post_save signals.
    clear_workspace_context()
    workspace_a, workspace_b = two_workspaces
    project_a = AgentccProject.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_a,
        name="Scope Project A",
    )
    project_b = AgentccProject.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_b,
        name="Scope Project B",
    )
    other_org = Organization.objects.create(name="API Key Scope Other Org")

    return {
        "org_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-org",
            name="org-key",
            organization=organization,
            workspace=None,
        ),
        "default_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-default",
            name="default-key",
            organization=organization,
            workspace=workspace,
        ),
        "key_a": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-ws-a",
            name="ws-a-key",
            organization=organization,
            workspace=workspace_a,
        ),
        "key_b": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-ws-b",
            name="ws-b-key",
            organization=organization,
            workspace=workspace_b,
        ),
        "project_a_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-proj-a",
            name="proj-a-key",
            organization=organization,
            workspace=None,
            project=project_a,
        ),
        "project_b_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-proj-b",
            name="proj-b-key",
            organization=organization,
            workspace=None,
            project=project_b,
        ),
        "other_org_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-other-org",
            name="other-org-key",
            organization=other_org,
            workspace=None,
        ),
        "deleted_key": AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-deleted",
            name="deleted-key",
            organization=organization,
            workspace=workspace_a,
            deleted=True,
        ),
    }


class TestAgentccAPIKeyWorkspaceScope:
    def test_workspace_member_lists_only_own_workspace_and_org_level_keys(
        self, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )

        response = _call(
            "get",
            "list",
            API_KEYS_URL,
            member,
            organization=organization,
            workspace=workspace_a,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _gateway_ids(response) == {"gw-org", "gw-ws-a", "gw-proj-a"}

    def test_default_workspace_member_lists_default_and_org_keys_not_other_workspaces(
        self, organization, workspace, scoped_keys
    ):
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace]
        )

        response = _call(
            "get",
            "list",
            API_KEYS_URL,
            member,
            organization=organization,
            workspace=workspace,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _gateway_ids(response) == {"gw-org", "gw-default"}

    def test_active_keys_of_a_deleted_workspace_are_listed_for_who_can_revoke_them(
        self, organization, two_workspaces, scoped_keys
    ):
        """An Owner or Admin finds them from every workspace, and a member the
        keys that are their own."""
        workspace_a, workspace_b = two_workspaces
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-ws-b-revoked",
            name="ws-b-revoked-key",
            organization=organization,
            workspace=workspace_b,
            status=AgentccAPIKey.REVOKED,
        )
        workspace_b.is_active = False
        workspace_b.save(update_fields=["is_active"])
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        admin = _org_user(
            organization, Level.ADMIN, OrganizationRoles.ADMIN, [workspace_a]
        )
        for gateway_key_id, scope_fields in (
            ("gw-own-b", {"workspace": workspace_b}),
            ("gw-own-proj-b", {"project": scoped_keys["project_b_key"].project}),
        ):
            AgentccAPIKey.no_workspace_objects.create(
                gateway_key_id=gateway_key_id,
                name=gateway_key_id,
                organization=organization,
                user=member,
                **scope_fields,
            )
        scope = {"organization": organization, "workspace": workspace_a}
        of_workspace_a = {"gw-org", "gw-ws-a", "gw-proj-a"}
        own = {"gw-own-b", "gw-own-proj-b"}

        for reader, of_workspace_b in (
            (member, own),
            (admin, own | {"gw-ws-b", "gw-proj-b"}),
        ):
            response = _call("get", "list", API_KEYS_URL, reader, **scope)

            assert response.status_code == status.HTTP_200_OK
            assert _gateway_ids(response) == of_workspace_a | of_workspace_b

        key = scoped_keys["key_b"]
        own_key = AgentccAPIKey.no_workspace_objects.get(gateway_key_id="gw-own-b")

        def revoke(reader, api_key):
            path = f"{API_KEYS_URL}{api_key.id}/revoke/"
            return _call("post", "revoke", path, reader, pk=str(api_key.id), **scope)

        with patch("agentcc.services.auth_bridge.get_gateway_client") as gateway:
            assert revoke(member, key).status_code == status.HTTP_404_NOT_FOUND
            gateway.return_value.revoke_key.assert_not_called()

            for reader, api_key in ((member, own_key), (admin, key)):
                assert revoke(reader, api_key).status_code == status.HTTP_200_OK
                gateway.return_value.revoke_key.assert_called_with(
                    api_key.gateway_key_id
                )
                api_key.refresh_from_db()
                assert api_key.status == AgentccAPIKey.REVOKED

    def test_a_reader_without_a_user_gets_no_key_of_a_deleted_workspace(
        self, organization, two_workspaces, scoped_keys
    ):
        workspace_a, workspace_b = two_workspaces
        workspace_b.is_active = False
        workspace_b.save(update_fields=["is_active"])
        request = SimpleNamespace(organization=organization, workspace=workspace_a)

        keys = scope_api_keys_for_request(
            AgentccAPIKey.no_workspace_objects.filter(
                organization=organization, deleted=False
            ),
            request,
        )

        assert set(keys.values_list("gateway_key_id", flat=True)) == {
            "gw-org",
            "gw-ws-a",
            "gw-proj-a",
        }

    @pytest.mark.parametrize(
        "hidden_key",
        ["key_b", "project_b_key", "default_key"],
    )
    def test_workspace_member_cannot_retrieve_out_of_scope_key(
        self, organization, two_workspaces, scoped_keys, hidden_key
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys[hidden_key]

        response = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{key.id}/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(key.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    @patch("agentcc.views.api_key.logger.exception")
    def test_retrieve_404_does_not_log_exception_traceback(
        self, mock_log_exception, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        hidden = scoped_keys["key_b"]
        missing_id = uuid.uuid4()

        hidden_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{hidden.id}/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(hidden.id),
        )
        missing_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{missing_id}/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(missing_id),
        )

        assert hidden_resp.status_code == status.HTTP_404_NOT_FOUND
        assert missing_resp.status_code == status.HTTP_404_NOT_FOUND
        mock_log_exception.assert_not_called()

    @pytest.mark.parametrize("visible_key", ["key_a", "project_a_key", "org_key"])
    def test_workspace_member_can_retrieve_in_scope_key(
        self, organization, two_workspaces, scoped_keys, visible_key
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys[visible_key]

        response = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{key.id}/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(key.id),
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["id"] == str(key.id)

    @pytest.mark.parametrize("hidden_key", ["key_b", "project_b_key"])
    @patch("agentcc.views.api_key.auth_bridge")
    def test_workspace_member_cannot_mutate_other_workspace_key(
        self, mock_bridge, organization, two_workspaces, scoped_keys, hidden_key
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys[hidden_key]
        detail_url = f"{API_KEYS_URL}{key.id}/"

        for method, action, path, payload in (
            ("patch", "partial_update", detail_url, {"name": "renamed"}),
            ("put", "update", detail_url, {"name": "renamed"}),
            ("post", "revoke", f"{detail_url}revoke/", None),
            ("delete", "destroy", detail_url, None),
        ):
            response = _call(
                method,
                action,
                path,
                member,
                organization=organization,
                workspace=workspace_a,
                data=payload,
                pk=str(key.id),
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

        mock_bridge.update_key.assert_not_called()
        mock_bridge.revoke_key.assert_not_called()
        mock_bridge.retire_key.assert_not_called()
        stored = AgentccAPIKey._base_manager.get(id=key.id)
        assert stored.deleted is False
        assert stored.status == AgentccAPIKey.ACTIVE

    @patch("agentcc.views.api_key.auth_bridge")
    def test_workspace_member_can_update_revoke_and_delete_own_workspace_key(
        self, mock_bridge, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        key = scoped_keys["key_a"]
        # A member changes only a key that is theirs.
        AgentccAPIKey._base_manager.filter(pk=key.pk).update(user=member)
        key.refresh_from_db()
        detail_url = f"{API_KEYS_URL}{key.id}/"
        mock_bridge.update_key.return_value = key
        mock_bridge.revoke_key.return_value = (key, False)

        patch_resp = _call(
            "patch",
            "partial_update",
            detail_url,
            member,
            organization=organization,
            workspace=workspace_a,
            data={"name": "updated_name"},
            pk=str(key.id),
        )
        put_resp = _call(
            "put",
            "update",
            detail_url,
            member,
            organization=organization,
            workspace=workspace_a,
            data={"name": "put_updated_name"},
            pk=str(key.id),
        )
        revoke_resp = _call(
            "post",
            "revoke",
            f"{detail_url}revoke/",
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(key.id),
        )
        delete_resp = _call(
            "delete",
            "destroy",
            detail_url,
            member,
            organization=organization,
            workspace=workspace_a,
            pk=str(key.id),
        )

        assert patch_resp.status_code == status.HTTP_200_OK
        assert put_resp.status_code == status.HTTP_200_OK
        assert revoke_resp.status_code == status.HTTP_200_OK
        assert delete_resp.status_code == status.HTTP_204_NO_CONTENT
        assert mock_bridge.update_key.call_count == 2
        mock_bridge.revoke_key.assert_called_once_with(key)
        mock_bridge.retire_key.assert_called_once_with(key)


class TestAgentccAPIKeyNoWorkspaceRule:
    @pytest.mark.parametrize(
        "level, role",
        [
            (Level.MEMBER, OrganizationRoles.MEMBER),
            (Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY),
        ],
    )
    def test_below_admin_without_workspace_lists_no_keys(
        self, organization, scoped_keys, level, role
    ):
        member = _org_user(organization, level, role)

        response = _call(
            "get",
            "list",
            API_KEYS_URL,
            member,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == []

    @pytest.mark.parametrize("key_name", ["org_key", "key_a", "key_b"])
    @patch("agentcc.views.api_key.auth_bridge")
    def test_member_without_workspace_gets_404_on_detail_and_mutations(
        self, mock_bridge, organization, scoped_keys, key_name
    ):
        member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
        key = scoped_keys[key_name]
        detail_url = f"{API_KEYS_URL}{key.id}/"

        for method, action, path, payload in (
            ("get", "retrieve", detail_url, None),
            ("patch", "partial_update", detail_url, {"name": "renamed"}),
            ("put", "update", detail_url, {"name": "renamed"}),
            ("post", "revoke", f"{detail_url}revoke/", None),
            ("delete", "destroy", detail_url, None),
        ):
            response = _call(
                method,
                action,
                path,
                member,
                organization=organization,
                workspace=None,
                data=payload,
                pk=str(key.id),
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

        mock_bridge.update_key.assert_not_called()
        mock_bridge.revoke_key.assert_not_called()
        mock_bridge.retire_key.assert_not_called()

    @pytest.mark.parametrize(
        "level, role",
        [
            (Level.ADMIN, OrganizationRoles.ADMIN),
            (Level.OWNER, OrganizationRoles.OWNER),
        ],
    )
    def test_admin_and_owner_without_workspace_read_every_org_key(
        self, organization, scoped_keys, level, role
    ):
        admin = _org_user(organization, level, role)

        list_resp = _call(
            "get",
            "list",
            API_KEYS_URL,
            admin,
            organization=organization,
            workspace=None,
        )
        assert list_resp.status_code == status.HTTP_200_OK
        assert _gateway_ids(list_resp) == {
            "gw-org",
            "gw-default",
            "gw-ws-a",
            "gw-ws-b",
            "gw-proj-a",
            "gw-proj-b",
        }

        detail_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{scoped_keys['key_b'].id}/",
            admin,
            organization=organization,
            workspace=None,
            pk=str(scoped_keys["key_b"].id),
        )
        assert detail_resp.status_code == status.HTTP_200_OK
        assert detail_resp.data["result"]["id"] == str(scoped_keys["key_b"].id)

        other_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{scoped_keys['other_org_key'].id}/",
            admin,
            organization=organization,
            workspace=None,
            pk=str(scoped_keys["other_org_key"].id),
        )
        assert other_resp.status_code == status.HTTP_404_NOT_FOUND

    def test_marked_no_workspace_access_request_reads_no_keys(
        self, organization, scoped_keys
    ):
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

        list_resp = _call(
            "get",
            "list",
            API_KEYS_URL,
            admin,
            organization=organization,
            workspace=None,
            no_workspace_access=True,
        )
        detail_resp = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{scoped_keys['org_key'].id}/",
            admin,
            organization=organization,
            workspace=None,
            no_workspace_access=True,
            pk=str(scoped_keys["org_key"].id),
        )

        assert list_resp.status_code == status.HTTP_200_OK
        assert list_resp.data["result"] == []
        assert detail_resp.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize(
        "level, role",
        [
            (Level.ADMIN, OrganizationRoles.ADMIN),
            (Level.OWNER, OrganizationRoles.OWNER),
        ],
    )
    @pytest.mark.parametrize("key_name", ["default_key", "key_b", "project_b_key"])
    def test_admin_and_owner_without_workspace_only_read_a_workspace_key(
        self, key_gateway, organization, scoped_keys, level, role, key_name
    ):
        admin = _org_user(organization, level, role)
        key = scoped_keys[key_name]

        detail = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{key.id}/",
            admin,
            organization=organization,
            workspace=None,
            pk=str(key.id),
        )
        responses = _change(admin, key, organization=organization, workspace=None)

        assert detail.status_code == status.HTTP_200_OK
        assert _statuses(responses) == dict.fromkeys(
            KEY_CHANGES, status.HTTP_403_FORBIDDEN
        )
        messages = {response.data["message"] for response in responses.values()}
        assert messages == {KEY_OF_A_WORKSPACE}
        key_gateway.update_key.assert_not_called()
        key_gateway.import_keys.assert_not_called()
        key_gateway.revoke_key.assert_not_called()
        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.name, stored.status, stored.deleted) == (
            key.name,
            AgentccAPIKey.ACTIVE,
            False,
        )

    @pytest.mark.parametrize("found", ["none", "inactive", "deleted"])
    def test_admin_without_workspace_changes_an_organization_wide_key(
        self, key_gateway, organization, two_workspaces, scoped_keys, found
    ):
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
        key = scoped_keys["org_key"]
        # A grace period needs a secret that the rotation replaced.
        AgentccAPIKey._base_manager.filter(pk=key.pk).update(key_hash="0" * 64)

        responses = _change(
            admin,
            key,
            organization=organization,
            workspace=_as_found(two_workspaces[1], found),
        )

        assert _statuses(responses) == CHANGED
        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.name, stored.status, stored.deleted) == (
            "renamed",
            AgentccAPIKey.REVOKED,
            True,
        )
        assert stored.workspace_id is None


@pytest.fixture(
    params=[
        (Level.MEMBER, OrganizationRoles.MEMBER),
        (Level.ADMIN, OrganizationRoles.ADMIN),
    ],
    ids=["member", "admin"],
)
def maker(request, organization, two_workspaces):
    """Someone who can make keys in both workspaces."""
    level, role = request.param
    return _org_user(organization, level, role, two_workspaces)


class TestAPIKeyNeedsAnActiveWorkspace:
    """A workspace that is inactive or deleted counts as no workspace."""

    @pytest.mark.parametrize("found", ["inactive", "deleted"])
    @pytest.mark.parametrize("key_name", ["key_b", "project_b_key"])
    def test_a_key_of_such_a_workspace_is_only_read(
        self,
        key_gateway,
        organization,
        two_workspaces,
        maker,
        scoped_keys,
        key_name,
        found,
    ):
        key = scoped_keys[key_name]
        # A member changes only a key that is theirs.
        AgentccAPIKey._base_manager.filter(pk=key.pk).update(user=maker)
        in_b = {
            "organization": organization,
            "workspace": _as_found(two_workspaces[1], found),
        }

        responses = _change(maker, key, **in_b)
        responses["replace"] = _replace(maker, key, **in_b)
        responses["replace, no project"] = _replace(maker, key, **in_b, project_id=None)

        assert set(_statuses(responses).values()) == {status.HTTP_403_FORBIDDEN}
        messages = {response.data["message"] for response in responses.values()}
        assert messages == {KEY_OF_A_WORKSPACE}
        assert key_gateway.method_calls == []
        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.name, stored.status, stored.deleted) == (
            key.name,
            AgentccAPIKey.ACTIVE,
            False,
        )

    @pytest.mark.parametrize("found", ["inactive", "deleted"])
    def test_a_member_does_not_change_an_organization_wide_key_without_one(
        self, key_gateway, organization, two_workspaces, scoped_keys, found
    ):
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, two_workspaces
        )
        key = scoped_keys["org_key"]
        AgentccAPIKey._base_manager.filter(pk=key.pk).update(user=member)
        in_b = {
            "organization": organization,
            "workspace": _as_found(two_workspaces[1], found),
        }

        responses = _change(member, key, **in_b)
        responses["replace"] = _replace(member, key, **in_b)

        assert set(_statuses(responses).values()) == {status.HTTP_403_FORBIDDEN}
        assert key_gateway.method_calls == []
        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.name, stored.status) == (key.name, AgentccAPIKey.ACTIVE)

    @pytest.mark.parametrize("found", ["none", "inactive", "deleted"])
    def test_a_replacement_does_not_get_a_project_of_a_workspace_without_one(
        self, key_gateway, organization, two_workspaces, scoped_keys, found
    ):
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
        key = scoped_keys["org_key"]

        response = _replace(
            admin,
            key,
            organization=organization,
            workspace=_as_found(two_workspaces[1], found),
            project_id=str(scoped_keys["project_b_key"].project_id),
        )

        # In-place rotation ignores project_id overrides so an organization-wide
        # key never gains a workspace project without an active workspace.
        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert response.data["result"]["id"] == str(key.id)
        key_gateway.create_key.assert_not_called()
        key_gateway.import_keys.assert_called_once()
        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.status, stored.workspace_id, stored.project_id) == (
            AgentccAPIKey.ACTIVE,
            None,
            None,
        )


class TestNewAPIKeyBelongsToItsWorkspace:
    """A new key is made in the workspace of the request and is changed there."""

    @pytest.fixture
    def key_made_in_b(self, key_gateway, organization, two_workspaces, maker):
        _, workspace_b = two_workspaces
        response = _call(
            "post",
            "create",
            API_KEYS_URL,
            maker,
            organization=organization,
            workspace=workspace_b,
            data={"name": "made-in-b"},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.data
        return AgentccAPIKey._base_manager.get(pk=response.data["result"]["id"])

    def test_it_is_not_reached_from_another_workspace(
        self, key_gateway, organization, two_workspaces, maker, key_made_in_b
    ):
        workspace_a, workspace_b = two_workspaces
        in_a = {"organization": organization, "workspace": workspace_a}
        key = key_made_in_b

        listed = _call("get", "list", API_KEYS_URL, maker, **in_a)
        assert listed.status_code == status.HTTP_200_OK
        assert _gateway_ids(listed) == set()
        detail = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{key.id}/",
            maker,
            **in_a,
            pk=str(key.id),
        )
        assert detail.status_code == status.HTTP_404_NOT_FOUND
        assert _statuses(_change(maker, key, **in_a)) == dict.fromkeys(
            KEY_CHANGES, status.HTTP_404_NOT_FOUND
        )
        replaced = _replace(maker, key, **in_a)
        assert replaced.status_code == status.HTTP_404_NOT_FOUND

        key_gateway.create_key.assert_called_once()
        key_gateway.update_key.assert_not_called()
        key_gateway.import_keys.assert_not_called()
        key_gateway.revoke_key.assert_not_called()
        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.name, stored.status, stored.deleted, stored.workspace_id) == (
            "made-in-b",
            AgentccAPIKey.ACTIVE,
            False,
            workspace_b.id,
        )

    def test_it_is_listed_and_changed_in_its_own_workspace(
        self, key_gateway, organization, two_workspaces, maker, key_made_in_b
    ):
        _, workspace_b = two_workspaces
        in_b = {"organization": organization, "workspace": workspace_b}
        key = key_made_in_b
        assert (key.workspace_id, key.user_id) == (workspace_b.id, maker.id)
        sent = key_gateway.create_key.call_args.kwargs["metadata"]
        assert sent["workspace_id"] == str(workspace_b.id)

        listed = _call("get", "list", API_KEYS_URL, maker, **in_b)
        assert _gateway_ids(listed) == {"gw-made"}
        detail = _call(
            "get",
            "retrieve",
            f"{API_KEYS_URL}{key.id}/",
            maker,
            **in_b,
            pk=str(key.id),
        )
        assert detail.status_code == status.HTTP_200_OK
        assert _statuses(_change(maker, key, **in_b)) == CHANGED

        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.name, stored.status, stored.deleted) == (
            "renamed",
            AgentccAPIKey.REVOKED,
            True,
        )

    def test_a_replacement_without_the_project_stays_in_its_workspace(
        self, key_gateway, organization, two_workspaces, maker, scoped_keys
    ):
        workspace_a, workspace_b = two_workspaces
        # Only its project makes this key one of workspace B.
        key = scoped_keys["project_b_key"]
        orig_project_id = key.project_id
        AgentccAPIKey._base_manager.filter(pk=key.pk).update(user=maker)
        in_a = {"organization": organization, "workspace": workspace_a}
        in_b = {"organization": organization, "workspace": workspace_b}

        response = _replace(maker, key, **in_b, project_id=None)

        # In-place rotation keeps the key's project and workspace scope intact.
        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert response.data["result"]["id"] == str(key.id)
        key_gateway.create_key.assert_not_called()
        key_gateway.import_keys.assert_called_once()
        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert (stored.workspace_id, stored.project_id) == (None, orig_project_id)
        listed_in_a = _call("get", "list", API_KEYS_URL, maker, **in_a)
        assert key.gateway_key_id not in _gateway_ids(listed_in_a)
        listed_in_b = _call("get", "list", API_KEYS_URL, maker, **in_b)
        assert key.gateway_key_id in _gateway_ids(listed_in_b)

    @pytest.mark.parametrize(
        "level, role",
        [
            (Level.ADMIN, OrganizationRoles.ADMIN),
            (Level.OWNER, OrganizationRoles.OWNER),
        ],
    )
    @pytest.mark.parametrize("found", ["none", "inactive", "deleted"])
    def test_it_is_not_made_without_an_active_workspace(
        self, key_gateway, organization, two_workspaces, level, role, found
    ):
        response = _call(
            "post",
            "create",
            API_KEYS_URL,
            _org_user(organization, level, role),
            organization=organization,
            workspace=_as_found(two_workspaces[1], found),
            data={"name": "no-workspace"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        # CreateKeyDialog.jsx in the dashboard knows this code.
        assert response.data["code"] == "personal_key_workspace_required"
        assert response.data["message"] == (
            "Choose or join a workspace to create API keys."
        )
        key_gateway.create_key.assert_not_called()
        assert not AgentccAPIKey._base_manager.filter(
            organization=organization
        ).exists()

    def test_a_workspace_of_another_organization_does_not_count(
        self, organization, two_workspaces
    ):
        from agentcc.permissions import active_workspace

        workspace_a, _ = two_workspaces
        request = SimpleNamespace(organization=organization, workspace=workspace_a)
        assert active_workspace(request) is workspace_a

        request.organization = Organization.objects.create(name="API Key Scope Other")
        assert active_workspace(request) is None


def _jwt_client(user, organization, workspace=None):
    """Sign in via /accounts/token/ so real APIKeyAuthentication and middleware run."""
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.json()
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _json_gateway_ids(response):
    return {row["gateway_key_id"] for row in response.json()["result"]}


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyWorkspaceScopeHTTP:
    """Real-user HTTP tests through /accounts/token/, APIKeyAuthentication, and URLs."""

    @pytest.fixture(autouse=True)
    def _reset_context(self):
        clear_workspace_context()
        yield
        clear_workspace_context()

    def test_workspace_member_list_and_detail_scoped_through_real_http(
        self, organization, two_workspaces, scoped_keys
    ):
        workspace_a, workspace_b = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        client = _jwt_client(member, organization, workspace_a)

        list_resp = client.get(API_KEYS_URL)
        assert list_resp.status_code == status.HTTP_200_OK, list_resp.json()
        assert _json_gateway_ids(list_resp) == {"gw-org", "gw-ws-a", "gw-proj-a"}

        for visible_name in ("key_a", "project_a_key", "org_key"):
            key = scoped_keys[visible_name]
            detail_resp = client.get(f"{API_KEYS_URL}{key.id}/")
            assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.json()
            assert detail_resp.json()["result"]["id"] == str(key.id)

        for hidden_name in (
            "key_b",
            "project_b_key",
            "default_key",
            "other_org_key",
            "deleted_key",
        ):
            key = scoped_keys[hidden_name]
            detail_resp = client.get(f"{API_KEYS_URL}{key.id}/")
            assert detail_resp.status_code == status.HTTP_404_NOT_FOUND, hidden_name

        # Requesting workspace_b directly via header is denied by real auth.
        other_ws_client = _jwt_client(member, organization, workspace_b)
        denied_resp = other_ws_client.get(API_KEYS_URL)
        assert denied_resp.status_code == status.HTTP_403_FORBIDDEN, denied_resp.json()

    @patch("agentcc.views.api_key.auth_bridge")
    def test_workspace_member_mutations_scoped_through_real_http(
        self, mock_bridge, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        client = _jwt_client(member, organization, workspace_a)

        for hidden_name in ("key_b", "project_b_key"):
            key = scoped_keys[hidden_name]
            detail_url = f"{API_KEYS_URL}{key.id}/"
            resp = client.patch(detail_url, {"name": "renamed"}, format="json")
            assert resp.status_code == status.HTTP_404_NOT_FOUND
            resp = client.put(detail_url, {"name": "renamed"}, format="json")
            assert resp.status_code == status.HTTP_404_NOT_FOUND
            resp = client.post(f"{detail_url}revoke/")
            assert resp.status_code == status.HTTP_404_NOT_FOUND
            resp = client.delete(detail_url)
            assert resp.status_code == status.HTTP_404_NOT_FOUND

            stored = AgentccAPIKey._base_manager.get(id=key.id)
            assert stored.deleted is False
            assert stored.status == AgentccAPIKey.ACTIVE

        mock_bridge.update_key.assert_not_called()
        mock_bridge.revoke_key.assert_not_called()
        mock_bridge.retire_key.assert_not_called()

        own_key = scoped_keys["key_a"]
        # A member changes only a key that is theirs.
        AgentccAPIKey._base_manager.filter(pk=own_key.pk).update(user=member)
        own_key.refresh_from_db()
        own_url = f"{API_KEYS_URL}{own_key.id}/"
        mock_bridge.update_key.return_value = own_key
        mock_bridge.revoke_key.return_value = (own_key, False)

        patch_resp = client.patch(own_url, {"name": "updated_name"}, format="json")
        put_resp = client.put(own_url, {"name": "put_updated_name"}, format="json")
        revoke_resp = client.post(f"{own_url}revoke/")
        delete_resp = client.delete(own_url)

        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
        assert put_resp.status_code == status.HTTP_200_OK, put_resp.json()
        assert revoke_resp.status_code == status.HTTP_200_OK, revoke_resp.json()
        assert delete_resp.status_code == status.HTTP_204_NO_CONTENT
        assert patch_resp.json()["result"]["id"] == str(own_key.id)
        assert put_resp.json()["result"]["id"] == str(own_key.id)
        assert revoke_resp.json()["result"]["id"] == str(own_key.id)
        assert mock_bridge.update_key.call_count == 2
        mock_bridge.revoke_key.assert_called_once_with(own_key)
        mock_bridge.retire_key.assert_called_once_with(own_key)

    def test_default_workspace_member_and_admin_switch_scoped_through_real_http(
        self, organization, workspace, two_workspaces, scoped_keys
    ):
        workspace_a, workspace_b = two_workspaces
        default_member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace]
        )
        default_client = _jwt_client(default_member, organization, workspace)

        default_list = default_client.get(API_KEYS_URL)
        assert default_list.status_code == status.HTTP_200_OK, default_list.json()
        assert _json_gateway_ids(default_list) == {"gw-org", "gw-default"}
        resp = default_client.get(f"{API_KEYS_URL}{scoped_keys['key_a'].id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        resp = default_client.get(f"{API_KEYS_URL}{scoped_keys['default_key'].id}/")
        assert resp.status_code == status.HTTP_200_OK

        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
        admin_ws_a = _jwt_client(admin, organization, workspace_a)
        resp_a = admin_ws_a.get(API_KEYS_URL)
        assert resp_a.status_code == status.HTTP_200_OK, resp_a.json()
        assert _json_gateway_ids(resp_a) == {"gw-org", "gw-ws-a", "gw-proj-a"}
        resp = admin_ws_a.get(f"{API_KEYS_URL}{scoped_keys['key_b'].id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

        admin_ws_b = _jwt_client(admin, organization, workspace_b)
        resp_b = admin_ws_b.get(API_KEYS_URL)
        assert resp_b.status_code == status.HTTP_200_OK, resp_b.json()
        assert _json_gateway_ids(resp_b) == {"gw-org", "gw-ws-b", "gw-proj-b"}
        resp = admin_ws_b.get(f"{API_KEYS_URL}{scoped_keys['key_a'].id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_key_created_via_post_carries_workspace_and_is_hidden_from_other_workspace(
        self, mock_gateway_client, organization, two_workspaces
    ):
        """POST keys carry the creating workspace and stay hidden elsewhere."""
        workspace_a, workspace_b = two_workspaces
        member_a = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        member_b = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_b]
        )
        project_b = AgentccProject.no_workspace_objects.create(
            organization=organization,
            workspace=workspace_b,
            name="Created Key Project B",
        )
        mock_gateway_client.return_value.create_key.side_effect = [
            {
                "id": "gw-created-ws-b",
                "key": "pk-created-ws-b-secret",
                "key_prefix": "pk-wsb",
                "models": [],
                "providers": [],
            },
            {
                "id": "gw-created-proj-b",
                "key": "pk-created-proj-b-secret",
                "key_prefix": "pk-proj",
                "models": [],
                "providers": [],
            },
        ]

        client_b = _jwt_client(member_b, organization, workspace_b)
        ws_resp = client_b.post(
            API_KEYS_URL,
            {"name": "created-from-ws-b"},
            format="json",
        )
        assert ws_resp.status_code == status.HTTP_201_CREATED, ws_resp.json()
        ws_key_id = ws_resp.json()["result"]["id"]
        ws_key_row = AgentccAPIKey.no_workspace_objects.get(id=ws_key_id)
        assert ws_key_row.workspace_id == workspace_b.id
        assert ws_key_row.project_id is None

        project_resp = client_b.post(
            API_KEYS_URL,
            {"name": "project-scoped-from-ws-b", "project_id": str(project_b.id)},
            format="json",
        )
        assert project_resp.status_code == status.HTTP_201_CREATED, project_resp.json()
        project_key_id = project_resp.json()["result"]["id"]
        project_key_row = AgentccAPIKey.no_workspace_objects.get(id=project_key_id)
        assert project_key_row.workspace_id == workspace_b.id
        assert project_key_row.project_id == project_b.id

        # Both keys are listed and readable from their creating workspace B.
        list_b = client_b.get(API_KEYS_URL)
        assert list_b.status_code == status.HTTP_200_OK, list_b.json()
        ids_b = _json_gateway_ids(list_b)
        assert {"gw-created-ws-b", "gw-created-proj-b"} <= ids_b
        detail_ws_b = client_b.get(f"{API_KEYS_URL}{ws_key_id}/")
        assert detail_ws_b.status_code == status.HTTP_200_OK

        # Neither key is listed or readable from workspace A.
        client_a = _jwt_client(member_a, organization, workspace_a)
        list_a = client_a.get(API_KEYS_URL)
        assert list_a.status_code == status.HTTP_200_OK, list_a.json()
        ids_a = _json_gateway_ids(list_a)
        assert "gw-created-ws-b" not in ids_a
        assert "gw-created-proj-b" not in ids_a

        detail_ws = client_a.get(f"{API_KEYS_URL}{ws_key_id}/")
        assert detail_ws.status_code == status.HTTP_404_NOT_FOUND
        detail_project = client_a.get(f"{API_KEYS_URL}{project_key_id}/")
        assert detail_project.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestGuardrailPolicyAPIKeyScope:
    """Guardrail-policy applied_keys validation uses the same key workspace scope."""

    @pytest.fixture(autouse=True)
    def _reset_context(self):
        clear_workspace_context()
        yield
        clear_workspace_context()

    @patch("agentcc.services.config_push.get_gateway_client")
    def test_guardrail_policy_create_patch_and_apply_reject_out_of_scope_keys(
        self, mock_gateway_client, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member_a = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        client_a = _jwt_client(member_a, organization, workspace_a)

        for hidden_name in ("key_b", "project_b_key", "default_key"):
            bad_create = client_a.post(
                GUARDRAIL_POLICIES_URL,
                _policy_payload(f"bad-{hidden_name}", [scoped_keys[hidden_name].id]),
                format="json",
            )
            assert bad_create.status_code == status.HTTP_400_BAD_REQUEST, hidden_name
            assert "applied_keys" in bad_create.json()["result"]

        assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=organization
        ).exists()
        mock_gateway_client.assert_not_called()

        # In-scope workspace, project, and org-wide keys are accepted.
        allowed_ids = [
            str(scoped_keys["key_a"].id),
            str(scoped_keys["project_a_key"].id),
            str(scoped_keys["org_key"].id),
        ]
        good_create = client_a.post(
            GUARDRAIL_POLICIES_URL,
            _policy_payload("scoped-policy", allowed_ids),
            format="json",
        )
        assert good_create.status_code == status.HTTP_200_OK, good_create.json()
        policy_id = good_create.json()["result"]["id"]
        assert good_create.json()["result"]["applied_keys"] == allowed_ids

        # PATCH and apply reject keys from another workspace without mutating.
        bad_patch = client_a.patch(
            f"{GUARDRAIL_POLICIES_URL}{policy_id}/",
            {"applied_keys": [str(scoped_keys["key_b"].id)]},
            format="json",
        )
        assert bad_patch.status_code == status.HTTP_400_BAD_REQUEST
        assert "applied_keys" in bad_patch.json()["result"]

        bad_apply = client_a.post(
            f"{GUARDRAIL_POLICIES_URL}{policy_id}/apply/",
            {"key_ids": [str(scoped_keys["project_b_key"].id)]},
            format="json",
        )
        assert bad_apply.status_code == status.HTTP_400_BAD_REQUEST
        assert "applied_keys" in bad_apply.json()["result"]

        policy = AgentccGuardrailPolicy.no_workspace_objects.get(id=policy_id)
        assert policy.applied_keys == allowed_ids

        # Apply succeeds for an in-scope key.
        good_apply = client_a.post(
            f"{GUARDRAIL_POLICIES_URL}{policy_id}/apply/",
            {"key_ids": [str(scoped_keys["key_a"].id)]},
            format="json",
        )
        assert good_apply.status_code == status.HTTP_200_OK, good_apply.json()
        policy.refresh_from_db()
        assert policy.applied_keys == [str(scoped_keys["key_a"].id)]

    def test_guardrail_policy_serializer_enforces_no_workspace_rules(
        self, organization, scoped_keys
    ):
        member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

        def _validate(actor, key_ids, *, no_workspace_access=False):
            clear_workspace_context()
            req = APIRequestFactory().post(GUARDRAIL_POLICIES_URL)
            req.user = actor
            req.organization = organization
            req.workspace = None
            if no_workspace_access:
                setattr(req, NO_WORKSPACE_ACCESS, True)
            serializer = AgentccGuardrailPolicySerializer(
                data=_policy_payload("no-ws-check", key_ids),
                context={"organization": organization, "request": req},
            )
            return serializer.is_valid(), serializer.errors

        valid, errors = _validate(member, [scoped_keys["org_key"].id])
        assert not valid
        assert "applied_keys" in errors

        valid, errors = _validate(
            admin, [scoped_keys["org_key"].id], no_workspace_access=True
        )
        assert not valid
        assert "applied_keys" in errors

        valid, errors = _validate(
            admin, [scoped_keys["org_key"].id, scoped_keys["key_b"].id]
        )
        assert valid, errors

    @patch("agentcc.services.config_push.get_gateway_client")
    def test_apply_projects_preserves_key_policy_across_workspaces(
        self, mock_gateway_client, organization, two_workspaces, scoped_keys
    ):
        workspace_a, _ = two_workspaces
        member = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        client = _jwt_client(member, organization, workspace_a)
        keys = [str(scoped_keys[name].id) for name in ("key_a", "key_b")]
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="project-assignment",
            scope=AgentccGuardrailPolicy.SCOPE_KEY,
            mode="monitor",
            applied_keys=keys,
            applied_projects=[],
            checks=[],
        )
        url = f"{GUARDRAIL_POLICIES_URL}{policy.id}/apply/"
        payload = {"project_ids": [str(scoped_keys["project_a_key"].project_id)]}

        mock_gateway_client.reset_mock()
        response = client.post(url, payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "applied_keys" in response.json()["result"]
        policy.refresh_from_db()
        assert policy.scope == AgentccGuardrailPolicy.SCOPE_KEY
        assert policy.applied_keys == keys
        assert policy.applied_projects == []
        mock_gateway_client.assert_not_called()

        # A key list entirely in this workspace can be replaced by projects.
        policy.applied_keys = keys[:1]
        policy.save(update_fields=["applied_keys"])
        accepted = client.post(url, payload, format="json")
        assert accepted.status_code == status.HTTP_200_OK, accepted.json()
        policy.refresh_from_db()
        assert policy.scope == AgentccGuardrailPolicy.SCOPE_PROJECT
        assert policy.applied_keys == []
        assert policy.applied_projects == payload["project_ids"]

    @patch("agentcc.services.config_push.get_gateway_client")
    def test_guardrail_policy_update_and_apply_preserve_out_of_scope_keys(
        self, mock_gateway_client, organization, two_workspaces, scoped_keys
    ):
        """Saving an org-wide policy from workspace A keeps workspace B's key IDs."""
        workspace_a, _ = two_workspaces
        member_a = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, [workspace_a]
        )
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

        key_a_id = str(scoped_keys["key_a"].id)
        project_a_id = str(scoped_keys["project_a_key"].id)
        key_b_id = str(scoped_keys["key_b"].id)
        project_b_id = str(scoped_keys["project_b_key"].id)
        default_key_id = str(scoped_keys["default_key"].id)

        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="cross-workspace-policy",
            scope=AgentccGuardrailPolicy.SCOPE_KEY,
            mode="monitor",
            applied_keys=[key_a_id, key_b_id, project_b_id],
            checks=[
                {"name": "secret-detection", "enabled": True, "action": "block"},
            ],
            runs_on_gateway=True,
        )

        client_a = _jwt_client(member_a, organization, workspace_a)
        policy_url = f"{GUARDRAIL_POLICIES_URL}{policy.id}/"

        # Workspace-A PolicyDialog save submits only keys visible in workspace A
        # (swapping key_a -> project_a_key); workspace-B keys must stay attached.
        patch_resp = client_a.patch(
            policy_url,
            {
                "name": "renamed-from-ws-a",
                "scope": "key",
                "applied_keys": [project_a_id],
            },
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
        policy.refresh_from_db()
        assert policy.name == "renamed-from-ws-a"
        assert policy.applied_keys == [project_a_id, key_b_id, project_b_id]

        # Full PUT round-trip echoing stored out-of-scope IDs is accepted.
        put_payload = _policy_payload(
            "put-from-ws-a", [project_a_id, key_b_id, project_b_id]
        )
        put_resp = client_a.put(policy_url, put_payload, format="json")
        assert put_resp.status_code == status.HTTP_200_OK, put_resp.json()
        policy.refresh_from_db()
        assert policy.applied_keys == [project_a_id, key_b_id, project_b_id]

        # /apply/ from workspace A updates workspace-A keys and keeps workspace-B keys.
        apply_resp = client_a.post(
            f"{policy_url}apply/",
            {"key_ids": [key_a_id]},
            format="json",
        )
        assert apply_resp.status_code == status.HTTP_200_OK, apply_resp.json()
        policy.refresh_from_db()
        assert policy.applied_keys == [key_a_id, key_b_id, project_b_id]

        # Removing all workspace-A keys keeps workspace-B keys protected.
        clear_ws_a = client_a.patch(
            policy_url,
            {"scope": "key", "applied_keys": []},
            format="json",
        )
        assert clear_ws_a.status_code == status.HTTP_200_OK, clear_ws_a.json()
        policy.refresh_from_db()
        assert policy.applied_keys == [key_b_id, project_b_id]

        # Attaching an unassigned out-of-scope key is still rejected.
        bad_attach = client_a.patch(
            policy_url,
            {"applied_keys": [key_a_id, default_key_id]},
            format="json",
        )
        assert bad_attach.status_code == status.HTTP_400_BAD_REQUEST
        assert "applied_keys" in bad_attach.json()["result"]

        # Switching to project scope while out-of-scope keys remain is rejected.
        bad_scope = client_a.patch(
            policy_url,
            {"scope": "project", "applied_keys": []},
            format="json",
        )
        assert bad_scope.status_code == status.HTTP_400_BAD_REQUEST
        assert "applied_keys" in bad_scope.json()["result"]
        policy.refresh_from_db()
        assert policy.scope == AgentccGuardrailPolicy.SCOPE_KEY
        assert policy.applied_keys == [key_b_id, project_b_id]

        # Deleted out-of-scope keys are dropped while live out-of-scope keys stay.
        scoped_keys["project_b_key"].deleted = True
        scoped_keys["project_b_key"].save(update_fields=["deleted"])
        cleanup_resp = client_a.patch(
            policy_url,
            {"applied_keys": [key_a_id]},
            format="json",
        )
        assert cleanup_resp.status_code == status.HTTP_200_OK, cleanup_resp.json()
        policy.refresh_from_db()
        assert policy.applied_keys == [key_a_id, key_b_id]

        # An org Admin with no workspace sees all org keys and can remove key_b.
        clear_workspace_context()
        admin_req = APIRequestFactory().patch(policy_url)
        admin_req.user = admin
        admin_req.organization = organization
        admin_req.workspace = None
        admin_serializer = AgentccGuardrailPolicySerializer(
            policy,
            data={"applied_keys": [key_a_id]},
            partial=True,
            context={"organization": organization, "request": admin_req},
        )
        assert admin_serializer.is_valid(), admin_serializer.errors
        admin_serializer.save()
        policy.refresh_from_db()
        assert policy.applied_keys == [key_a_id]
