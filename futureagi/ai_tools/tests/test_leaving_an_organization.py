"""Somebody who leaves an organization keeps their account while another one has them.

Who another organization has is the rule of ``User.get_membership_level``: an active
membership, or the organization link of an older account without any membership record.
"""

import threading
import time
import uuid

import pytest
from django.db import connection, connections, transaction
from rest_framework.test import APIClient

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.service_grant import BatchCancellationIntent, ServiceGrant
from accounts.models.user import User
from accounts.services import member_role_service
from accounts.services.workspace_members import org_member_user_ids
from accounts.views import organization_views
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

LEAVE = ["deactivate_user", "remove_user"]

ACTIVE = {"is_active": True}
INACTIVE = {"is_active": False}
DELETED = {"is_active": False, "deleted": True}

# The membership records in other organizations, which of these organizations the
# account is linked to, and whether the person is still a member of one of them.
ELSEWHERE = {
    "none": ([], None, False),
    "active": ([ACTIVE], None, True),
    "active and linked": ([ACTIVE], 0, True),
    "inactive": ([INACTIVE], None, False),
    "inactive and linked": ([INACTIVE], 0, False),
    "deleted and linked": ([DELETED], 0, False),
    "linked without a record": ([None], 0, True),
    "two, linked to the inactive one": ([INACTIVE, ACTIVE], 0, True),
    "two, both inactive": ([INACTIVE, INACTIVE], 1, False),
}


def _membership(account, organization, **state):
    role = {"role": OrganizationRoles.MEMBER, "level": Level.MEMBER}
    OrganizationMembership.no_workspace_objects.create(
        user=account, organization=organization, **{**role, **state}
    )


def _account(organization, **fields):
    return User.objects.create_user(
        email=f"leaves-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Leaves",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        **fields,
    )


@pytest.mark.parametrize("tool", LEAVE)
@pytest.mark.parametrize(
    ("records", "linked_to", "stays"), ELSEWHERE.values(), ids=ELSEWHERE
)
def test_the_account_stays_on_only_for_a_member_of_another_organization(
    tool_context, tool, records, linked_to, stays
):
    here = tool_context.organization
    others = [Organization.objects.create(name=f"Other {n}") for n in range(2)]
    account = _account(here if linked_to is None else others[linked_to])
    _membership(account, here, **ACTIVE)
    for organization, state in zip(others, records, strict=False):
        if state is not None:
            _membership(account, organization, **state)

    result = run_tool(tool, {"user_id": str(account.pk)}, tool_context)

    assert not result.is_error, result.content
    account = User.objects.get(pk=account.pk)
    levels = [account.get_membership_level(organization) for organization in others]
    assert account.is_active is stays
    assert any(level is not None for level in levels) is stays
    assert account.get_membership_level(here) is None
    assert account.deactivation_source == (None if stays else str(here.pk))


@pytest.mark.parametrize(
    "records", [[], [ACTIVE], [INACTIVE], [INACTIVE, ACTIVE]], ids=str
)
def test_the_tools_and_the_members_page_agree(auth_client, tool_context, records):
    """The page finds only accounts that are linked to its own organization."""
    here = tool_context.organization
    accounts = {way: _account(here) for way in [*LEAVE, "page"]}
    for account in accounts.values():
        _membership(account, here, **ACTIVE)
        for number, state in enumerate(records):
            other = Organization.objects.create(name=f"Other {number}")
            _membership(account, other, **state)

    for tool in LEAVE:
        result = run_tool(tool, {"user_id": str(accounts[tool].pk)}, tool_context)
        assert not result.is_error, result.content
    response = auth_client.post(
        "/accounts/user/deactivate/",
        {"user_id": str(accounts["page"].pk)},
        format="json",
    )

    assert response.status_code == 200, response.data
    states = {
        way: User.objects.values_list("is_active", flat=True).get(pk=account.pk)
        for way, account in accounts.items()
    }
    assert set(states.values()) == {ACTIVE in records}, states


def _leave(way, account, auth_client, tool_context):
    if way == "page":
        response = auth_client.post(
            "/accounts/user/deactivate/", {"user_id": str(account.pk)}, format="json"
        )
        assert response.status_code == 200, response.data
    else:
        result = run_tool(way, {"user_id": str(account.pk)}, tool_context)
        assert not result.is_error, result.content


