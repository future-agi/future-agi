"""A removed member's own API keys keep working inside the key's workspace only.

A removed member keeps an active account and a preserved membership of the key's
organization: inactive and not deleted. Their user keys act at that membership's
level, capped at Member, only in the workspace taken from the key. Below
organization Admin they act there only while a membership row of that workspace
is kept, not deleted, and at no more than its level. Member, invite, API key,
workspace and organization management stay closed to them, and no request
creates or reactivates a membership row. System keys keep their own rule.

A Workspace Admin's removal from one workspace turns that row off and keeps it,
so Reactivate can turn it back on while the user stays in the organization. The
organization removal deletes every row already off and turns the active ones
off, in every workspace of the organization. Reactivate after it turns back on
the rows it kept, and a deleted row stays deleted. When no kept row comes back,
the member gets a new default-workspace membership only if they hold no row
there at all, as their next sign-in would.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import WORKSPACE_WRITE_DENIED, APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import KEY_ACTING_CLOSED
from accounts.services.api_key_user import (
    BOUND_KEY_WORKSPACE_UNAVAILABLE,
    INVALID_API_KEY_MESSAGE,
)
from accounts.services.key_acting import (
    KEY_SELECTOR_DENIED,
    KeyActing,
    clear_key_acting,
    get_key_acting,
    reset_key_acting,
    resolve_key_scope,
    set_key_acting,
)
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import SYSTEM_KEY_CASES, system_key_tenant
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from mcp_server import mcp_app
from mcp_server.api_executor import APIExecutionError, ensure_urlconf_loaded
from mcp_server.generated_registry import registry
from model_hub.models.develop_dataset import Dataset
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

CREATE_DATASET = "/model-hub/develops/create-empty-dataset/"
LIST_DATASETS = "/model-hub/develops/get-datasets/"
SECRET_KEYS = "/accounts/key/get_secret_keys/"
USER_INFO = "/accounts/user-info/"
ORGANIZATION_REMOVE = "/accounts/organization/members/remove/"
ORGANIZATION_REACTIVATE = "/accounts/organization/members/reactivate/"
NOT_A_MEMBER = "You're not a member of this organization."
KEY_ACTING_MIDDLEWARE = "tfc.middleware.key_acting.KeyActingMiddleware"


@pytest.fixture(autouse=True)
def _key_acting_middleware(settings):
    """Requests run through the middleware that clears the acting level, first,
    as in the deployed middleware list."""
    settings.MIDDLEWARE = [
        KEY_ACTING_MIDDLEWARE,
        *(name for name in settings.MIDDLEWARE if name != KEY_ACTING_MIDDLEWARE),
    ]


@pytest.fixture(autouse=True)
def _fresh_context():
    yield
    clear_key_acting()
    clear_workspace_context()


def _send(client, method, path, data=None, **headers):
    """Send one request with no workspace context left from an earlier one."""
    clear_workspace_context()
    if data is None:
        return getattr(client, method)(path, **headers)
    return getattr(client, method)(path, data, format="json", **headers)


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _session(user, organization, workspace):
    """A signed-in session of ``user``, through the real sign-in endpoint."""
    clear_workspace_context()
    return _jwt_client(user, organization, workspace)


def _workspace(organization, created_by, name):
    """A non-default workspace of ``organization``."""
    clear_workspace_context()
    return Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        created_by=created_by,
        is_active=True,
        is_default=False,
    )


def _member(organization, workspace, *, level=Level.MEMBER, prefix="removed"):
    """An active user holding ``level``, with a matching role in ``workspace``."""
    ws_level = Level.get_default_ws_level(level)
    return _make_workspace_user(
        organization,
        workspace,
        org_role=Level.LEVEL_TO_ORG_STRING[level],
        org_level=level,
        ws_role=Level.to_ws_role(ws_level),
        ws_level=ws_level,
        prefix=prefix,
    )


def _workspace_viewer(organization, workspace, *, prefix):
    """An active organization Member who holds Workspace Viewer in ``workspace``."""
    return _make_workspace_user(
        organization,
        workspace,
        org_role=Level.LEVEL_TO_ORG_STRING[Level.MEMBER],
        org_level=Level.MEMBER,
        ws_role=Level.to_ws_role(Level.WORKSPACE_VIEWER),
        ws_level=Level.WORKSPACE_VIEWER,
        prefix=prefix,
    )


def _join(user, workspace):
    """Add ``user``, an active member, to ``workspace`` as a Workspace Member."""
    clear_workspace_context()
    return create_workspace_membership(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )


def _key(organization, user, workspace=None):
    """A user key of ``user``, bound to ``workspace`` or, without one, unbound."""
    clear_workspace_context()
    key = OrgApiKey.no_workspace_objects.create(
        name=f"Member key {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    if workspace is None:
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
        key.refresh_from_db()
    return key


def _remove(user, organization):
    """Remove ``user`` from ``organization`` as removal does: rows kept, all off."""
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace__organization=organization
    ).update(is_active=False)


def _remove_from_organization(owner, member):
    """Remove ``member`` from the organization through the members endpoint."""
    response = _send(owner, "delete", ORGANIZATION_REMOVE, {"user_id": str(member.id)})
    assert response.status_code == status.HTTP_200_OK, response.data


def _remove_from_workspace(owner, member, workspace):
    """Remove ``member`` from ``workspace`` only, through the workspace endpoint."""
    path = f"/accounts/workspace/{workspace.id}/members/remove/"
    response = _send(owner, "delete", path, {"user_id": str(member.id)})
    assert response.status_code == status.HTTP_200_OK, response.data


def _remove_from_team_workspace(owner, member, workspace):
    """Remove ``member`` from ``workspace`` only, through the team endpoint."""
    path = f"/accounts/team/users/{member.id}/?workspace_id={workspace.id}"
    response = _send(owner, "delete", path)
    assert response.status_code == status.HTTP_200_OK, response.data
    return response


def _delete_workspace_member(owner, member, workspace):
    """Remove ``member`` from ``workspace`` only, through the member endpoint."""
    path = f"/accounts/workspaces/{workspace.id}/members/{member.id}/"
    response = _send(owner, "delete", path)
    assert response.status_code == status.HTTP_200_OK, response.data
    return response


def _workspace_admin_session(organization, workspace):
    """A signed-in organization Member who is Workspace Admin of ``workspace``."""
    admin = _make_workspace_user(
        organization,
        workspace,
        org_role=Level.LEVEL_TO_ORG_STRING[Level.MEMBER],
        org_level=Level.MEMBER,
        ws_role=Level.to_ws_role(Level.WORKSPACE_ADMIN),
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="workspace-admin",
    )
    return _session(admin, organization, workspace)


def _viewer_with_member_row(organization, workspace, *, prefix):
    """An active organization Viewer who holds Workspace Member in ``workspace``."""
    return _make_workspace_user(
        organization,
        workspace,
        org_role=Level.LEVEL_TO_ORG_STRING[Level.VIEWER],
        org_level=Level.VIEWER,
        ws_role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        ws_level=Level.WORKSPACE_MEMBER,
        prefix=prefix,
    )


def _remove_from_managed_workspace(admin, member):
    """Remove ``member`` through the members endpoint as a Workspace Admin below
    organization Admin: only the rows in the workspaces they administer go off."""
    response = _send(admin, "delete", ORGANIZATION_REMOVE, {"user_id": str(member.id)})
    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["result"]["message"] == "Member removed from workspace."


def _reactivate_in_managed_workspace(admin, member):
    """Reactivate ``member`` through the members endpoint as a Workspace Admin
    below organization Admin: their rows in those workspaces come back on."""
    body = {"user_id": str(member.id)}
    response = _send(admin, "post", ORGANIZATION_REACTIVATE, body)
    assert response.status_code == status.HTTP_200_OK, response.data


def _row(member, workspace):
    """Whether ``member``'s row of ``workspace`` is active, and whether deleted."""
    row = WorkspaceMembership._base_manager.get(user=member, workspace=workspace)
    return row.is_active, row.deleted


