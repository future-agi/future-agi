"""Dataset access and the workspace sharing policy: the Share dialog's wire
contracts, and refusal across organizations and workspaces."""

import uuid
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import generate_encrypted_message
from accounts.models.audit_log import AuditLog
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.develop_dataset import Dataset
from model_hub.tests.dataset_collab_tenants import make_client, make_tenant
from model_hub.views.dataset_share import (
    DatasetAccessView,
    WorkspaceSharingPolicyView,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.shared_link import SharedLink

pytestmark = pytest.mark.django_db

LEVELS = [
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
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="member-test-password",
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
    return DatasetAccessRecord.objects.get(dataset=dataset)


def saved_access(dataset, granted_by, workspace_level="edit_run", **levels_by_person):
    """An access record as an earlier build stored it."""
    return DatasetAccessRecord.objects.create(
        dataset=dataset,
        workspace_level=workspace_level,
        grants=[
            {
                "user_id": person,
                "level": level,
                "granted_by": {"id": str(granted_by.pk), "name": granted_by.name},
                "granted_at": timezone.now().isoformat(),
            }
            for person, level in levels_by_person.items()
        ],
    )


def demote(user, organization, workspace):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=Level.VIEWER, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(level=Level.WORKSPACE_VIEWER, role="workspace_viewer")


def test_routes_resolve_to_the_sharing_views(dataset, workspace):
    assert resolve(access_url(dataset)).func.view_class is DatasetAccessView
    assert resolve(policy_url(workspace)).func.view_class is (
        WorkspaceSharingPolicyView
    )


def test_access_read_has_exact_form_fields(auth_client, dataset, workspace, user):
    response = auth_client.get(access_url(dataset))
    assert response.status_code == 200
    assert response.json() == {
        "dataset_id": str(dataset.pk),
        "dataset_name": "Shared examples",
        "workspace": {"id": str(workspace.pk), "name": workspace.name},
        "workspace_level": "edit_run",
        "levels": LEVELS,
        "grant_levels": [
            {
                "key": "manage",
                "label": "Manage",
                "perms": ["view", "download", "edit", "run", "manage"],
            },
            *LEVELS,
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
    # A read never creates the access record.
    assert not DatasetAccessRecord.objects.filter(dataset=dataset).exists()


def test_workspace_member_has_default_access_without_a_record(
    auth_client, dataset, member
):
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
    assert not DatasetAccessRecord.objects.filter(dataset=dataset).exists()


@pytest.mark.parametrize(
    "data",
    [
        *(
            {"workspace_level": level}
            for level in ("none", "view", "view_download", "edit")
        ),
        *(
            {"grants": [{"level": level}]}
            for level in ("none", "view", "view_download", "edit", "edit_run", "manage")
        ),
        {"workspace_level": "edit_run", "grants": [{"level": "none"}]},
    ],
)
def test_a_dataset_is_open_to_everyone_in_its_workspace(
    auth_client, dataset, member, workspace, data
):
    grants = [{**grant, "user_id": str(member.pk)} for grant in data.get("grants", [])]
    response = put_access(auth_client, dataset, **{**data, "grants": grants})
    assert response.status_code == 409
    message = (
        "Access levels for a single dataset can't be set in this version. "
        f"Everyone in {workspace.name} has access to this dataset, "
        "as their workspace role allows."
    )
    assert response.json() == {"status": False, "error": message, "result": message}
    assert not DatasetAccessRecord.objects.filter(dataset=dataset).exists()

    auth_client.force_authenticate(user=member)
    mine = auth_client.get(access_url(dataset)).json()["me"]
    assert (mine["level"], mine["requestable"]) == ("edit_run", [])


def test_the_level_everyone_has_can_be_saved_and_leaves_nothing_to_ask_for(
    auth_client, dataset, member
):
    saved = put_access(auth_client, dataset, workspace_level="edit_run")
    assert saved.status_code == 200
    auth_client.force_authenticate(user=member)
    assert auth_client.get(access_url(dataset)).json()["me"]["level"] == "edit_run"
    for permission in ("view", "download", "edit", "run"):
        asked = auth_client.post(
            access_url(dataset), {"request": permission}, format="json"
        )
        assert asked.status_code == 409
    assert record(dataset).requests == []


def test_opening_a_dataset_again_grants_its_open_requests(
    auth_client, dataset, member, user
):
    saved_access(dataset, user, "none")
    auth_client.force_authenticate(user=member)
    asked = auth_client.post(access_url(dataset), {"request": "run"}, format="json")
    assert asked.status_code == 201
    auth_client.force_authenticate(user=user)
    opened = put_access(auth_client, dataset, workspace_level="edit_run")
    assert (opened.status_code, opened.json()["requests"]) == (200, [])
    assert record(dataset).requests[0]["status"] == "granted"
    auth_client.force_authenticate(user=member)
    assert auth_client.get(access_url(dataset)).json()["me"]["level"] == "edit_run"


def test_saved_access_is_read_and_removing_a_grant_restores_workspace(
    auth_client,
    dataset,
    member,
    user,
):
    saved_access(dataset, user, "view", **{str(member.pk): "edit"})
    body = auth_client.get(access_url(dataset)).json()
    assert body["grants"] == [
        {
            "user": {"id": str(member.pk), "name": member.name, "email": member.email},
            "level": "edit",
            "granted_by": {"id": str(user.pk), "name": user.name},
            "granted_at": record(dataset).grants[0]["granted_at"],
        }
    ]
    assert body["workspace_level"] == "view"
    auth_client.force_authenticate(user=member)
    mine = auth_client.get(access_url(dataset)).json()["me"]
    assert (mine["level"], mine["via"], mine["requestable"]) == (
        "edit",
        "grant",
        ["run"],
    )
    auth_client.force_authenticate(user=user)
    removed = put_access(
        auth_client,
        dataset,
        grants=[{"user_id": str(member.pk), "level": None}],
    )
    assert removed.status_code == 200
    assert record(dataset).grants == []
    auth_client.force_authenticate(user=member)
    assert auth_client.get(access_url(dataset)).json()["me"]["level"] == "view"


def test_request_is_idempotent_private_and_resolved_by_opening_the_dataset(
    auth_client,
    dataset,
    member,
    user,
):
    saved_access(dataset, user, "view")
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
    granted = put_access(auth_client, dataset, workspace_level="edit_run")
    assert granted.json()["requests"] == []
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
    saved_access(dataset, user, "view")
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
    data = {"request": "edit"} if method == "post" else {"workspace_level": "none"}
    response = getattr(auth_client, method)(access_url(dataset), data, format="json")
    assert response.status_code == 404
    assert response.json() == {
        "status": False,
        "error": "Dataset not found",
        "result": "Dataset not found",
    }
    assert not DatasetAccessRecord.objects.filter(dataset=dataset).exists()


def test_another_organization_cannot_read_or_change_access_or_policy():
    a, b = make_tenant("share-a"), make_tenant("share-b")
    client = make_client(b)
    try:
        for method, url, body in (
            ("get", access_url(a["dataset"]), {}),
            ("put", access_url(a["dataset"]), {"workspace_level": "none"}),
            ("post", access_url(a["dataset"]), {"request": "view"}),
            ("get", policy_url(a["workspace"]), {}),
            ("put", policy_url(a["workspace"]), {"public_links": True}),
        ):
            response = getattr(client, method)(url, body, format="json")
            assert response.status_code == 404, (method, url, response.content)
            assert response.json()["status"] is False
        assert not DatasetAccessRecord.objects.filter(dataset=a["dataset"]).exists()
        owner = make_client(a)
        try:
            policy = owner.get(policy_url(a["workspace"])).json()
            assert policy["public_links"] is False
            assert policy["updated_by"] is None
        finally:
            owner.stop_workspace_injection()
    finally:
        client.stop_workspace_injection()
        clear_workspace_context()


def test_unauthenticated_requests_are_refused(dataset, workspace):
    client = APIClient()
    assert client.get(access_url(dataset)).status_code in (401, 403)
    assert client.get(policy_url(workspace)).status_code in (401, 403)
    assert client.put(
        policy_url(workspace), {"public_links": True}, format="json"
    ).status_code in (401, 403)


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
    assert read.json()["me"]["perms"]["download"] is True
    assert read.json()["me"]["requestable"] == []
    DatasetAccessRecord.objects.create(dataset=dataset, workspace_level="view")
    read = auth_client.get(access_url(dataset))
    assert read.json()["me"]["perms"]["download"] is False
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
    body = auth_client.get(access_url(dataset)).json()
    assert body["workspace_level"] == "edit_run"
    assert body["grants"] == []


def test_inactive_member_cannot_be_granted_access(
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
    member,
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
    nested = put_access(
        auth_client,
        dataset,
        grants=[{"user_id": str(member.pk), "level": "view", "granted_by": "self"}],
    )
    assert nested.status_code == 400
    assert nested.json()["error"] == "Unknown field."
    assert not DatasetAccessRecord.objects.filter(dataset=dataset).exists()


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
    policy = auth_client.get(policy_url(workspace)).json()
    assert (policy["max_days"], policy["public_links"]) == (30, False)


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
    refused = auth_client.put(policy_url(workspace), {"max_days": 5}, format="json")
    assert refused.status_code == 403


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


def test_manage_grant_never_bypasses_viewer_ceiling(
    auth_client,
    dataset,
    member,
    organization,
    workspace,
    user,
):
    saved_access(dataset, user, "view", **{str(member.pk): "manage"})
    auth_client.force_authenticate(user=member)
    opened = put_access(auth_client, dataset, workspace_level="edit_run")
    assert opened.status_code == 200
    assert auth_client.get(access_url(dataset)).json()["can_manage"] is True
    demote(member, organization, workspace)
    view = auth_client.get(access_url(dataset)).json()
    assert view["me"]["level"] == "view_download"
    assert view["me"]["via"] == "ceiling"
    assert view["can_manage"] is False
    assert put_access(auth_client, dataset, workspace_level="none").status_code == 403
    assert record(dataset).workspace_level == "edit_run"


def test_viewer_keeps_download_unless_an_admin_narrows_it(
    auth_client,
    dataset,
    member,
    organization,
    workspace,
    user,
):
    def me():
        return auth_client.get(access_url(dataset)).json()["me"]

    demote(member, organization, workspace)
    auth_client.force_authenticate(user=member)
    assert me()["level"] == "view_download"
    assert me()["via"] == "ceiling"
    assert me()["perms"] == {
        "view": True,
        "download": True,
        "edit": False,
        "run": False,
        "manage": False,
    }
    saved_access(dataset, user, **{str(member.pk): "view"})
    assert (me()["level"], me()["via"]) == ("view", "grant")
    assert me()["perms"]["download"] is False
    asked = auth_client.post(
        access_url(dataset), {"request": "download"}, format="json"
    )
    assert asked.status_code == 201
    auth_client.force_authenticate(user=user)
    lifted = put_access(
        auth_client,
        dataset,
        grants=[{"user_id": str(member.pk), "level": None}],
    )
    assert lifted.status_code == 200
    assert record(dataset).requests[0]["status"] == "granted"
    auth_client.force_authenticate(user=member)
    assert me()["perms"]["download"] is True


def test_non_manager_cannot_see_other_members_requests(
    auth_client,
    dataset,
    member,
    user,
    workspace,
    organization,
):
    saved_access(dataset, user, "view")
    auth_client.force_authenticate(user=member)
    asked = auth_client.post(access_url(dataset), {"request": "edit"}, format="json")
    assert asked.status_code == 201
    auth_client.force_authenticate(user=user)
    demote(user, organization, workspace)
    assert auth_client.get(access_url(dataset)).json()["requests"] == []


def test_no_access_read_refuses_but_self_service_request_remains_available(
    auth_client,
    dataset,
    member,
    user,
):
    saved_access(dataset, user, "none")
    auth_client.force_authenticate(user=member)
    refused = auth_client.get(access_url(dataset))
    assert refused.status_code == 403
    assert refused.json()["missing_permission"] == "view"
    assert refused.json()["requested"] is False
    asked = auth_client.post(access_url(dataset), {"request": "view"}, format="json")
    assert asked.status_code == 201
    assert auth_client.get(access_url(dataset)).json()["requested"] is True


def test_policy_counts_only_live_dataset_links_under_its_maximum(
    auth_client,
    dataset,
    workspace,
    user,
):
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
        **common, expires_at=now + timedelta(days=20)
    )
    old = SharedLink.no_workspace_objects.create(
        **common, expires_at=now + timedelta(days=20)
    )
    SharedLink.no_workspace_objects.filter(pk=old.pk).update(
        created_at=now - timedelta(days=10),
    )
    SharedLink.no_workspace_objects.create(**common, expires_at=now - timedelta(days=1))
    SharedLink.no_workspace_objects.create(
        **common, expires_at=now + timedelta(days=1), is_active=False
    )
    SharedLink.no_workspace_objects.create(
        **{**common, "resource_type": "dashboard"},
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
    saved_access(dataset, user, "view")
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
    # The read never moved the legacy dataset into a workspace.
    assert Dataset.no_workspace_objects.get(pk=dataset.pk).workspace_id is None


def test_viewer_requests_through_real_bearer_authentication(
    auth_client,
    dataset,
    member,
    organization,
    workspace,
):
    demote(member, organization, workspace)
    token = AuthToken.objects.create(
        user=member,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    bearer = generate_encrypted_message(
        {"user_id": str(member.pk), "id": str(token.pk)}
    )
    auth_client.stop_workspace_injection()
    DatasetAccessRecord.objects.create(dataset=dataset, workspace_level="view")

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
    assert first.status_code == 201, first.data
    again = send("post", {"request": "download"})
    assert again.status_code == 200
    assert again.data == first.data
    assert len(record(dataset).requests) == 1
    # The workspace write check still refuses a viewer's PUT.
    refused = send("put", {"workspace_level": "none"})
    assert refused.status_code == 403
    assert refused.data["detail"] == "Write access denied to this workspace"
    assert record(dataset).workspace_level == "view"
    assert send("post", {"request": "download"}, uuid.uuid4()).status_code == 403


def test_mutations_audit_and_notify_once_after_commit(
    auth_client,
    dataset,
    member,
    user,
    workspace,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    deliver = Mock()
    monkeypatch.setattr("tfc.utils.email.email_helper", deliver)
    saved_access(dataset, user, "view")
    auth_client.force_authenticate(user=member)
    with django_capture_on_commit_callbacks(execute=True):
        first = auth_client.post(
            access_url(dataset), {"request": "edit"}, format="json"
        )
        assert first.status_code == 201
        assert deliver.call_count == 0
        again = auth_client.post(
            access_url(dataset), {"request": "edit"}, format="json"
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
    auth_client.force_authenticate(user=user)
    opened = put_access(auth_client, dataset, workspace_level="edit_run")
    assert opened.status_code == 200
    assert (
        AuditLog.no_workspace_objects.filter(
            action="dataset.access_changed",
            actor=user,
            target_id=dataset.pk,
        ).count()
        == 1
    )
    changed = auth_client.put(
        policy_url(workspace), {"public_links": True}, format="json"
    )
    assert changed.status_code == 200
    event = AuditLog.no_workspace_objects.get(action="workspace.sharing_policy_changed")
    assert event.target_id == workspace.pk
    assert event.actor_id == user.pk
    assert event.changes["after"]["public_links"] is True
