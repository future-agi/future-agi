"""The sharing forms' access and workspace-policy wire contracts."""

import uuid

import pytest
from django.apps import apps

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.develop_dataset import Dataset
from tfc.constants.levels import Level

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Shared examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


@pytest.fixture
def member(organization, workspace):
    person = User.objects.create_user(
        email=f"member-{uuid.uuid4()}@example.test",
        name="Workspace member",
        organization=organization,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={"level": Level.MEMBER, "role": "Member", "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=person,
        workspace=workspace,
        defaults={
            "level": Level.WORKSPACE_MEMBER,
            "role": "workspace_member",
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return person


def access_url(dataset):
    return f"/model-hub/datasets/{dataset.pk}/access/"


def policy_url(workspace):
    return f"/model-hub/workspaces/{workspace.pk}/sharing-policy/"


def put_access(client, dataset, **data):
    return client.put(access_url(dataset), data, format="json")


def record(dataset):
    return apps.get_model("model_hub", "DatasetAccessRecord").objects.get(
        dataset=dataset
    )


def demote(user, organization, workspace):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=Level.VIEWER, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(level=Level.WORKSPACE_VIEWER, role="workspace_viewer")


def test_access_read_has_exact_form_fields(auth_client, dataset, workspace, user):
    response = auth_client.get(access_url(dataset))
    assert response.status_code == 200
    body = response.json()
    levels = [
        {
            "key": "edit_run",
            "label": "Edit and run",
            "perms": ["view", "download", "edit", "run"],
        },
        {"key": "edit", "label": "Edit", "perms": ["view", "download", "edit"]},
        {
            "key": "view_download",
            "label": "View and download",
            "perms": ["view", "download"],
        },
        {"key": "view", "label": "View", "perms": ["view"]},
        {"key": "none", "label": "No access", "perms": []},
    ]
    assert body == {
        "dataset_id": str(dataset.pk),
        "dataset_name": "Shared examples",
        "workspace": {"id": str(workspace.pk), "name": workspace.name},
        "workspace_level": "edit_run",
        "levels": levels,
        "grant_levels": [
            {
                "key": "manage",
                "label": "Manage",
                "perms": ["view", "download", "edit", "run", "manage"],
            },
            *levels,
        ],
        "grants": [],
        "requests": [],
        "ask": [],
        "can_manage": True,
        "me": {
            "user_id": str(user.pk),
            "name": user.name,
            "role": "admin",
            "level": "edit_run",
            "via": "admin",
            "requestable": [],
            "perms": dict.fromkeys(["view", "download", "edit", "run", "manage"], True),
        },
    }


def test_workspace_member_keeps_default_access_until_explicitly_restricted(
    auth_client,
    dataset,
    member,
    user,
):
    records = apps.get_model("model_hub", "DatasetAccessRecord").objects
    versions = apps.get_model("model_hub", "DatasetVersion").no_workspace_objects
    assert records.filter(dataset=dataset).exists() is False
    auth_client.force_authenticate(user=member)
    response = auth_client.get(access_url(dataset))
    assert response.status_code == 200
    assert response.json()["me"] == {
        "user_id": str(member.pk),
        "name": member.name,
        "role": "member",
        "level": "edit_run",
        "via": "workspace",
        "requestable": [],
        "perms": {
            "view": True,
            "download": True,
            "edit": True,
            "run": True,
            "manage": False,
        },
    }
    version_id = save_version(auth_client, dataset, "Workspace member example")
    assert records.filter(dataset=dataset).exists() is False
    auth_client.force_authenticate(user=user)
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    auth_client.force_authenticate(user=member)
    refused = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": []},
        format="json",
    )
    assert refused.status_code == 403
    assert refused.json()["missing_permission"] == "edit"
    assert [
        str(pk)
        for pk in versions.filter(dataset=dataset).values_list(
            "pk",
            flat=True,
        )
    ] == [version_id]


@pytest.mark.parametrize("viewer", [False, True])
def test_assignment_status_preserves_assignee_access_without_dataset_edit(
    auth_client,
    dataset,
    member,
    user,
    workspace,
    organization,
    viewer,
):
    rows = apps.get_model("model_hub", "Row").no_workspace_objects
    assignments = apps.get_model("model_hub", "DatasetCollabAssignment").objects
    root = f"/model-hub/datasets/{dataset.pk}/assignments/"
    identities = []
    for order, assignee in enumerate((member, user)):
        row = rows.create(dataset=dataset, order=order)
        response = auth_client.post(
            root,
            {
                "row_ids": [str(row.pk)],
                "assignee_id": str(assignee.pk),
            },
            format="json",
        )
        assert response.status_code == 201
        identities.append(response.json()["result"]["assignments"][0]["id"])
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    if viewer:
        demote(member, organization, workspace)
    auth_client.force_authenticate(user=member)
    listed = auth_client.get(root)
    assert listed.status_code == 200
    assert listed.json()["result"]["me"]["perms"] == {"view": True, "edit": False}
    mine, other = identities
    changed = auth_client.patch(
        f"{root}{mine}/",
        {"status": "done"},
        format="json",
    )
    assert changed.status_code == 200
    assert changed.json()["result"]["assignment"]["done_by"] == {
        "id": str(member.pk),
        "name": member.name,
    }
    refused = auth_client.patch(
        f"{root}{mine}/",
        {"due_at": None},
        format="json",
    )
    assert refused.status_code == 403
    assert refused.json()["result"] == (
        "You need edit access to this dataset to change assignments."
    )
    refused = auth_client.patch(
        f"{root}{other}/",
        {"status": "done"},
        format="json",
    )
    assert refused.status_code == 403
    assert refused.json()["result"] == (
        "Only the assignee or an editor can mark this done."
    )
    assert assignments.get(pk=mine).status == "done"
    assert assignments.get(pk=mine).due_at is None
    assert assignments.get(pk=other).status == "open"


def test_access_update_persists_and_removing_grant_restores_workspace(
    auth_client,
    dataset,
    member,
    user,
):
    response = put_access(
        auth_client,
        dataset,
        workspace_level="view",
        grants=[{"user_id": str(member.pk), "level": "edit"}],
    )
    assert response.status_code == 200
    body = response.json()
    grant = body["grants"][0]
    assert grant == {
        "user": {"id": str(member.pk), "name": member.name, "email": member.email},
        "level": "edit",
        "granted_by": {"id": str(user.pk), "name": user.name},
        "granted_at": record(dataset).grants[0]["granted_at"],
    }
    assert record(dataset).workspace_level == "view"
    assert auth_client.get(access_url(dataset)).json() == body
    auth_client.force_authenticate(user=member)
    mine = auth_client.get(access_url(dataset)).json()["me"]
    assert (mine["level"], mine["via"], mine["requestable"]) == (
        "edit",
        "grant",
        ["run"],
    )
    auth_client.force_authenticate(user=user)
    assert (
        put_access(
            auth_client,
            dataset,
            grants=[{"user_id": str(member.pk), "level": None}],
        ).status_code
        == 200
    )
    assert record(dataset).grants == []
    auth_client.force_authenticate(user=member)
    assert auth_client.get(access_url(dataset)).json()["me"]["level"] == "view"


def test_request_is_idempotent_private_and_resolved_by_grant(
    auth_client,
    dataset,
    member,
    user,
):
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    auth_client.force_authenticate(user=member)
    first = auth_client.post(access_url(dataset), {"request": "edit"}, format="json")
    assert first.status_code == 201
    pending = record(dataset).requests[0]
    assert first.json() == {"requested": True, "request_id": pending["id"]}
    again = auth_client.post(access_url(dataset), {"request": "edit"}, format="json")
    assert again.status_code == 200
    assert again.json() == first.json()
    assert len(record(dataset).requests) == 1
    assert auth_client.get(access_url(dataset)).json()["requests"] == [
        {key: pending[key] for key in ("id", "user", "perm", "at")}
    ]
    auth_client.force_authenticate(user=user)
    assert (
        put_access(
            auth_client,
            dataset,
            grants=[{"user_id": str(member.pk), "level": "edit"}],
        ).json()["requests"]
        == []
    )
    assert record(dataset).requests[0]["status"] == "granted"
    auth_client.force_authenticate(user=member)
    refusal = auth_client.post(access_url(dataset), {"request": "edit"}, format="json")
    assert refusal.status_code == 409
    assert refusal.json()["error"] == "You already have edit access to this dataset."


def test_dismissing_request_does_not_grant_permission(
    auth_client,
    dataset,
    member,
    user,
):
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    auth_client.force_authenticate(user=member)
    request_id = auth_client.post(
        access_url(dataset), {"request": "run"}, format="json"
    ).json()["request_id"]
    auth_client.force_authenticate(user=user)
    response = put_access(auth_client, dataset, dismiss_requests=[request_id])
    assert response.status_code == 200
    assert response.json()["requests"] == []
    assert record(dataset).requests[0]["status"] == "dismissed"
    assert record(dataset).grants == []


@pytest.mark.parametrize("method", ["get", "put", "post"])
@pytest.mark.parametrize("hidden_by", ["organization", "workspace", "deleted"])
def test_other_tenant_dataset_is_not_found(
    auth_client,
    dataset,
    workspace,
    user,
    method,
    hidden_by,
):
    if hidden_by == "organization":
        change = {"organization": Organization.objects.create(name="Other tenant")}
    elif hidden_by == "workspace":
        change = {
            "workspace": Workspace.no_workspace_objects.create(
                name="Other workspace",
                organization=user.organization,
                created_by=user,
            )
        }
    else:
        change = {"deleted": True}
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(**change)
    data = {"request": "edit"} if method == "post" else {}
    response = getattr(auth_client, method)(access_url(dataset), data, format="json")
    assert response.status_code == 404
    assert response.json() == {
        "status": False,
        "error": "Dataset not found",
        "result": "Dataset not found",
    }


def test_viewer_cannot_manage_but_can_request_download(
    auth_client,
    dataset,
    organization,
    workspace,
    user,
):
    demote(user, organization, workspace)
    read = auth_client.get(access_url(dataset))
    assert read.status_code == 200
    assert read.json()["me"]["requestable"] == ["download"]
    refused = put_access(auth_client, dataset, workspace_level="none")
    assert refused.status_code == 403
    assert refused.json()["error"] == "You need manage access to this dataset."
    policy = auth_client.put(
        policy_url(workspace), {"public_links": True}, format="json"
    )
    assert policy.status_code == 403
    assert policy.json()["error"] == (
        "Only workspace admins can change the sharing policy."
    )
    asked = auth_client.post(
        access_url(dataset), {"request": "download"}, format="json"
    )
    assert asked.status_code == 201
    too_high = auth_client.post(access_url(dataset), {"request": "edit"}, format="json")
    assert too_high.status_code == 400
    assert too_high.json()["error"] == (
        "Workspace viewers can view and download at most. "
        "Ask a workspace admin to make you a member."
    )


@pytest.mark.parametrize(
    "data, message",
    [
        (
            {"workspace_level": "manage"},
            "Choose one of: Edit and run, Edit, View and download, View, No access.",
        ),
        (
            {"grants": [{"user_id": str(uuid.uuid4()), "level": "view"}]},
            "Only members of this workspace can be given access.",
        ),
    ],
)
def test_access_validation_is_atomic(auth_client, dataset, data, message):
    response = put_access(auth_client, dataset, **data)
    assert response.status_code == 400
    assert response.json()["error"] == message
    assert auth_client.get(access_url(dataset)).json()["workspace_level"] == "edit_run"
    assert auth_client.get(access_url(dataset)).json()["grants"] == []


def test_foreign_member_and_invalid_grant_cannot_change_access(
    auth_client,
    dataset,
    member,
    workspace,
):
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(is_active=False)
    response = put_access(
        auth_client,
        dataset,
        workspace_level="none",
        grants=[{"user_id": str(member.pk), "level": "view"}],
    )
    assert response.status_code == 400
    assert response.json()["error"] == (
        "Only members of this workspace can be given access."
    )
    assert auth_client.get(access_url(dataset)).json()["workspace_level"] == "edit_run"


def test_unknown_fields_and_invalid_requests_are_refused(
    auth_client,
    dataset,
    workspace,
):
    assert put_access(auth_client, dataset, can_manage=True).status_code == 400
    invalid = auth_client.post(
        access_url(dataset), {"request": "manage"}, format="json"
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"] == "Ask for one of: view, download, edit, run."
    assert (
        auth_client.put(
            policy_url(workspace), {"can_edit": True}, format="json"
        ).status_code
        == 400
    )


def test_policy_default_update_and_readback(auth_client, workspace, user):
    response = auth_client.get(policy_url(workspace))
    assert response.status_code == 200
    assert response.json() == {
        "workspace_id": str(workspace.pk),
        "workspace_name": workspace.name,
        "public_links": False,
        "max_days": 30,
        "max_days_limit": 30,
        "expiry_choices": [1, 7, 30],
        "default_expiry_days": 7,
        "active_links": 0,
        "can_edit": True,
        "updated_by": None,
        "updated_at": None,
    }
    updated = auth_client.put(
        policy_url(workspace), {"public_links": True, "max_days": 3}, format="json"
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["public_links"] is True
    assert body["expiry_choices"] == [1, 3]
    assert body["default_expiry_days"] == 3
    assert body["updated_by"] == {"id": str(user.pk), "name": user.name}
    assert body["updated_at"] is not None
    assert auth_client.get(policy_url(workspace)).json() == body
    assert auth_client.put(policy_url(workspace), {}, format="json").json() == body


@pytest.mark.parametrize(
    "data, message",
    [
        ({"max_days": 0}, "Links can last 1 to 30 days."),
        ({"max_days": 31}, "Links can last 1 to 30 days."),
        ({"max_days": 1.5}, "Links can last 1 to 30 days."),
        ({"public_links": "true"}, "public_links is true or false."),
    ],
)
def test_policy_validation_refuses_without_mutation(
    auth_client,
    workspace,
    data,
    message,
):
    response = auth_client.put(policy_url(workspace), data, format="json")
    assert response.status_code == 400
    assert response.json()["error"] == message
    assert auth_client.get(policy_url(workspace)).json()["max_days"] == 30
    assert auth_client.get(policy_url(workspace)).json()["public_links"] is False


@pytest.mark.parametrize("method", ["get", "put"])
def test_policy_of_another_workspace_is_not_found(auth_client, workspace, user, method):
    other = Workspace.no_workspace_objects.create(
        name="Other workspace",
        organization=workspace.organization,
        created_by=user,
    )
    response = getattr(auth_client, method)(policy_url(other), {}, format="json")
    assert response.status_code == 404
    assert response.json()["error"] == "Workspace not found"


def test_non_admin_policy_hides_active_link_count(auth_client, workspace, member):
    auth_client.force_authenticate(user=member)
    response = auth_client.get(policy_url(workspace))
    assert response.status_code == 200
    assert response.json()["can_edit"] is False
    assert "active_links" not in response.json()
    assert (
        auth_client.put(
            policy_url(workspace), {"max_days": 5}, format="json"
        ).status_code
        == 403
    )


def test_grant_validation_after_valid_entry_preserves_all_state(
    auth_client,
    dataset,
    member,
):
    response = put_access(
        auth_client,
        dataset,
        workspace_level="view",
        grants=[
            {"user_id": str(member.pk), "level": "view"},
            {"user_id": str(member.pk), "level": "invalid"},
        ],
    )
    assert response.status_code == 400
    assert response.json()["error"] == (
        "Choose one of: Manage, Edit and run, Edit, View and download, View, No access."
    )
    body = auth_client.get(access_url(dataset)).json()
    assert body["workspace_level"] == "edit_run"
    assert body["grants"] == []
    assert (
        put_access(
            auth_client,
            dataset,
            grants=[{"user_id": str(member.pk), "level": "view", "granted_by": "self"}],
        ).json()["error"]
        == "Unknown field."
    )


def test_manage_grant_never_bypasses_viewer_ceiling(
    auth_client,
    dataset,
    member,
    organization,
    workspace,
    user,
):
    assert (
        put_access(
            auth_client,
            dataset,
            grants=[{"user_id": str(member.pk), "level": "manage"}],
        ).status_code
        == 200
    )
    auth_client.force_authenticate(user=member)
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    assert auth_client.get(access_url(dataset)).json()["can_manage"] is True
    demote(member, organization, workspace)
    view = auth_client.get(access_url(dataset)).json()
    assert view["me"]["level"] == "view_download"
    assert view["me"]["via"] == "ceiling"
    assert view["can_manage"] is False
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 403
    assert record(dataset).workspace_level == "view"


def test_non_manager_cannot_see_other_members_requests(
    auth_client,
    dataset,
    member,
    user,
    workspace,
    organization,
):
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    auth_client.force_authenticate(user=member)
    assert (
        auth_client.post(
            access_url(dataset), {"request": "edit"}, format="json"
        ).status_code
        == 201
    )
    auth_client.force_authenticate(user=user)
    demote(user, organization, workspace)
    assert auth_client.get(access_url(dataset)).json()["requests"] == []


def test_no_access_read_refuses_but_self_service_request_remains_available(
    auth_client,
    dataset,
    member,
    user,
):
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    auth_client.force_authenticate(user=member)
    refused = auth_client.get(access_url(dataset))
    assert refused.status_code == 403
    assert refused.json()["missing_permission"] == "view"
    assert refused.json()["requested"] is False
    assert (
        auth_client.post(
            access_url(dataset), {"request": "view"}, format="json"
        ).status_code
        == 201
    )
    assert auth_client.get(access_url(dataset)).json()["requested"] is True


def test_policy_counts_only_live_dataset_links_under_its_maximum(
    auth_client,
    dataset,
    workspace,
    user,
):
    from datetime import timedelta

    from django.utils import timezone

    from tracer.models.shared_link import SharedLink

    now = timezone.now()
    common = {
        "organization": workspace.organization,
        "workspace": workspace,
        "created_by": user,
        "resource_id": str(dataset.pk),
        "resource_type": "dataset",
        "access_type": "public",
    }
    live = SharedLink.no_workspace_objects.create(
        **common,
        expires_at=now + timedelta(days=20),
    )
    old = SharedLink.no_workspace_objects.create(
        **common,
        expires_at=now + timedelta(days=20),
    )
    SharedLink.no_workspace_objects.filter(pk=old.pk).update(
        created_at=now - timedelta(days=10),
    )
    SharedLink.no_workspace_objects.create(
        **common,
        expires_at=now - timedelta(days=1),
    )
    SharedLink.no_workspace_objects.create(
        **common,
        expires_at=now + timedelta(days=1),
        is_active=False,
    )
    SharedLink.no_workspace_objects.create(
        **{**common, "resource_type": "trace"},
        expires_at=now + timedelta(days=1),
    )
    assert auth_client.get(policy_url(workspace)).json()["active_links"] == 2
    response = auth_client.put(policy_url(workspace), {"max_days": 3}, format="json")
    assert response.status_code == 200
    assert response.json()["active_links"] == 1
    SharedLink.no_workspace_objects.filter(pk=live.pk).update(deleted=True)
    assert auth_client.get(policy_url(workspace)).json()["active_links"] == 0


@pytest.mark.parametrize("method", ["get", "put", "post"])
def test_legacy_dataset_uses_only_default_workspace(
    auth_client,
    dataset,
    workspace,
    user,
    member,
    method,
):
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(workspace=None)
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    data = {"request": "edit"} if method == "post" else {}
    if method == "post":
        auth_client.force_authenticate(user=member)
    response = getattr(auth_client, method)(access_url(dataset), data, format="json")
    assert response.status_code == (201 if method == "post" else 200)
    if method != "post":
        assert response.json()["workspace"]["id"] == str(workspace.pk)
    other = Workspace.no_workspace_objects.create(
        name="Non-default",
        organization=workspace.organization,
        created_by=user,
    )
    auth_client.force_authenticate(user=user)
    auth_client.set_workspace(other)
    response = getattr(auth_client, method)(access_url(dataset), data, format="json")
    assert response.status_code == 404
    assert response.json()["error"] == "Dataset not found"


def test_viewer_requests_through_real_bearer_authentication(
    auth_client,
    dataset,
    member,
    organization,
    workspace,
):
    from django.urls import resolve
    from django.utils import timezone
    from rest_framework.test import APIRequestFactory

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import AuthToken, AuthTokenType
    from tfc.middleware.workspace_context import clear_workspace_context

    demote(member, organization, workspace)
    token = AuthToken.objects.create(
        user=member,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    bearer = generate_encrypted_message(
        {
            "user_id": str(member.pk),
            "id": str(token.pk),
        }
    )
    auth_client.stop_workspace_injection()

    def send(method, body, workspace_id=workspace.pk):
        clear_workspace_context()
        request = getattr(APIRequestFactory(), method)(
            access_url(dataset),
            body,
            format="json",
            HTTP_HOST="localhost",
            HTTP_AUTHORIZATION=f"Bearer {bearer}",
            HTTP_X_WORKSPACE_ID=str(workspace_id),
            HTTP_X_ORGANIZATION_ID=str(organization.pk),
        )
        match = resolve(access_url(dataset))
        request.resolver_match = match
        try:
            return match.func(request, *match.args, **match.kwargs)
        finally:
            clear_workspace_context()

    first = send("post", {"request": "download"})
    assert first.status_code == 201
    again = send("post", {"request": "download"})
    assert again.status_code == 200
    assert again.data == first.data
    assert len(record(dataset).requests) == 1
    assert send("put", {"workspace_level": "none"}).status_code == 403
    assert send("post", {"request": "download"}, uuid.uuid4()).status_code == 403


@pytest.mark.parametrize(
    "level, permission, route, method, body",
    [
        ("none", "view", "get-dataset-table", "get", {}),
        ("view", "download", "download_dataset", "get", {}),
        ("view", "edit", "add_empty_rows", "post", {"number_of_rows": 1}),
        ("edit", "run", "start_evals_process", "post", {}),
    ],
)
def test_saved_access_protects_existing_dataset_operations(
    auth_client,
    dataset,
    member,
    level,
    permission,
    route,
    method,
    body,
):
    assert put_access(auth_client, dataset, workspace_level=level).status_code == 200
    auth_client.force_authenticate(user=member)
    response = getattr(auth_client, method)(
        f"/model-hub/develops/{dataset.pk}/{route}/",
        body,
        format="json",
    )
    assert response.status_code == 403
    assert response.json()["missing_permission"] == permission


def test_saved_access_filters_lists_and_refuses_bulk_deletion(
    auth_client,
    dataset,
    member,
):
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    auth_client.force_authenticate(user=member)
    for route in ("get-datasets", "get-datasets-names"):
        response = auth_client.get(f"/model-hub/develops/{route}/")
        assert response.status_code == 200
        assert str(dataset.pk) not in str(response.json())
    response = auth_client.delete(
        "/model-hub/develops/delete_dataset/",
        {"dataset_ids": [str(dataset.pk)]},
        format="json",
    )
    assert response.status_code == 403
    assert response.json()["missing_permission"] == "view"
    assert Dataset.no_workspace_objects.filter(pk=dataset.pk).exists()


def test_mutations_audit_and_notify_once_after_commit(
    auth_client,
    dataset,
    member,
    user,
    workspace,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from unittest.mock import Mock

    from accounts.models.audit_log import AuditLog

    deliver = Mock()
    monkeypatch.setattr("tfc.utils.email.email_helper", deliver)
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    auth_client.force_authenticate(user=member)
    with django_capture_on_commit_callbacks(execute=True):
        first = auth_client.post(
            access_url(dataset),
            {"request": "edit"},
            format="json",
        )
        assert first.status_code == 201
        assert deliver.call_count == 0
        again = auth_client.post(
            access_url(dataset),
            {"request": "edit"},
            format="json",
        )
        assert again.status_code == 200
    assert deliver.call_count == 1
    assert deliver.call_args.args[3] == [user.email]
    event = AuditLog.no_workspace_objects.get(action="dataset.access_requested")
    assert event.organization_id == workspace.organization_id
    assert event.actor_id == member.pk
    assert event.target_id == dataset.pk
    assert event.metadata["workspace_id"] == str(workspace.pk)
    assert event.changes["request_id"] == first.json()["request_id"]
    assert (
        AuditLog.no_workspace_objects.filter(
            action="dataset.access_changed",
            actor=user,
            target_id=dataset.pk,
        ).count()
        == 1
    )
    auth_client.force_authenticate(user=user)
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    event = AuditLog.no_workspace_objects.get(action="workspace.sharing_policy_changed")
    assert event.target_id == workspace.pk
    assert event.actor_id == user.pk
    assert event.changes["after"]["public_links"] is True


def test_indirect_cell_read_respects_saved_dataset_access(auth_client, dataset, member):
    from model_hub.models.develop_dataset import Cell, Column, Row

    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    column = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Input",
        data_type="text",
        source="run_prompt",
    )
    cell = Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=column,
        value="Private example",
    )
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    auth_client.force_authenticate(user=member)
    response = auth_client.post(
        "/model-hub/develops/get-cell-data/",
        {"row_ids": [str(cell.row_id)], "column_ids": [str(cell.column_id)]},
        format="json",
    )
    assert response.status_code == 403
    assert response.json()["missing_permission"] == "view"


@pytest.mark.parametrize("viewer", [False, True])
def test_expression_preview_needs_view_but_persistence_still_needs_edit(
    auth_client,
    dataset,
    member,
    user,
    workspace,
    organization,
    viewer,
):
    rows = apps.get_model("model_hub", "Row").no_workspace_objects
    columns = apps.get_model("model_hub", "Column").no_workspace_objects
    cells = apps.get_model("model_hub", "Cell").no_workspace_objects
    row = rows.create(dataset=dataset, order=0)
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    if viewer:
        demote(member, organization, workspace)
    auth_client.force_authenticate(user=member)
    url = f"/model-hub/develops/{dataset.pk}/add_expression_column/"
    body = {"new_column_name": "Preview", "expr": "1 + 2"}
    preview = auth_client.post(url, {**body, "dry_run": True}, format="json")
    assert preview.status_code == 200
    assert preview.json() == {
        "status": True,
        "result": {
            "data_type": "integer",
            "preview_results": [
                {
                    "row_id": str(row.pk),
                    "row_number": 1,
                    "output": "3",
                    "status": "pass",
                    "error": None,
                }
            ],
        },
    }
    for extra in ({}, {"dry_run": False}, {"dry_run": "false"}):
        refused = auth_client.post(url, {**body, **extra}, format="json")
        assert refused.status_code == 403
    assert columns.filter(dataset=dataset).count() == 0
    assert cells.filter(dataset=dataset).count() == 0
    auth_client.force_authenticate(user=user)
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    auth_client.force_authenticate(user=member)
    hidden = auth_client.post(url, {**body, "dry_run": True}, format="json")
    assert hidden.status_code == 403
    assert hidden.json()["missing_permission"] == "view"
    assert columns.filter(dataset=dataset).count() == 0
    assert cells.filter(dataset=dataset).count() == 0
    assert list(rows.filter(dataset=dataset).values_list("pk", flat=True)) == [row.pk]


@pytest.mark.parametrize(
    "extra, expected",
    [
        ({"dry_run": True}, "view"),
        ({"dry_run": "true"}, "view"),
        ({}, "edit"),
        ({"dry_run": False}, "edit"),
        ({"dry_run": "false"}, "edit"),
        ({"dry_run": "invalid"}, "edit"),
        ({"dry_run": {"value": True}}, "edit"),
        ({"dry_run": [True]}, "edit"),
        ({"dry_run": True, "unexpected": True}, "edit"),
        ({"dry_run": True, "reads": ["invalid"]}, "edit"),
        ({"dry_run": True, "first_n_rows": 0}, "edit"),
    ],
)
def test_expression_acl_uses_the_validated_preview_schema(extra, expected):
    from types import SimpleNamespace

    from model_hub.services.dataset_permissions import operation_permission
    from model_hub.views.expression_columns import ExpressionColumnView

    request = SimpleNamespace(method="POST", data={"expr": "1 + 2", **extra})
    assert operation_permission(request, ExpressionColumnView()) == expected


def save_version(client, dataset, text):
    response = client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": [{"input": {"question": text}, "expected": "Answer"}]},
        format="json",
    )
    assert response.status_code == 201
    return response.json()["result"]["id"]


def create_link(client, dataset, mode="frozen", **options):
    return client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "dataset",
            "resource_id": str(dataset.pk),
            "access_type": "public",
            "expires_in_days": 7,
            "version": mode,
            "include": {"rows": True, "experiments": False, "feedback": False},
            **options,
        },
        format="json",
    )


@pytest.mark.parametrize(
    "method, action",
    [
        ("patch", "options"),
        ("put", "options"),
        ("post", "add"),
        ("delete", "remove"),
    ],
)
def test_dataset_link_mutation_refusals_preserve_all_records(
    auth_client,
    dataset,
    workspace,
    user,
    member,
    method,
    action,
):
    from tracer.models.shared_link import SharedLink, SharedLinkAccess

    save_version(auth_client, dataset, "Original")
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    created = create_link(auth_client, dataset)
    assert created.status_code == 201
    link_id = created.json()["result"]["id"]
    # Legacy ACL rows must survive a refused mutation of a dataset link, too.
    access = SharedLinkAccess.no_workspace_objects.create(
        shared_link_id=link_id,
        email=member.email,
        user=member,
        granted_by=user,
    )
    links = SharedLink.no_workspace_objects.filter(pk=link_id)
    entries = SharedLinkAccess.no_workspace_objects.filter(shared_link_id=link_id)
    records = apps.get_model("model_hub", "DatasetPublicLink").objects.filter(
        link_id=link_id,
    )
    before = (list(links.values()), list(entries.values()), list(records.values()))
    url = f"/tracer/shared-links/{link_id}/"
    body = {"is_active": False, "access_type": "restricted"}
    message = "Create a new dataset link to change its options."
    if action == "add":
        url += "access/"
        body = {"emails": ["another@example.test"]}
    elif action == "remove":
        url += f"access/{access.pk}/"
        body = {}
    if action != "options":
        message = "Dataset links use the workspace sharing policy."
    refused = getattr(auth_client, method)(url, body, format="json")
    assert refused.status_code == 400
    assert refused.json() == {
        "status": False,
        "error": message,
        "result": message,
    }
    after = (list(links.values()), list(entries.values()), list(records.values()))
    assert after == before


@pytest.mark.parametrize("debug", [False, True])
def test_dataset_link_creation_runs_request_and_response_contracts(
    auth_client,
    dataset,
    workspace,
    settings,
    debug,
):
    from unittest.mock import patch

    from model_hub.serializers.dataset_share import DatasetPublicLinkInputSerializer
    from tfc.utils import api_contracts
    from tracer.serializers.shared_link import SharedLinkMutationResponseSerializer

    save_version(auth_client, dataset, "Original")
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    settings.DEBUG = debug
    with (
        patch.object(
            api_contracts,
            "_validate_serializer",
            wraps=api_contracts._validate_serializer,
        ) as request_validation,
        patch.object(
            api_contracts,
            "_validate_response",
            wraps=api_contracts._validate_response,
        ) as response_validation,
    ):
        created = create_link(
            auth_client,
            dataset,
            expires_in_days="7",
            include={"rows": True},
        )
    assert created.status_code == 201
    request_validation.assert_called_once_with(
        DatasetPublicLinkInputSerializer,
        {
            "resource_type": "dataset",
            "resource_id": str(dataset.pk),
            "access_type": "public",
            "expires_in_days": "7",
            "version": "frozen",
            "include": {"rows": True},
        },
        reject_unknown_fields=False,
        partial=False,
        context=None,
    )
    if debug:
        response_validation.assert_called_once_with(
            "create",
            SharedLinkMutationResponseSerializer,
            created,
            False,
        )
    else:
        response_validation.assert_not_called()
    link = created.json()["result"]
    assert link["resource_id"] == str(dataset.pk)
    assert link["expires_in_days"] == 7
    assert link["include"] == {
        "rows": True,
        "experiments": False,
        "feedback": False,
    }


def test_link_create_declares_runtime_validation_for_its_request_schema():
    from tracer.serializers.shared_link import SharedLinkCreateSerializer
    from tracer.views.shared_link import SharedLinkViewSet

    schema = SharedLinkViewSet.create._swagger_auto_schema
    assert schema["request_body"] is SharedLinkCreateSerializer
    assert schema.get("runtime_request_validation") is True


def test_generic_link_creation_keeps_defaults_and_validation_errors(
    auth_client,
    dataset,
    user,
    monkeypatch,
):
    from tracer.models.shared_link import SharedLink

    # A generic (non-dataset) link that still goes through the shared resource
    # lookup; trace links are bound to the trace's project and resolved by it.

    resource_id = str(uuid.uuid4())
    looked_up = []

    def resource_exists(resource_type, identifier, organization, workspace):
        looked_up.append((resource_type, identifier, organization.pk, workspace.pk))
        return True

    monkeypatch.setattr(
        "tracer.views.shared_link._shared_resource_exists",
        resource_exists,
    )
    created = auth_client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "dashboard",
            "resource_id": resource_id,
            "emails": ["reader@example.test"],
            "legacy_extra": True,
        },
        format="json",
    )
    assert created.status_code == 201
    assert looked_up == [
        ("dashboard", resource_id, dataset.organization_id, dataset.workspace_id),
    ]
    link = created.json()["result"]
    assert link["resource_type"] == "dashboard"
    assert link["resource_id"] == resource_id
    assert link["access_type"] == "restricted"
    assert link["expires_at"] is None
    assert link["created_by"] == str(user.pk)
    assert [entry["email"] for entry in link["access_list"]] == ["reader@example.test"]
    refused = auth_client.post(
        "/tracer/shared-links/",
        {"resource_type": "dashboard"},
        format="json",
    )
    assert refused.status_code == 400
    assert refused.json()["code"] == "required"
    assert refused.json()["details"] == {"resource_id": ["This field is required."]}
    assert looked_up == [
        ("dashboard", resource_id, dataset.organization_id, dataset.workspace_id),
    ]
    assert list(
        SharedLink.no_workspace_objects.values_list(
            "resource_id",
            flat=True,
        )
    ) == [resource_id]


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("frozen", "Original"),
        ("latest", "Revised"),
    ],
)
def test_shipped_public_link_form_resolves_version_and_revokes(
    auth_client,
    api_client,
    dataset,
    workspace,
    user,
    mode,
    expected,
):
    first_version = save_version(auth_client, dataset, "Original")
    assert create_link(auth_client, dataset).status_code == 403
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    created = create_link(auth_client, dataset, mode)
    assert created.status_code == 201
    link = created.json()["result"]
    assert link["version"] == mode
    assert link["version_id"] == first_version
    assert link["version_number"] == 1
    assert link["include"] == {"rows": True, "experiments": False, "feedback": False}
    assert link["state"] == "active"
    assert link["opens"] is True
    assert link["url_path"] == f"/shared/{link['token']}"
    assert link["created_by"] == {"id": str(user.pk), "name": user.name}
    second_version = save_version(auth_client, dataset, "Revised")
    public_url = f"/tracer/shared/{link['token']}/"
    response = api_client.get(public_url)
    assert response.status_code == 200
    result = response.json()
    assert result["resource_type"] == "dataset"
    assert result["resource_id"] == str(dataset.pk)
    assert result["access_type"] == "public"
    data = result["data"]
    assert data["version"]["id"] == (
        first_version if mode == "frozen" else second_version
    )
    assert data["rows"]["items"][0]["values"] == {
        "question": expected,
        "expected": "Answer",
    }
    assert data["rows"]["total"] == 1
    assert data["shared_by"] == {"id": str(user.pk), "name": user.name}
    assert "experiments" not in data
    assert "feedback" not in data
    listed = auth_client.get(
        "/tracer/shared-links/",
        {
            "resource_type": "dataset",
            "resource_id": str(dataset.pk),
        },
    )
    assert listed.status_code == 200
    assert listed.json()["result"][0]["views"] == 1
    revoked = auth_client.delete(f"/tracer/shared-links/{link['id']}/")
    assert revoked.status_code == 200
    assert revoked.json()["result"]["state"] == "revoked"
    assert api_client.get(public_url).status_code == 404