def _mcp_write(key, name):
    """Write a dataset named ``name`` with ``key`` through the MCP entry.

    ``None`` when the entry refuses the key; otherwise the status of the one
    tool call made, 200 when it wrote.
    """
    clear_workspace_context()
    ensure_urlconf_loaded()
    try:
        context = mcp_app._authenticate_and_set_context(key.api_key, key.secret_key)
        if context is None:
            return None
        tool = registry.get("create_dataset")
        try:
            mcp_app.executor.execute_sync(tool, {"new_dataset_name": name}, context)
        except APIExecutionError as error:
            return error.status_code
        return status.HTTP_200_OK
    finally:
        mcp_app._clear_context()


def _memberships(user):
    """Every membership row of ``user`` as stored, deleted rows included."""
    fields = ("pk", "is_active", "deleted", "level", "role")
    organization_rows = OrganizationMembership._base_manager.filter(user=user)
    workspace_rows = WorkspaceMembership._base_manager.filter(user=user)
    return (
        list(organization_rows.order_by("pk").values_list(*fields)),
        list(workspace_rows.order_by("pk").values_list(*fields)),
    )


def _owner_elsewhere(user):
    """Another organization ``user`` owns, and its default workspace."""
    clear_workspace_context()
    other = Organization.objects.create(name=f"Other org {uuid4().hex[:8]}")
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other,
        role=Level.LEVEL_TO_ORG_STRING[Level.OWNER],
        level=Level.OWNER,
        is_active=True,
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Other default",
        organization=other,
        created_by=user,
        is_active=True,
        is_default=True,
    )
    return other, workspace


def _dataset(organization, workspace, name):
    clear_workspace_context()
    return Dataset.no_workspace_objects.create(
        name=name, organization=organization, workspace=workspace
    )


def _create_dataset(client, name, **headers):
    body = {"new_dataset_name": name}
    return _send(client, "post", CREATE_DATASET, body, **headers)


def _dataset_names(response):
    return {row["name"] for row in response.data["result"]["datasets"]}


def _written(name):
    return Dataset.no_workspace_objects.filter(name=name).exists()


