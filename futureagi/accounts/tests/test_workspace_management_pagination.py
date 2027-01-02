"""Pagination clamping tests for ManageTeamView (GET /accounts/team/users/)."""

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

SMALL_CAP = 20


def _seed_team_members(organization: Organization, count: int) -> None:
    users = [
        User(
            email=f"member-{i:04d}@team-page-cap.example.com",
            name=f"Member {i:04d}",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        for i in range(count)
    ]
    created = User.objects.bulk_create(users)
    OrganizationMembership.no_workspace_objects.bulk_create(
        [
            OrganizationMembership(
                user=member,
                organization=organization,
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=True,
            )
            for member in created
        ]
    )


def _seed_other_org_user() -> User:
    other_org = Organization.objects.create(name="Isolated Other Org")
    return User.objects.create_user(
        email="outsider@other-org.example.com",
        password="testpassword123",
        name="Outsider User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )


@pytest.mark.django_db
class TestManageTeamPaginationClamping:
    """Verify page_size and page clamping on GET /accounts/team/users/."""

    def test_clamps_oversized_page_size_and_isolates_tenant(
        self, auth_client, organization, monkeypatch
    ):
        monkeypatch.setattr("common.utils.page_limits.API_MAX_PAGE_SIZE", SMALL_CAP)
        _seed_team_members(organization, SMALL_CAP + 5)
        outsider = _seed_other_org_user()

        response = auth_client.get(
            "/accounts/team/users/",
            {"page": 1, "page_size": SMALL_CAP + 500},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total"] == SMALL_CAP + 6
        assert len(result["results"]) == SMALL_CAP
        returned_emails = {row["email"] for row in result["results"]}
        assert outsider.email not in returned_emails

    @pytest.mark.parametrize(
        ("params", "expected_len"),
        [
            ({}, 10),
            ({"page": 1, "page_size": 5}, 5),
            ({"page": 2, "page_size": 5}, 5),
            ({"page": 1, "page_size": 0}, 10),
            ({"page": 1, "page_size": -5}, 10),
            ({"page": 1, "page_size": "not-a-number"}, 10),
            ({"page": 0, "page_size": 5}, 5),
            ({"page": -3, "page_size": 5}, 5),
            ({"page": "abc", "page_size": 5}, 5),
        ],
    )
    def test_handles_default_normal_non_positive_and_non_numeric_params(
        self, auth_client, organization, params, expected_len
    ):
        _seed_team_members(organization, 12)
        outsider = _seed_other_org_user()

        response = auth_client.get("/accounts/team/users/", params)

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total"] == 13
        assert len(result["results"]) == expected_len
        returned_emails = {row["email"] for row in result["results"]}
        assert outsider.email not in returned_emails