@pytest.mark.parametrize("way", [*LEAVE, "page"])
@pytest.mark.parametrize("elsewhere", [True, False])
def test_a_member_without_a_record_is_out_too(
    auth_client, tool_context, way, elsewhere
):
    here = tool_context.organization
    account = _account(here)
    if elsewhere:
        _membership(account, Organization.objects.create(name="Other"), **ACTIVE)
    assert account.get_membership_level(here) == Level.MEMBER

    _leave(way, account, auth_client, tool_context)

    account = User.objects.get(pk=account.pk)
    assert account.is_active is elsewhere
    assert account.get_membership_level(here) is None
    assert not org_member_user_ids(here).filter(pk=account.pk).exists()


@pytest.mark.parametrize("way", ["deactivate_user", "page"])
@pytest.mark.parametrize("elsewhere", [True, False])
def test_a_deactivated_member_without_a_record_can_be_reactivated(
    auth_client, tool_context, way, elsewhere
):
    here = tool_context.organization
    account = _account(here)
    if elsewhere:
        _membership(account, Organization.objects.create(name="Other"), **ACTIVE)
    _leave(way, account, auth_client, tool_context)

    response = auth_client.post(
        "/accounts/organization/members/reactivate/",
        {"user_id": str(account.pk)},
        format="json",
    )

    assert response.status_code == 200, response.data
    account = User.objects.get(pk=account.pk)
    assert account.is_active
    assert account.get_membership_level(here) == Level.MEMBER


@pytest.mark.parametrize("tool", LEAVE)
@pytest.mark.parametrize("elsewhere", [True, False])
def test_sessions_of_another_organization_stay_with_the_account(
    tool_context, tool, elsewhere
):
    here, other = tool_context.organization, Organization.objects.create(name="Other")
    account = _account(here)
    _membership(account, here, **ACTIVE)
    _membership(account, other, is_active=elsewhere)
    here_id, other_id, unbound_id = (
        AuthToken.objects.create(
            user=account,
            auth_type=AuthTokenType.ACCESS.value,
            scoped_organization=organization,
        ).pk
        for organization in (here, other, None)
    )

    result = run_tool(tool, {"user_id": str(account.pk)}, tool_context)

    assert not result.is_error, result.content
    active = set(
        AuthToken.objects.filter(user=account, is_active=True).values_list(
            "pk", flat=True
        )
    )
    assert active == ({other_id} if elsewhere else set()), (here_id, unbound_id)


@pytest.mark.parametrize("way", [*LEAVE, "page"])
@pytest.mark.parametrize("elsewhere", [True, False])
def test_running_batches_end_in_this_organization_only(
    auth_client, tool_context, way, elsewhere
):
    here, other = tool_context.organization, Organization.objects.create(name="Other")
    account = _account(here)
    _membership(account, here, **ACTIVE)
    _membership(account, other, is_active=elsewhere)
    grants = {
        organization.pk: ServiceGrant.objects.create(
            jti=uuid.uuid4().hex[:24],
            kind="batch",
            kid="k1",
            aud="agentcc-gateway",
            org=organization.pk,
            user=account.pk,
            via="grant",
            sub="batch:1",
            scope="batch",
            iat=int(time.time()),
            exp=int(time.time()) + 3600,
            batch_ref=uuid.uuid4(),
        ).pk
        for organization in (here, other)
    }

    _leave(way, account, auth_client, tool_context)

    ended = ServiceGrant.objects.filter(user=account.pk, revoked_at__isnull=False)
    assert list(ended.values_list("pk", flat=True)) == [grants[here.pk]]
    assert BatchCancellationIntent.objects.filter(grant_id=grants[here.pk]).exists()


def _in_thread(tool, params, context):
    """The thread, and a list that gets the tool's result."""
    results = []

    def call():
        try:
            results.append(run_tool(tool, params, context))
        finally:
            connections.close_all()

    return threading.Thread(target=call), results


def _context(tool_context, actor):
    return ToolContext(
        user=User.objects.get(pk=actor.pk),
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        support_session=False,
    )