def test_public_resolution_obeys_live_policy_and_tenant_management(
    auth_client,
    api_client,
    dataset,
    workspace,
    member,
    user,
):
    from datetime import timedelta

    from django.utils import timezone

    from tracer.models.shared_link import SharedLink

    save_version(auth_client, dataset, "Original")
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    response = create_link(
        auth_client,
        dataset,
        include={
            "rows": True,
            "experiments": True,
            "feedback": True,
        },
    )
    assert response.status_code == 201
    link = response.json()["result"]
    url = f"/tracer/shared/{link['token']}/"
    data = api_client.get(url).json()["data"]
    assert data["experiments"] == {"runs": [], "results": {}}
    assert data["feedback"] == {"by_row": {}}
    auth_client.force_authenticate(user=member)
    listing = auth_client.get(
        "/tracer/shared-links/",
        {
            "resource_type": "dataset",
            "resource_id": str(dataset.pk),
        },
    ).json()["result"]
    assert len(listing) == 1
    assert "token" not in listing[0]
    assert "url_path" not in listing[0]
    assert auth_client.get(f"/tracer/shared-links/{link['id']}/").status_code == 404
    assert create_link(auth_client, dataset).status_code == 403
    assert auth_client.delete(f"/tracer/shared-links/{link['id']}/").status_code == 404
    auth_client.force_authenticate(user=user)
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": False},
            format="json",
        ).status_code
        == 200
    )
    assert api_client.get(url).status_code == 403
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True, "max_days": 1},
            format="json",
        ).status_code
        == 200
    )
    SharedLink.no_workspace_objects.filter(pk=link["id"]).update(
        created_at=timezone.now() - timedelta(days=2),
    )
    expired = api_client.get(url)
    assert expired.status_code == 410
    assert expired.json()["error"] == "This link has expired."
    other = Workspace.no_workspace_objects.create(
        name="Unrelated",
        organization=workspace.organization,
        created_by=user,
    )
    auth_client.set_workspace(other)
    assert create_link(auth_client, dataset).status_code == 404
    assert auth_client.delete(f"/tracer/shared-links/{link['id']}/").status_code == 404