def _management_rows(organization):
    """API key and invite rows of ``organization``, deleted ones included."""
    return (
        OrgApiKey._base_manager.filter(organization=organization).count(),
        OrganizationInvite._base_manager.filter(organization=organization).count(),
    )


def test_a_removed_members_key_request_is_scoped_to_the_key_workspace(
    organization, user
):
    own = _workspace(organization, user, "Scoped workspace")
    member = _member(organization, own, prefix="scoped")
    key = _key(organization, member, own)
    _remove(member, organization)
    django_request = APIRequestFactory().get(
        LIST_DATASETS, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
    )
    request = Request(django_request)

    result = APIKeyAuthentication().authenticate(request)
    acting = get_key_acting()

    assert result is not None
    assert result[0] == member
    assert request.organization == organization
    assert request.workspace == own
    # Response middleware reads the scope from the underlying request.
    assert django_request._authenticated_request_scope == (organization, own)
    assert acting is not None
    assert (acting.user_id, acting.organization_id) == (member.pk, organization.pk)
    assert acting.workspace_id == own.pk
    assert acting.level == Level.MEMBER
    assert acting.workspace_level == Level.WORKSPACE_MEMBER


def test_a_removed_members_key_writes_in_the_key_workspace(organization, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    before = _memberships(member)

    response = _create_dataset(_key_client(key), "Written with the key")

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset_id = response.data["result"]["dataset_id"]
    dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    assert dataset.workspace_id == own.id
    assert dataset.organization_id == organization.id
    assert _memberships(member) == before


def test_a_removed_members_key_reads_the_key_workspace_only(organization, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    _dataset(organization, own, "In the key workspace")
    _dataset(organization, _workspace(organization, user, "Other"), "Elsewhere")
    before = _memberships(member)

    response = _send(_key_client(key), "get", LIST_DATASETS)

    assert response.status_code == status.HTTP_200_OK, response.data
    names = _dataset_names(response)
    assert "In the key workspace" in names
    assert "Elsewhere" not in names
    assert _memberships(member) == before


def test_a_removed_viewers_key_reads_but_does_not_write(organization, user):
    own = _workspace(organization, user, "Key workspace")
    viewer = _member(organization, own, level=Level.VIEWER, prefix="removed-viewer")
    key = _key(organization, viewer, own)
    _remove(viewer, organization)
    client = _key_client(key)

    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written by a viewer")

    assert read.status_code == status.HTTP_200_OK, read.data
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == WORKSPACE_WRITE_DENIED
    assert not _written("Written by a viewer")


@pytest.mark.parametrize("header", ["HTTP_X_WORKSPACE_ID", "HTTP_X_ORGANIZATION_ID"])
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "unbound"])
def test_a_removed_members_key_refuses_another_organization_of_theirs(
    organization, workspace, header, bound
):
    member = _member(organization, workspace)
    key = _key(organization, member, workspace if bound else None)
    _remove(member, organization)
    other, other_workspace = _owner_elsewhere(member)
    named = other_workspace if header == "HTTP_X_WORKSPACE_ID" else other
    client = _key_client(key)
    before = _memberships(member)

    control = _create_dataset(client, "Written in the key workspace")
    refused = _create_dataset(client, "Written elsewhere", **{header: str(named.id)})

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == KEY_SELECTOR_DENIED
    assert not _written("Written elsewhere")
    assert not Dataset.no_workspace_objects.filter(organization=other).exists()
    assert _memberships(member) == before


def test_a_removed_members_unbound_key_acts_in_the_existing_default_workspace(
    organization, workspace, user
):
    second = _workspace(organization, user, "Second workspace")
    member = _member(organization, second)
    # A Member needs a kept membership of the default workspace to act there.
    _join(member, workspace)
    key = _key(organization, member)
    _remove(member, organization)
    before = _memberships(member)
    workspaces = Workspace.no_workspace_objects.filter(organization=organization)
    count = workspaces.count()

    response = _create_dataset(_key_client(key), "Written without a header")

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset_id = response.data["result"]["dataset_id"]
    dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    assert dataset.workspace_id == workspace.id
    assert workspaces.count() == count
    assert _memberships(member) == before


def _named_by_header(client, workspace_id):
    return _create_dataset(client, "By header", HTTP_X_WORKSPACE_ID=workspace_id)


def _named_by_query(client, workspace_id):
    return _send(client, "get", f"{LIST_DATASETS}?workspace_id={workspace_id}")


def _named_by_body(client, workspace_id):
    body = {"new_dataset_name": "By body", "workspace_id": workspace_id}
    return _send(client, "post", CREATE_DATASET, body)


NAMED_BY = {
    "header": _named_by_header,
    "query": _named_by_query,
    "body": _named_by_body,
}


@pytest.mark.parametrize("how", list(NAMED_BY))
def test_a_removed_members_unbound_key_refuses_another_workspace_it_names(
    organization, workspace, user, how
):
    second = _workspace(organization, user, "Second workspace")
    member = _member(organization, second)
    _join(member, workspace)
    key = _key(organization, member)
    _remove(member, organization)
    client = _key_client(key)

    control = _send(client, "get", LIST_DATASETS)
    refused = NAMED_BY[how](client, str(second.id))

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == KEY_SELECTOR_DENIED
    assert not Dataset.no_workspace_objects.filter(workspace=second).exists()
    assert not _written("By header")
    assert not _written("By body")


