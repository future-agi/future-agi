"""Workspace admin checks for a workspace-bound API key use the key's own workspace.

No API key changes members, invitations or roles: such a change asks for a
person's own sign-in before any workspace is checked. Reads, and the shared
admin check, keep a bound key to its own workspace.
"""

from unittest.mock import MagicMock

import pytest
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import RefuseOrgApiKeyChanges
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    IsOrganizationAdminOrWorkspaceAdmin,
    bound_key_names_other_workspace,
)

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


def test_a_request_without_a_key_is_not_limited():
    request = MagicMock(spec=[])

    assert bound_key_names_other_workspace(request, "any-workspace") is False


def _owner_setup():
    """An Owner's key bound to a workspace, a second workspace of the same
    organization and a Member of it."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, owner, key_type="user", user=owner)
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