@pytest.mark.parametrize(
    "options",
    [
        {"version": "moving"},
        {"expires_in_days": 0},
        {"include": {"rows": False}},
        {"access_type": "restricted"},
        {"expires_at": None},
    ],
)
def test_dataset_public_link_validation(auth_client, dataset, workspace, options):
    from unittest.mock import patch

    from model_hub.serializers.dataset_share import DatasetPublicLinkInputSerializer
    from tfc.utils import api_contracts
    from tracer.models.shared_link import SharedLink

    save_version(auth_client, dataset, "Original")
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    with patch.object(
        api_contracts,
        "_validate_serializer",
        wraps=api_contracts._validate_serializer,
    ) as request_validation:
        response = create_link(auth_client, dataset, **options)
    assert response.status_code == 400
    request_validation.assert_called_once()
    assert request_validation.call_args.args[0] is DatasetPublicLinkInputSerializer
    assert SharedLink.no_workspace_objects.count() == 0
    if "expires_at" in options:
        assert response.json() == {
            "status": False,
            "error": "Unknown field.",
            "result": "Unknown field.",
        }
    assert apps.get_model("model_hub", "DatasetPublicLink").objects.count() == 0


def test_public_include_options_freeze_real_run_output_and_human_feedback(
    auth_client,
    api_client,
    dataset,
    workspace,
    user,
):
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.develop_dataset import Row
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
    from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
    from model_hub.models.score import Score

    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {
            "items": [
                {
                    "input": {"question": "Example"},
                    "legacy_row_id": str(row.pk),
                }
            ]
        },
        format="json",
    )
    assert saved.status_code == 201
    version_id = saved.json()["result"]["id"]
    item = apps.get_model("model_hub", "DatasetVersionItem").objects.get(
        dataset_version_id=version_id,
    )
    template = EvalTemplate.no_workspace_objects.create(name="Correctness")
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Correctness",
        template=template,
        dataset=dataset,
        organization=workspace.organization,
        workspace=workspace,
    )
    evaluator_version = str(uuid.uuid4())
    pin = {
        "metric_id": str(metric.pk),
        "evaluator_version_id": evaluator_version,
        "output_type_normalized": "pass_fail",
    }
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version_id=version_id,
        task_kind="external",
        status="completed",
        evaluator_versions=[pin],
    )
    result = ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=item.example_id,
        output="Original output",
        status="completed",
        score_refs=[
            {
                "metric_id": str(metric.pk),
                "evaluator_version_id": evaluator_version,
                "status": "assessed",
                "value": 1,
            }
        ],
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=item.example_id,
        trial_number=2,
        output="Second output",
        status="completed",
        score_refs=[
            {
                "metric_id": str(metric.pk),
                "evaluator_version_id": evaluator_version,
                "status": "assessed",
                "value": 0,
            }
        ],
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Review",
        type="text",
        organization=workspace.organization,
        workspace=workspace,
    )
    feedback = Score.no_workspace_objects.create(
        source_type="dataset_row",
        dataset_row=row,
        label=label,
        value="Useful",
        organization=workspace.organization,
        workspace=workspace,
        annotator=user,
    )
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    created = create_link(
        auth_client,
        dataset,
        include={
            "rows": True,
            "experiments": True,
            "feedback": True,
        },
    )
    assert created.status_code == 201
    token = created.json()["result"]["token"]
    ExperimentRunItem.no_workspace_objects.filter(pk=result.pk).update(output="Changed")
    Score.no_workspace_objects.filter(pk=feedback.pk).update(value="Changed")
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    row_id = str(item.example_id)
    assert data["experiments"]["runs"] == [
        {
            "run_id": f"{run.pk}:trial:{number}",
            "label": f"Run {number} · Trial {number}",
            "name": "Run",
            "scored": 1,
            "total": 1,
            "metrics": [
                {
                    "key": str(metric.pk),
                    "name": "Correctness",
                    "avg": value,
                    "pass_rate": value,
                }
            ],
        }
        for number, value in [(1, 1.0), (2, 0.0)]
    ]
    assert data["experiments"]["results"][row_id] == [
        {
            "run_id": f"{run.pk}:trial:{number}",
            "output": output,
            "evals": [
                {
                    "key": str(metric.pk),
                    "name": "Correctness",
                    "value": value,
                    "passed": bool(value),
                    "status": "assessed",
                    "display": display,
                }
            ],
        }
        for number, output, value, display in [
            (1, "Original output", 1, "Pass"),
            (2, "Second output", 0, "Fail"),
        ]
    ]
    # Annotators are named per link, never by their workspace identity.
    assert data["feedback"]["by_row"][row_id] == [
        {
            "label": "Review",
            "value": "Useful",
            "notes": None,
            "by": "Reviewer 1",
        }
    ]


