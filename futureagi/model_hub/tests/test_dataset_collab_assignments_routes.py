"""PG16 tests for mounted dataset assignment routes (DatasetAssignmentsView & Detail)."""

from __future__ import annotations

import uuid

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context


def _make_tenant(prefix: str):
    org = Organization.objects.create(name=f"{prefix} Org")
    owner = User.objects.create_user(
        email=f"{prefix.lower()}-owner-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Owner",
        organization=org,
    )
    assignee = User.objects.create_user(
        email=f"{prefix.lower()}-assignee-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Assignee",
        organization=org,
    )
    bystander = User.objects.create_user(
        email=f"{prefix.lower()}-bystander-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Bystander",
        organization=org,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix} Workspace",
        organization=org,
        is_default=True,
        created_by=owner,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=owner,
        organization=org,
        defaults={"level": Level.OWNER, "is_active": True},
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=assignee,
        organization=org,
        defaults={"level": Level.MEMBER, "is_active": True},
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=bystander,
        organization=org,
        defaults={"level": Level.MEMBER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=owner,
        workspace=workspace,
        defaults={"level": Level.WORKSPACE_ADMIN, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=assignee,
        workspace=workspace,
        defaults={"level": Level.VIEWER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=bystander,
        workspace=workspace,
        defaults={"level": Level.VIEWER, "is_active": True},
    )
    return org, workspace, owner, assignee, bystander


def _auth_client(user, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    set_workspace_context(workspace=workspace, organization=user.organization)
    return client


def _make_dataset_with_row(org, workspace, owner):
    set_workspace_context(workspace=workspace, organization=org)
    dataset = Dataset.objects.create(
        name=f"assign-ds-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=workspace,
        user=owner,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="prompt",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(row=row, column=col, value="hello")
    return dataset, row


@pytest.mark.django_db
def test_dataset_assignments_routes_list_create_patch_and_tenancy():
    org_a, ws_a, owner_a, assignee_a, bystander_a = _make_tenant("AssignA")
    org_b, ws_b, owner_b, _assignee_b, _bystander_b = _make_tenant("AssignB")
    dataset, row = _make_dataset_with_row(org_a, ws_a, owner_a)

    list_url = reverse("dataset-assignments", kwargs={"dataset_id": dataset.id})
    assert list_url == f"/model-hub/datasets/{dataset.id}/assignments/"

    owner_client = _auth_client(owner_a, ws_a)

    # 1. GET empty assignments list returns 200.
    empty_resp = owner_client.get(list_url)
    assert empty_resp.status_code == status.HTTP_200_OK
    assert empty_resp.json()["result"]["assignments"] == []

    # 2. POST creates row assignment -> 201.
    create_resp = owner_client.post(
        list_url,
        {
            "row_ids": [str(row.id)],
            "assignee_id": str(assignee_a.id),
            "note": "Please verify row output",
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    created_result = create_resp.json()["result"]
    assert created_result["created"] == 1
    assert len(created_result["assignments"]) == 1
    assignment_id = created_result["assignments"][0]["id"]

    detail_url = reverse(
        "dataset-assignment-detail",
        kwargs={"dataset_id": dataset.id, "assignment_id": assignment_id},
    )
    assert (
        detail_url == f"/model-hub/datasets/{dataset.id}/assignments/{assignment_id}/"
    )

    # 3. GET reflects the created open assignment.
    listed_resp = owner_client.get(list_url)
    assert listed_resp.status_code == status.HTTP_200_OK
    listed = listed_resp.json()["result"]
    assert len(listed["assignments"]) == 1
    assert listed["assignments"][0]["id"] == assignment_id
    assert listed["assignments"][0]["status"] == "open"

    # 4. Non-assignee viewer cannot patch status -> 403.
    bystander_client = _auth_client(bystander_a, ws_a)
    denied = bystander_client.patch(detail_url, {"status": "done"}, format="json")
    assert denied.status_code == status.HTTP_403_FORBIDDEN

    # 5. Assignee (even as workspace viewer) can mark own assignment done -> 200.
    assignee_client = _auth_client(assignee_a, ws_a)
    patched = assignee_client.patch(detail_url, {"status": "done"}, format="json")
    assert patched.status_code == status.HTTP_200_OK
    assert patched.json()["result"]["assignment"]["status"] == "done"

    # 6. Cross-organization tenant cannot access list or detail -> 404.
    other_org_client = _auth_client(owner_b, ws_b)
    assert other_org_client.get(list_url).status_code == status.HTTP_404_NOT_FOUND
    assert (
        other_org_client.patch(
            detail_url, {"status": "open"}, format="json"
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def _join(org, name, level, workspace=None, seat=None):
    user = User.objects.create_user(
        email=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=name,
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user, organization=org, defaults={"level": level, "is_active": True}
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user, workspace=workspace, defaults={"level": seat, "is_active": True}
        )
    return user


@pytest.fixture
def team(db):
    """One workspace with every kind of seat, and a colleague who works elsewhere."""
    org, workspace, owner, assignee, bystander = _make_tenant("People")
    dataset, row = _make_dataset_with_row(org, workspace, owner)
    people = {
        "owner": owner,
        "assignee": assignee,
        "bystander": bystander,
        # Organization admins open every workspace without a seat in it.
        "admin": _join(org, "Unseated Admin", Level.ADMIN),
        "member": _join(
            org, "Seated Member", Level.VIEWER, workspace, Level.WORKSPACE_MEMBER
        ),
        "viewer": _join(
            org, "Seated Viewer", Level.VIEWER, workspace, Level.WORKSPACE_VIEWER
        ),
    }
    elsewhere = _join(org, "Works Elsewhere", Level.MEMBER)
    assert all(user.can_access_workspace(workspace) for user in people.values())
    assert not elsewhere.can_access_workspace(workspace)
    assert not people["viewer"].can_write_to_workspace(workspace)
    return {
        "org": org,
        "workspace": workspace,
        "dataset": dataset,
        "row": row,
        "people": people,
        "elsewhere": elsewhere,
        "assignments": reverse(
            "dataset-assignments", kwargs={"dataset_id": dataset.id}
        ),
        "comments": reverse(
            "dataset-row-comments",
            kwargs={"dataset_id": dataset.id, "row_id": row.id},
        ),
    }


@pytest.mark.parametrize("role", ["owner", "admin", "member", "viewer"])
def test_assign_list_offers_the_people_of_this_workspace(team, role):
    client = _auth_client(team["people"][role], team["workspace"])

    response = client.get(team["assignments"])

    assert response.status_code == status.HTTP_200_OK
    members = response.json()["result"]["members"]
    assert {m["id"]: (m["name"], m["email"], m["can_view"]) for m in members} == {
        str(u.id): (u.name, u.email, True) for u in team["people"].values()
    }
    assert team["elsewhere"].email not in response.content.decode()


def test_assign_list_read_with_a_workspace_key_offers_the_same_people(team):
    key = OrgApiKey.no_workspace_objects.create(
        name="SDK",
        organization=team["org"],
        workspace=team["workspace"],
        user=team["people"]["owner"],
        type="user",
        enabled=True,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    response = client.get(team["assignments"])

    assert response.status_code == status.HTTP_200_OK
    assert {m["id"] for m in response.json()["result"]["members"]} == {
        str(u.id) for u in team["people"].values()
    }


@pytest.mark.parametrize("role", ["admin", "member"])
def test_admins_and_members_assign_rows_to_the_people_offered(team, role):
    client = _auth_client(team["people"][role], team["workspace"])
    offered = client.get(team["assignments"]).json()["result"]["members"]

    for person in offered:
        saved = client.post(
            team["assignments"],
            {"row_ids": [str(team["row"].id)], "assignee_id": person["id"]},
            format="json",
        )
        assert saved.status_code == status.HTTP_201_CREATED, saved.content

    refused = client.post(
        team["assignments"],
        {
            "row_ids": [str(team["row"].id)],
            "assignee_id": str(team["elsewhere"].id),
        },
        format="json",
    )
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert "can't view this dataset." in refused.content.decode()


def test_an_assigned_person_is_named_after_leaving_the_workspace(team):
    assignee = team["people"]["assignee"]
    client = _auth_client(team["people"]["owner"], team["workspace"])
    saved = client.post(
        team["assignments"],
        {"row_ids": [str(team["row"].id)], "assignee_id": str(assignee.id)},
        format="json",
    )
    assert saved.status_code == status.HTTP_201_CREATED
    WorkspaceMembership.no_workspace_objects.filter(
        user=assignee, workspace=team["workspace"]
    ).update(is_active=False)

    result = client.get(team["assignments"]).json()["result"]

    assert str(assignee.id) not in {m["id"] for m in result["members"]}
    named = {"id": str(assignee.id), "name": assignee.name}
    assert [a["assignee"] for a in result["assignments"]] == [named]
    assert result["people"] == [{**named, "open": 1, "rows": 1}]


def test_row_comments_answer_access_for_workspace_people_and_those_mentioned(team):
    client = _auth_client(team["people"]["owner"], team["workspace"])
    here = {str(u.id): True for u in team["people"].values()}
    another = _join(team["org"], "Also Elsewhere", Level.MEMBER)

    assert client.get(team["comments"]).json()["result"]["access"] == here

    # The composer says so when somebody already mentioned can't open the dataset.
    elsewhere = team["elsewhere"]
    posted = client.post(
        team["comments"],
        {"body": f"@[{elsewhere.name}](user:{elsewhere.id}) please look"},
        format="json",
    )
    assert posted.status_code == status.HTTP_201_CREATED
    assert posted.json()["result"]["mentions"] == [
        {"id": str(elsewhere.id), "name": elsewhere.name, "can_view": False}
    ]
    viewer = _auth_client(team["people"]["viewer"], team["workspace"])
    access = viewer.get(team["comments"]).json()["result"]["access"]
    assert access == {**here, str(elsewhere.id): False}
    assert str(another.id) not in access


def test_unassigned_rows_are_counted_and_listed_without_walking_the_dataset(team):
    """Every read counts them. Walking 100,000 rows for that took 0.7 to 2.3 s;
    counting them takes 0.2 s in as many queries."""
    client = _auth_client(team["people"]["owner"], team["workspace"])
    rows = [team["row"]]
    rows += [Row(dataset=team["dataset"], order=n) for n in range(1, 600)]
    Row._base_manager.bulk_create(rows[1:])
    taken = [rows[0], rows[2]]
    saved = client.post(
        team["assignments"],
        {
            "row_ids": [str(row.pk) for row in taken],
            "assignee_id": str(team["people"]["assignee"].pk),
        },
        format="json",
    )
    assert saved.status_code == status.HTTP_201_CREATED, saved.content

    for who, listed in {
        # As many as one assignment takes, in the grid's order.
        "nobody": [rows[1], *rows[3:502]],
        "me": [],
        "anyone": taken,
    }.items():
        response = client.get(team["assignments"], {"assignee": who})
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["counts"]["unassigned"] == len(rows) - len(taken)
        assert result["limits"]["max_rows"] == 500
        assert result["row_ids"] == [str(row.pk) for row in listed]
