"""Workspace administration with a bound key stays in its own workspace."""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import RefuseOrgApiKeyChanges, RefusesWorkspaceBoundKey
from accounts.services.token_service import issue_tokens
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, join, make_key, make_organization
from accounts.utils import lock_account_and_membership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    IsOrganizationAdminOrWorkspaceAdmin,
    bound_key_names_other_workspace,
)
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _grant(user, workspace, level):
    return create_workspace_membership(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(level),
        level=level,
        is_active=True,
    )


def _authenticated(key, *, header=None, body=None, query=None):
    """A request authenticated with ``key``'s pair, as the REST API does."""
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/api/test/"
    request.headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
    if header:
        request.headers["X-Workspace-Id"] = header
    request.GET = request.query_params = query or {}
    request.META = {}
    request.data = body or {}
    request.user, request.auth = APIKeyAuthentication().authenticate(request)
    return request


def _member_setup(key_type="user"):
    """A Member whose key is bound to a workspace where they are a member, and
    who is an admin of a second workspace."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, owner, key_type=key_type, user=member)
    _grant(member, key.workspace, Level.WORKSPACE_MEMBER)
    admin_of = Workspace.no_workspace_objects.create(
        name="Administered workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    _grant(member, admin_of, Level.WORKSPACE_ADMIN)
    return member, key, admin_of


def _allowed(request):
    permission = IsOrganizationAdminOrWorkspaceAdmin()
    return permission.has_permission(request, None), permission.message


NAMED_BY = {
    "header": lambda other: {"header": other},
    "body workspace_id": lambda other: {"body": {"workspace_id": other}},
    "body workspaceId": lambda other: {"body": {"workspaceId": other}},
    "query workspace_id": lambda other: {"query": {"workspace_id": other}},
    "query workspaceId": lambda other: {"query": {"workspaceId": other}},
}


@pytest.mark.parametrize("named_by", NAMED_BY.values(), ids=list(NAMED_BY))
def test_bound_key_cannot_name_another_workspace(named_by):
    _, key, admin_of = _member_setup()
    request = _authenticated(key, **named_by(str(admin_of.id)))
    assert request.workspace.id == key.workspace_id

    allowed, message = _allowed(request)

    assert allowed is False
    assert message == BOUND_KEY_OTHER_WORKSPACE


@pytest.mark.parametrize("named", [True, False], ids=["named", "not-named"])
def test_bound_key_whose_workspace_cannot_be_used_is_refused(named):
    # The member administers ``admin_of``; the key's own workspace is
    # deactivated, so the key may not act as admin anywhere.
    _, key, admin_of = _member_setup()
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(is_active=False)
    try:
        request = _authenticated(key, header=str(admin_of.id) if named else None)
    except PermissionDenied:
        # Authentication may refuse such a key already; that is also a refusal.
        return

    allowed, message = _allowed(request)

    assert allowed is False
    assert message == BOUND_KEY_OTHER_WORKSPACE


def test_bound_key_is_checked_in_its_own_workspace():
    member, key, _ = _member_setup()

    assert _allowed(_authenticated(key))[0] is False

    admin = Level.WORKSPACE_ADMIN
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace_id=key.workspace_id
    ).update(level=admin, role=Level.to_ws_role(admin))
    clear_workspace_context()
    request = _authenticated(key, header=str(key.workspace_id))

    assert _allowed(request)[0] is True


def test_unbound_key_is_checked_in_the_workspace_it_names():
    _, key, admin_of = _member_setup()
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()

    request = _authenticated(key, header=str(admin_of.id))

    assert request.workspace.id == admin_of.id
    assert _allowed(request)[0] is True


def test_bound_key_may_name_its_own_workspace_in_any_uuid_spelling():
    _, key, _ = _member_setup()
    own = str(key.workspace_id)
    request = _authenticated(key)

    assert bound_key_names_other_workspace(request, own.upper()) is False
    assert bound_key_names_other_workspace(request, own.replace("-", "")) is False
    assert bound_key_names_other_workspace(request, "not-a-workspace-id") is True


def test_system_key_is_not_limited_to_its_workspace():
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    key = make_key(organization, owner, key_type="system")
    request = _authenticated(key, header=str(key.workspace_id))

    assert bound_key_names_other_workspace(request, "another-workspace") is False


def test_system_key_refuses_a_workspace_of_another_organization():
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    key = make_key(organization, owner, key_type="system")
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(
        is_active=False, is_default=False
    )
    usable = Workspace.no_workspace_objects.create(
        name="Usable workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=True,
    )
    _grant(owner, usable, Level.WORKSPACE_ADMIN)
    # The key's user may use the named workspace; only its organization differs.
    other_organization = make_organization()
    join(owner, other_organization, level=Level.OWNER)
    named = Workspace.no_workspace_objects.create(
        name="Workspace of another organization",
        organization=other_organization,
        created_by=owner,
        is_active=True,
        is_default=True,
    )
    _grant(owner, named, Level.WORKSPACE_ADMIN)

    with pytest.raises(PermissionDenied) as exc_info:
        _authenticated(key, header=str(named.id))

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
    assert exc_info.value.detail.code == SELECTION_CODE
    # With no workspace named, the same key acts in its organization's default.
    assert _authenticated(key).workspace.id == usable.id


def test_a_request_without_a_key_is_not_limited():
    request = MagicMock(spec=[])

    assert bound_key_names_other_workspace(request, "any-workspace") is False


def _owner_setup(key_type="user"):
    """An Owner's key bound to a workspace, a second workspace of the same
    organization and a Member of it."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(
        organization,
        owner,
        key_type=key_type,
        user=owner if key_type == "user" else None,
    )
    other = Workspace.no_workspace_objects.create(
        name="Second workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    _grant(member, other, Level.WORKSPACE_MEMBER)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return organization, key, member, other, client


SIGN_IN_CODE = "api_key_session"


def _refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert BOUND_KEY_OTHER_WORKSPACE in str(response.data)


SELECTION_CODE = "tenant_selection_unavailable"


def _selection_denied(response, other):
    """Authentication refuses a bound key whose route names another workspace,
    or whose workspace selections disagree, before any member check runs."""
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    body = response.content.decode()
    assert SELECTION_CODE in body, body
    assert BOUND_KEY_OTHER_WORKSPACE not in body
    assert str(other.id) not in body
    assert other.name not in body


def _asks_for_sign_in(response):
    """A change made with an API key is refused before any workspace check."""
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["code"] == SIGN_IN_CODE, response.data
    assert RefuseOrgApiKeyChanges.message in str(response.data)


@pytest.mark.parametrize("own_too", [False, True], ids=["other", "own-and-other"])
def test_invite_naming_another_workspace_is_refused(own_too):
    organization, key, _, other, client = _owner_setup()
    access = [{"workspace_id": str(other.id), "level": Level.WORKSPACE_MEMBER}]
    if own_too:
        own = {"workspace_id": str(key.workspace_id), "level": Level.WORKSPACE_MEMBER}
        access.insert(0, own)

    response = client.post(
        "/accounts/organization/invite/",
        {
            "emails": ["invitee@example.invalid"],
            "org_level": Level.MEMBER,
            "workspace_access": access,
        },
        format="json",
    )

    _asks_for_sign_in(response)
    assert not OrganizationInvite.objects.filter(organization=organization).exists()
    assert not User.objects.filter(email="invitee@example.invalid").exists()


@pytest.mark.parametrize(
    "named_by", ["body workspace_id", "query workspace_id", "query workspaceId"]
)
def test_role_update_naming_another_workspace_is_refused(named_by):
    _, key, member, other, client = _owner_setup()
    body = {
        "user_id": str(member.id),
        "new_role": OrganizationRoles.WORKSPACE_ADMIN,
        "workspace_id": str(key.workspace_id),
    }
    query = ""
    if named_by == "body workspace_id":
        body["workspace_id"] = str(other.id)
    else:
        query = f"?{named_by.split()[1]}={other.id}"

    response = client.post(f"/accounts/user/role/update/{query}", body, format="json")

    _asks_for_sign_in(response)
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=member, level=Level.WORKSPACE_ADMIN
    ).exists()


