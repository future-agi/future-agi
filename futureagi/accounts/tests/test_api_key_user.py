"""The user an API key acts as, on the X-Api-Key and Basic credential paths."""

import base64
from unittest.mock import MagicMock

import pytest
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.services.api_key_user import INVALID_API_KEY_MESSAGE, api_key_user
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import (
    SYSTEM_KEY_CASES,
    add_user,
    make_key,
    make_organization,
    system_key_tenant,
    user_key_tenant,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

REFUSED = f"^{INVALID_API_KEY_MESSAGE}$"
NOT_A_MEMBER = "^You're not a member of this organization.$"


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _request():
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/api/test/"
    request.headers = {}
    request.GET = {}
    request.META = {}
    return request


def _header_auth(key):
    request = _request()
    request.headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
    return APIKeyAuthentication().authenticate(request)


def _basic_auth(key):
    pair = f"{key.api_key}:{key.secret_key}".encode()
    request = _request()
    request.META = {"HTTP_AUTHORIZATION": f"Basic {base64.b64encode(pair).decode()}"}
    return LangfuseBasicAuthentication().authenticate(request)


each_path = pytest.mark.parametrize(
    "authenticate", [_header_auth, _basic_auth], ids=["api-key", "basic"]
)
each_system_key_case = pytest.mark.parametrize("case", list(SYSTEM_KEY_CASES))


@each_path
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_active_user_authenticates(authenticate, key_type):
    key, user = user_key_tenant(key_type=key_type, active=True)

    authenticated, _ = authenticate(key)

    assert authenticated == user


@each_path
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_inactive_user_is_refused(authenticate, key_type):
    key, _ = user_key_tenant(key_type=key_type, active=False)

    with pytest.raises(AuthenticationFailed, match=REFUSED):
        authenticate(key)


@each_path
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_removed_member_is_refused(authenticate, key_type):
    key, _ = user_key_tenant(key_type=key_type, active=True, membership_active=False)

    with pytest.raises(PermissionDenied, match=NOT_A_MEMBER):
        authenticate(key)


@each_system_key_case
def test_system_key_user(case):
    key, expected = system_key_tenant(case)

    assert api_key_user(key) == expected


@each_path
@each_system_key_case
def test_system_key_authenticates_as_its_user(authenticate, case):
    key, expected = system_key_tenant(case)

    if expected is None:
        with pytest.raises(AuthenticationFailed, match=REFUSED):
            authenticate(key)
        return
    # The key is bound to its workspace and acts only there (a user who cannot
    # use it is refused: test_bound_key_workspace), so open it to the user.
    if not expected.can_access_workspace(key.workspace):
        create_workspace_membership(
            workspace=key.workspace,
            user=expected,
            role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    first, _ = authenticate(key)
    clear_workspace_context()
    # The first request may add a workspace membership; the user must not move.
    second, _ = authenticate(key)

    assert first == expected
    assert second == expected


@each_path
@pytest.mark.parametrize("user_deactivated", [True, False])
def test_system_key_is_refused_not_moved_to_a_later_owner(
    authenticate, user_deactivated
):
    # The earliest linked user is a Member; an Admin deactivates them, which
    # ends their membership and, without another organization, their account.
    organization = make_organization()
    earliest = add_user(organization, level=Level.MEMBER, days_old=3)
    owner = add_user(organization, level=Level.OWNER, days_old=2)
    admin = add_user(organization, level=Level.ADMIN, days_old=1)
    key = make_key(organization, admin, key_type="system")
    assert api_key_user(key) == earliest

    OrganizationMembership.no_workspace_objects.filter(
        user=earliest, organization=organization
    ).update(is_active=False)
    if user_deactivated:
        User.objects.filter(pk=earliest.pk).update(is_active=False)

    assert owner.get_membership_level(organization) == Level.OWNER
    assert api_key_user(key) is None
    with pytest.raises(AuthenticationFailed, match=REFUSED):
        authenticate(key)


@pytest.mark.parametrize("key_type", ["coding_agent", "rl_trainer"])
@pytest.mark.parametrize("active", [True, False])
def test_a_minted_key_acts_as_its_active_minter_only_when_asked(active, key_type):
    minter = User(email="minter@example.invalid", is_active=active)
    key = OrgApiKey(type=key_type, minted_by=minter)

    assert api_key_user(key, minter_acts=True) is (minter if active else None)
    assert api_key_user(key) is None