def test_a_removed_members_unbound_key_is_refused_without_a_default_workspace(
    organization, workspace
):
    member = _member(organization, workspace)
    key = _key(organization, member)
    _remove(member, organization)
    client = _key_client(key)
    control = _send(client, "get", LIST_DATASETS)
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)
    workspaces = Workspace.no_workspace_objects.filter(organization=organization)
    count = workspaces.count()

    refused = _create_dataset(client, "Written with no default workspace")

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE
    assert workspaces.count() == count
    assert not _written("Written with no default workspace")


@pytest.mark.parametrize("default_row", ["never held", "removed", "member deleted"])
def test_a_removed_members_unbound_key_needs_a_kept_default_workspace_row(
    organization, workspace, user, default_row
):
    second = _workspace(organization, user, "Second workspace")
    member = _member(organization, second)
    key = _key(organization, member)
    owner = _session(user, organization, workspace)
    if default_row == "removed":
        _join(member, workspace)
        _remove_from_workspace(owner, member, workspace)
    elif default_row == "member deleted":
        _join(member, workspace)
        _delete_workspace_member(owner, member, workspace)
    _remove_from_organization(owner, member)
    client = _key_client(key)
    before = _memberships(member)

    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written without a default workspace row")

    assert read.status_code == status.HTTP_403_FORBIDDEN, read.data
    assert read.data["detail"] == NOT_A_MEMBER
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == NOT_A_MEMBER
    assert not _written("Written without a default workspace row")
    assert _memberships(member) == before


def test_a_removed_workspace_viewers_unbound_key_reads_but_does_not_write(
    organization, workspace, user
):
    viewer = _workspace_viewer(organization, workspace, prefix="default-viewer")
    key = _key(organization, viewer)
    _dataset(organization, workspace, "In the default workspace")
    _remove_from_organization(_session(user, organization, workspace), viewer)
    client = _key_client(key)
    before = _memberships(viewer)

    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written by a default workspace viewer")

    assert read.status_code == status.HTTP_200_OK, read.data
    assert "In the default workspace" in _dataset_names(read)
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == WORKSPACE_WRITE_DENIED
    assert not _written("Written by a default workspace viewer")
    assert _memberships(viewer) == before


def test_a_key_refused_after_workspace_removal_stays_refused_after_organization_removal(
    organization, workspace, user
):
    removed_from = _workspace(organization, user, "Removed from")
    kept = _workspace(organization, user, "Kept")
    member = _member(organization, removed_from)
    _join(member, kept)
    key = _key(organization, member, removed_from)
    kept_key = _key(organization, member, kept)
    owner = _session(user, organization, workspace)
    client = _key_client(key)
    _remove_from_workspace(owner, member, removed_from)
    refused_as_member = _send(client, "get", LIST_DATASETS)

    _remove_from_organization(owner, member)
    before = _memberships(member)
    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written after both removals")
    over_mcp = _mcp_write(key, "Written over MCP after both removals")
    kept_read = _send(_key_client(kept_key), "get", LIST_DATASETS)

    assert refused_as_member.status_code == status.HTTP_403_FORBIDDEN
    assert refused_as_member.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE
    assert read.status_code == status.HTTP_403_FORBIDDEN, read.data
    assert read.data["detail"] == NOT_A_MEMBER
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == NOT_A_MEMBER
    assert over_mcp is None
    assert not _written("Written after both removals")
    assert not _written("Written over MCP after both removals")
    # The workspace whose membership was kept still works for that key.
    assert kept_read.status_code == status.HTTP_200_OK, kept_read.data
    assert _memberships(member) == before


def test_a_workspace_viewers_key_still_only_reads_after_organization_removal(
    organization, workspace, user
):
    viewed = _workspace(organization, user, "Viewed")
    viewer = _workspace_viewer(organization, viewed, prefix="workspace-viewer")
    key = _key(organization, viewer, viewed)
    _dataset(organization, viewed, "In the viewed workspace")
    client = _key_client(key)
    write_as_member = _create_dataset(client, "Written while a member")

    _remove_from_organization(_session(user, organization, workspace), viewer)
    before = _memberships(viewer)
    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written after removal")
    over_mcp = _mcp_write(key, "Written over MCP after removal")

    assert write_as_member.status_code == status.HTTP_403_FORBIDDEN
    assert read.status_code == status.HTTP_200_OK, read.data
    assert "In the viewed workspace" in _dataset_names(read)
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == WORKSPACE_WRITE_DENIED
    assert over_mcp == status.HTTP_403_FORBIDDEN
    assert not _written("Written while a member")
    assert not _written("Written after removal")
    assert not _written("Written over MCP after removal")
    assert _memberships(viewer) == before


TEAM_REMOVAL_MESSAGES = {
    "member": "Member removed from workspace",
    "invited member": "Invited member removed from workspace",
}