@pytest.mark.parametrize("mode", ["frozen", "latest"])
def test_public_feedback_never_names_an_annotator(
    auth_client, api_client, dataset, workspace, member, mode
):
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.develop_dataset import Row
    from model_hub.models.score import Score

    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": [{"input": {"question": "Example"}, "legacy_row_id": str(row.pk)}]},
        format="json",
    )
    assert saved.status_code == 201
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Review",
        type="text",
        organization=workspace.organization,
        workspace=workspace,
    )
    for value in ("Useful", "Clear"):
        Score.no_workspace_objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            value=value,
            organization=workspace.organization,
            workspace=workspace,
            annotator=member,
        )
    assert (
        auth_client.put(
            policy_url(workspace), {"public_links": True}, format="json"
        ).status_code
        == 200
    )
    created = create_link(
        auth_client,
        dataset,
        mode=mode,
        include={"rows": True, "experiments": False, "feedback": True},
    )
    assert created.status_code == 201
    response = api_client.get(f"/tracer/shared/{created.json()['result']['token']}/")
    assert response.status_code == 200
    body = response.content.decode()
    assert member.name not in body
    assert member.email not in body
    entries = [
        entry
        for entries in response.json()["data"]["feedback"]["by_row"].values()
        for entry in entries
    ]
    # One annotator, one pseudonym for the whole link.
    assert sorted(entry["by"] for entry in entries) == ["Reviewer 1", "Reviewer 1"]


def test_links_frozen_with_annotator_names_are_relabelled_on_read(
    auth_client, api_client, dataset, workspace, member
):
    from model_hub.models.dataset_share import DatasetPublicLink
    from model_hub.models.develop_dataset import Row

    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": [{"input": {"question": "Example"}, "legacy_row_id": str(row.pk)}]},
        format="json",
    )
    assert saved.status_code == 201
    assert (
        auth_client.put(
            policy_url(workspace), {"public_links": True}, format="json"
        ).status_code
        == 200
    )
    created = create_link(
        auth_client,
        dataset,
        include={"rows": True, "experiments": False, "feedback": True},
    )
    assert created.status_code == 201
    # A link frozen before pseudonyms stored the annotator's display name.
    record = DatasetPublicLink.objects.get(link_id=created.json()["result"]["id"])
    payload = record.payload
    payload["snapshot"]["feedback"] = {
        "by_row": {
            "row-a": [
                {"label": "Review", "value": "Useful", "notes": None, "by": member.name}
            ],
            "row-b": [
                {"label": "Review", "value": "Clear", "notes": None, "by": member.name}
            ],
        }
    }
    DatasetPublicLink.objects.filter(pk=record.pk).update(payload=payload)
    response = api_client.get(f"/tracer/shared/{created.json()['result']['token']}/")
    assert response.status_code == 200
    assert member.name not in response.content.decode()
    by_row = response.json()["data"]["feedback"]["by_row"]
    assert [by_row["row-a"][0]["by"], by_row["row-b"][0]["by"]] == [
        "Reviewer 1",
        "Reviewer 1",
    ]


@pytest.mark.parametrize(
    "stored, shown",
    [
        # An existing label read first keeps its number.
        (["Reviewer 2", "MEMBER"], ["Reviewer 2", "Reviewer 1"]),
        # A name read before an existing label never takes that label's number.
        (
            ["MEMBER", "Reviewer 1", "Second annotator", "MEMBER", None],
            ["Reviewer 2", "Reviewer 1", "Reviewer 3", "Reviewer 2", None],
        ),
    ],
)
def test_relabelling_keeps_existing_reviewer_labels_stable(
    auth_client, api_client, dataset, workspace, member, stored, shown
):
    """fi-security T39-S3-1: a frozen payload holding both "Reviewer N" labels
    and names relabelled the labels too, renumbering them."""
    from model_hub.models.dataset_share import DatasetPublicLink
    from model_hub.models.develop_dataset import Row

    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": [{"input": {"question": "Example"}, "legacy_row_id": str(row.pk)}]},
        format="json",
    )
    assert saved.status_code == 201
    assert (
        auth_client.put(
            policy_url(workspace), {"public_links": True}, format="json"
        ).status_code
        == 200
    )
    created = create_link(
        auth_client,
        dataset,
        include={"rows": True, "experiments": False, "feedback": True},
    )
    assert created.status_code == 201
    record = DatasetPublicLink.objects.get(link_id=created.json()["result"]["id"])
    payload = record.payload
    # One row keeps the entries in their stored order.
    payload["snapshot"]["feedback"] = {
        "by_row": {
            "row-a": [
                {
                    "label": "Review",
                    "value": "Useful",
                    "notes": None,
                    "by": member.name if by == "MEMBER" else by,
                }
                for by in stored
            ]
        }
    }
    DatasetPublicLink.objects.filter(pk=record.pk).update(payload=payload)
    response = api_client.get(f"/tracer/shared/{created.json()['result']['token']}/")
    assert response.status_code == 200
    body = response.content.decode()
    assert member.name not in body
    assert "Second annotator" not in body
    by_row = response.json()["data"]["feedback"]["by_row"]
    assert [entry["by"] for entry in by_row["row-a"]] == shown


@pytest.mark.parametrize("level, allowed", [("none", False), ("view", True)])
def test_optimization_reads_follow_saved_access(
    auth_client,
    dataset,
    member,
    level,
    allowed,
):
    from model_hub.models.develop_optimisation import OptimizationDataset

    optimization = OptimizationDataset.no_workspace_objects.create(
        dataset=dataset,
        name="Private optimization",
        optimize_type="PROMPT_TEMPLATE",
        messages=[{"role": "user", "content": "Private input"}],
        optimized_k_prompts=["Private result"],
    )
    assert put_access(auth_client, dataset, workspace_level=level).status_code == 200
    auth_client.force_authenticate(user=member)
    listing = auth_client.get("/model-hub/optimisation/")
    assert listing.status_code == 200
    assert (str(optimization.pk) in str(listing.json())) is allowed
    detail = auth_client.get(f"/model-hub/optimisation/{optimization.pk}/")
    assert detail.status_code == (200 if allowed else 403)
    if allowed:
        assert detail.json()["name"] == "Private optimization"
    else:
        assert detail.json()["missing_permission"] == "view"


@pytest.mark.parametrize("level, permission", [("none", "view"), ("view", "edit")])
def test_optimization_update_by_identifier_requires_saved_access(
    auth_client,
    dataset,
    member,
    user,
    level,
    permission,
):
    from model_hub.models.develop_optimisation import OptimizationDataset

    optimization = OptimizationDataset.no_workspace_objects.create(
        dataset=dataset,
        name="Original",
        optimize_type="PROMPT_TEMPLATE",
    )
    url = f"/model-hub/optimisation/update/{optimization.pk}/"
    assert put_access(auth_client, dataset, workspace_level=level).status_code == 200
    auth_client.force_authenticate(user=member)
    response = auth_client.put(url, {"name": "Changed"}, format="json")
    assert response.status_code == 403
    assert response.json()["missing_permission"] == permission
    optimization.refresh_from_db()
    assert optimization.name == "Original"
    auth_client.force_authenticate(user=user)
    assert put_access(auth_client, dataset, workspace_level="edit").status_code == 200
    auth_client.force_authenticate(user=member)
    response = auth_client.put(url, {"name": "Changed"}, format="json")
    assert response.status_code == 200
    optimization.refresh_from_db()
    assert optimization.name == "Changed"


@pytest.mark.parametrize("saved", [False, True])
def test_split_writes_membership_and_export_with_access_boundary(
    auth_client,
    dataset,
    member,
    saved,
):
    from model_hub.models.dataset_splits import DatasetSplit
    from model_hub.models.develop_dataset import Row

    if saved:
        changed = put_access(auth_client, dataset, workspace_level="edit")
        assert changed.status_code == 200
    auth_client.force_authenticate(user=member)
    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    root = f"/model-hub/datasets/{dataset.pk}/splits/"
    created = auth_client.post(root, {"name": "train"}, format="json")
    assert created.status_code == 200
    split_id = created.json()["result"]["id"]
    detail = f"{root}{split_id}/"
    changed = auth_client.patch(detail, {"name": "review"}, format="json")
    assert changed.status_code == 200
    assert changed.json()["result"]["name"] == "review"
    membership = auth_client.post(
        f"{root}membership/",
        {
            "row_ids": [str(row.pk)],
            "add": [split_id],
        },
        format="json",
    )
    assert membership.status_code == 200
    assert membership.json()["result"] == {"updated": 1}
    read = auth_client.get(f"{root}membership/", {"row_id": str(row.pk)})
    assert read.status_code == 200
    assert read.json()["result"] == {
        "row_id": str(row.pk),
        "split_ids": [split_id],
    }
    exported = auth_client.get(f"{root}export/", {"split_id": split_id})
    assert exported.status_code == 200
    assert exported.json()["result"] == {
        "dataset_id": str(dataset.pk),
        "split": {
            "id": split_id,
            "name": "review",
            "color": "info",
            "description": "",
            "row_count": 1,
        },
        "rows": [{"row_id": str(row.pk), "fields": {}}],
    }
    deleted = auth_client.delete(detail)
    assert deleted.status_code == 200
    assert deleted.json()["result"] == {"deleted": split_id}
    assert not DatasetSplit.objects.filter(pk=split_id).exists()


def test_experiment_deletion_requires_run_not_edit(
    auth_client,
    dataset,
    member,
    user,
    monkeypatch,
):
    from unittest.mock import Mock

    from model_hub.models.experiments import ExperimentsTable

    cancel = Mock()
    monkeypatch.setattr("tfc.temporal.experiments.cancel_experiment_workflow", cancel)
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        name="Permission example",
        user=user,
    )
    body = {"experiment_ids": [str(experiment.pk)]}
    url = "/model-hub/experiments/v2/delete/"
    assert put_access(auth_client, dataset, workspace_level="edit").status_code == 200
    auth_client.force_authenticate(user=member)
    refused = auth_client.delete(url, body, format="json")
    assert refused.status_code == 403
    assert refused.json()["missing_permission"] == "run"
    assert cancel.call_count == 0
    experiment.refresh_from_db()
    assert experiment.deleted is False
    auth_client.force_authenticate(user=user)
    changed = put_access(auth_client, dataset, workspace_level="edit_run")
    assert changed.status_code == 200
    auth_client.force_authenticate(user=member)
    deleted = auth_client.delete(url, body, format="json")
    assert deleted.status_code == 200
    assert deleted.json()["result"]["deleted_count"] == 1
    assert cancel.call_args.args == (str(experiment.pk),)
    experiment.refresh_from_db()
    assert experiment.deleted is True


