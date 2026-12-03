"""The user an API key acts as, on the X-Api-Key and Basic credential paths."""

import base64
from unittest.mock import MagicMock

import pytest
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from accounts.models.user import OrgApiKey, User
from accounts.services.api_key_user import (
    INVALID_API_KEY_MESSAGE,
    active_organization_owner,
    api_key_user,
)
from accounts.tests._api_key_tenant import (
    add_user,
    make_organization,
    system_key_tenant,
    user_key_tenant,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

REFUSED = f"^{INVALID_API_KEY_MESSAGE}$"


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
def test_system_key_acts_as_active_owner(authenticate):
    key, owner = system_key_tenant(owner_active=True)

    authenticated, _ = authenticate(key)

    assert authenticated == owner


@each_path
def test_system_key_is_refused_without_active_owner(authenticate):
    key, _ = system_key_tenant(owner_active=False)

    with pytest.raises(AuthenticationFailed, match=REFUSED):
        authenticate(key)


def test_owner_without_membership_rows_counts_as_owner():
    organization = make_organization()
    add_user(organization, level=Level.ADMIN, days_old=2)
    legacy = add_user(organization, level=None, days_old=1)

    assert active_organization_owner(organization.pk) == legacy


def test_owner_role_without_owner_membership_is_not_an_owner():
    organization = make_organization()
    member = add_user(organization, level=Level.MEMBER)
    # The legacy role column says owner, but the membership row decides.
    User.objects.filter(pk=member.pk).update(organization_role=OrganizationRoles.OWNER)

    assert active_organization_owner(organization.pk) is None


def test_inactive_legacy_owner_is_not_an_owner():
    organization = make_organization()
    add_user(organization, level=None, active=False)

    assert active_organization_owner(organization.pk) is None


def test_owner_of_this_organization_comes_before_an_invited_owner():
    organization = make_organization()
    invited = add_user(organization, level=Level.OWNER, days_old=2)
    User.objects.filter(pk=invited.pk).update(organization=make_organization())
    founder = add_user(organization, level=Level.OWNER, days_old=1)

    assert active_organization_owner(organization.pk) == founder


def test_invited_owner_is_used_when_no_owner_belongs_here():
    organization = make_organization()
    invited = add_user(organization, level=Level.OWNER)
    User.objects.filter(pk=invited.pk).update(organization=make_organization())

    assert active_organization_owner(organization.pk) == invited


@pytest.mark.parametrize("active", [True, False])
def test_coding_agent_key_acts_as_its_active_minter_only_when_asked(active):
    minter = User(email="minter@example.invalid", is_active=active)
    key = OrgApiKey(type="coding_agent", minted_by=minter)

    assert api_key_user(key, minter_acts=True) is (minter if active else None)
    assert api_key_user(key) is None