@pytest.mark.parametrize("joined_as", list(TEAM_REMOVAL_MESSAGES))
def test_a_team_workspace_removal_deletes_the_row_and_the_key_stays_refused(
    organization, workspace, user, joined_as
):
    removed_from = _workspace(organization, user, "Removed from")
    member = _member(organization, removed_from, prefix="team")
    if joined_as == "invited member":
        # Linked to another organization, so the team endpoint reads this
        # organization's membership as an invited one.
        elsewhere = Organization.objects.create(name=f"Own org {uuid4().hex[:8]}")
        User.objects.filter(pk=member.pk).update(organization=elsewhere)
    key = _key(organization, member, removed_from)
    owner = _session(user, organization, workspace)

    removed = _remove_from_team_workspace(owner, member, removed_from)
    row = WorkspaceMembership._base_manager.get(user=member, workspace=removed_from)
    _remove_from_organization(owner, member)
    before = _memberships(member)
    client = _key_client(key)
    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written after a team removal")

    result = removed.data["result"]
    assert result["message"].startswith(TEAM_REMOVAL_MESSAGES[joined_as])
    assert result["removed_from"] == "workspace_only"
    assert (row.is_active, row.deleted) == (False, True)
    assert read.status_code == status.HTTP_403_FORBIDDEN, read.data
    assert read.data["detail"] == NOT_A_MEMBER
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == NOT_A_MEMBER
    assert not _written("Written after a team removal")
    assert _memberships(member) == before


def test_a_workspace_member_delete_deletes_the_row_and_the_key_stays_refused(
    organization, workspace, user
):
    removed_from = _workspace(organization, user, "Removed from")
    kept = _workspace(organization, user, "Kept")
    member = _member(organization, removed_from, prefix="member-delete")
    _join(member, kept)
    key = _key(organization, member, removed_from)
    kept_key = _key(organization, member, kept)
    owner = _session(user, organization, workspace)
    client = _key_client(key)

    removed = _delete_workspace_member(owner, member, removed_from)
    row = WorkspaceMembership._base_manager.get(user=member, workspace=removed_from)
    refused_as_member = _send(client, "get", LIST_DATASETS)
    _remove_from_organization(owner, member)
    before = _memberships(member)
    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written after a member delete")
    over_mcp = _mcp_write(key, "Written over MCP after a member delete")
    kept_read = _send(_key_client(kept_key), "get", LIST_DATASETS)

    message = removed.data["result"]["message"]
    assert message == "User removed from workspace successfully"
    assert (row.is_active, row.deleted) == (False, True)
    assert refused_as_member.status_code == status.HTTP_403_FORBIDDEN
    assert refused_as_member.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE
    assert read.status_code == status.HTTP_403_FORBIDDEN, read.data
    assert read.data["detail"] == NOT_A_MEMBER
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == NOT_A_MEMBER
    assert over_mcp is None
    assert not _written("Written after a member delete")
    assert not _written("Written over MCP after a member delete")
    # The workspace whose membership was kept still works for that key.
    assert kept_read.status_code == status.HTTP_200_OK, kept_read.data
    assert _memberships(member) == before


def test_an_organization_removal_deletes_a_row_a_workspace_admin_turned_off(
    organization, workspace, user
):
    managed = _workspace(organization, user, "Managed")
    kept = _workspace(organization, user, "Kept")
    viewer = _member(organization, managed, level=Level.VIEWER, prefix="managed")
    _join(viewer, kept)
    key = _key(organization, viewer, managed)
    kept_key = _key(organization, viewer, kept)
    admin = _workspace_admin_session(organization, managed)
    _remove_from_managed_workspace(admin, viewer)
    turned_off = _row(viewer, managed)

    _remove_from_organization(_session(user, organization, workspace), viewer)
    before = _memberships(viewer)
    read = _send(_key_client(key), "get", LIST_DATASETS)
    kept_read = _send(_key_client(kept_key), "get", LIST_DATASETS)

    assert turned_off == (False, False)
    assert _row(viewer, managed) == (False, True)
    assert _row(viewer, kept) == (False, False)
    assert read.status_code == status.HTTP_403_FORBIDDEN, read.data
    assert read.data["detail"] == NOT_A_MEMBER
    # The workspace whose row the organization removal turned off still works.
    assert kept_read.status_code == status.HTTP_200_OK, kept_read.data
    assert _memberships(viewer) == before


def test_reactivate_turns_back_on_a_row_a_workspace_admin_turned_off(
    organization, user
):
    managed = _workspace(organization, user, "Managed")
    kept = _workspace(organization, user, "Kept")
    viewer = _member(organization, managed, level=Level.VIEWER, prefix="restored")
    _join(viewer, kept)
    _dataset(organization, managed, "In the managed workspace")
    key = _key(organization, viewer, managed)
    client = _key_client(key)
    admin = _workspace_admin_session(organization, managed)
    _remove_from_managed_workspace(admin, viewer)
    refused = _send(client, "get", LIST_DATASETS)

    _reactivate_in_managed_workspace(admin, viewer)
    read = _send(client, "get", LIST_DATASETS)

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE
    assert _row(viewer, managed) == (True, False)
    membership = OrganizationMembership.no_workspace_objects.get(
        user=viewer, organization=organization
    )
    assert membership.is_active is True
    assert read.status_code == status.HTTP_200_OK, read.data
    assert "In the managed workspace" in _dataset_names(read)