def test_url_boundary_preserves_late_workspace_initial_instrumentation(
    auth_client,
    dataset,
    monkeypatch,
):
    from rest_framework.views import APIView

    original, calls = APIView.initial, []

    def instrumented(view, request, *args, **kwargs):
        calls.append(type(view).__name__)
        return original(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", instrumented)
    monkeypatch.setattr(auth_client, "_start_workspace_injection", lambda: None)
    assert auth_client.get(access_url(dataset)).status_code == 200
    assert calls == ["DatasetAccessView"]


# A legacy experiment written into the dataset itself, or into a snapshot with
# no stored identity, may hold outputs of edited or unpublished rows: neither is
# bound to the published version, so neither is shown.
@pytest.mark.parametrize("snapshot", [False, True])
def test_public_link_leaves_out_legacy_variants_without_a_version_link(
    auth_client,
    api_client,
    dataset,
    workspace,
    user,
    snapshot,
):
    from model_hub.models.develop_dataset import Cell, Column, Row
    from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable

    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {
            "items": [
                {
                    "input": {"question": "Legacy example"},
                    "legacy_row_id": str(row.pk),
                }
            ]
        },
        format="json",
    )
    assert saved.status_code == 201
    target = dataset
    if snapshot:
        target = Dataset.no_workspace_objects.create(
            name="Older snapshot",
            organization=workspace.organization,
            workspace=workspace,
            user=user,
            column_order=[],
            column_config={},
        )
        row = Row.no_workspace_objects.create(dataset=target, order=1)
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        user=user,
        name="Legacy experiment",
        snapshot_dataset=target if snapshot else None,
    )
    variant = ExperimentDatasetTable.no_workspace_objects.create(
        experiment=experiment,
        name="Variant",
    )
    output = Column.no_workspace_objects.create(
        dataset=target,
        name="Output",
        data_type="text",
        source="experiment",
        source_id=str(variant.pk),
    )
    evaluation = Column.no_workspace_objects.create(
        dataset=target,
        name="Quality",
        data_type="text",
        source="experiment_evaluation",
        source_id=f"{variant.pk}-sourceid-{uuid.uuid4()}",
    )
    variant.columns.add(output, evaluation)
    for column, value in [(output, "Legacy answer"), (evaluation, "0.75")]:
        Cell.no_workspace_objects.create(
            dataset=target,
            column=column,
            row=row,
            value=value,
        )
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    created = create_link(
        auth_client,
        dataset,
        include={
            "rows": True,
            "experiments": True,
            "feedback": False,
        },
    )
    assert created.status_code == 201
    link = created.json()["result"]
    result = api_client.get(f"/tracer/shared/{link['token']}/").json()["data"]
    assert result["experiments"] == {"runs": [], "results": {}}


def test_public_results_leave_out_a_legacy_experiment_run_on_edited_rows(
    auth_client,
    api_client,
    dataset,
    workspace,
    user,
):
    from model_hub.models.develop_dataset import Cell, Column, Row
    from model_hub.models.experiments import (
        ExperimentDatasetTable,
        ExperimentRun,
        ExperimentRunItem,
        ExperimentsTable,
    )
    from model_hub.models.native_experiment_runs import (
        NativeExampleBinding,
        NativeExperimentSnapshot,
    )

    version_model = apps.get_model("model_hub", "DatasetVersion")
    item_model = apps.get_model("model_hub", "DatasetVersionItem")

    def save(text):
        response = auth_client.post(
            f"/model-hub/datasets/{dataset.pk}/versions/",
            {"items": [{"input": {"question": text}, "legacy_row_id": str(source.pk)}]},
            format="json",
        )
        assert response.status_code == 201
        version_id = response.json()["result"]["id"]
        return version_id, item_model.objects.get(dataset_version_id=version_id)

    source = Row.no_workspace_objects.create(dataset=dataset, order=1)
    published, item = save("Published")
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version_id=published,
        task_kind="external",
        status="completed",
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=item.example_id,
        output="Native answer",
        status="completed",
    )
    # The row is edited after publishing; an experiment run captures it.
    captured, captured_item = save("Edited")
    version_model.objects.filter(pk=captured).update(
        metadata={"capture": "native-snapshot-v1"}
    )

    def legacy_output(experiment, target, row, value):
        variant = ExperimentDatasetTable.no_workspace_objects.create(
            experiment=experiment,
            name="Variant",
        )
        column = Column.no_workspace_objects.create(
            dataset=target,
            name="Output",
            data_type="text",
            source="experiment",
            source_id=str(variant.pk),
        )
        variant.columns.add(column)
        Cell.no_workspace_objects.create(
            dataset=target, column=column, row=row, value=value
        )

    direct = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        user=user,
        name="Written into the dataset",
    )
    legacy_output(direct, dataset, source, "Direct answer")
    snapshot = Dataset.no_workspace_objects.create(
        name="Snapshot of the edited row",
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    copied = Row.no_workspace_objects.create(dataset=snapshot, order=1)
    captured_experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        snapshot_dataset=snapshot,
        user=user,
        name="Captured from the edited row",
    )
    identity = NativeExperimentSnapshot.objects.create(
        experiment=captured_experiment,
        snapshot_dataset=snapshot,
        dataset_version_id=captured,
    )
    NativeExampleBinding.objects.create(
        snapshot=identity,
        source_row_id=source.pk,
        snapshot_row=copied,
        version_item=captured_item,
        row_order=1,
    )
    legacy_output(captured_experiment, snapshot, copied, "Captured answer")
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    created = create_link(
        auth_client,
        dataset,
        include={"rows": True, "experiments": True, "feedback": False},
    )
    assert created.status_code == 201
    token = created.json()["result"]["token"]
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    assert data["version"]["id"] == published
    assert [row["values"]["question"] for row in data["rows"]["items"]] == ["Published"]
    assert [run["name"] for run in data["experiments"]["runs"]] == ["Run"]
    assert data["experiments"]["results"] == {
        str(item.example_id): [
            {"run_id": str(run.pk), "output": "Native answer", "evals": []}
        ]
    }


def test_a_quick_test_experiment_never_appears_in_public_results(
    auth_client,
    api_client,
    dataset,
    workspace,
    user,
):
    from model_hub.models.develop_dataset import Cell, Column, Row
    from model_hub.models.experiments import (
        ExperimentDatasetTable,
        ExperimentRun,
        ExperimentRunItem,
        ExperimentsTable,
    )
    from model_hub.models.native_experiment_runs import (
        NativeExampleBinding,
        NativeExperimentSnapshot,
    )

    source = Row.no_workspace_objects.create(dataset=dataset, order=1)
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": [{"input": {"question": "Shared"}, "legacy_row_id": str(source.pk)}]},
        format="json",
    )
    assert saved.status_code == 201
    published = saved.json()["result"]["id"]
    item = apps.get_model("model_hub", "DatasetVersionItem").objects.get(
        dataset_version_id=published,
    )

    def native_run(experiment, output, metadata):
        run = ExperimentRun.no_workspace_objects.create(
            dataset_version_id=published,
            experiment=experiment,
            task_kind="external",
            status="completed",
            metadata=metadata,
        )
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=item.example_id,
            output=output,
            status="completed",
        )
        return run

    quick = {"kind": "quick_test"}
    normal = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Normal experiment"
    )
    kept = native_run(normal, "Normal answer", {})
    # Native path: the hidden host and its run both carry the stored marker.
    host = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Quick test 1", run_metadata=quick
    )
    native_run(host, "Quick answer", quick)
    # Legacy path: a host whose snapshot is bound to the published version.
    snapshot = Dataset.no_workspace_objects.create(
        name="Quick test snapshot",
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    copied = Row.no_workspace_objects.create(dataset=snapshot, order=1)
    legacy_host = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        snapshot_dataset=snapshot,
        user=user,
        name="Quick test 2",
        run_metadata=quick,
    )
    identity = NativeExperimentSnapshot.objects.create(
        experiment=legacy_host,
        snapshot_dataset=snapshot,
        dataset_version_id=published,
    )
    NativeExampleBinding.objects.create(
        snapshot=identity,
        source_row_id=source.pk,
        snapshot_row=copied,
        version_item=item,
        row_order=1,
    )
    variant = ExperimentDatasetTable.no_workspace_objects.create(
        experiment=legacy_host,
        name="Variant",
    )
    column = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Output",
        data_type="text",
        source="experiment",
        source_id=str(variant.pk),
    )
    variant.columns.add(column)
    Cell.no_workspace_objects.create(
        dataset=snapshot, column=column, row=copied, value="Quick legacy answer"
    )
    _public_links_on(auth_client, workspace)
    created = create_link(
        auth_client,
        dataset,
        include={"rows": True, "experiments": True, "feedback": False},
    )
    assert created.status_code == 201
    token = created.json()["result"]["token"]
    response = api_client.get(f"/tracer/shared/{token}/")
    assert response.status_code == 200
    projected = response.json()["data"]["experiments"]
    assert [run["name"] for run in projected["runs"]] == ["Normal experiment"]
    assert projected["results"] == {
        str(item.example_id): [
            {"run_id": str(kept.pk), "output": "Normal answer", "evals": []}
        ]
    }


def _public_links_on(auth_client, workspace):
    response = auth_client.put(
        policy_url(workspace),
        {"public_links": True},
        format="json",
    )
    assert response.status_code == 200


def test_latest_link_serves_the_saved_version_not_a_capture(
    auth_client,
    api_client,
    dataset,
    workspace,
):
    saved = save_version(auth_client, dataset, "Saved")
    _public_links_on(auth_client, workspace)
    created = create_link(auth_client, dataset, "latest")
    assert created.status_code == 201
    # An experiment run captures the live rows as a version of its own.
    captured = save_version(auth_client, dataset, "Captured live row")
    apps.get_model("model_hub", "DatasetVersion").objects.filter(pk=captured).update(
        metadata={"capture": "native-snapshot-v1"}
    )
    token = created.json()["result"]["token"]
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    assert data["version"]["id"] == saved
    assert [row["values"]["question"] for row in data["rows"]["items"]] == ["Saved"]


def test_a_deleted_saved_version_is_never_served(
    auth_client,
    api_client,
    dataset,
    workspace,
):
    kept = save_version(auth_client, dataset, "Kept")
    _public_links_on(auth_client, workspace)
    created = create_link(auth_client, dataset, "latest")
    assert created.status_code == 201
    removed = save_version(auth_client, dataset, "Removed")
    apps.get_model("model_hub", "DatasetVersion").objects.filter(pk=removed).update(
        deleted=True
    )
    token = created.json()["result"]["token"]
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    assert data["version"]["id"] == kept
    assert [row["values"]["question"] for row in data["rows"]["items"]] == ["Kept"]


def test_dataset_link_operations_match_declared_output_serializers(
    auth_client,
    dataset,
    workspace,
):
    assert auth_client.get(access_url(dataset)).status_code == 200
    from model_hub.serializers.dataset_share import DatasetPublicLinkSerializer
    from tracer.serializers.shared_link import (
        SharedLinkListingResponseSerializer,
        SharedLinkMutationResponseSerializer,
        SharedLinkRevokeResponseSerializer,
    )

    save_version(auth_client, dataset, "Example")
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    created = create_link(auth_client, dataset)
    assert created.status_code == 201
    link = created.json()["result"]
    serializer = DatasetPublicLinkSerializer(data=link)
    assert serializer.is_valid(), serializer.errors
    responses = [
        (SharedLinkMutationResponseSerializer, created),
        (
            SharedLinkListingResponseSerializer,
            auth_client.get(
                "/tracer/shared-links/",
                {"resource_type": "dataset", "resource_id": str(dataset.pk)},
            ),
        ),
        (
            SharedLinkRevokeResponseSerializer,
            auth_client.delete(
                f"/tracer/shared-links/{link['id']}/",
            ),
        ),
    ]
    for serializer_class, response in responses:
        serializer = serializer_class(data=response.json())
        assert serializer.is_valid(), serializer.errors


def test_generic_link_list_and_revoke_keep_their_wire_variant(
    auth_client,
    dataset,
    workspace,
    user,
):
    assert auth_client.get(access_url(dataset)).status_code == 200
    from tracer.models.shared_link import SharedLink
    from tracer.serializers.shared_link import (
        SharedLinkListingResponseSerializer,
        SharedLinkRevokeResponseSerializer,
    )

    # Dashboard is a generic link type; a trace link without its bound project
    # is hidden from listings by design (it can never resolve).
    link = SharedLink.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        created_by=user,
        resource_type="dashboard",
        resource_id=str(uuid.uuid4()),
        access_type="public",
    )
    response = auth_client.get("/tracer/shared-links/", {"resource_type": "dashboard"})
    assert response.status_code == 200
    assert response.json()["result"][0]["created_by"] == str(user.pk)
    serializer = SharedLinkListingResponseSerializer(data=response.json())
    assert serializer.is_valid(), serializer.errors
    revoked = auth_client.delete(f"/tracer/shared-links/{link.pk}/")
    assert revoked.json() == {"status": True, "result": {"message": "Link revoked"}}
    serializer = SharedLinkRevokeResponseSerializer(data=revoked.json())
    assert serializer.is_valid(), serializer.errors


@pytest.fixture
def column_optimization(dataset, monkeypatch):
    from unittest.mock import Mock

    from model_hub.models.dataset_optimization_trial import DatasetOptimizationTrial
    from model_hub.models.develop_dataset import Column
    from model_hub.models.optimize_dataset import OptimizeDataset

    feature = Mock()
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", feature)
    column = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Output",
        data_type="text",
        source="run_prompt",
    )
    run = OptimizeDataset.no_workspace_objects.create(
        column=column,
        name="Column optimization",
        optimizer_algorithm="random_search",
        optimize_type="PromptTemplate",
        environment="Training",
        version="1.0",
        status="pending",
        organization=dataset.organization,
        workspace=dataset.workspace,
    )
    trial = DatasetOptimizationTrial.no_workspace_objects.create(
        optimization_run=run,
        trial_number=1,
        prompt="Trial prompt",
        average_score=0.5,
    )
    return run, trial, feature


def test_column_optimization_list_reflects_access_changes(
    auth_client,
    dataset,
    member,
    user,
    column_optimization,
):
    run, _, feature = column_optimization
    for level, expected in [
        ("view", [str(run.pk)]),
        ("none", []),
        ("view", [str(run.pk)]),
    ]:
        auth_client.force_authenticate(user=user)
        changed = put_access(auth_client, dataset, workspace_level=level)
        assert changed.status_code == 200
        auth_client.force_authenticate(user=member)
        response = auth_client.get("/model-hub/dataset-optimization/")
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["result"]["table"]] == expected
        assert response.json()["result"]["metadata"]["total_rows"] == len(expected)
    assert feature.call_count == 3