def test_team_read_and_removal_naming_another_workspace_are_refused():
    _, _, member, other, client = _owner_setup()

    listed = client.get(f"/accounts/team/users/?workspace_id={other.id}")
    removed = client.delete(
        f"/accounts/team/users/{member.id}/?workspace_id={other.id}"
    )

    # A key may read the team, in its own workspace only.
    _refused(listed)
    _asks_for_sign_in(removed)
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=other, is_active=True
    ).exists()
    assert User.objects.filter(pk=member.pk, is_active=True).exists()


@pytest.fixture
def owner_for_view_check(monkeypatch):
    """Exercise the view's workspace check independently of the sign-in rule."""
    monkeypatch.setattr(
        RefuseOrgApiKeyChanges, "has_permission", lambda self, request, view: True
    )
    return _owner_setup()


def test_invite_view_rejects_other_workspace(owner_for_view_check):
    organization, _, _, other, client = owner_for_view_check
    email = "invitee@example.invalid"

    response = client.post(
        "/accounts/organization/invite/",
        {
            "emails": [email],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": str(other.id), "level": Level.WORKSPACE_MEMBER}
            ],
        },
        format="json",
    )

    _refused(response)
    assert not OrganizationInvite.objects.filter(organization=organization).exists()
    assert not User.objects.filter(email=email).exists()


