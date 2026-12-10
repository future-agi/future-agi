"""GET /accounts/workspaces/<id>/members/ lists only people still in the
organization.

A seat left behind by someone whose organization membership was deactivated or
deleted is neither listed nor found by member_id, the same rule as the
/accounts/workspace/<id>/members/ list. A missing member answers exactly like an
id that was never in the workspace.
"""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

NOT_FOUND_TEXT = "User not found in workspace"

REMOVALS = [
    pytest.param({"is_active": False}, id="deactivated"),
    pytest.param({"deleted": True}, id="deleted"),
]


def _list_url(workspace):
    return f"/accounts/workspaces/{workspace.id}/members/"


def _detail_url(workspace, member_id):
    return f"/accounts/workspaces/{workspace.id}/members/{member_id}/"


def _account(organization, email):
    return User.objects.create_user(
        email=email,
        password="pass123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )


def _org_membership(user, organization):
    return OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )


def _seat(workspace, user, org_membership=None):
    return WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=user,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_membership,
        is_active=True,
    )


def _member(organization, workspace, email):
    user = _account(organization, email)
    om = _org_membership(user, organization)
    _seat(workspace, user, om)
    return user, om


def _remove(om, change):
    OrganizationMembership.no_workspace_objects.filter(pk=om.pk).update(**change)


def _listed_emails(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return {member["email"] for member in response.json()["result"]["members"]}


def _found_emails(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return [member["email"] for member in response.json()["result"]["members"]]


def _assert_not_found(response):
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert NOT_FOUND_TEXT in response.content.decode()


@pytest.mark.parametrize("change", REMOVALS)
def test_removed_member_seat_is_not_listed(
    auth_client, organization, workspace, change
):
    _member(organization, workspace, "stays@futureagi.com")
    _, om = _member(organization, workspace, "removed@futureagi.com")
    _remove(om, change)

    emails = _listed_emails(auth_client.get(_list_url(workspace)))

    assert "stays@futureagi.com" in emails
    assert "removed@futureagi.com" not in emails


@pytest.mark.parametrize("change", REMOVALS)
def test_removed_member_is_not_found_by_member_id(
    auth_client, organization, workspace, change
):
    removed, om = _member(organization, workspace, "removed@futureagi.com")
    _remove(om, change)

    _assert_not_found(auth_client.get(_detail_url(workspace, removed.id)))


def test_removed_member_with_unlinked_seat_is_neither_listed_nor_found(
    auth_client, organization, workspace
):
    # The seat never pointed at a membership and the only row is inactive, so
    # the legacy account fallback does not apply either.
    removed = _account(organization, "unlinked@futureagi.com")
    om = _org_membership(removed, organization)
    _seat(workspace, removed)
    _remove(om, {"is_active": False})

    emails = _listed_emails(auth_client.get(_list_url(workspace)))

    assert "unlinked@futureagi.com" not in emails
    _assert_not_found(auth_client.get(_detail_url(workspace, removed.id)))


def test_seat_linked_to_another_organization_is_neither_listed_nor_found(
    auth_client, organization, workspace
):
    other_org = Organization.objects.create(name="Other Organization")
    outsider = _account(other_org, "outsider@futureagi.com")
    _seat(workspace, outsider, _org_membership(outsider, other_org))

    emails = _listed_emails(auth_client.get(_list_url(workspace)))

    assert "outsider@futureagi.com" not in emails
    _assert_not_found(auth_client.get(_detail_url(workspace, outsider.id)))


def test_removed_member_answers_like_an_unknown_id(
    auth_client, organization, workspace
):
    removed, om = _member(organization, workspace, "removed@futureagi.com")
    _remove(om, {"is_active": False})

    for_removed = auth_client.get(_detail_url(workspace, removed.id))
    for_unknown = auth_client.get(_detail_url(workspace, uuid.uuid4()))

    _assert_not_found(for_removed)
    assert for_unknown.status_code == status.HTTP_404_NOT_FOUND
    assert for_removed.json() == for_unknown.json()


def test_active_member_is_still_listed_and_found(auth_client, organization, workspace):
    member, _ = _member(organization, workspace, "active@futureagi.com")

    emails = _listed_emails(auth_client.get(_list_url(workspace)))
    found = _found_emails(auth_client.get(_detail_url(workspace, member.id)))

    assert "active@futureagi.com" in emails
    assert found == ["active@futureagi.com"]


def test_legacy_account_without_membership_row_is_still_listed_and_found(
    auth_client, organization, workspace
):
    legacy = _account(organization, "legacy@futureagi.com")
    _seat(workspace, legacy)
    assert not OrganizationMembership._base_manager.filter(user=legacy).exists()

    emails = _listed_emails(auth_client.get(_list_url(workspace)))
    found = _found_emails(auth_client.get(_detail_url(workspace, legacy.id)))

    assert "legacy@futureagi.com" in emails
    assert found == ["legacy@futureagi.com"]


def test_member_added_back_is_still_listed_and_found(
    auth_client, organization, workspace
):
    # The seat still points at the deleted membership; the new one keeps it.
    member, old_om = _member(organization, workspace, "readded@futureagi.com")
    _remove(old_om, {"deleted": True})
    _org_membership(member, organization)

    emails = _listed_emails(auth_client.get(_list_url(workspace)))
    found = _found_emails(auth_client.get(_detail_url(workspace, member.id)))

    assert "readded@futureagi.com" in emails
    assert found == ["readded@futureagi.com"]
