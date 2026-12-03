"""A key acts as its user, so it stops working while that user is inactive.

Covers the key-pair headers (``APIKeyAuthentication``) and HTTP Basic
(``LangfuseBasicAuthentication``): a user key, the organization's system key,
which acts as the earliest active member, and a coding agent key, which acts as
the member who minted it. For the system key, "member" means an active,
non-deleted organization membership, or no membership row at all (an account
from before memberships).
"""

import base64
import uuid
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIRequestFactory

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.tests.test_rbac_regressions import _make_workspace_user
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.audit import mute_audit_signals

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

INACTIVE = "User account is inactive"
NO_USER = "No user found for API key"


def _set_active(user, active):
    User.objects.filter(pk=user.pk).update(is_active=active)


def _user_key(organization, workspace, user):
    return OrgApiKey.no_workspace_objects.create(
        name="person-key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
    )


def _system_key(organization, workspace):
    return OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )


def _header_request(key):
    return APIRequestFactory().get(
        "/accounts/user-info/",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )


def _basic_request(key):
    # Built as test_ingest_key_refused builds one: a bare mock, no auto-attributes.
    encoded = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode(
        "ascii"
    )
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/api/test/"
    request.headers = {}
    request.GET = {}
    request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}
    return request


def _authenticate(transport, key):
    if transport == "basic":
        return LangfuseBasicAuthentication().authenticate(_basic_request(key))
    return APIKeyAuthentication().authenticate(_header_request(key))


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


def _memberships(user, organization):
    """Every membership row of ``user`` in ``organization``, deleted ones too."""
    return OrganizationMembership._base_manager.filter(
        user=user, organization=organization
    )


@pytest.mark.parametrize("transport", ["header", "basic"])
def test_a_user_key_is_refused_while_its_user_is_inactive(
    user, organization, workspace, transport
):
    key = _user_key(organization, workspace, user)
    _set_active(user, False)

    with pytest.raises(AuthenticationFailed, match=INACTIVE):
        _authenticate(transport, key)

    # The same key works again once its user is active.
    _set_active(user, True)
    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == user.id


@pytest.mark.parametrize("transport", ["header", "basic"])
def test_a_system_key_acts_as_the_earliest_active_member(
    user, organization, workspace, transport
):
    later = _later_member(organization, workspace, user)
    key = _system_key(organization, workspace)

    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == user.id

    # The earliest member is inactive: the next active member acts instead.
    _set_active(user, False)
    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == later.id
    assert authenticated.is_active

    # No active member is left: the key is refused.
    _set_active(later, False)
    with pytest.raises(AuthenticationFailed, match=NO_USER):
        _authenticate(transport, key)


@pytest.mark.parametrize("transport", ["header", "basic"])
def test_a_system_key_skips_an_earliest_user_whose_membership_is_inactive(
    user, organization, workspace, transport
):
    later = _later_member(organization, workspace, user)
    key = _system_key(organization, workspace)
    _memberships(user, organization).update(is_active=False)

    # The account itself is unchanged: active, and still linked to the org.
    user.refresh_from_db()
    assert user.is_active
    assert user.organization_id == organization.id

    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == later.id

    # The earliest user acts again once the membership is active.
    _memberships(user, organization).update(is_active=True)
    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == user.id


@pytest.mark.parametrize("transport", ["header", "basic"])
def test_a_system_key_skips_an_earliest_user_whose_membership_is_deleted(
    user, organization, workspace, transport
):
    later = _later_member(organization, workspace, user)
    key = _system_key(organization, workspace)
    # Only the deleted flag is set; the row still reads as active.
    _memberships(user, organization).update(deleted=True)
    rows = _memberships(user, organization).values_list("is_active", "deleted")
    assert list(rows) == [(True, True)]

    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == later.id


@pytest.mark.parametrize("transport", ["header", "basic"])
def test_a_system_key_acts_as_an_active_user_with_no_membership_rows(
    user, organization, workspace, transport
):
    later = _later_member(organization, workspace, user)
    key = _system_key(organization, workspace)
    # Accounts from before memberships: linked to the org, no row at all.
    with mute_audit_signals():
        for account in (user, later):
            _memberships(account, organization).delete()
    for account in (user, later):
        assert not _memberships(account, organization).exists()
    later.refresh_from_db()
    assert later.organization_id == organization.id

    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == user.id

    # The earliest account is inactive: the later one with no rows acts.
    _set_active(user, False)
    authenticated, _ = _authenticate(transport, key)
    assert authenticated.id == later.id
    assert authenticated.is_active


def test_a_coding_agent_key_is_refused_while_its_minter_is_inactive(
    user, organization, workspace, monkeypatch
):
    # The route gate is stubbed so the request reaches the user check; the
    # recorded calls show the request went through the coding agent branch.
    checked = []
    monkeypatch.setattr(
        "simulate.authentication.refuse_coding_agent_request",
        lambda request, org_api_key: checked.append(org_api_key.id),
    )
    key = OrgApiKey.no_workspace_objects.create(
        name="coding agent",
        organization=organization,
        workspace=workspace,
        type="coding_agent",
        minted_by=user,
        simulation_environment_id=uuid.uuid4(),
    )
    _set_active(user, False)

    with pytest.raises(AuthenticationFailed, match=INACTIVE):
        APIKeyAuthentication().authenticate(_header_request(key))
    assert checked == [key.id]

    # The same key acts as its minter again once the minter is active.
    _set_active(user, True)
    authenticated, _ = APIKeyAuthentication().authenticate(_header_request(key))
    assert authenticated.id == user.id
    assert checked == [key.id, key.id]
