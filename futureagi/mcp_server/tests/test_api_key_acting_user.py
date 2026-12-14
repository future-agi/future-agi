"""The user an API key acts as at the MCP entry point."""

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import (
    SYSTEM_KEY_CASES,
    add_user,
    make_key,
    make_organization,
    system_key_tenant,
    user_key_tenant,
)
from mcp_server import mcp_app
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _reset_request_context():
    yield
    mcp_app._clear_context()
    clear_workspace_context()


def _authenticate(key, workspace_id=None):
    return mcp_app._authenticate_and_set_context(
        key.api_key, key.secret_key, workspace_id
    )


def _grant(user, workspace):
    return create_workspace_membership(
        workspace=workspace, user=user, role=Level.to_ws_role(Level.WORKSPACE_MEMBER)
    )


@pytest.mark.parametrize("change", ["inactive-workspace", "removed-grant"])
def test_bound_key_requires_its_workspace_to_remain_accessible(change):
    org = make_organization()
    user = add_user(org, level=Level.MEMBER)
    key = make_key(org, user, key_type="mcp", user=user)
    grant = _grant(user, key.workspace)
    other = Workspace.no_workspace_objects.create(
        name="Other workspace", organization=org, created_by=user
    )
    _grant(user, other)
    assert _authenticate(key).workspace == key.workspace
    mcp_app._clear_context()

    if change == "inactive-workspace":
        key.workspace.is_active = False
        key.workspace.save(update_fields=["is_active"])
    else:
        grant.delete()

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, str(other.pk))
    assert mcp_app._current_context() is None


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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_hard_deleted_member_is_refused_during_replica_lag(
    key_type,
    lagging_replica,  # noqa: F811
    settings,
):
    key, user = user_key_tenant(key_type=key_type, active=True)
    settings.READ_REPLICA_OPT_IN = ["OrganizationMembership"]
    lagging_replica.freeze()
    context = _authenticate(key)
    assert context is not None
    assert context.user == user
    mcp_app._clear_context()

    memberships = OrganizationMembership.all_objects.filter(
        user=user, organization=key.organization
    )
    memberships.using("default").delete()
    assert not memberships.using("default").exists()
    assert memberships.using(lagging_replica.alias).exists()
    user.refresh_from_db(using="default")
    assert user.is_active
    assert user.organization_id == key.organization_id
    assert _authenticate(key) is None
    assert mcp_app._current_context() is None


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
    if expected is None:
        assert _authenticate(key) is None
        return

    # A Member selects only a workspace they hold a grant in; an Admin needs none.
    if expected.get_membership_level(key.organization) < Level.ADMIN:
        _grant(expected, key.workspace)
    context = _authenticate(key)
    assert context is not None
    assert context.user == expected


@pytest.mark.parametrize("named", [True, False], ids=["named", "default"])
def test_system_key_with_an_unusable_stored_workspace_uses_a_usable_one(named):
    org = make_organization()
    admin = add_user(org, level=Level.ADMIN)
    key = make_key(org, admin, key_type="system")
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(
        is_active=False, is_default=False
    )
    usable = Workspace.no_workspace_objects.create(
        name="Usable workspace",
        organization=org,
        created_by=admin,
        is_active=True,
        is_default=True,
    )

    context = _authenticate(key, str(usable.pk) if named else None)

    assert context is not None
    assert context.workspace == usable


@pytest.mark.parametrize("own_grant", [False, True], ids=["no-grant", "own-grant"])
def test_system_key_default_never_selects_a_stored_workspace_without_a_grant(
    own_grant,
):
    org = make_organization()
    member = add_user(org, level=Level.MEMBER)
    key = make_key(org, member, key_type="system")
    stored = key.workspace
    Workspace.no_workspace_objects.filter(pk=stored.pk).update(is_default=False)
    own = Workspace.no_workspace_objects.create(
        name="Member workspace",
        organization=org,
        created_by=member,
        is_active=True,
        is_default=True,
    )
    if own_grant:
        _grant(member, own)

    if own_grant:
        context = _authenticate(key)
        assert context is not None
        assert context.workspace == own
    else:
        with pytest.raises(mcp_app.WorkspaceDenied):
            _authenticate(key)
        assert mcp_app._current_context() is None

    assert not WorkspaceMembership.all_objects.filter(
        user=member, workspace=stored
    ).exists()


def test_system_key_cannot_reach_a_workspace_its_user_has_no_grant_in():
    org = make_organization()
    member = add_user(org, level=Level.MEMBER)
    key = make_key(org, member, key_type="system")
    _grant(member, key.workspace)
    foreign = Workspace.no_workspace_objects.create(
        name="Workspace without a grant",
        organization=org,
        created_by=member,
        is_active=True,
        is_default=False,
    )

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, str(foreign.pk))

    assert mcp_app._current_context() is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_disabled_on_primary_is_refused_during_replica_lag(
    key_type,
    lagging_replica,  # noqa: F811
    settings,
):
    key, _ = user_key_tenant(key_type=key_type, active=True)
    settings.READ_REPLICA_OPT_IN = ["OrgApiKey"]
    lagging_replica.freeze()
    assert _authenticate(key) is not None
    mcp_app._clear_context()

    OrgApiKey.no_workspace_objects.using("default").filter(pk=key.pk).update(
        enabled=False
    )
    assert not OrgApiKey.no_workspace_objects.using("default").get(pk=key.pk).enabled
    assert (
        OrgApiKey.no_workspace_objects.using(lagging_replica.alias)
        .get(pk=key.pk)
        .enabled
    )
    assert _authenticate(key) is None
    assert mcp_app._current_context() is None