def test_role_update_view_rejects_other_workspace(owner_for_view_check):
    _, _, member, other, client = owner_for_view_check
    membership = WorkspaceMembership.no_workspace_objects.get(
        user=member, workspace=other
    )
    original_role, original_level = membership.role, membership.level

    response = client.post(
        "/accounts/user/role/update/",
        {
            "user_id": str(member.id),
            "new_role": OrganizationRoles.WORKSPACE_ADMIN,
            "workspace_id": str(other.id),
        },
        format="json",
    )

    _refused(response)
    membership.refresh_from_db()
    assert (membership.role, membership.level) == (original_role, original_level)


def test_team_delete_view_rejects_other_workspace(owner_for_view_check):
    _, _, member, other, client = owner_for_view_check

    response = client.delete(
        f"/accounts/team/users/{member.id}/?workspace_id={other.id}"
    )

    _refused(response)
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=other, is_active=True
    ).exists()
    assert User.objects.filter(pk=member.pk, is_active=True).exists()


def _not_refused(response):
    assert response.status_code != status.HTTP_403_FORBIDDEN, response.data
    assert BOUND_KEY_OTHER_WORKSPACE not in str(response.data)


def test_team_read_naming_the_keys_own_workspace_is_not_refused():
    _, key, _, _, client = _owner_setup()

    listed = client.get(f"/accounts/team/users/?workspace_id={key.workspace_id}")

    _not_refused(listed)


def test_member_changes_naming_the_keys_own_workspace_ask_for_sign_in():
    organization, key, member, _, client = _owner_setup()
    own = str(key.workspace_id)
    _grant(member, key.workspace, Level.WORKSPACE_MEMBER)

    invited = client.post(
        "/accounts/organization/invite/",
        {
            "emails": ["own-invitee@example.invalid"],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": own, "level": Level.WORKSPACE_MEMBER},
            ],
        },
        format="json",
    )
    updated = client.post(
        "/accounts/user/role/update/",
        {
            "user_id": str(member.id),
            "new_role": OrganizationRoles.WORKSPACE_ADMIN,
            "workspace_id": own,
        },
        format="json",
    )
    removed = client.delete(f"/accounts/team/users/{member.id}/?workspace_id={own}")

    for response in (invited, updated, removed):
        _asks_for_sign_in(response)
    assert not OrganizationInvite.objects.filter(organization=organization).exists()
    assert not User.objects.filter(email="own-invitee@example.invalid").exists()
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=member, level=Level.WORKSPACE_ADMIN
    ).exists()
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=key.workspace, is_active=True
    ).exists()
    assert User.objects.filter(pk=member.pk, is_active=True).exists()


