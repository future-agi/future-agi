"""Somebody who leaves an organization keeps their account while another one has them.

Who another organization has is the rule of ``User.get_membership_level``: an active
membership, or the organization link of an older account without any membership record.
"""

import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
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
    OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        **state,
    )


def _account(organization):
    return User.objects.create_user(
        email=f"leaves-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Leaves",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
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
