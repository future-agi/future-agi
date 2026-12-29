"""Writer-role enforcement for AgentccAPIKeyViewSet routes.

Read routes (list, retrieve) stay open to authenticated Viewers; create,
update, partial update, revoke, delete, and organization-wide sync require an
organization writer role (Member or above) in the resolved request organization
as well as workspace write access when a workspace is selected. A new key needs a
workspace; a sync does not. A Member changes only a key that is theirs, and not its
limits; an Admin or Owner changes every key of the selected workspace and every
organization-wide one.
"""

import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.sos_service import start_sos_session
from agentcc.models import AgentccAPIKey
from agentcc.views.api_key import AgentccAPIKeyViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.permissions.utils import VIEWER_READ_ONLY_CODE
from tfc.tests.sign_in import SignedInClient, password_sign_in, sign_in

pytestmark = pytest.mark.django_db

API_KEYS_URL = "/agentcc/api-keys/"


def _make_user(
    organization,
    *,
    org_level,
    org_role,
    workspace=None,
    ws_level=None,
    ws_role=None,
):
    user = User.objects.create_user(
        email=f"gw-key-role-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Gateway Key Role User",
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    if workspace is not None and ws_level is not None and ws_role is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _make_org_key(organization, name="org-gateway-key", user=None):
    clear_workspace_context()
    key = AgentccAPIKey.no_workspace_objects.create(
        gateway_key_id=f"gw-{uuid.uuid4().hex[:10]}",
        key_prefix="pk-org",
        name=name,
        owner="ops",
        status=AgentccAPIKey.ACTIVE,
        organization=organization,
        workspace=None,
        user=user,
    )
    AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()
    assert key.workspace_id is None
    return key


def _direct_call(
    method, action, path, user, *, organization, workspace, data=None, **kw
):
    """Invoke AgentccAPIKeyViewSet directly without global auth middleware."""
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
    force_authenticate(request, user=user)
    return AgentccAPIKeyViewSet.as_view({method: action})(request, **kw)


@patch("agentcc.views.api_key.auth_bridge")
def test_org_viewer_with_workspace_member_role_cannot_write_or_sync_keys(
    mock_bridge, organization, workspace
):
    actor = _make_user(
        organization,
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    key = _make_org_key(organization)
    client = password_sign_in(actor, workspace)

    # Reads remain available to Viewers.
    list_resp = client.get(API_KEYS_URL)
    detail_resp = client.get(f"{API_KEYS_URL}{key.id}/")
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content

    # Every mutation and org-wide sync is rejected despite workspace Member seat.
    create_resp = client.post(API_KEYS_URL, {"name": "viewer-minted"}, format="json")
    patch_resp = client.patch(
        f"{API_KEYS_URL}{key.id}/", {"name": "renamed"}, format="json"
    )
    put_resp = client.put(
        f"{API_KEYS_URL}{key.id}/", {"name": "renamed-put"}, format="json"
    )
    revoke_resp = client.post(f"{API_KEYS_URL}{key.id}/revoke/")
    delete_resp = client.delete(f"{API_KEYS_URL}{key.id}/")
    sync_resp = client.post(f"{API_KEYS_URL}sync/")

    writes = (create_resp, patch_resp, put_resp, revoke_resp, delete_resp, sync_resp)
    for resp in writes:
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
        assert resp.json()["code"] == VIEWER_READ_ONLY_CODE

    mock_bridge.provision_key.assert_not_called()
    mock_bridge.update_key.assert_not_called()
    mock_bridge.revoke_key.assert_not_called()
    mock_bridge.sync_keys.assert_not_called()
    key.refresh_from_db()
    assert key.name == "org-gateway-key"
    assert key.status == AgentccAPIKey.ACTIVE
    assert key.deleted is False


@patch("agentcc.views.api_key.auth_bridge")
def test_org_viewer_workspace_member_api_key_cannot_write_or_sync_keys(
    mock_bridge, organization, workspace
):
    actor = _make_user(
        organization,
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    org_api_key = OrgApiKey.no_workspace_objects.create(
        name=f"ws-member-key-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        type="user",
        user=actor,
        enabled=True,
    )
    key = _make_org_key(organization)
    client = SignedInClient()
    client.credentials(
        HTTP_X_API_KEY=org_api_key.api_key,
        HTTP_X_SECRET_KEY=org_api_key.secret_key,
    )

    assert client.get(API_KEYS_URL).status_code == status.HTTP_200_OK
    assert client.get(f"{API_KEYS_URL}{key.id}/").status_code == status.HTTP_200_OK

    for resp in (
        client.post(API_KEYS_URL, {"name": "key-minted"}, format="json"),
        client.patch(f"{API_KEYS_URL}{key.id}/", {"name": "renamed"}, format="json"),
        client.put(f"{API_KEYS_URL}{key.id}/", {"name": "renamed-put"}, format="json"),
        client.post(f"{API_KEYS_URL}{key.id}/revoke/"),
        client.delete(f"{API_KEYS_URL}{key.id}/"),
        client.post(f"{API_KEYS_URL}sync/"),
    ):
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
        assert resp.json()["code"] == VIEWER_READ_ONLY_CODE

    mock_bridge.provision_key.assert_not_called()
    mock_bridge.update_key.assert_not_called()
    mock_bridge.revoke_key.assert_not_called()
    mock_bridge.sync_keys.assert_not_called()


@patch("agentcc.views.api_key.auth_bridge")
def test_workspace_viewer_can_read_but_is_denied_writes_and_sync_over_http(
    mock_bridge, organization, workspace
):
    """Pin global APIKeyAuthentication write denial for a plain Viewer."""
    viewer = _make_user(
        organization,
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        workspace=workspace,
        ws_level=Level.WORKSPACE_VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
    )
    key = _make_org_key(organization)
    client = password_sign_in(viewer, workspace)

    assert client.get(API_KEYS_URL).status_code == status.HTTP_200_OK
    assert client.get(f"{API_KEYS_URL}{key.id}/").status_code == status.HTTP_200_OK

    for resp in (
        client.post(API_KEYS_URL, {"name": "blocked"}, format="json"),
        client.patch(f"{API_KEYS_URL}{key.id}/", {"name": "blocked"}, format="json"),
        client.put(f"{API_KEYS_URL}{key.id}/", {"name": "blocked"}, format="json"),
        client.post(f"{API_KEYS_URL}{key.id}/revoke/"),
        client.delete(f"{API_KEYS_URL}{key.id}/"),
        client.post(f"{API_KEYS_URL}sync/"),
    ):
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content

    mock_bridge.provision_key.assert_not_called()
    mock_bridge.update_key.assert_not_called()
    mock_bridge.revoke_key.assert_not_called()
    mock_bridge.sync_keys.assert_not_called()
    key.refresh_from_db()
    assert key.status == AgentccAPIKey.ACTIVE
    assert key.deleted is False


@patch("agentcc.views.api_key.auth_bridge")
def test_viewset_permission_denies_viewer_and_invalid_scope_directly(
    mock_bridge, organization, workspace
):
    viewer = _make_user(
        organization,
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        workspace=workspace,
        ws_level=Level.WORKSPACE_VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
    )
    member = _make_user(
        organization,
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    other_org = Organization.objects.create(name=f"other-org-{uuid.uuid4().hex[:6]}")
    other_ws = Workspace.no_workspace_objects.create(
        name="Other WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=member,
    )
    key = _make_org_key(organization)

    list_resp = _direct_call(
        "get",
        "list",
        API_KEYS_URL,
        viewer,
        organization=organization,
        workspace=workspace,
    )
    assert list_resp.status_code == status.HTTP_200_OK
    retrieve_resp = _direct_call(
        "get",
        "retrieve",
        f"{API_KEYS_URL}{key.id}/",
        viewer,
        organization=organization,
        workspace=workspace,
        pk=str(key.id),
    )
    assert retrieve_resp.status_code == status.HTTP_200_OK

    direct_writes = (
        ("post", "create", API_KEYS_URL, {"name": "blocked"}, {}),
        (
            "patch",
            "partial_update",
            f"{API_KEYS_URL}{key.id}/",
            {"name": "blocked"},
            {"pk": str(key.id)},
        ),
        (
            "put",
            "update",
            f"{API_KEYS_URL}{key.id}/",
            {"name": "blocked"},
            {"pk": str(key.id)},
        ),
        (
            "post",
            "revoke",
            f"{API_KEYS_URL}{key.id}/revoke/",
            None,
            {"pk": str(key.id)},
        ),
        ("delete", "destroy", f"{API_KEYS_URL}{key.id}/", None, {"pk": str(key.id)}),
        ("post", "sync", f"{API_KEYS_URL}sync/", None, {}),
    )
    for method, action, path, data, kw in direct_writes:
        resp = _direct_call(
            method,
            action,
            path,
            viewer,
            organization=organization,
            workspace=workspace,
            data=data,
            **kw,
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data

    # Missing request.organization fails closed rather than reading user.organization.
    no_org_resp = _direct_call(
        "post",
        "sync",
        f"{API_KEYS_URL}sync/",
        member,
        organization=None,
        workspace=None,
    )
    assert no_org_resp.status_code == status.HTTP_403_FORBIDDEN

    # Mismatched workspace organization fails closed.
    mismatch_resp = _direct_call(
        "post",
        "sync",
        f"{API_KEYS_URL}sync/",
        member,
        organization=organization,
        workspace=other_ws,
    )
    assert mismatch_resp.status_code == status.HTTP_403_FORBIDDEN

    mock_bridge.provision_key.assert_not_called()
    mock_bridge.update_key.assert_not_called()
    mock_bridge.revoke_key.assert_not_called()
    mock_bridge.sync_keys.assert_not_called()


@patch("agentcc.views.api_key.auth_bridge")
def test_owner_in_home_org_who_is_viewer_in_target_org_cannot_write_keys(
    mock_bridge, organization, workspace
):
    target_org = Organization.objects.create(name=f"target-org-{uuid.uuid4().hex[:6]}")
    actor = _make_user(
        organization,
        org_level=Level.OWNER,
        org_role=OrganizationRoles.OWNER,
        workspace=workspace,
        ws_level=Level.WORKSPACE_ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
    )
    target_ws = Workspace.no_workspace_objects.create(
        name="Target WS",
        organization=target_org,
        is_default=True,
        is_active=True,
        created_by=actor,
    )
    target_membership = OrganizationMembership.no_workspace_objects.create(
        user=actor,
        organization=target_org,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=actor,
        workspace=target_ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=target_membership,
        is_active=True,
    )
    target_key = _make_org_key(target_org, name="target-org-key")
    client = password_sign_in(actor, target_ws)

    assert client.get(API_KEYS_URL).status_code == status.HTTP_200_OK

    for resp in (
        client.post(API_KEYS_URL, {"name": "cross-org-mint"}, format="json"),
        client.patch(
            f"{API_KEYS_URL}{target_key.id}/", {"name": "renamed"}, format="json"
        ),
        client.post(f"{API_KEYS_URL}{target_key.id}/revoke/"),
        client.post(f"{API_KEYS_URL}sync/"),
    ):
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
        assert resp.json()["code"] == VIEWER_READ_ONLY_CODE

    mock_bridge.provision_key.assert_not_called()
    mock_bridge.update_key.assert_not_called()
    mock_bridge.revoke_key.assert_not_called()
    mock_bridge.sync_keys.assert_not_called()


@patch("agentcc.views.api_key.auth_bridge")
def test_org_member_and_admin_keep_key_write_and_sync_access(
    mock_bridge, organization, workspace
):
    member = _make_user(
        organization,
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    admin = _make_user(
        organization,
        org_level=Level.ADMIN,
        org_role=OrganizationRoles.ADMIN,
    )
    key = _make_org_key(organization, user=member)
    now = timezone.now()
    created = AgentccAPIKey(
        gateway_key_id=f"gw-created-{uuid.uuid4().hex[:8]}",
        key_prefix="pk-new",
        name="member-created",
        owner="",
        status=AgentccAPIKey.ACTIVE,
        allowed_models=[],
        allowed_providers=[],
        metadata={},
        organization=organization,
        workspace=None,
    )
    created.created_at = now
    created.updated_at = now
    mock_bridge.provision_key.return_value = (created, "pk-new-full")
    mock_bridge.update_key.return_value = key
    mock_bridge.revoke_key.return_value = (key, False)
    mock_bridge.sync_keys.return_value = 1

    member_client = password_sign_in(member, workspace)
    assert member_client.get(API_KEYS_URL).status_code == status.HTTP_200_OK
    detail_resp = member_client.get(f"{API_KEYS_URL}{key.id}/")
    assert detail_resp.status_code == status.HTTP_200_OK
    create_resp = member_client.post(
        API_KEYS_URL, {"name": "member-created"}, format="json"
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    patch_resp = member_client.patch(
        f"{API_KEYS_URL}{key.id}/", {"name": "member-edited"}, format="json"
    )
    assert patch_resp.status_code == status.HTTP_200_OK
    put_resp = member_client.put(
        f"{API_KEYS_URL}{key.id}/", {"name": "member-put"}, format="json"
    )
    assert put_resp.status_code == status.HTTP_200_OK
    revoke_resp = member_client.post(f"{API_KEYS_URL}{key.id}/revoke/")
    assert revoke_resp.status_code == status.HTTP_200_OK
    # Org-wide sync is restricted to organization Admins and Owners.
    sync_resp = member_client.post(f"{API_KEYS_URL}sync/")
    assert sync_resp.status_code == status.HTTP_403_FORBIDDEN
    delete_resp = member_client.delete(f"{API_KEYS_URL}{key.id}/")
    assert delete_resp.status_code == status.HTTP_204_NO_CONTENT

    # An org Admin who names no workspace acts in the default one.
    admin_client = sign_in(admin, organization=organization, workspace=None)
    admin_sync = admin_client.post(f"{API_KEYS_URL}sync/")
    assert admin_sync.status_code == status.HTTP_200_OK
    admin_create = admin_client.post(
        API_KEYS_URL, {"name": "admin-created"}, format="json"
    )
    assert admin_create.status_code == status.HTTP_201_CREATED
    # With no workspace at all, a sync still works and a new key is not made.
    direct_admin_sync = _direct_call(
        "post",
        "sync",
        f"{API_KEYS_URL}sync/",
        admin,
        organization=organization,
        workspace=None,
    )
    assert direct_admin_sync.status_code == status.HTTP_200_OK
    provisioned = mock_bridge.provision_key.call_count
    direct_admin_create = _direct_call(
        "post",
        "create",
        API_KEYS_URL,
        admin,
        organization=organization,
        workspace=None,
        data={"name": "admin-created"},
    )
    assert direct_admin_create.status_code == status.HTTP_403_FORBIDDEN
    assert direct_admin_create.data["code"] == "personal_key_workspace_required"
    assert mock_bridge.provision_key.call_count == provisioned

    # Support sessions remain denied on create (RefusesSupportSession preserved).
    access = start_sos_session(member, source="test")["access"]
    support_client = SignedInClient()
    support_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    support_resp = support_client.post(
        API_KEYS_URL, {"name": "support-blocked"}, format="json"
    )
    assert support_resp.status_code == status.HTTP_403_FORBIDDEN, support_resp.content
    assert support_resp.json()["code"] == "support_session"


def _org_member(organization, workspace):
    return _make_user(
        organization,
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )


def _change_responses(client, key):
    url = f"{API_KEYS_URL}{key.id}/"
    return {
        "patch": client.patch(url, {"name": "renamed"}, format="json"),
        "put": client.put(url, {"name": "renamed"}, format="json"),
        "revoke": client.post(f"{url}revoke/"),
        "rotate-secret": client.post(
            f"{url}rotate-secret/", {"grace_period": "24h"}, format="json"
        ),
        "end-grace-period": client.post(f"{url}end-grace-period/"),
        "delete": client.delete(url),
    }


@pytest.mark.parametrize("key_user", ["admin", "nobody"])
@patch("agentcc.views.api_key.auth_bridge")
def test_member_cannot_change_a_key_that_is_not_theirs(
    mock_bridge, organization, workspace, key_user
):
    member = _org_member(organization, workspace)
    admin = _make_user(
        organization, org_level=Level.ADMIN, org_role=OrganizationRoles.ADMIN
    )
    key = _make_org_key(organization, user=admin if key_user == "admin" else None)
    mock_bridge.update_key.return_value = key
    mock_bridge.revoke_key.return_value = (key, False)
    mock_bridge.rotate_key_secret.return_value = (key, "pk-new-full", False)
    mock_bridge.end_previous_secret.return_value = (key, False)
    mock_bridge.retire_key.return_value = False

    responses = _change_responses(password_sign_in(member, workspace), key)

    assert {name: resp.status_code for name, resp in responses.items()} == (
        dict.fromkeys(responses, status.HTTP_403_FORBIDDEN)
    )
    for method in (
        "update_key",
        "revoke_key",
        "rotate_key_secret",
        "end_previous_secret",
        "retire_key",
    ):
        getattr(mock_bridge, method).assert_not_called()


@patch("agentcc.views.api_key.auth_bridge")
def test_member_cannot_lift_the_limits_of_their_own_key(
    mock_bridge, organization, workspace
):
    member = _org_member(organization, workspace)
    key = _make_org_key(organization, user=member)
    mock_bridge.update_key.return_value = key
    client = password_sign_in(member, workspace)
    url = f"{API_KEYS_URL}{key.id}/"

    for body in (
        {"allowed_models": []},
        {"allowed_providers": []},
        {"metadata_enforcement": "off"},
        {"expires_at": None},
        {"name": "renamed", "allowed_models": ["openai/gpt-4o"]},
    ):
        for method in (client.patch, client.put):
            resp = method(url, body, format="json")
            assert resp.status_code == status.HTTP_403_FORBIDDEN, (body, resp.content)
    mock_bridge.update_key.assert_not_called()

    renamed = client.patch(url, {"name": "renamed"}, format="json")
    assert renamed.status_code == status.HTTP_200_OK, renamed.content


@patch("agentcc.views.api_key.auth_bridge")
def test_admin_changes_the_limits_of_another_users_key(
    mock_bridge, organization, workspace
):
    member = _org_member(organization, workspace)
    admin = _make_user(
        organization, org_level=Level.ADMIN, org_role=OrganizationRoles.ADMIN
    )
    key = _make_org_key(organization, user=member)
    mock_bridge.update_key.return_value = key

    resp = sign_in(admin, organization=organization, workspace=None).patch(
        f"{API_KEYS_URL}{key.id}/",
        {"allowed_models": ["openai/gpt-4o"]},
        format="json",
    )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    mock_bridge.update_key.assert_called_once_with(
        key, allowed_models=["openai/gpt-4o"]
    )