@pytest.mark.parametrize("suffix", ["", "steps/", "graph/", "trial/", "trial/prompt/"])
def test_column_optimization_identifier_reads_reflect_access_changes(
    auth_client,
    dataset,
    member,
    user,
    column_optimization,
    suffix,
):
    run, trial, _ = column_optimization
    suffix = suffix.replace("trial/", f"trial/{trial.pk}/")
    url = f"/model-hub/dataset-optimization/{run.pk}/{suffix}"
    for level, expected in [("view", 200), ("none", 403), ("view", 200)]:
        auth_client.force_authenticate(user=user)
        changed = put_access(auth_client, dataset, workspace_level=level)
        assert changed.status_code == 200
        auth_client.force_authenticate(user=member)
        response = auth_client.get(url)
        assert response.status_code == expected
        if expected == 403:
            assert response.json()["missing_permission"] == "view"
        elif suffix.endswith("prompt/"):
            assert response.json()["result"]["trial_prompt"] == "Trial prompt"


@pytest.mark.parametrize(
    "level, missing",
    [
        ("none", "view"),
        ("view", "run"),
        ("edit", "run"),
    ],
)
def test_column_optimization_stop_requires_run_permission(
    auth_client,
    dataset,
    member,
    user,
    column_optimization,
    monkeypatch,
    level,
    missing,
):
    from unittest.mock import Mock

    run, _, _ = column_optimization
    cancel = Mock(return_value=True)
    monkeypatch.setattr(
        "model_hub.views.dataset_optimization.cancel_dataset_optimization",
        cancel,
    )
    url = f"/model-hub/dataset-optimization/{run.pk}/stop/"
    assert put_access(auth_client, dataset, workspace_level=level).status_code == 200
    auth_client.force_authenticate(user=member)
    refused = auth_client.post(url, {}, format="json")
    assert refused.status_code == 403
    assert refused.json()["missing_permission"] == missing
    assert cancel.call_count == 0
    run.refresh_from_db()
    assert run.status == "pending"
    auth_client.force_authenticate(user=user)
    changed = put_access(auth_client, dataset, workspace_level="edit_run")
    assert changed.status_code == 200
    auth_client.force_authenticate(user=member)
    stopped = auth_client.post(url, {}, format="json")
    assert stopped.status_code == 200
    assert stopped.json()["result"] == {
        "success": True,
        "message": "Optimization cancelled successfully",
        "id": str(run.pk),
    }
    assert cancel.call_args.args == (str(run.pk),)
    run.refresh_from_db()
    assert run.status == "cancelled"


@pytest.mark.parametrize("hidden_by", ["workspace", "organization"])
def test_column_optimization_retains_tenant_scoping(
    auth_client,
    dataset,
    workspace,
    user,
    column_optimization,
    hidden_by,
):
    run, trial, _ = column_optimization
    changed = put_access(auth_client, dataset, workspace_level="edit_run")
    assert changed.status_code == 200
    changes = {"organization": Organization.objects.create(name="Other tenant")}
    if hidden_by == "workspace":
        changes = {
            "workspace": Workspace.no_workspace_objects.create(
                name="Other workspace",
                organization=workspace.organization,
                created_by=user,
            )
        }
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(**changes)
    root = "/model-hub/dataset-optimization/"
    listing = auth_client.get(root)
    assert listing.status_code == 200
    assert listing.json()["result"]["table"] == []
    for suffix in ["", "graph/", f"trial/{trial.pk}/prompt/"]:
        assert auth_client.get(f"{root}{run.pk}/{suffix}").status_code == 404
    stopped = auth_client.post(f"{root}{run.pk}/stop/", {}, format="json")
    assert stopped.status_code == 404


def test_column_optimization_retains_independent_feature_check(
    auth_client,
    dataset,
    column_optimization,
):
    from rest_framework.exceptions import PermissionDenied

    run, _, feature = column_optimization
    changed = put_access(auth_client, dataset, workspace_level="edit_run")
    assert changed.status_code == 200
    feature.side_effect = PermissionDenied("Optimization is unavailable")
    response = auth_client.get(f"/model-hub/dataset-optimization/{run.pk}/")
    assert response.status_code == 403
    assert response.json()["detail"] == "Optimization is unavailable"
    assert feature.call_count == 1


@pytest.mark.parametrize("level", ["view", "edit"])
def test_external_run_required_version_controls_creation_and_replay(
    auth_client,
    dataset,
    member,
    user,
    level,
):
    from model_hub.models.experiments import ExperimentRun

    version_id = save_version(auth_client, dataset, "External example")
    item = apps.get_model("model_hub", "DatasetVersionItem").objects.get(
        dataset_version_id=version_id,
    )
    body = {
        "run_id": str(uuid.uuid4()),
        "dataset_version_id": version_id,
        "expected_items": [{"example_id": str(item.example_id), "trial_number": 1}],
    }
    url = "/model-hub/experiment-runs/"
    assert put_access(auth_client, dataset, workspace_level=level).status_code == 200
    auth_client.force_authenticate(user=member)
    for _ in range(2):
        refused = auth_client.post(url, body, format="json")
        assert refused.status_code == 403
        assert refused.json()["missing_permission"] == "run"
        assert not ExperimentRun.no_workspace_objects.filter(pk=body["run_id"]).exists()
    auth_client.force_authenticate(user=user)
    changed = put_access(auth_client, dataset, workspace_level="edit_run")
    assert changed.status_code == 200
    auth_client.force_authenticate(user=member)
    created = auth_client.post(url, body, format="json")
    assert created.status_code == 200
    assert created.json()["result"]["id"] == body["run_id"]
    assert created.json()["result"]["dataset_version_id"] == version_id
    assert created.json()["result"]["experiment_id"] is None
    assert created.json()["result"]["expected_items"] == body["expected_items"]
    replay = auth_client.post(url, body, format="json")
    assert replay.status_code == 200
    assert replay.json() == created.json()
    assert ExperimentRun.no_workspace_objects.filter(pk=body["run_id"]).count() == 1
    auth_client.force_authenticate(user=user)
    assert put_access(auth_client, dataset, workspace_level=level).status_code == 200
    auth_client.force_authenticate(user=member)
    refused = auth_client.post(url, body, format="json")
    assert refused.status_code == 403
    assert refused.json()["missing_permission"] == "run"
    assert ExperimentRun.no_workspace_objects.filter(pk=body["run_id"]).count() == 1


@pytest.fixture
def shared_queue_item(dataset, workspace, user, member):
    from model_hub.models.annotation_queues import (
        AnnotationQueue,
        AnnotationQueueAnnotator,
        AnnotationQueueLabel,
        QueueItem,
    )
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.develop_dataset import Row

    queue = AnnotationQueue.no_workspace_objects.create(
        name="Dataset review",
        dataset=dataset,
        workspace=workspace,
        organization=workspace.organization,
        created_by=user,
        status="active",
        annotations_required=1,
        requires_review=False,
        auto_assign=False,
    )
    role = AnnotationQueueAnnotator.no_workspace_objects.create(
        queue=queue,
        user=member,
        role="annotator",
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Review",
        type="text",
        organization=workspace.organization,
        workspace=workspace,
        settings={"min_length": 0, "max_length": 1000, "placeholder": ""},
    )
    AnnotationQueueLabel.no_workspace_objects.create(
        queue=queue,
        label=label,
        required=True,
    )
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        dataset_row=Row.no_workspace_objects.create(
            dataset=dataset,
            order=1,
        ),
        source_type="dataset_row",
        organization=workspace.organization,
        workspace=workspace,
        assigned_to=member,
        status="pending",
    )
    return queue, item, label, role


def test_view_member_can_discuss_skip_annotate_and_complete(
    auth_client,
    dataset,
    member,
    shared_queue_item,
    monkeypatch,
):
    from model_hub.models.annotation_queues import QueueItemReviewComment
    from model_hub.models.score import Score

    monkeypatch.setattr(
        "model_hub.views.annotation_queues._notify_annotation_discussion",
        lambda *a: None,
    )
    queue, item, label, _ = shared_queue_item
    root = f"/model-hub/annotation-queues/{queue.pk}/items/{item.pk}/"
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    auth_client.force_authenticate(user=member)
    discussed = auth_client.post(
        f"{root}discussion/",
        {"comment": "Please review this answer"},
        format="json",
    )
    assert discussed.status_code == 200
    assert (
        QueueItemReviewComment.no_workspace_objects.get(
            queue_item=item,
            action="comment",
        ).comment
        == "Please review this answer"
    )
    skipped = auth_client.post(f"{root}skip/", {}, format="json")
    assert skipped.status_code == 200
    assert skipped.json()["result"] == {
        "skipped_item_id": str(item.pk),
        "next_item": None,
    }
    item.refresh_from_db()
    assert item.status == "skipped"
    submitted = auth_client.post(
        f"{root}annotations/submit/",
        {
            "annotations": [{"label_id": str(label.pk), "value": {"text": "Useful"}}],
        },
        format="json",
    )
    assert submitted.status_code == 200
    score = Score.no_workspace_objects.get(
        queue_item=item,
        annotator=member,
        label=label,
    )
    assert score.value == {"text": "Useful"}
    completed = auth_client.post(f"{root}complete/", {}, format="json")
    assert completed.status_code == 200
    assert completed.json()["result"] == {
        "completed_item_id": str(item.pk),
        "next_item": None,
    }
    item.refresh_from_db()
    assert item.status == "completed"


@pytest.mark.parametrize("action", ["annotations/submit", "complete"])
def test_workspace_viewer_cannot_score_even_with_queue_role(
    auth_client,
    dataset,
    member,
    organization,
    workspace,
    shared_queue_item,
    action,
):
    from model_hub.models.score import Score

    queue, item, label, _ = shared_queue_item
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    demote(member, organization, workspace)
    auth_client.force_authenticate(user=member)
    body = {"annotations": [{"label_id": str(label.pk), "value": {"text": "Useful"}}]}
    response = auth_client.post(
        f"/model-hub/annotation-queues/{queue.pk}/items/{item.pk}/{action}/",
        body if action == "annotations/submit" else {},
        format="json",
    )
    assert response.status_code == 403
    assert response.json()["missing_permission"] == "score"
    assert response.json()["error"] == (
        "Viewers can't score review items. Ask a workspace member."
    )
    assert not Score.no_workspace_objects.filter(queue_item=item).exists()
    item.refresh_from_db()
    assert item.status == "pending"


@pytest.mark.parametrize(
    "action, message",
    [
        ("discussion", "Only queue members can discuss this item."),
        ("skip", "Only queue members can skip items in this queue."),
        ("annotations/submit", "Only queue annotators or managers can annotate items."),
        ("complete", "Only queue annotators or managers can annotate items."),
    ],
)
def test_view_member_still_needs_queue_role(
    auth_client,
    dataset,
    member,
    shared_queue_item,
    action,
    message,
):
    queue, item, label, role = shared_queue_item
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    if action == "complete":
        from model_hub.models.score import Score

        Score.no_workspace_objects.create(
            source_type="dataset_row",
            dataset_row=item.dataset_row,
            queue_item=item,
            label=label,
            annotator=member,
            value={"text": "Useful"},
            organization=dataset.organization,
            workspace=dataset.workspace,
        )
    role.delete()
    auth_client.force_authenticate(user=member)
    body = (
        {"comment": "Review"}
        if action == "discussion"
        else (
            {"annotations": [{"label_id": str(label.pk), "value": {"text": "Useful"}}]}
            if action == "annotations/submit"
            else {}
        )
    )
    response = auth_client.post(
        f"/model-hub/annotation-queues/{queue.pk}/items/{item.pk}/{action}/",
        body,
        format="json",
    )
    assert response.status_code == 403
    assert response.json()["error"] == message
    item.refresh_from_db()
    assert item.status == "pending"


