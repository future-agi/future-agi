"""The user an API key acts as, on the X-Api-Key and Basic credential paths."""

import base64
from unittest.mock import MagicMock

import pytest
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from accounts.models.user import OrgApiKey, User
from accounts.services.api_key_user import INVALID_API_KEY_MESSAGE, api_key_user
from accounts.tests._api_key_tenant import (
    SYSTEM_KEY_CASES,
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
    first, _ = authenticate(key)
    clear_workspace_context()
    # The first request may add a workspace membership; the user must not move.
    second, _ = authenticate(key)

    assert first == expected
    assert second == expected


def test_system_key_may_act_as_a_lower_role_than_a_later_owner():
    # The earliest user is a deactivated owner; the next earliest active member
    # acts, at Member level, although an active owner joined later.
    key, expected = system_key_tenant("skips_inactive_user")

    authenticated, _ = _header_auth(key)

    assert authenticated == expected
    assert authenticated.get_membership_level(key.organization) == Level.MEMBER


@pytest.mark.parametrize("active", [True, False])
def test_coding_agent_key_acts_as_its_active_minter_only_when_asked(active):
    minter = User(email="minter@example.invalid", is_active=active)
    key = OrgApiKey(type="coding_agent", minted_by=minter)

    assert api_key_user(key, minter_acts=True) is (minter if active else None)
    assert api_key_user(key) is None