def _reactivate_in_organization(owner: APIClient, member: User) -> None:
    """Reactivate ``member`` through the members endpoint as an organization
    Owner: the organization membership comes back on."""
    body = {"user_id": str(member.id)}
    response = _send(owner, "post", ORGANIZATION_REACTIVATE, body)
    assert response.status_code == status.HTTP_200_OK, response.data


def _organization_row_active(member: User, organization: Organization) -> bool:
    """Whether ``member``'s membership of ``organization`` is active."""
    return OrganizationMembership.no_workspace_objects.get(
        user=member, organization=organization
    ).is_active


def _workspace_rows(
    member: User, organization: Organization
) -> dict[UUID, tuple[bool, bool]]:
    """``member``'s rows in ``organization`` by workspace: active, and deleted."""
    rows = WorkspaceMembership._base_manager.filter(
        user=member, workspace__organization=organization
    )
    return {row.workspace_id: (row.is_active, row.deleted) for row in rows}


# Workspace-only removals by an organization Owner that delete the row.
WORKSPACE_ROW_DELETES = {
    "team": _remove_from_team_workspace,
    "member delete": _delete_workspace_member,
}


@pytest.mark.parametrize("removal", list(WORKSPACE_ROW_DELETES))
def test_reactivate_leaves_a_deleted_default_workspace_row_deleted(
    organization, workspace, user, removal
):
    # The member holds a row of the default workspace only.
    member = _member(organization, workspace, prefix="default-only")
    key = _key(organization, member, workspace)
    client = _key_client(key)
    # While the member is removed, an unbound key acts only in the default
    # workspace, and only with a row kept there.
    unbound = _key_client(_key(organization, member))
    owner = _session(user, organization, workspace)
    WORKSPACE_ROW_DELETES[removal](owner, member, workspace)
    rows = _memberships(member)[1]

    assert _row(member, workspace) == (False, True)
    for cycle in range(2):
        _remove_from_organization(owner, member)
        as_removed = _send(client, "get", LIST_DATASETS)
        unbound_as_removed = _send(unbound, "get", LIST_DATASETS)
        _reactivate_in_organization(owner, member)
        read = _send(client, "get", LIST_DATASETS)
        name = f"Written after Reactivate {cycle}"
        write = _create_dataset(client, name)

        assert as_removed.status_code == status.HTTP_403_FORBIDDEN, as_removed.data
        assert as_removed.data["detail"] == NOT_A_MEMBER
        assert unbound_as_removed.status_code == status.HTTP_403_FORBIDDEN
        assert unbound_as_removed.data["detail"] == NOT_A_MEMBER
        assert _organization_row_active(member, organization) is True
        # The deleted row stays deleted and off, and no other row is made.
        assert _memberships(member)[1] == rows
        assert _row(member, workspace) == (False, True)
        assert read.status_code == status.HTTP_403_FORBIDDEN, read.data
        assert read.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE
        assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
        assert write.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE
        assert not _written(name)


@pytest.mark.parametrize("removal", list(WORKSPACE_ROW_DELETES))
def test_reactivate_turns_back_on_the_kept_rows_and_not_the_deleted_ones(
    organization, workspace, user, removal
):
    kept = _workspace(organization, user, "Kept")
    removed_from = _workspace(organization, user, "Removed from")
    member = _member(organization, kept, prefix="kept-rows")
    _join(member, workspace)
    _join(member, removed_from)
    kept_key = _key(organization, member, kept)
    removed_key = _key(organization, member, removed_from)
    owner = _session(user, organization, workspace)
    WORKSPACE_ROW_DELETES[removal](owner, member, removed_from)
    _remove_from_organization(owner, member)
    as_removed = _workspace_rows(member, organization)

    _reactivate_in_organization(owner, member)
    kept_read = _send(_key_client(kept_key), "get", LIST_DATASETS)
    refused = _send(_key_client(removed_key), "get", LIST_DATASETS)

    assert as_removed == {
        workspace.id: (False, False),
        kept.id: (False, False),
        removed_from.id: (False, True),
    }
    assert _organization_row_active(member, organization) is True
    assert _workspace_rows(member, organization) == {
        workspace.id: (True, False),
        kept.id: (True, False),
        removed_from.id: (False, True),
    }
    assert kept_read.status_code == status.HTTP_200_OK, kept_read.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE


@pytest.mark.parametrize("removal", list(WORKSPACE_ROW_DELETES))
def test_reactivate_adds_the_default_workspace_when_every_row_was_deleted(
    organization, workspace, user, removal
):
    # The member holds one row, outside the default workspace, and it is
    # deleted: Reactivate turns no row back on, and the member holds no row of
    # the default workspace, so one is made there as at the next sign-in.
    only = _workspace(organization, user, "Only workspace")
    member = _member(organization, only, prefix="every-row-deleted")
    only_key = _key(organization, member, only)
    owner = _session(user, organization, workspace)
    WORKSPACE_ROW_DELETES[removal](owner, member, only)
    _remove_from_organization(owner, member)
    as_removed = _workspace_rows(member, organization)

    _reactivate_in_organization(owner, member)
    default_row = WorkspaceMembership._base_manager.get(
        user=member, workspace=workspace
    )
    refused = _send(_key_client(only_key), "get", LIST_DATASETS)

    assert as_removed == {only.id: (False, True)}
    assert _organization_row_active(member, organization) is True
    assert _workspace_rows(member, organization) == {
        only.id: (False, True),
        workspace.id: (True, False),
    }
    assert default_row.level == Level.get_default_ws_level(Level.MEMBER)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE


def test_an_organization_removal_keeps_active_rows_for_the_key_at_the_cap(
    organization, workspace, user
):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own, prefix="active-rows")
    key = _key(organization, member, own)

    _remove_from_organization(_session(user, organization, workspace), member)
    row = _row(member, own)
    response = _create_dataset(_key_client(key), "Written after removal at the cap")

    assert row == (False, False)
    assert response.status_code == status.HTTP_200_OK, response.data
    dataset_id = response.data["result"]["dataset_id"]
    assert Dataset.no_workspace_objects.get(id=dataset_id).workspace_id == own.id


def test_an_organization_removal_covers_rows_outside_the_removers_workspace(
    organization, workspace, user
):
    managed = _workspace(organization, user, "Managed")
    second = _workspace(organization, user, "Second")
    elsewhere = _workspace(organization, user, "Remover's workspace")
    viewer = _member(organization, managed, level=Level.VIEWER, prefix="spread")
    _join(viewer, second)
    _join(viewer, workspace)
    admin = _workspace_admin_session(organization, managed)
    _remove_from_managed_workspace(admin, viewer)

    # The remover's request is in a workspace the member holds no row of.
    _remove_from_organization(_session(user, organization, elsewhere), viewer)
    rows = WorkspaceMembership._base_manager.filter(
        user=viewer, workspace__organization=organization
    )
    stored = {row.workspace_id: (row.is_active, row.deleted) for row in rows}

    assert stored == {
        managed.id: (False, True),
        second.id: (False, False),
        workspace.id: (False, False),
    }


def test_an_organization_viewer_acts_as_viewer_in_a_workspace_member_row(
    organization, workspace, user
):
    own = _workspace(organization, user, "Member row")
    viewer = _viewer_with_member_row(organization, own, prefix="capped-viewer")
    key = _key(organization, viewer, own)
    _dataset(organization, own, "In the member row workspace")
    client = _key_client(key)

    _remove_from_organization(_session(user, organization, workspace), viewer)
    scope = resolve_key_scope(key, viewer)
    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written by a capped viewer")
    over_mcp = _mcp_write(key, "Written over MCP by a capped viewer")

    assert _row(viewer, own) == (False, False)
    # The workspace level is capped at the kept organization level, Viewer.
    assert scope is not None
    assert scope.acting.level == Level.VIEWER
    assert scope.acting.workspace_level == Level.WORKSPACE_VIEWER
    assert read.status_code == status.HTTP_200_OK, read.data
    assert "In the member row workspace" in _dataset_names(read)
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == WORKSPACE_WRITE_DENIED
    assert over_mcp == status.HTTP_403_FORBIDDEN
    assert not _written("Written by a capped viewer")
    assert not _written("Written over MCP by a capped viewer")


def _delete_key(key, member, organization):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(
        deleted=True, deleted_at=timezone.now()
    )


def _disable_key(key, member, organization):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(enabled=False)


def _expire_key(key, member, organization):
    expired = timezone.now() - timedelta(minutes=1)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(expires_at=expired)


def _deactivate_account(key, member, organization):
    User.objects.filter(pk=member.pk).update(is_active=False)


def _delete_membership_row(key, member, organization):
    # Cancelling an invite deletes the waiting membership row this way.
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).update(deleted=True, deleted_at=timezone.now())


def _drop_membership_row(key, member, organization):
    # Linked to another organization, so no legacy organization link applies.
    other = Organization.objects.create(name=f"Own org {uuid4().hex[:8]}")
    User.objects.filter(pk=member.pk).update(organization=other)
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).delete()


REFUSALS = {
    "deleted key": (_delete_key, 401, INVALID_API_KEY_MESSAGE),
    "disabled key": (_disable_key, 401, "API key is disabled"),
    "expired key": (_expire_key, 401, "API key has expired"),
    "deactivated account": (_deactivate_account, 401, INVALID_API_KEY_MESSAGE),
    "deleted membership row": (_delete_membership_row, 403, NOT_A_MEMBER),
    "no membership row": (_drop_membership_row, 403, NOT_A_MEMBER),
}


@pytest.mark.parametrize("case", list(REFUSALS))
def test_a_removed_members_key_keeps_every_other_refusal(organization, user, case):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    client = _key_client(key)
    control = _create_dataset(client, "Written before the change")
    make_unusable, status_code, detail = REFUSALS[case]
    make_unusable(key, member, organization)
    before = _memberships(member)

    refused = _create_dataset(client, "Written after the change")

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status_code, refused.data
    assert refused.data["detail"] == detail
    assert not _written("Written after the change")
    assert _memberships(member) == before


