"""A key bound to a workspace acts only in that workspace, or is refused."""

import base64
import re
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.api_key_user import BOUND_KEY_WORKSPACE_UNAVAILABLE
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, join, make_key, make_organization
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

UNAVAILABLE = f"^{re.escape(BOUND_KEY_WORKSPACE_UNAVAILABLE)}$"


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _request(headers=None, meta=None):
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/api/test/"
    request.headers = headers or {}
    request.GET = {}
    request.META = meta or {}
    return request


def _header_auth(key, workspace_header=None):
    headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
    if workspace_header:
        headers["X-Workspace-Id"] = workspace_header
    request = _request(headers=headers)
    APIKeyAuthentication().authenticate(request)
    return request


def _basic_auth(key, workspace_header=None):
    pair = f"{key.api_key}:{key.secret_key}".encode()
    headers = {"X-Workspace-Id": workspace_header} if workspace_header else {}
    request = _request(
        headers=headers,
        meta={"HTTP_AUTHORIZATION": f"Basic {base64.b64encode(pair).decode()}"},
    )
    LangfuseBasicAuthentication().authenticate(request)
    return request


each_path = pytest.mark.parametrize(
    "authenticate", [_header_auth, _basic_auth], ids=["api-key", "basic"]
)


def _workspace(organization, created_by, *, name):
    return Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        created_by=created_by,
        is_active=True,
        is_default=False,
    )


def _grant(user, workspace):
    return create_workspace_membership(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )


def _prefer(user, organization, workspace):
    """Make ``workspace`` the user's remembered workspace in ``organization``."""
    User.objects.filter(pk=user.pk).update(
        config={"orgWorkspaceMap": {str(organization.id): str(workspace.id)}}
    )


def _member_setup():
    """A Member's key bound to a workspace they belong to, and a second workspace
    they also belong to and have as their current workspace."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, owner, key_type="user", user=member)
    _grant(member, key.workspace)
    other = _workspace(organization, owner, name="Second workspace")
    _grant(member, other)
    _prefer(member, organization, other)
    return organization, member, key, other


def _deactivate(key, _member, _other):
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(is_active=False)


def _soft_delete(key, _member, _other):
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(
        deleted=True, deleted_at=timezone.now()
    )


def _remove_membership(key, member, _other):
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace_id=key.workspace_id
    ).update(is_active=False)


def _move_to_another_organization(key, member, _other):
    # Not reachable through the API; the rule must still hold for such a row. The
    # member may use the foreign workspace, so only the key's organization rules
    # it out.
    foreign_org = make_organization()
    join(member, foreign_org, level=Level.OWNER)
    foreign = _workspace(foreign_org, member, name="Foreign")
    assert member.can_access_workspace(foreign)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=foreign)


UNUSABLE = {
    "deactivated": _deactivate,
    "soft-deleted": _soft_delete,
    "membership removed": _remove_membership,
    "other organization": _move_to_another_organization,
}


@each_path
def test_bound_key_acts_in_its_own_workspace_whatever_the_header(authenticate):
    _, _, key, other = _member_setup()

    request = authenticate(key, str(other.id))

    assert request.workspace.id == key.workspace_id


@each_path
@pytest.mark.parametrize("make_unusable", UNUSABLE.values(), ids=list(UNUSABLE))
@pytest.mark.parametrize("with_header", [True, False], ids=["header", "no-header"])
def test_bound_key_is_refused_when_its_workspace_cannot_be_used(
    authenticate, make_unusable, with_header
):
    _, member, key, other = _member_setup()
    make_unusable(key, member, other)
    key.refresh_from_db()
    # The member can still use ``other``, their current workspace, which the
    # header may also name; the key must still be refused.
    assert member.can_access_workspace(other)

    with pytest.raises(PermissionDenied, match=UNAVAILABLE) as refused:
        authenticate(key, str(other.id) if with_header else None)

    assert refused.value.status_code == 403


@each_path
def test_unbound_key_uses_the_workspace_header_else_the_current_one(authenticate):
    _, _, key, other = _member_setup()
    named = key.workspace
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()

    assert authenticate(key, str(named.id)).workspace.id == named.id
    clear_workspace_context()
    assert authenticate(key).workspace.id == other.id


def _system_key_setup():
    """A system key acting as its organization's earliest user, a Member who
    belongs to the key's workspace and to a second workspace."""
    organization = make_organization()
    member = add_user(organization, level=Level.MEMBER, days_old=3)
    owner = add_user(organization, level=Level.OWNER, days_old=2)
    key = make_key(organization, owner, key_type="system")
    _grant(member, key.workspace)
    other = _workspace(organization, owner, name="Second workspace")
    _grant(member, other)
    return member, key, other


@each_path
def test_system_key_acts_in_its_own_workspace_while_it_can_be_used(authenticate):
    _, key, other = _system_key_setup()

    request = authenticate(key, str(other.id))

    assert request.workspace.id == key.workspace_id


@each_path
@pytest.mark.parametrize("make_unusable", UNUSABLE.values(), ids=list(UNUSABLE))
def test_system_key_uses_the_header_when_its_workspace_cannot_be_used(
    authenticate, make_unusable
):
    # The organization's system key acts for the whole organization, so it
    # chooses a workspace as an unbound key does.
    member, key, other = _system_key_setup()
    make_unusable(key, member, other)
    key.refresh_from_db()

    request = authenticate(key, str(other.id))

    assert request.workspace.id == other.id
