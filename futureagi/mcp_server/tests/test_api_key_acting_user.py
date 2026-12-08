"""The user an API key acts as at the MCP entry point."""

import pytest

from accounts.models.user import OrgApiKey
from accounts.tests._api_key_tenant import (
    SYSTEM_KEY_CASES,
    system_key_tenant,
    user_key_tenant,
)
from mcp_server import mcp_app
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _reset_request_context():
    yield
    mcp_app._clear_context()
    clear_workspace_context()


def _authenticate(key):
    return mcp_app._authenticate_and_set_context(key.api_key, key.secret_key)


@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_active_user_authenticates(key_type):
    key, user = user_key_tenant(key_type=key_type, active=True)

    context = _authenticate(key)

    assert context is not None
    assert context.user == user


@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_inactive_user_is_refused(key_type):
    key, _ = user_key_tenant(key_type=key_type, active=False)

    assert _authenticate(key) is None


@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_removed_member_is_refused(key_type):
    # An enabled key whose user is active but no longer a member.
    key, _ = user_key_tenant(key_type=key_type, active=True, membership_active=False)

    assert _authenticate(key) is None


def test_deleted_key_is_refused():
    # OrgApiKey.objects already leaves out deleted rows, so this also held
    # before the lookup named deleted=False. The explicit filter, and this test,
    # keep it true if that manager changes.
    key, _ = user_key_tenant(key_type="mcp", active=True)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(deleted=True)

    assert _authenticate(key) is None


@pytest.mark.parametrize("case", list(SYSTEM_KEY_CASES))
def test_system_key_acts_as_its_user(case):
    key, expected = system_key_tenant(case)

    context = _authenticate(key)

    if expected is None:
        assert context is None
    else:
        assert context is not None
        assert context.user == expected