def _closed_surface(name, workspace):
    """The method, path and body of one management call."""
    surfaces = {
        "mint key": (
            "post",
            "/accounts/key/generate_secret_key/",
            {"key_name": "Minted with the key"},
        ),
        "invite member": (
            "post",
            "/accounts/organization/invite/",
            {"emails": ["invitee@example.com"], "org_level": Level.VIEWER},
        ),
        "list keys": ("get", SECRET_KEYS, None),
        "organization key": ("get", "/accounts/keys/", None),
        "list members": ("get", "/accounts/organization/members/", None),
        "list workspace members": (
            "get",
            f"/accounts/workspace/{workspace.id}/members/",
            None,
        ),
    }
    return surfaces[name]


CLOSED_SURFACES = [
    "mint key",
    "invite member",
    "list keys",
    "organization key",
    "list members",
    "list workspace members",
]


@pytest.mark.parametrize("surface", CLOSED_SURFACES)
def test_management_stays_closed_to_a_removed_admins_key(organization, user, surface):
    own = _workspace(organization, user, "Key workspace")
    admin = _member(organization, own, level=Level.ADMIN, prefix="removed-admin")
    key = _key(organization, admin, own)
    _remove(admin, organization)
    client = _key_client(key)
    method, path, body = _closed_surface(surface, own)
    rows = _management_rows(organization)
    before = _memberships(admin)

    control = _send(client, "get", LIST_DATASETS)
    refused = _send(client, method, path, body)

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == KEY_ACTING_CLOSED
    assert _management_rows(organization) == rows
    assert _memberships(admin) == before


def test_the_acting_value_ends_with_the_key_request(organization, workspace, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    teammate = _member(organization, workspace, prefix="teammate")
    session = _session(teammate, organization, workspace)

    acted = _send(_key_client(key), "get", LIST_DATASETS)
    left_over = get_key_acting()
    after = _send(session, "get", SECRET_KEYS)

    assert acted.status_code == status.HTTP_200_OK, acted.data
    assert left_over is None
    # The key list is closed to a key acting for a removed member, so it opens
    # here only when the teammate's request starts with no acting value.
    assert after.status_code == status.HTTP_200_OK, after.data


def test_a_removed_members_session_still_has_no_organization(organization, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    session = _session(member, organization, own)
    rows = _memberships(member)
    before = _send(session, "get", LIST_DATASETS)

    acted = _send(_key_client(key), "get", LIST_DATASETS)
    after = _send(session, "get", LIST_DATASETS)
    info = _send(session, "get", USER_INFO)

    assert before.status_code == status.HTTP_403_FORBIDDEN, before.data
    assert acted.status_code == status.HTTP_200_OK, acted.data
    assert after.status_code == status.HTTP_403_FORBIDDEN, after.data
    assert after.data["detail"] == before.data["detail"]
    assert info.status_code == status.HTTP_200_OK, info.data
    assert info.data["requires_org_setup"] is True
    assert _memberships(member) == rows


@pytest.mark.parametrize("case", list(SYSTEM_KEY_CASES))
def test_a_system_key_keeps_its_own_user_rule(case):
    key, expected = system_key_tenant(case)

    response = _send(_key_client(key), "get", USER_INFO)

    if expected is None:
        assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.data
        assert response.data["detail"] == INVALID_API_KEY_MESSAGE
    else:
        assert response.status_code == status.HTTP_200_OK, response.data
        assert expected.email in str(response.data)
    assert get_key_acting() is None


def test_a_system_key_still_reaches_key_management():
    key, _ = system_key_tenant("earliest_member")

    response = _send(_key_client(key), "get", SECRET_KEYS)

    assert response.status_code == status.HTTP_200_OK, response.data


def test_the_acting_level_names_one_user_in_one_organization(organization, user):
    own = _workspace(organization, user, "Acting workspace")
    second = _workspace(organization, user, "Second workspace")
    member = _member(organization, own, prefix="acting")
    colleague = _member(organization, own, prefix="colleague")
    _remove(member, organization)
    _remove(colleague, organization)
    elsewhere, elsewhere_workspace = _owner_elsewhere(user)
    rows = (_memberships(member), _memberships(colleague))

    acting = KeyActing(
        member.pk, organization.pk, Level.MEMBER, own.pk, Level.WORKSPACE_MEMBER
    )
    token = set_key_acting(acting)
    try:
        assert member.get_membership_level(organization) == Level.MEMBER
        assert member.can_access_workspace(own) is True
        assert member.can_access_workspace(second) is False
        assert member.has_global_workspace_access(organization) is False
        assert member.get_membership_level(elsewhere) is None
        assert member.can_access_workspace(elsewhere_workspace) is False
        assert colleague.get_membership_level(organization) is None
        assert colleague.can_access_workspace(own) is False
        assert colleague.get_workspace_role(own) is None
        assert user.get_membership_level(elsewhere) == Level.OWNER
    finally:
        reset_key_acting(token)

    assert member.get_membership_level(organization) is None
    assert member.can_access_workspace(own) is False
    assert (_memberships(member), _memberships(colleague)) == rows