def test_system_key_may_name_another_workspace_for_the_admin_check():
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    key = make_key(organization, owner, key_type="system")
    other = Workspace.no_workspace_objects.create(
        name="Second workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )

    request = _authenticated(key, header=str(other.id))

    assert _allowed(request)[0] is True


@pytest.fixture(params=["bound-own", "bound-other", "unbound", "system", "session"])
def member_access(request):
    caller = request.param
    key_type = "system" if caller == "system" else "user"
    _, key, member, other, client = _owner_setup(key_type)
    _grant(member, key.workspace, Level.WORKSPACE_VIEWER)
    _grant(other.created_by, other, Level.WORKSPACE_ADMIN)
    target = key.workspace if caller == "bound-own" else other
    if caller == "unbound":
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    elif caller == "session":
        token = issue_tokens(other.created_by)["access"]
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return caller, client, member, target


def test_workspace_member_list_scope(member_access):
    caller, client, member, target = member_access
    sibling = Workspace.no_workspace_objects.exclude(pk=target.pk).get(
        organization=target.organization
    )
    # A non-admin member of each workspace, present in that workspace only.
    unique_to_target = add_user(target.organization, level=Level.MEMBER)
    _grant(unique_to_target, target, Level.WORKSPACE_MEMBER)
    unique_to_sibling = add_user(target.organization, level=Level.MEMBER)
    _grant(unique_to_sibling, sibling, Level.WORKSPACE_MEMBER)
    response = client.get(f"/accounts/workspace/{target.id}/members/")

    if caller == "bound-other":
        _selection_denied(response, target)
        assert "results" not in str(response.data)
        assert member.email not in str(response.data)
        return

    assert response.status_code == status.HTTP_200_OK, response.data
    membership = WorkspaceMembership.no_workspace_objects.get(
        workspace=target, user=member
    )
    rows = {row["email"]: row for row in response.data["result"]["results"]}
    assert target.created_by.email in rows
    assert rows[member.email]["ws_level"] == membership.level
    assert unique_to_target.email in rows
    assert unique_to_sibling.email not in rows


def test_user_list_scope(member_access):
    caller, client, member, target = member_access
    organization = target.organization
    other = Workspace.no_workspace_objects.exclude(pk=target.pk).get(
        organization=organization
    )
    elsewhere = add_user(organization, level=Level.MEMBER)
    _grant(elsewhere, other, Level.WORKSPACE_MEMBER)
    viewer = add_user(organization, level=Level.VIEWER)
    _grant(viewer, other, Level.WORKSPACE_VIEWER)
    inactive = _grant(viewer, target, Level.WORKSPACE_VIEWER)
    inactive.is_active = False
    inactive.save(update_fields=["is_active"])
    admin = add_user(organization, level=Level.ADMIN)
    admin_without_account_role = add_user(organization, level=Level.ADMIN)
    # Both grants are organization-wide, without a workspace membership.
    User.objects.filter(pk=admin.pk).update(organization_role=OrganizationRoles.MEMBER)
    User.objects.filter(pk=admin_without_account_role.pk).update(organization_role=None)
    admin.organization_memberships.filter(organization=organization).update(level=None)
    admin_without_account_role.organization_memberships.filter(
        organization=organization
    ).update(role=OrganizationRoles.MEMBER)
    admins = (admin, admin_without_account_role)
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user__in=admins, workspace=target
    ).exists()
    # An organization Admin whose explicit workspace row is lower.
    admin_lower_row = add_user(organization, level=Level.ADMIN)
    _grant(admin_lower_row, target, Level.WORKSPACE_VIEWER)

    response = client.get("/accounts/user/list/", {"workspace_id": str(target.id)})

    if caller == "bound-other":
        _refused(response)
        assert "results" not in str(response.data)
        assert member.email not in str(response.data)
        return

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = {row["email"]: row for row in response.data["results"]}
    membership = WorkspaceMembership.no_workspace_objects.get(
        workspace=target, user=member
    )
    assert rows[member.email]["workspace_role"] == membership.role
    assert (elsewhere.email in rows) == (caller != "bound-own")
    assert (viewer.email in rows) == (caller != "bound-own")
    workspace_admin = OrganizationRoles.WORKSPACE_ADMIN
    for org_admin in admins:
        assert rows[org_admin.email]["role"] == OrganizationRoles.ADMIN
        assert rows[org_admin.email]["workspace_role"] == workspace_admin

    if caller != "bound-own":
        return

    filtered = client.get(
        "/accounts/user/list/",
        {"workspace_id": str(target.id), "filter_role": [workspace_admin]},
    )
    assert filtered.status_code == status.HTTP_200_OK, filtered.data
    emails = {row["email"] for row in filtered.data["results"]}
    assert {admin.email, admin_without_account_role.email} <= emails
    assert member.email not in emails
    # The filter and the returned role agree for an Admin with a lower row.
    filtered_rows = {row["email"]: row for row in filtered.data["results"]}
    assert filtered_rows[admin_lower_row.email]["workspace_role"] == workspace_admin


@pytest.mark.parametrize("action", ["role", "remove"])
def test_workspace_member_change_scope(member_access, action):
    caller, client, member, target = member_access
    memberships = WorkspaceMembership.no_workspace_objects.filter(
        user=member, is_active=True
    )
    fields = ("workspace_id", "role", "level")
    expected = set(memberships.values_list(*fields))
    assert len(expected) == 2
    url = f"/accounts/workspace/{target.id}/members/{action}/"
    body = {"user_id": str(member.id)}
    if action == "role":
        body["ws_level"] = Level.WORKSPACE_ADMIN
        response = client.post(url, body, format="json")
    else:
        response = client.delete(url, body, format="json")

    if caller == "bound-other":
        _selection_denied(response, target)
    elif caller in {"bound-own", "unbound", "system"}:
        _asks_for_sign_in(response)
    else:
        assert response.status_code == status.HTTP_200_OK, response.data
        expected = {row for row in expected if row[0] != target.id}
        if action == "role":
            level = Level.WORKSPACE_ADMIN
            expected.add((target.id, Level.to_ws_role(level), level))
    assert set(memberships.values_list(*fields)) == expected