@pytest.mark.parametrize("linked", ["external", "draft", "native"])
def test_public_mixed_experiment_preserves_unrepresented_legacy_outputs(
    auth_client,
    api_client,
    dataset,
    workspace,
    user,
    linked,
):
    from model_hub.models.develop_dataset import Cell, Column, Row
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
    from model_hub.models.experiments import (
        ExperimentDatasetTable,
        ExperimentRun,
        ExperimentRunItem,
        ExperimentsTable,
    )
    from model_hub.models.native_experiment_runs import (
        NativeExampleBinding,
        NativeExperimentSnapshot,
        NativeRunBinding,
    )

    source = Row.no_workspace_objects.create(dataset=dataset, order=1)
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {
            "items": [
                {
                    "input": {"question": "Mixed example"},
                    "legacy_row_id": str(source.pk),
                }
            ]
        },
        format="json",
    )
    assert saved.status_code == 201
    item = apps.get_model("model_hub", "DatasetVersionItem").objects.get(
        dataset_version_id=saved.json()["result"]["id"],
    )
    snapshot = Dataset.no_workspace_objects.create(
        name="Snapshot",
        workspace=workspace,
        organization=workspace.organization,
        user=user,
        column_order=[],
        column_config={},
    )
    row = Row.no_workspace_objects.create(dataset=snapshot, order=1)
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        snapshot_dataset=snapshot,
        user=user,
        name="Mixed experiment",
    )
    identity = NativeExperimentSnapshot.objects.create(
        experiment=experiment,
        snapshot_dataset=snapshot,
        dataset_version=item.dataset_version,
    )
    NativeExampleBinding.objects.create(
        snapshot=identity,
        source_row_id=source.pk,
        snapshot_row=row,
        version_item=item,
        row_order=1,
    )
    represented = ExperimentDatasetTable.no_workspace_objects.create(
        experiment=experiment,
        name="Represented",
    )
    retained = ExperimentDatasetTable.no_workspace_objects.create(
        experiment=experiment,
        name="Retained",
    )
    output = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Recorded",
        source="experiment",
        data_type="text",
        source_id=str(represented.pk),
    )
    legacy = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Legacy",
        source="experiment",
        data_type="text",
        source_id=str(retained.pk),
    )
    sibling = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Sibling",
        source="experiment",
        data_type="text",
        source_id=str(represented.pk),
    )
    evaluation = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Quality",
        source="experiment_evaluation",
        data_type="text",
        source_id=f"{retained.pk}-sourceid-{uuid.uuid4()}",
    )
    represented.columns.add(output, sibling)
    retained.columns.add(legacy, evaluation)
    for column, value in [
        (output, "Old output"),
        (sibling, "Sibling output"),
        (legacy, "Legacy answer"),
        (evaluation, "0.75"),
    ]:
        Cell.no_workspace_objects.create(
            dataset=snapshot,
            row=row,
            column=column,
            value=value,
        )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Correctness",
        template=EvalTemplate.no_workspace_objects.create(
            name="Correctness",
        ),
        dataset=snapshot,
        organization=workspace.organization,
        workspace=workspace,
    )
    evaluator = str(uuid.uuid4())
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=item.dataset_version,
        experiment=experiment,
        task_kind="external",
        status="draft" if linked == "draft" else "completed",
        evaluator_versions=[
            {
                "metric_id": str(metric.pk),
                "evaluator_version_id": evaluator,
                "output_type_normalized": "pass_fail",
            }
        ],
    )
    if linked != "draft":
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=item.example_id,
            status="completed",
            output="Run output",
            score_refs=[
                {
                    "metric_id": str(metric.pk),
                    "evaluator_version_id": evaluator,
                    "value": 1,
                    "status": "assessed",
                }
            ],
        )
    if linked == "native":
        NativeRunBinding.objects.create(
            run=run,
            snapshot=identity,
            variant=represented,
            output_column=output,
            execution_id=uuid.uuid4(),
            native_config_id=uuid.uuid4(),
            request_hash="a" * 64,
        )
    assert (
        auth_client.put(
            policy_url(workspace),
            {"public_links": True},
            format="json",
        ).status_code
        == 200
    )
    created = create_link(
        auth_client,
        dataset,
        include={
            "rows": True,
            "experiments": True,
            "feedback": False,
        },
    )
    assert created.status_code == 201
    response = api_client.get(f"/tracer/shared/{created.json()['result']['token']}/")
    assert response.status_code == 200
    projected = response.json()["data"]["experiments"]
    entries = {
        entry["run_id"]: entry for entry in projected["results"][str(item.example_id)]
    }
    legacy_id = f"legacy:{retained.pk}:{legacy.pk}"
    assert entries[legacy_id] == {
        "run_id": legacy_id,
        "output": "Legacy answer",
        "evals": [
            {
                "key": str(evaluation.pk),
                "name": "Quality",
                "value": 0.75,
                "passed": None,
                "status": "assessed",
                "display": "0.75",
            }
        ],
    }
    sibling_id = f"legacy:{represented.pk}:{sibling.pk}"
    assert entries[sibling_id]["output"] == "Sibling output"
    old_id = f"legacy:{represented.pk}:{output.pk}"
    expected_ids = {legacy_id, sibling_id}
    if linked != "native":
        expected_ids.add(old_id)
        assert entries[old_id]["output"] == "Old output"
    if linked != "draft":
        expected_ids.add(str(run.pk))
        assert entries[str(run.pk)] == {
            "run_id": str(run.pk),
            "output": "Run output",
            "evals": [
                {
                    "key": str(metric.pk),
                    "name": "Correctness",
                    "value": 1,
                    "passed": True,
                    "status": "assessed",
                    "display": "Pass",
                }
            ],
        }
    assert set(entries) == expected_ids
    summaries = {entry["run_id"]: entry for entry in projected["runs"]}
    assert summaries[legacy_id]["metrics"] == [
        {
            "key": str(evaluation.pk),
            "name": "Quality",
            "avg": 0.75,
            "pass_rate": None,
        }
    ]
    assert summaries[legacy_id]["scored"] == 1
    if linked != "draft":
        assert summaries[str(run.pk)]["metrics"] == [
            {
                "key": str(metric.pk),
                "name": "Correctness",
                "avg": 1.0,
                "pass_rate": 1.0,
            }
        ]


@pytest.fixture(
    params=[
        "row",
        "snapshot",
        "prototype",
        "queue_row",
        "queue_prototype",
        "queue_dataset",
        "queue_sibling",
        "queue_sibling_prototype",
    ]
)
def saved_dataset_score(request, dataset, member, shared_queue_item):
    from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
    from model_hub.models.score import Score

    queue, item, label, _ = shared_queue_item
    AnnotationQueue.no_workspace_objects.filter(pk=queue.pk).update(dataset=None)
    QueueItem.no_workspace_objects.filter(pk=item.pk).update(
        source_type="trace",
        dataset_row=None,
        trace_id=uuid.uuid4(),
    )
    item.refresh_from_db()
    source = {"source_type": "trace", "trace_id": item.trace_id}
    provenance = {}
    if request.param in {"row", "snapshot"}:
        parent = dataset
        if request.param == "snapshot":
            parent = Dataset.no_workspace_objects.create(
                name="Review snapshot",
                organization=dataset.organization,
                workspace=dataset.workspace,
                user=dataset.user,
            )
            apps.get_model("model_hub", "ExperimentsTable").no_workspace_objects.create(
                dataset=dataset,
                snapshot_dataset=parent,
                user=dataset.user,
                name="Saved experiment",
            )
        source = {
            "source_type": "dataset_row",
            "dataset_row": apps.get_model(
                "model_hub", "Row"
            ).no_workspace_objects.create(
                dataset=parent,
                order=2,
            ),
        }
    elif request.param in {"prototype", "queue_prototype", "queue_sibling_prototype"}:
        run = apps.get_model("model_hub", "RunPrompter").no_workspace_objects.create(
            dataset=dataset,
            name="Reviewed prompt",
            model="test-model",
            messages=[],
            organization=dataset.organization,
            workspace=dataset.workspace,
        )
        if request.param == "prototype":
            source = {"source_type": "prototype_run", "prototype_run": run}
        elif request.param == "queue_sibling_prototype":
            QueueItem.no_workspace_objects.create(
                queue=queue,
                source_type="prototype_run",
                prototype_run=run,
                organization=dataset.organization,
                workspace=dataset.workspace,
            )
            provenance = {"queue_item": item}
        else:
            # Historical scores may retain only their queue's source provenance.
            QueueItem.no_workspace_objects.filter(pk=item.pk).update(
                source_type="prototype_run",
                trace_id=None,
                prototype_run=run,
            )
            provenance = {"queue_item": item}
    else:
        provenance = {"queue_item": item}
        if request.param == "queue_dataset":
            AnnotationQueue.no_workspace_objects.filter(pk=queue.pk).update(
                dataset=dataset,
            )
        else:
            row = apps.get_model("model_hub", "Row").no_workspace_objects.create(
                dataset=dataset,
                order=2,
            )
            if request.param == "queue_row":
                QueueItem.no_workspace_objects.filter(pk=item.pk).update(
                    source_type="dataset_row",
                    trace_id=None,
                    dataset_row=row,
                )
            else:
                QueueItem.no_workspace_objects.create(
                    queue=queue,
                    source_type="dataset_row",
                    dataset_row=row,
                    organization=dataset.organization,
                    workspace=dataset.workspace,
                )
    return Score.no_workspace_objects.create(
        **source,
        **provenance,
        label=label,
        annotator=member,
        value={"text": "Saved review"},
        notes="Original note",
        organization=dataset.organization,
        workspace=dataset.workspace,
    )


def test_saved_score_reads_follow_sharing_changes(
    auth_client,
    dataset,
    member,
    user,
    saved_dataset_score,
):
    score = saved_dataset_score
    root = "/model-hub/scores/"
    for level, expected in [
        ("view", [str(score.pk)]),
        ("none", []),
        ("view", [str(score.pk)]),
    ]:
        auth_client.force_authenticate(user=user)
        changed = put_access(auth_client, dataset, workspace_level=level)
        assert changed.status_code == 200
        auth_client.force_authenticate(user=member)
        listed = auth_client.get(root)
        assert listed.status_code == 200
        assert [entry["id"] for entry in listed.json()["results"]] == expected
        assert listed.json()["count"] == len(expected)
        detail = auth_client.get(f"{root}{score.pk}/")
        assert detail.status_code == (200 if expected else 403)
        if expected:
            assert detail.json()["value"] == {"text": "Saved review"}
            assert detail.json()["notes"] == "Original note"
        else:
            assert detail.json()["missing_permission"] == "view"
            assert detail.json()["dataset_id"] == str(dataset.pk)
        source = auth_client.get(
            f"{root}for-source/",
            {
                "source_type": score.source_type,
                "source_id": str(score.get_source_id()),
            },
        )
        if level == "none" and score.source_type == "dataset_row":
            assert source.status_code == 403
            assert source.json()["missing_permission"] == "view"
        else:
            assert source.status_code == 200
            assert [entry["id"] for entry in source.json()["result"]] == expected


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_saved_score_identifier_mutations_follow_grant_revocation(
    auth_client,
    dataset,
    member,
    user,
    saved_dataset_score,
    method,
):
    score = saved_dataset_score
    url = f"/model-hub/scores/{score.pk}/"
    assert (
        put_access(
            auth_client,
            dataset,
            workspace_level="view",
            grants=[{"user_id": str(member.pk), "level": "none"}],
        ).status_code
        == 200
    )
    auth_client.force_authenticate(user=member)
    body = {"value": {"text": "Updated review"}, "notes": "Updated note"}
    refused = getattr(auth_client, method)(url, body, format="json")
    assert refused.status_code == 403
    assert refused.json()["missing_permission"] == "view"
    assert refused.json()["error"] == "You need view access to this dataset."
    score.refresh_from_db()
    assert score.value == {"text": "Saved review"}
    assert score.value_history == []
    assert score.notes == "Original note"
    assert score.deleted is False
    auth_client.force_authenticate(user=user)
    changed = put_access(
        auth_client,
        dataset,
        grants=[{"user_id": str(member.pk), "level": None}],
    )
    assert changed.status_code == 200
    auth_client.force_authenticate(user=member)
    accepted = getattr(auth_client, method)(url, body, format="json")
    assert accepted.status_code == 200
    score.refresh_from_db()
    if method == "delete":
        assert accepted.json() == {"status": True, "result": {"deleted": True}}
        assert score.deleted is True
    else:
        assert accepted.json()["id"] == str(score.pk)
        assert accepted.json()["value"] == {"text": "Updated review"}
        assert score.value == {"text": "Updated review"}
        assert score.notes == "Updated note"
        assert score.value_history[0]["value"] == {"text": "Saved review"}


@pytest.mark.parametrize("hidden_by", ["workspace", "organization"])
@pytest.mark.parametrize("target", ["score", "dataset"])
def test_saved_score_preserves_tenant_hiding(
    auth_client,
    dataset,
    member,
    user,
    saved_dataset_score,
    hidden_by,
    target,
):
    from model_hub.models.score import Score

    score = saved_dataset_score
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    if hidden_by == "workspace":
        changes = {
            "workspace": Workspace.no_workspace_objects.create(
                name="Other score workspace",
                organization=dataset.organization,
                created_by=user,
            )
        }
    else:
        changes = {"organization": Organization.objects.create(name="Other tenant")}
    if target == "score":
        Score.no_workspace_objects.filter(pk=score.pk).update(**changes)
    else:
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(**changes)
    auth_client.force_authenticate(user=member)
    root = "/model-hub/scores/"
    response = auth_client.get(root)
    assert response.status_code == 200
    assert response.json()["results"] == []
    for method in ["get", "put", "patch", "delete"]:
        response = getattr(auth_client, method)(
            f"{root}{score.pk}/",
            {"value": {"text": "Not allowed"}},
            format="json",
        )
        assert response.status_code == 404
    score.refresh_from_db()
    assert score.value == {"text": "Saved review"}
    assert score.deleted is False


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_saved_score_keeps_annotator_ownership(
    auth_client,
    dataset,
    member,
    user,
    saved_dataset_score,
    method,
):
    from model_hub.models.score import Score

    score = saved_dataset_score
    Score.no_workspace_objects.filter(pk=score.pk).update(annotator=user)
    assert put_access(auth_client, dataset, workspace_level="view").status_code == 200
    auth_client.force_authenticate(user=member)
    response = getattr(auth_client, method)(
        f"/model-hub/scores/{score.pk}/",
        {"value": {"text": "Not mine"}},
        format="json",
    )
    assert response.status_code == 400
    verb = "delete" if method == "delete" else "update"
    assert response.json()["error"] == (
        f"You do not have permission to {verb} this score."
    )
    score.refresh_from_db()
    assert score.value == {"text": "Saved review"}
    assert score.deleted is False


def test_non_dataset_score_is_unchanged_by_dataset_revocation(
    auth_client,
    dataset,
    member,
    shared_queue_item,
):
    from model_hub.models.score import Score

    _, _, label, _ = shared_queue_item
    score = Score.no_workspace_objects.create(
        source_type="trace",
        trace_id=uuid.uuid4(),
        label=label,
        annotator=member,
        value={"text": "Independent review"},
        organization=dataset.organization,
        workspace=dataset.workspace,
    )
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    auth_client.force_authenticate(user=member)
    root = "/model-hub/scores/"
    listed = auth_client.get(root)
    assert listed.status_code == 200
    assert [entry["id"] for entry in listed.json()["results"]] == [str(score.pk)]
    source = auth_client.get(
        f"{root}for-source/",
        {
            "source_type": "trace",
            "source_id": str(score.trace_id),
        },
    )
    assert source.status_code == 200
    assert [entry["id"] for entry in source.json()["result"]] == [str(score.pk)]
    detail = auth_client.get(f"{root}{score.pk}/")
    assert detail.status_code == 200
    assert detail.json()["value"] == {"text": "Independent review"}
    updated = auth_client.patch(
        f"{root}{score.pk}/",
        {"notes": "Still writable"},
        format="json",
    )
    assert updated.status_code == 200
    assert updated.json()["notes"] == "Still writable"
    removed = auth_client.delete(f"{root}{score.pk}/")
    assert removed.status_code == 200
    assert removed.json() == {"status": True, "result": {"deleted": True}}
    score.refresh_from_db()
    assert score.deleted is True
    assert score.notes == "Still writable"


