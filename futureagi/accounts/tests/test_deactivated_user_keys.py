"""A deactivated account loses its API keys, and gets none back on reactivation."""

from unittest.mock import patch

import pytest
from rest_framework.exceptions import AuthenticationFailed

from accounts.models.user import DEACTIVATION_SOURCE_STAFF, OrgApiKey, User
from accounts.tests._api_key_tenant import (
    add_user,
    join,
    make_key,
    make_organization,
)
from accounts.tests.test_api_key_user import _header_auth
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _enabled(key):
    key.refresh_from_db(fields=["enabled"])
    return key.enabled


def _key(workspace, key_type, **fields):
    return OrgApiKey.no_workspace_objects.create(
        name=f"Synthetic {key_type} key",
        organization=workspace.organization,
        workspace=workspace,
        type=key_type,
        **fields,
    )


def _org_with_keys():
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER, days_old=2)
    member = add_user(organization, level=Level.MEMBER, days_old=1)
    own = make_key(organization, owner, key_type="user", user=member)
    workspace = own.workspace
    keys = {
        "own": own,
        "mcp": _key(workspace, "mcp", user=member),
        "minted": _key(workspace, "rl_trainer", minted_by=member),
        "system": _key(workspace, "system"),
        "owner": _key(workspace, "user", user=owner),
    }
    return member, keys


@patch("accounts.key_cache.publish_key_revocation")
def test_deactivation_disables_the_users_keys(
    publish, django_capture_on_commit_callbacks
):
    member, keys = _org_with_keys()

    with django_capture_on_commit_callbacks(execute=True):
        assert member.deactivate_account(DEACTIVATION_SOURCE_STAFF)

    assert not _enabled(keys["own"])
    assert not _enabled(keys["mcp"])
    assert not _enabled(keys["minted"])
    assert _enabled(keys["system"])
    assert _enabled(keys["owner"])
    revoked = {call.args for call in publish.call_args_list}
    assert revoked == {
        (keys[name].api_key, keys[name].secret_key) for name in ("own", "mcp", "minted")
    }


def test_deactivation_reaches_keys_in_other_organizations():
    member, keys = _org_with_keys()
    elsewhere = make_organization()
    join(member, elsewhere, level=Level.MEMBER)
    other_key = make_key(elsewhere, member, key_type="user", user=member)

    member.deactivate_account(DEACTIVATION_SOURCE_STAFF)

    assert not _enabled(other_key)


def test_deactivating_an_inactive_account_leaves_keys_alone():
    member, keys = _org_with_keys()
    User.objects.filter(pk=member.pk).update(is_active=False)

    assert not member.deactivate_account(DEACTIVATION_SOURCE_STAFF)

    assert _enabled(keys["own"])


def test_reactivated_user_cannot_use_old_keys():
    member, keys = _org_with_keys()
    member.deactivate_account(DEACTIVATION_SOURCE_STAFF)

    User.objects.filter(pk=member.pk).update(is_active=True, deactivation_source=None)

    with pytest.raises(AuthenticationFailed, match="^API key is disabled$"):
        _header_auth(keys["own"])
