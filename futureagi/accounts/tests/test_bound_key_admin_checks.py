"""Workspace admin checks for a workspace-bound API key use the key's own workspace."""

from unittest.mock import MagicMock

import pytest

from accounts.authentication import APIKeyAuthentication
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from tfc.constants.levels import Level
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


def _authenticated(key, *, header=None, body=None):
    """A request authenticated with ``key``'s pair, as the REST API does."""
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/api/test/"
    request.headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
    if header:
        request.headers["X-Workspace-Id"] = header
    request.GET = {}
    request.META = {}
    request.data = body or {}
    APIKeyAuthentication().authenticate(request)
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


@pytest.mark.parametrize("named_by", ["header", "body"])
def test_bound_key_cannot_name_another_workspace(named_by):
    _, key, admin_of = _member_setup()
    other = str(admin_of.id)
    request = (
        _authenticated(key, header=other)
        if named_by == "header"
        else _authenticated(key, body={"workspace_id": other})
    )
    assert request.workspace.id == key.workspace_id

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