@pytest.fixture
def score_post_context(dataset, member, user, shared_queue_item, monkeypatch):
    from types import SimpleNamespace

    from model_hub.models.ai_model import AIModel
    from model_hub.models.annotation_queues import (
        AnnotationQueue,
        QueueItem,
        QueueItemNote,
    )
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.score import Score
    from tracer.models.project import Project

    def make(kind, default=False):
        queue, item, label, _ = shared_queue_item
        AnnotationsLabels.no_workspace_objects.filter(pk=label.pk).update(
            allow_notes=True,
        )
        parent = dataset
        if kind in {"snapshot", "queue_snapshot"}:
            parent = Dataset.no_workspace_objects.create(
                name="Score snapshot",
                organization=dataset.organization,
                workspace=dataset.workspace,
                user=user,
            )
            apps.get_model("model_hub", "ExperimentsTable").no_workspace_objects.create(
                dataset=dataset,
                snapshot_dataset=parent,
                user=user,
                name="Scored experiment",
            )
        row = apps.get_model("model_hub", "Row").no_workspace_objects.create(
            dataset=parent,
            order=2,
        )
        source = {"source_type": "dataset_row", "dataset_row": row}
        queue_fields = {"dataset": parent if default else None, "is_default": default}
        if kind == "prototype":
            run = apps.get_model(
                "model_hub",
                "RunPrompter",
            ).no_workspace_objects.create(
                dataset=dataset,
                name="Scored prompt",
                model="test-model",
                messages=[],
                organization=dataset.organization,
                workspace=dataset.workspace,
            )
            source = {"source_type": "prototype_run", "prototype_run": run}
        elif kind.startswith("queue_") or kind == "independent":
            project = Project.no_workspace_objects.create(
                name="Score provenance",
                organization=dataset.organization,
                workspace=dataset.workspace,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            )
            trace_id = uuid.uuid4()

            def root_span(source_id, *, project_ids=None):
                if str(source_id) == str(trace_id) and str(project.pk) in (
                    project_ids or []
                ):
                    return SimpleNamespace(project_id=project.pk)
                return None

            # Stub only the external trace read; real tenant/project and queue
            # resolvers, authorization, persistence and serialization still run.
            monkeypatch.setattr(
                "model_hub.utils.annotation_queue_helpers._ch_root_span_for_trace",
                root_span,
            )
            source = {"source_type": "trace", "trace_id": trace_id}
            queue_fields.update(project=project, dataset=None)
            if kind == "queue_dataset":
                queue_fields["dataset"] = dataset
            elif kind in {"queue_row", "queue_snapshot", "queue_prototype"}:
                sibling = {"source_type": "dataset_row", "dataset_row": row}
                if kind == "queue_prototype":
                    run = apps.get_model(
                        "model_hub",
                        "RunPrompter",
                    ).no_workspace_objects.create(
                        dataset=dataset,
                        name="Queue prompt",
                        model="test-model",
                        messages=[],
                        organization=dataset.organization,
                        workspace=dataset.workspace,
                    )
                    sibling = {"source_type": "prototype_run", "prototype_run": run}
                QueueItem.no_workspace_objects.create(
                    queue=queue,
                    **sibling,
                    organization=dataset.organization,
                    workspace=dataset.workspace,
                )
        AnnotationQueue.no_workspace_objects.filter(pk=queue.pk).update(**queue_fields)
        QueueItem.no_workspace_objects.filter(pk=item.pk).update(
            **{"dataset_row": None, **source},
        )
        item.refresh_from_db()
        history = [
            {"value": {"text": "Earlier review"}, "at": "2026-01-01T00:00:00+00:00"}
        ]
        score = Score.no_workspace_objects.create(
            **source,
            queue_item=item,
            label=label,
            annotator=member,
            value={"text": "Saved review"},
            notes="Original note",
            value_history=history,
            organization=dataset.organization,
            workspace=dataset.workspace,
        )
        note = QueueItemNote.no_workspace_objects.create(
            queue_item=item,
            annotator=member,
            notes="Original item note",
            organization=dataset.organization,
            workspace=dataset.workspace,
        )
        return score, note

    return make


def score_post_body(score, bulk, explicit=True):
    body = {"source_type": score.source_type, "source_id": str(score.get_source_id())}
    answer = {
        "label_id": str(score.label_id),
        "value": {"text": "Updated review"},
        "notes": "Updated note",
    }
    body.update(
        {"scores": [answer], "span_notes": "Updated item note"} if bulk else answer
    )
    if explicit:
        body["queue_item_id"] = str(score.queue_item_id)
    return body


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("revocation", ["workspace", "grant"])
@pytest.mark.parametrize(
    "kind, default",
    [
        ("row", False),
        ("row", True),
        ("snapshot", False),
        ("snapshot", True),
        ("prototype", False),
        ("queue_dataset", False),
        ("queue_dataset", True),
        ("queue_row", False),
        ("queue_row", True),
        ("queue_prototype", False),
        ("queue_prototype", True),
        ("queue_snapshot", False),
        ("queue_snapshot", True),
    ],
)
def test_saved_score_posts_follow_sharing_revocation_and_restoration(
    auth_client,
    dataset,
    member,
    user,
    score_post_context,
    bulk,
    revocation,
    kind,
    default,
):
    from model_hub.models.annotation_queues import AnnotationQueueAnnotator
    from model_hub.models.score import Score

    score, note = score_post_context(kind, default)
    before = (
        score.value,
        score.notes,
        score.value_history,
        score.updated_at,
        score.value_updated_at,
    )
    role = AnnotationQueueAnnotator.no_workspace_objects.get(
        queue_id=score.queue_item.queue_id,
        user=member,
    )
    roles_before = (role.role, role.roles, role.updated_at)
    changed = put_access(
        auth_client,
        dataset,
        workspace_level="none" if revocation == "workspace" else "view",
        grants=(
            [{"user_id": str(member.pk), "level": "none"}]
            if revocation == "grant"
            else []
        ),
    )
    assert changed.status_code == 200
    auth_client.force_authenticate(user=member)
    url = "/model-hub/scores/bulk/" if bulk else "/model-hub/scores/"
    body = score_post_body(score, bulk, explicit=not default)
    refused = auth_client.post(url, body, format="json")
    assert refused.status_code == 403
    assert refused.json()["error"] == "You need view access to this dataset."
    assert refused.json()["missing_permission"] == "view"
    assert refused.json()["dataset_id"] == str(dataset.pk)
    assert set(refused.json()) == {
        "status",
        "error",
        "result",
        "code",
        "missing_permission",
        "dataset_id",
        "dataset_name",
        "ask",
        "requested",
    }
    for evidence in [
        "Saved review",
        "Earlier review",
        "Original note",
        "value_history",
        str(score.pk),
    ]:
        assert evidence not in refused.content.decode()
    score.refresh_from_db()
    assert (
        score.value,
        score.notes,
        score.value_history,
        score.updated_at,
        score.value_updated_at,
    ) == before
    assert Score.no_workspace_objects.filter(queue_item=score.queue_item).count() == 1
    note.refresh_from_db()
    assert (note.notes, note.deleted) == ("Original item note", False)
    role.refresh_from_db()
    assert (role.role, role.roles, role.updated_at) == roles_before
    auth_client.force_authenticate(user=user)
    restored = put_access(
        auth_client,
        dataset,
        workspace_level="view",
        grants=[{"user_id": str(member.pk), "level": None}],
    )
    assert restored.status_code == 200
    auth_client.force_authenticate(user=member)
    accepted = auth_client.post(url, body, format="json")
    assert accepted.status_code == 200
    result = accepted.json()["result"]
    if bulk:
        assert result["errors"] == []
        assert result["failed_labels"] == []
        assert result["failed_reasons"] == {}
        assert result["success_labels"] == [str(score.label_id)]
        assert len(result["scores"]) == 1
        result = result["scores"][0]
    expected_history = before[2] + [{"value": before[0], "at": before[3].isoformat()}]
    assert result["id"] == str(score.pk)
    assert result["value"] == {"text": "Updated review"}
    assert result["notes"] == "Updated note"
    assert result["value_history"] == expected_history
    score.refresh_from_db()
    assert (score.value, score.notes, score.value_history) == (
        {"text": "Updated review"},
        "Updated note",
        expected_history,
    )
    assert Score.no_workspace_objects.filter(queue_item=score.queue_item).count() == 1
    note.refresh_from_db()
    assert note.notes == ("Updated item note" if bulk else "Original item note")


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("default", [False, True])
@pytest.mark.parametrize("same_annotator", [False, True])
def test_non_dataset_score_posts_keep_annotator_scope(
    auth_client,
    dataset,
    member,
    user,
    score_post_context,
    bulk,
    default,
    same_annotator,
):
    from model_hub.models.score import Score

    score, _ = score_post_context("independent", default)
    if not same_annotator:
        Score.no_workspace_objects.filter(pk=score.pk).update(annotator=user)
    before = (score.value, score.notes, score.value_history)
    previous_at = score.updated_at.isoformat()
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    auth_client.force_authenticate(user=member)
    response = auth_client.post(
        "/model-hub/scores/bulk/" if bulk else "/model-hub/scores/",
        score_post_body(score, bulk, explicit=not default),
        format="json",
    )
    assert response.status_code == 200
    result = response.json()["result"]
    if bulk:
        assert result["errors"] == []
        assert len(result["scores"]) == 1
        result = result["scores"][0]
    own = Score.no_workspace_objects.get(queue_item=score.queue_item, annotator=member)
    assert result["id"] == str(own.pk)
    assert result["annotator"] == str(member.pk)
    assert result["value"] == {"text": "Updated review"}
    assert result["notes"] == "Updated note"
    expected_history = (
        before[2] + [{"value": before[0], "at": previous_at}] if same_annotator else []
    )
    assert result["value_history"] == expected_history
    score.refresh_from_db()
    if same_annotator:
        assert own.pk == score.pk
        assert (score.value, score.notes, score.value_history) == (
            {"text": "Updated review"},
            "Updated note",
            expected_history,
        )
        assert score.annotator_id == member.pk
    else:
        assert (score.value, score.notes, score.value_history) == before
        assert score.annotator_id == user.pk


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("hidden_by", ["workspace", "organization"])
@pytest.mark.parametrize("kind", ["prototype", "queue_dataset"])
def test_score_posts_hide_foreign_dataset_parents(
    auth_client,
    dataset,
    member,
    user,
    score_post_context,
    bulk,
    hidden_by,
    kind,
):
    score, note = score_post_context(kind)
    before = (score.value, score.notes, score.value_history)
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    if hidden_by == "workspace":
        changes = {
            "workspace": Workspace.no_workspace_objects.create(
                name="Other score workspace",
                organization=dataset.organization,
                created_by=user,
            )
        }
    else:
        changes = {"organization": Organization.objects.create(name="Other tenant")}
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(**changes)
    auth_client.force_authenticate(user=member)
    response = auth_client.post(
        "/model-hub/scores/bulk/" if bulk else "/model-hub/scores/",
        score_post_body(score, bulk),
        format="json",
    )
    assert response.status_code == 404
    assert response.json() == {
        "status": False,
        "error": "Dataset not found",
        "result": "Dataset not found",
    }
    score.refresh_from_db()
    assert (score.value, score.notes, score.value_history) == before
    note.refresh_from_db()
    assert (note.notes, note.deleted) == ("Original item note", False)


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("target", ["source", "queue_item"])
@pytest.mark.parametrize("hidden_by", ["workspace", "organization"])
def test_score_posts_preserve_resolved_source_and_queue_tenancy(
    auth_client,
    dataset,
    member,
    user,
    score_post_context,
    bulk,
    target,
    hidden_by,
):
    from model_hub.models.annotation_queues import QueueItem

    score, note = score_post_context("prototype")
    before = (score.value, score.notes, score.value_history)
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 200
    if hidden_by == "workspace":
        changes = {
            "workspace": Workspace.no_workspace_objects.create(
                name="Other source workspace",
                organization=dataset.organization,
                created_by=user,
            )
        }
    else:
        changes = {"organization": Organization.objects.create(name="Other tenant")}
    if target == "source":
        type(score.prototype_run).no_workspace_objects.filter(
            pk=score.prototype_run_id,
        ).update(**changes)
    else:
        QueueItem.no_workspace_objects.filter(pk=score.queue_item_id).update(**changes)
        # The source is readable; a foreign explicit item must still be refused.
        changed = put_access(auth_client, dataset, workspace_level="view")
        assert changed.status_code == 200
    auth_client.force_authenticate(user=member)
    response = auth_client.post(
        "/model-hub/scores/bulk/" if bulk else "/model-hub/scores/",
        score_post_body(score, bulk),
        format="json",
    )
    assert response.status_code == (404 if target == "source" else 400)
    assert response.json()["error"] == (
        f"Source not found: prototype_run={score.prototype_run_id}"
        if target == "source"
        else "Cannot resolve a default annotation queue for this source. "
        "Pass an explicit queue_item_id or score from a queue flow."
    )
    score.refresh_from_db()
    assert (score.value, score.notes, score.value_history) == before
    note.refresh_from_db()
    assert (note.notes, note.deleted) == ("Original item note", False)