@pytest.mark.parametrize("action", ["role", "remove"])
def test_workspace_member_change_needs_admin_authority(action):
    _, key, other = _member_setup()
    target = add_user(key.organization, level=Level.MEMBER)
    membership = _grant(target, key.workspace, Level.WORKSPACE_MEMBER)
    _grant(target, other, Level.WORKSPACE_MEMBER)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    url = f"/accounts/workspace/{key.workspace_id}/members/{action}/"
    body = {"user_id": str(target.id)}
    if action == "role":
        body["ws_level"] = Level.WORKSPACE_VIEWER
        response = client.post(url, body, format="json")
    else:
        response = client.delete(url, body, format="json")

    # A key never changes members, so the sign-in refusal comes before any
    # check of admin authority.
    _asks_for_sign_in(response)
    membership.refresh_from_db()
    assert membership.level == Level.WORKSPACE_MEMBER
    assert membership.is_active and not membership.deleted


@pytest.mark.parametrize("action", ["role", "remove"])
def test_workspace_member_change_by_a_plain_member_needs_admin_authority(action):
    _, key, other = _member_setup()
    caller = add_user(key.organization, level=Level.MEMBER)
    _grant(caller, key.workspace, Level.WORKSPACE_MEMBER)
    target = add_user(key.organization, level=Level.MEMBER)
    membership = _grant(target, key.workspace, Level.WORKSPACE_MEMBER)
    _grant(target, other, Level.WORKSPACE_MEMBER)
    client = _session_client(caller)
    url = f"/accounts/workspace/{key.workspace_id}/members/{action}/"
    body = {"user_id": str(target.id)}
    if action == "role":
        body["ws_level"] = Level.WORKSPACE_VIEWER
        response = client.post(url, body, format="json")
    else:
        response = client.delete(url, body, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["detail"] == get_error_message("WS_ADMIN_REQUIRED")
    membership.refresh_from_db()
    assert membership.level == Level.WORKSPACE_MEMBER
    assert membership.is_active and not membership.deleted


@pytest.mark.parametrize("selector", ["header", "body"])
def test_member_removal_requires_workspace_selectors_to_agree(selector):
    _, key, member, other, client = _owner_setup()
    _grant(member, key.workspace, Level.WORKSPACE_MEMBER)
    body = {"user_id": str(member.id)}
    headers = {}
    if selector == "header":
        headers["HTTP_X_WORKSPACE_ID"] = str(other.id)
    else:
        body["workspace_id"] = str(other.id)

    response = client.delete(
        f"/accounts/workspace/{key.workspace_id}/members/remove/",
        body,
        format="json",
        **headers,
    )

    if selector == "header":
        # The route names the key's workspace and the header another one.
        _selection_denied(response, other)
    else:
        _refused(response)
    memberships = WorkspaceMembership.no_workspace_objects.filter(
        user=member, is_active=True
    )
    assert set(memberships.values_list("workspace_id", flat=True)) == {
        key.workspace_id,
        other.id,
    }


def test_user_list_requires_resolution_to_the_keys_workspace():
    _, key, member, other, client = _owner_setup()
    _grant(other.created_by, other, Level.WORKSPACE_ADMIN)
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(is_active=False)

    response = client.get("/accounts/user/list/")

    _refused(response)
    assert member.email not in str(response.data)


@pytest.mark.parametrize(
    "endpoint", ["user-list", "workspace-members", "role", "remove"]
)
def test_inactive_binding_leaves_workspace_memberships_unchanged(endpoint):
    organization, key, member, other, client = _owner_setup()
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(
        is_active=False, is_default=False
    )
    Workspace.no_workspace_objects.filter(pk=other.pk).update(is_default=True)
    memberships = WorkspaceMembership._base_manager.filter(
        workspace__organization=organization
    ).order_by("pk")
    assert not memberships.filter(user=key.user, is_active=True).exists()
    before = list(memberships.values())

    url = f"/accounts/workspace/{key.workspace_id}/members/"
    if endpoint == "user-list":
        response = client.get(
            "/accounts/user/list/", {"workspace_id": str(key.workspace_id)}
        )
    elif endpoint == "workspace-members":
        response = client.get(url)
    elif endpoint == "role":
        response = client.post(
            f"{url}role/",
            {"user_id": str(member.pk), "ws_level": Level.WORKSPACE_ADMIN},
            format="json",
        )
    else:
        response = client.delete(
            f"{url}remove/", {"user_id": str(member.pk)}, format="json"
        )

    _refused(response)
    assert member.email not in str(response.data)
    assert list(memberships.values()) == before


def test_user_list_checks_every_workspace_filter():
    _, key, member, other, client = _owner_setup()
    response = client.get(
        "/accounts/user/list/", {"workspace_id": [str(other.id), str(key.workspace_id)]}
    )

    _selection_denied(response, other)
    assert member.email not in str(response.data)


def test_user_list_checks_implicit_workspace(monkeypatch):
    _, _, member, other, client = _owner_setup()
    monkeypatch.setattr(
        "accounts.views.workspace_management.get_current_workspace", lambda: other
    )

    response = client.get("/accounts/user/list/")

    _refused(response)
    assert member.email not in str(response.data)


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _session_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return client


@pytest.mark.parametrize(
    ("level", "role_text", "admitted"),
    [
        (Level.VIEWER, OrganizationRoles.MEMBER, False),
        (Level.MEMBER, Level.to_org_string(Level.VIEWER), True),
    ],
    ids=["stale-high-text", "stale-low-text"],
)
def test_user_list_follows_the_callers_level_not_the_role_text(
    level, role_text, admitted
):
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    caller = add_user(organization, level=level)
    key = make_key(organization, owner, key_type="user", user=caller)
    _grant(caller, key.workspace, Level.WORKSPACE_VIEWER)
    OrganizationMembership.no_workspace_objects.filter(
        user=caller, organization=organization
    ).update(role=role_text)
    User.objects.filter(pk=caller.pk).update(organization_role=role_text)

    response = _key_client(key).get(
        "/accounts/user/list/", {"workspace_id": str(key.workspace_id)}
    )

    if admitted:
        assert response.status_code == status.HTTP_200_OK, response.data
        assert caller.email in {row["email"] for row in response.data["results"]}
    else:
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        assert get_error_message("UNAUTHORIZED_ACCESS") in str(response.data)


def _after(change):
    """A stand-in for the member locks that first makes ``change``, as a
    request that finished while this one waited for them."""

    def locked(*args, **kwargs):
        change()
        return lock_account_and_membership(*args, **kwargs)

    return locked


def test_role_change_reads_the_target_after_locking_it():
    organization, key, member, _, _ = _owner_setup()
    workspace = key.workspace
    actor = add_user(organization, level=Level.MEMBER)
    _grant(actor, workspace, Level.WORKSPACE_ADMIN)
    _grant(member, workspace, Level.WORKSPACE_MEMBER)

    def promote():
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=workspace
        ).update(
            level=Level.WORKSPACE_ADMIN, role=Level.to_ws_role(Level.WORKSPACE_ADMIN)
        )

    # The role route takes every row it decides on through the shared member
    # lock; the promotion lands while this request waits for it.
    from accounts.services import member_role_service

    real_lock = member_role_service.lock_member_role_rows

    def promoted_then_locked(*args, **kwargs):
        promote()
        return real_lock(*args, **kwargs)

    with patch.object(
        member_role_service,
        "lock_member_role_rows",
        side_effect=promoted_then_locked,
    ):
        response = _session_client(actor).post(
            f"/accounts/workspace/{workspace.id}/members/role/",
            {"user_id": str(member.id), "ws_level": Level.WORKSPACE_VIEWER},
            format="json",
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(response.data)
    stored = WorkspaceMembership.no_workspace_objects.get(
        user=member, workspace=workspace
    )
    assert stored.level == Level.WORKSPACE_ADMIN


def test_removal_counts_the_targets_workspaces_after_locking_it():
    _, key, member, other, _ = _owner_setup()
    _grant(member, key.workspace, Level.WORKSPACE_MEMBER)

    def removed_elsewhere():
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=other
        ).update(is_active=False)

    from accounts.services.member_role_service import lock_member_role_rows

    def _after_role_lock(*args, **kwargs):
        removed_elsewhere()
        return lock_member_role_rows(*args, **kwargs)

    with patch(
        "accounts.views.rbac_views.lock_member_role_rows",
        side_effect=_after_role_lock,
    ):
        response = _session_client(key.user).delete(
            f"/accounts/workspace/{key.workspace_id}/members/remove/",
            {"user_id": str(member.id)},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(response.data)
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=key.workspace, is_active=True
    ).exists()