def _wait_for_blocked(count):
    """Until ``count`` connections to this database wait for a lock."""
    for _ in range(200):
        with connection.cursor() as cursor:
            # Else a transaction sees what it saw the first time.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                "current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0] >= count:
                return
        time.sleep(0.05)
    pytest.fail("The two calls did not reach the lock")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("tool", LEAVE)
@pytest.mark.parametrize("linked_only", [False, True])
@pytest.mark.parametrize("elsewhere", [False, True])
def test_two_owners_at_the_same_time_leave_one(
    tool_context, tool, linked_only, elsewhere
):
    """Also where both are older accounts without a membership record here."""
    here, other = tool_context.organization, Organization.objects.create(name="Other")
    OrganizationMembership.no_workspace_objects.filter(organization=here).delete()
    User.objects.filter(organization=here).update(organization=None)
    owners = [_account(here) for _ in range(2)]
    for owner in owners:
        if linked_only:
            owner.organization_role = OrganizationRoles.OWNER
            owner.save(update_fields=["organization_role"])
        else:
            _membership(owner, here, role=OrganizationRoles.OWNER, level=Level.OWNER)
        if elsewhere:
            _membership(owner, other)
    results = {}

    def leave(actor, target):
        context = _context(tool_context, actor)
        try:
            results[actor.pk] = run_tool(tool, {"user_id": str(target.pk)}, context)
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=leave, args=pair) for pair in (owners, owners[::-1])
    ]
    with transaction.atomic():
        # Both have asked whether they may before one of them goes on.
        list(User.objects.select_for_update().filter(pk__in=[o.pk for o in owners]))
        for thread in threads:
            thread.start()
        _wait_for_blocked(2)
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(result.is_error for result in results.values()) == [False, True]
    left = [User.objects.get(pk=owner.pk) for owner in owners]
    levels = [owner.get_membership_level(here) for owner in left if owner.is_active]
    assert [level for level in levels if level is not None] == [Level.OWNER]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("tool", LEAVE)
def test_an_organization_created_at_the_same_time_keeps_the_account_on(
    tool_context, tool, monkeypatch
):
    here = tool_context.organization
    account = _account(here)
    _membership(account, here, **ACTIVE)
    thread, results = _in_thread(
        tool, {"user_id": str(account.pk)}, _context(tool_context, tool_context.user)
    )
    create_seat = organization_views.create_workspace_membership

    def meanwhile(*args, **kwargs):
        # The new membership is written and not committed yet.
        thread.start()
        _wait_for_blocked(1)
        return create_seat(*args, **kwargs)

    monkeypatch.setattr(organization_views, "create_workspace_membership", meanwhile)
    client = APIClient()
    client.force_authenticate(user=User.objects.get(pk=account.pk))

    response = client.post(
        "/accounts/organizations/new/", {"name": "My own"}, format="json"
    )
    thread.join(timeout=30)

    assert response.status_code == 201, response.data
    assert not results[0].is_error, results[0].content
    account = User.objects.get(pk=account.pk)
    own = Organization.objects.get(name="My own")
    assert account.is_active
    assert account.get_membership_level(here) is None
    assert account.get_membership_level(own) == Level.OWNER


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("tool", LEAVE)
def test_a_role_change_at_the_same_time_does_not_stop_it(
    tool_context, tool, monkeypatch
):
    here = tool_context.organization
    # Who acts comes first in id order.
    actor, account = (
        _account(here, id=uuid.UUID(int=number)) for number in (2**64, 2**127)
    )
    _membership(actor, here, role=OrganizationRoles.OWNER, level=Level.OWNER)
    _membership(account, here, **ACTIVE)
    target = {"user_id": str(account.pk)}
    thread, results = _in_thread(tool, target, _context(tool_context, actor))
    update_role = member_role_service.update_member_role

    def meanwhile(*args, **kwargs):
        # The role tool holds its first locks.
        thread.start()
        _wait_for_blocked(1)
        return update_role(*args, **kwargs)

    monkeypatch.setattr(member_role_service, "update_member_role", meanwhile)

    role = run_tool(
        "update_user_role",
        {**target, "level": "org", "new_role": "Admin"},
        _context(tool_context, actor),
    )
    thread.join(timeout=30)

    assert not role.is_error, role.content
    assert not results[0].is_error, results[0].content
    assert User.objects.get(pk=account.pk).get_membership_level(here) is None
