"""A key pair at the MCP entry point (``_authenticate_and_set_context``) acts as
its user, so it stops working while that user is inactive or not a member of
the key's organization.

A person's key acts as its own user; the organization's system key acts as the
earliest active member. Every refusal below sits between two successful calls
on the same key, so the refusal comes from the user's state and not the key.
For either key, "member" means an active, non-deleted organization membership,
or no membership row at all (an account from before memberships).
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.tests.test_rbac_regressions import _make_workspace_user
from mcp_server import mcp_app
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.audit import mute_audit_signals

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _reset_request_context():
    yield
    mcp_app._clear_context()


def _set_active(user, active):
    User.objects.filter(pk=user.pk).update(is_active=active)


def _authenticate(key):
    return mcp_app._authenticate_and_set_context(key.api_key, key.secret_key)


def _later_member(organization, workspace, earliest):
    """A second member of ``organization``, created after ``earliest``."""
    User.objects.filter(pk=earliest.pk).update(
        created_at=timezone.now() - timedelta(days=1)
    )
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="later-member",
    )


def _system_key(organization, workspace):
    return OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )


def _memberships(user, organization):
    """Every membership row of ``user`` in ``organization``, deleted ones too."""
    return OrganizationMembership._base_manager.filter(
        user=user, organization=organization
    )


@pytest.mark.parametrize("key_type", ["mcp", "user"])
def test_a_person_key_is_refused_while_its_user_is_inactive(
    user, organization, workspace, key_type
):
    key = OrgApiKey.no_workspace_objects.create(
        name="person-key",
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user,
    )

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id

    _set_active(user, False)
    assert _authenticate(key) is None

    # The same key works again once its user is active.
    _set_active(user, True)
    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id


@pytest.mark.parametrize("key_type", ["mcp", "user"])
def test_a_person_key_is_refused_while_its_user_is_not_a_member(
    user, organization, workspace, key_type
):
    key = OrgApiKey.no_workspace_objects.create(
        name="person-key",
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user,
    )

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id

    _memberships(user, organization).update(is_active=False)
    # The account itself is unchanged: active, and still linked to the org.
    user.refresh_from_db()
    assert user.is_active
    assert user.organization_id == organization.id
    assert _authenticate(key) is None

    # The same key works again once the membership is active.
    _memberships(user, organization).update(is_active=True)
    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id


@pytest.mark.parametrize("key_type", ["mcp", "user"])
def test_a_person_key_is_refused_while_its_membership_is_deleted(
    user, organization, workspace, key_type
):
    key = OrgApiKey.no_workspace_objects.create(
        name="person-key",
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user,
    )

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id

    # Only the deleted flag is set; the row still reads as active.
    _memberships(user, organization).update(deleted=True)
    rows = _memberships(user, organization).values_list("is_active", "deleted")
    assert list(rows) == [(True, True)]
    user.refresh_from_db()
    assert user.is_active
    assert _authenticate(key) is None

    # The same key works again once the membership is restored.
    _memberships(user, organization).update(deleted=False)
    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id


def test_a_person_key_works_for_a_user_with_no_membership_rows(
    user, organization, workspace
):
    key = OrgApiKey.no_workspace_objects.create(
        name="person-key",
        organization=organization,
        workspace=workspace,
        type="mcp",
        user=user,
    )
    # An account from before memberships: linked to the org, no row at all.
    with mute_audit_signals():
        _memberships(user, organization).delete()
    assert not _memberships(user, organization).exists()

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id


def test_a_system_key_acts_as_the_earliest_active_member(user, organization, workspace):
    later = _later_member(organization, workspace, user)
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id

    # The earliest member is inactive: the next active member acts instead.
    _set_active(user, False)
    context = _authenticate(key)
    assert context is not None
    assert context.user.id == later.id
    assert context.user.is_active

    # No active member is left: the key is refused.
    _set_active(later, False)
    assert _authenticate(key) is None

    # The earliest member acts again once active.
    _set_active(user, True)
    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id


def test_a_system_key_skips_an_earliest_user_whose_membership_is_inactive(
    user, organization, workspace
):
    later = _later_member(organization, workspace, user)
    key = _system_key(organization, workspace)
    _memberships(user, organization).update(is_active=False)

    # The account itself is unchanged: active, and still linked to the org.
    user.refresh_from_db()
    assert user.is_active
    assert user.organization_id == organization.id

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == later.id

    # The earliest user acts again once the membership is active.
    _memberships(user, organization).update(is_active=True)
    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id


def test_a_system_key_skips_an_earliest_user_whose_membership_is_deleted(
    user, organization, workspace
):
    later = _later_member(organization, workspace, user)
    key = _system_key(organization, workspace)
    # Only the deleted flag is set; the row still reads as active.
    _memberships(user, organization).update(deleted=True)
    rows = _memberships(user, organization).values_list("is_active", "deleted")
    assert list(rows) == [(True, True)]

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == later.id


def test_a_system_key_acts_as_an_earliest_user_with_no_membership_rows(
    user, organization, workspace
):
    later = _later_member(organization, workspace, user)
    key = _system_key(organization, workspace)
    # An account from before memberships: linked to the org, no row at all.
    with mute_audit_signals():
        _memberships(user, organization).delete()
    assert not _memberships(user, organization).exists()

    context = _authenticate(key)
    assert context is not None
    assert context.user.id == user.id

    # Once that account is inactive, the next member acts.
    _set_active(user, False)
    context = _authenticate(key)
    assert context is not None
    assert context.user.id == later.id