def _in_both_workspaces(organization, key, other):
    """A Member of the key's workspace and of the second workspace."""
    member = add_user(organization, level=Level.MEMBER)
    _grant(member, key.workspace, Level.WORKSPACE_MEMBER)
    _grant(member, other, Level.WORKSPACE_MEMBER)
    return member


ADMIN_AND_OWNER = pytest.mark.parametrize(
    "level", [Level.ADMIN, Level.OWNER], ids=["admin-key", "owner-key"]
)


def _level_setup(level):
    """A user key of an organization Admin or Owner, bound to its workspace; a
    second workspace with a Member who belongs only to it."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    caller = owner if level == Level.OWNER else add_user(organization, level=level)
    key = make_key(organization, owner, key_type="user", user=caller)
    other = Workspace.no_workspace_objects.create(
        name="Second workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    only_other = add_user(organization, level=Level.MEMBER)
    _grant(only_other, other, Level.WORKSPACE_MEMBER)
    return organization, key, only_other, other


@ADMIN_AND_OWNER
def test_organization_member_list_stays_in_the_keys_workspace(level, monkeypatch):
    organization, key, only_other, other = _level_setup(level)
    shared = _in_both_workspaces(organization, key, other)
    url = "/accounts/organization/members/"

    refused = _key_client(key).get(url)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert only_other.email not in str(refused.data)

    # Exercise the view's own workspace filter independently of the permission gate.
    monkeypatch.setattr(
        RefusesWorkspaceBoundKey, "has_permission", lambda self, request, view: True
    )
    bound = _key_client(key).get(url)
    session = _session_client(key.user).get(url)

    assert bound.status_code == status.HTTP_200_OK, bound.data
    rows = {row["email"]: row for row in bound.data["result"]["results"]}
    assert shared.email in rows
    assert only_other.email not in rows
    assert [w["workspace_id"] for w in rows[shared.email]["workspaces"]] == [
        str(key.workspace_id)
    ]
    assert session.status_code == status.HTTP_200_OK, session.data
    session_rows = {row["email"]: row for row in session.data["result"]["results"]}
    assert {shared.email, only_other.email} <= set(session_rows)
    assert len(session_rows[shared.email]["workspaces"]) == 2


def test_team_list_stays_in_the_keys_workspace():
    organization, key, only_other, other, _ = _owner_setup()
    shared = _in_both_workspaces(organization, key, other)
    url = "/accounts/team/users/"

    bound = _key_client(key).get(url)
    named = _key_client(key).get(url, {"workspace_id": str(other.id)})
    session = _session_client(key.user).get(url)

    assert bound.status_code == status.HTTP_200_OK, bound.data
    emails = {row["email"] for row in bound.data["result"]["results"]}
    assert shared.email in emails
    assert only_other.email not in emails
    _refused(named)
    assert only_other.email not in str(named.data)
    assert session.status_code == status.HTTP_200_OK, session.data
    session_emails = {row["email"] for row in session.data["result"]["results"]}
    assert {shared.email, only_other.email} <= session_emails


@ADMIN_AND_OWNER
def test_workspace_members_view_stays_in_the_keys_workspace(level):
    _, key, only_other, other = _level_setup(level)
    client = _key_client(key)

    own = client.get(f"/accounts/workspaces/{key.workspace_id}/members/")
    elsewhere = client.get(f"/accounts/workspaces/{other.id}/members/")
    session = _session_client(key.user).get(f"/accounts/workspaces/{other.id}/members/")

    assert own.status_code == status.HTTP_200_OK, own.data
    assert own.data["result"]["workspace"]["id"] == str(key.workspace_id)
    _selection_denied(elsewhere, other)
    assert only_other.email not in str(elsewhere.data)
    assert session.status_code == status.HTTP_200_OK, session.data
    session_emails = {row["email"] for row in session.data["result"]["members"]}
    assert only_other.email in session_emails


@pytest.mark.parametrize(
    ("level", "role_text", "expected"),
    [
        (Level.ADMIN, OrganizationRoles.MEMBER, status.HTTP_200_OK),
        (Level.MEMBER, OrganizationRoles.ADMIN, status.HTTP_403_FORBIDDEN),
    ],
    ids=["admin-level-member-text", "member-level-admin-text"],
)
def test_workspace_members_view_follows_the_session_callers_level(
    level, role_text, expected
):
    organization, key, _, _ = _level_setup(Level.OWNER)
    caller = add_user(organization, level=level)
    OrganizationMembership.no_workspace_objects.filter(
        user=caller, organization=organization
    ).update(role=role_text)
    User.objects.filter(pk=caller.pk).update(organization_role=role_text)

    response = _session_client(caller).get(
        f"/accounts/workspaces/{key.workspace_id}/members/"
    )

    assert response.status_code == expected, response.data


def test_organization_member_list_filters_invites_for_a_bound_key(monkeypatch):
    organization, key, _, other = _level_setup(Level.ADMIN)

    def invite(email: str, level: int, workspace: Workspace) -> OrganizationInvite:
        access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
        return OrganizationInvite.objects.create(
            organization=organization,
            target_email=email,
            level=level,
            workspace_access=access,
        )

    invite("other-only@example.invalid", Level.MEMBER, other)
    invite("own-workspace@example.invalid", Level.MEMBER, key.workspace)
    invite("admin-level@example.invalid", Level.ADMIN, other)

    refused = _key_client(key).get("/accounts/organization/members/")
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert "other-only@example.invalid" not in str(refused.data)

    monkeypatch.setattr(
        RefusesWorkspaceBoundKey, "has_permission", lambda self, request, view: True
    )
    response = _key_client(key).get("/accounts/organization/members/")

    assert response.status_code == status.HTTP_200_OK, response.data
    invites = {
        row["email"]
        for row in response.data["result"]["results"]
        if row["type"] == "invite"
    }
    assert invites == {"own-workspace@example.invalid", "admin-level@example.invalid"}


def test_team_list_for_a_bound_key_includes_only_active_organization_admins():
    organization, key, _, _ = _level_setup(Level.OWNER)
    active_admin = add_user(organization, level=Level.ADMIN)
    deactivated_admin = add_user(
        organization, level=Level.ADMIN, membership_active=False
    )
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user__in=(active_admin, deactivated_admin), workspace=key.workspace
    ).exists()

    response = _key_client(key).get("/accounts/team/users/")

    assert response.status_code == status.HTTP_200_OK, response.data
    emails = {row["email"] for row in response.data["result"]["results"]}
    assert active_admin.email in emails
    assert deactivated_admin.email not in emails


def test_workspace_admin_key_reads_its_workspace_and_changes_nothing():
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    admin = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, owner, key_type="user", user=admin)
    sibling = Workspace.no_workspace_objects.create(
        name="Sibling workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    _grant(admin, key.workspace, Level.WORKSPACE_ADMIN)
    target = add_user(organization, level=Level.MEMBER)
    _grant(target, key.workspace, Level.WORKSPACE_MEMBER)
    _grant(target, sibling, Level.WORKSPACE_MEMBER)
    client = _key_client(key)
    own = f"/accounts/workspace/{key.workspace_id}/members/"

    members = client.get(own)
    users = client.get("/accounts/user/list/", {"workspace_id": str(key.workspace_id)})
    assert members.status_code == status.HTTP_200_OK, members.data
    assert target.email in {row["email"] for row in members.data["result"]["results"]}
    assert users.status_code == status.HTTP_200_OK, users.data
    assert target.email in {row["email"] for row in users.data["results"]}

    memberships = WorkspaceMembership.no_workspace_objects.filter(
        user=target, is_active=True
    )
    before = set(memberships.values_list("workspace_id", "role", "level"))
    changed = client.post(
        f"{own}role/",
        {"user_id": str(target.id), "ws_level": Level.WORKSPACE_VIEWER},
        format="json",
    )
    removed = client.delete(f"{own}remove/", {"user_id": str(target.id)}, format="json")
    _asks_for_sign_in(changed)
    _asks_for_sign_in(removed)
    assert set(memberships.values_list("workspace_id", "role", "level")) == before

    sibling_members = client.get(f"/accounts/workspace/{sibling.id}/members/")
    sibling_users = client.get(
        "/accounts/user/list/", {"workspace_id": str(sibling.id)}
    )
    _selection_denied(sibling_members, sibling)
    _refused(sibling_users)
    assert target.email not in str(sibling_members.data)
    assert target.email not in str(sibling_users.data)


def test_bound_key_whose_workspace_is_inactive_is_refused():
    """A workspace-bound key whose own workspace is deactivated must be refused."""
    import uuid
    from types import SimpleNamespace

    own_id = uuid.uuid4()
    own_workspace = SimpleNamespace(id=own_id, deleted=False, is_active=False)
    request = SimpleNamespace(
        org_api_key=SimpleNamespace(
            workspace_id=own_id,
            workspace=own_workspace,
            type="user",
        ),
        workspace=own_workspace,
    )
    assert bound_key_names_other_workspace(request, str(own_id)) is True
    assert bound_key_names_other_workspace(request, None) is True


def test_member_workspace_authentication_is_always_paired_with_scope():
    """Every view using MemberWorkspaceAuthentication must pair MemberWorkspaceScope."""
    import inspect

    from accounts.authentication import MemberWorkspaceAuthentication
    from accounts.permissions import MemberWorkspaceScope
    from accounts.views import rbac_views, workspace, workspace_management

    paired = []
    unpaired = []
    for mod in (rbac_views, workspace, workspace_management):
        for name, obj in inspect.getmembers(mod, inspect.isclass):
            if obj.__module__ != mod.__name__:
                continue
            auth = getattr(obj, "authentication_classes", ()) or ()
            if MemberWorkspaceAuthentication in auth:
                perms = getattr(obj, "permission_classes", ()) or ()
                if MemberWorkspaceScope in perms:
                    paired.append(f"{mod.__name__}.{name}")
                else:
                    unpaired.append(f"{mod.__name__}.{name}")

    assert len(paired) >= 5
    assert unpaired == []
