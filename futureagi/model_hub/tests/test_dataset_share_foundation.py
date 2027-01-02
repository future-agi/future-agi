"""Shared dataset services: workspace scoping, sharing state and audit writes."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.http import Http404
from rest_framework.exceptions import PermissionDenied

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.services import dataset_share
from model_hub.services.dataset_audit_writes import (
    record_label_move,
    record_version_saved,
)
from model_hub.services.dataset_environments import is_environment
from model_hub.services.dataset_schema import typed_value
from model_hub.services.dataset_splits import scoped_dataset
from model_hub.utils.workspace_scope import legacy_dataset_filter
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


def _dataset(organization, workspace, user, name="Shared examples"):
    return Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def _person(organization, workspace, level, ws_level, name):
    person = User.objects.create_user(
        email=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:8]}@example.test",
        name=name,
        organization=organization,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={"level": level, "role": "Member", "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=person,
            workspace=workspace,
            defaults={
                "level": ws_level,
                "role": "workspace_member",
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return person


def _request(user, organization=None, workspace=None):
    return SimpleNamespace(user=user, organization=organization, workspace=workspace)


@pytest.fixture
def dataset(organization, workspace, user):
    return _dataset(organization, workspace, user)


@pytest.fixture
def member(organization, workspace):
    return _person(
        organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, "Member"
    )


@pytest.fixture
def viewer(organization, workspace):
    return _person(
        organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER, "Viewer"
    )


@pytest.fixture
def other_org():
    organization = Organization.objects.create(name="Other Organization")
    workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
    )
    owner = _person(organization, workspace, Level.OWNER, Level.OWNER, "Outsider")
    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        user=owner,
        dataset=_dataset(organization, workspace, owner, name="Other dataset"),
    )


def test_scoped_dataset_returns_a_dataset_of_the_active_workspace(
    user, organization, workspace, dataset
):
    request = _request(user, organization, workspace)
    assert scoped_dataset(request, dataset.pk) == dataset
    assert scoped_dataset(request, dataset.pk, write=True, lock=False) == dataset


def test_scoped_dataset_refuses_another_organizations_dataset(
    user, organization, workspace, other_org
):
    request = _request(user, organization, workspace)
    with pytest.raises(Http404):
        scoped_dataset(request, other_org.dataset.pk)


def test_scoped_dataset_refuses_a_workspace_of_another_organization(
    user, organization, other_org, dataset
):
    request = _request(user, organization, other_org.workspace)
    with pytest.raises(PermissionDenied):
        scoped_dataset(request, dataset.pk)


def test_scoped_dataset_needs_member_access_to_write(
    viewer, organization, workspace, dataset
):
    request = _request(viewer, organization, workspace)
    assert scoped_dataset(request, dataset.pk) == dataset
    with pytest.raises(PermissionDenied):
        scoped_dataset(request, dataset.pk, write=True)


def test_legacy_dataset_filter_matches_nothing_without_a_workspace(
    organization, dataset
):
    rows = Dataset.no_workspace_objects.filter(
        legacy_dataset_filter(None), organization=organization
    )
    assert not rows.exists()


def test_access_view_gives_the_workspace_admin_manage(user, dataset, workspace):
    view = dataset_share.access_view(_request(user), dataset)
    assert view["dataset_id"] == str(dataset.pk)
    assert view["workspace"] == {"id": str(workspace.pk), "name": workspace.name}
    assert view["workspace_level"] == "edit_run"
    assert view["can_manage"] is True
    assert view["me"]["via"] == "admin"
    assert view["me"]["perms"] == dict.fromkeys(
        ["view", "download", "edit", "run", "manage"], True
    )


@pytest.mark.parametrize("display_name", ["Renamed", ""], ids=["renamed", "old-row"])
def test_sharing_names_the_workspace_as_people_see_it(
    user,
    member,
    dataset,
    workspace,
    display_name,
    django_capture_on_commit_callbacks,
):
    """A rename changes only display_name; an old row can have none."""
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(
        display_name=display_name
    )
    workspace.refresh_from_db()
    dataset = Dataset.no_workspace_objects.get(pk=dataset.pk)
    shown = display_name or workspace.name

    view = dataset_share.access_view(_request(user), dataset)
    assert view["workspace"]["name"] == shown
    policy = dataset_share.policy_view(_request(user), workspace)
    assert policy["workspace_name"] == shown
    with pytest.raises(dataset_share.SharingRefusal) as refused:
        dataset_share.update_access(
            _request(user), dataset, {"workspace_level": "none"}
        )
    assert f"Everyone in {shown} has access" in refused.value.detail["error"]
    DatasetAccessRecord.objects.create(dataset=dataset, workspace_level="view")
    with (
        patch("tfc.utils.email.email_helper") as mail,
        django_capture_on_commit_callbacks(execute=True),
    ):
        dataset_share.request_access(_request(member), dataset, "edit")
    assert mail.call_args.args[2]["workspace"] == shown


def test_update_access_refuses_a_grant_to_another_organizations_user(
    user, dataset, other_org
):
    with pytest.raises(dataset_share.SharingRefusal) as refused:
        dataset_share.update_access(
            _request(user),
            dataset,
            {"grants": [{"user_id": other_org.user.pk, "level": "view"}]},
        )
    assert refused.value.status_code == 400
    assert refused.value.detail["user_id"] == str(other_org.user.pk)
    assert not DatasetAccessRecord.objects.filter(dataset=dataset).exists()
    assert not AuditLog.no_workspace_objects.filter(target_id=dataset.pk).exists()


def test_update_access_opens_a_dataset_and_audits_in_the_datasets_organization(
    user, member, dataset, organization
):
    DatasetAccessRecord.objects.create(
        dataset=dataset,
        workspace_level="view",
        grants=[
            {
                "user_id": str(member.pk),
                "level": "none",
                "granted_by": dataset_share.person(user),
                "granted_at": "2026-12-01T00:00:00+00:00",
            }
        ],
    )
    after = dataset_share.update_access(
        _request(user),
        dataset,
        {
            "workspace_level": "edit_run",
            "grants": [{"user_id": member.pk, "level": None}],
        },
    )
    assert (after["workspace_level"], after["grants"]) == ("edit_run", [])
    record = DatasetAccessRecord.objects.get(dataset=dataset)
    assert (record.workspace_level, record.grants) == ("edit_run", [])
    log = AuditLog.no_workspace_objects.get(target_id=dataset.pk)
    assert log.action == AuditAction.DATASET_ACCESS_CHANGED
    assert log.scope == AuditScope.WORKSPACE
    assert log.organization_id == organization.pk
    assert log.actor_id == user.pk


def test_a_member_without_manage_cannot_change_access(member, dataset):
    with pytest.raises(dataset_share.SharingRefusal) as refused:
        dataset_share.update_access(
            _request(member), dataset, {"workspace_level": "none"}
        )
    assert refused.value.status_code == 403
    assert refused.value.detail["missing_permission"] == "manage"


def test_request_access_records_one_open_request_and_audits_it(
    member, dataset, organization
):
    DatasetAccessRecord.objects.create(dataset=dataset, workspace_level="view")
    body, status = dataset_share.request_access(_request(member), dataset, "edit")
    assert status == 201 and body["requested"] is True
    again, again_status = dataset_share.request_access(
        _request(member), dataset, "edit"
    )
    assert again_status == 200 and again["request_id"] == body["request_id"]
    record = DatasetAccessRecord.objects.get(dataset=dataset)
    assert [r["perm"] for r in record.requests] == ["edit"]
    log = AuditLog.no_workspace_objects.get(action=AuditAction.DATASET_ACCESS_REQUESTED)
    assert log.organization_id == organization.pk
    assert log.changes == {"request_id": body["request_id"], "permission": "edit"}


def test_request_access_refuses_what_the_caller_already_has(member, dataset):
    with pytest.raises(dataset_share.SharingRefusal) as refused:
        dataset_share.request_access(_request(member), dataset, "view")
    assert refused.value.status_code == 409


def test_only_a_workspace_admin_changes_the_sharing_policy(
    user, member, workspace, organization
):
    with pytest.raises(dataset_share.SharingRefusal) as refused:
        dataset_share.update_policy(_request(member), workspace, {"max_days": 7})
    assert refused.value.status_code == 403
    policy = dataset_share.update_policy(
        _request(user), workspace, {"public_links": True, "max_days": 7}
    )
    assert policy["public_links"] is True
    assert policy["max_days"] == 7
    assert policy["can_edit"] is True
    log = AuditLog.no_workspace_objects.get(
        action=AuditAction.WORKSPACE_SHARING_POLICY_CHANGED
    )
    assert log.organization_id == organization.pk
    assert log.target_id == workspace.pk


def test_version_and_label_audits_keep_the_datasets_tenancy(
    user, dataset, organization, workspace
):
    version = DatasetVersion.objects.create(
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        created_by=user,
        description="First cut",
    )
    saved = record_version_saved(version, user)
    moved = record_label_move(dataset, user, "production", None, version.pk, "ship")
    for log in (saved, moved):
        assert log.organization_id == organization.pk
        assert log.scope == AuditScope.WORKSPACE
        assert log.metadata["dataset_id"] == str(dataset.pk)
        assert log.metadata["workspace_id"] == str(workspace.pk)
    assert saved.action == AuditAction.DATASET_VERSION_SAVED
    assert saved.changes == {"after": {"description": "First cut"}}
    assert moved.action == AuditAction.DATASET_LABEL_MOVED
    assert moved.metadata["label"] == "production"
    assert moved.changes["after"] == {"version": str(version.pk)}


def test_environment_labels_and_typed_values(dataset):
    assert is_environment(dataset, "production") is True
    assert is_environment(dataset, "candidate") is False
    dataset.dataset_config = {"environment_labels": ["candidate"]}
    assert is_environment(dataset, "candidate") is True
    assert typed_value("42", "integer") == 42
    assert typed_value("1.5", "float") == 1.5
    assert typed_value("false", "boolean") is False
    assert typed_value('{"a": [1]}', "json") == {"a": [1]}
    assert typed_value("", "text") is None
