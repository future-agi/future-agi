"""Two-organization scope tests for annotation label and queue serializers."""

import uuid
from types import SimpleNamespace

import pytest

from accounts.models import Organization, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.serializers.annotation_queues import QueueItemSerializer
from model_hub.serializers.develop_annotations import AnnotationsLabelsSerializer
from tracer.models.project import Project

_TEXT_SETTINGS = {"min_length": 1, "max_length": 100, "placeholder": "x"}


def _make_org_context(suffix: str):
    org = Organization.objects.create(name=f"Org {suffix}")
    ws = Workspace.objects.create(
        name=f"WS {suffix}", organization=org, is_default=True
    )
    user = User.objects.create_user(
        email=f"annotator-{suffix}@example.com",
        password="test-password-123",
        name=f"User {suffix}",
        organization=org,
    )
    OrganizationMembership.objects.create(
        user=user, organization=org, role="admin", is_active=True
    )
    WorkspaceMembership.objects.create(
        user=user, workspace=ws, role="admin", is_active=True
    )
    project = Project.objects.create(
        name=f"Project {suffix}",
        organization=org,
        workspace=ws,
        model_type="Numeric",
        trace_type="observe",
    )
    request = SimpleNamespace(user=user, organization=org, workspace=ws)
    return org, ws, user, project, request


@pytest.mark.django_db
def test_annotation_label_serializer_rejects_other_org_and_other_workspace_project():
    org_a, _ws_a, _user_a, project_a, request_a = _make_org_context("label-a")
    _org_b, _ws_b, _user_b, project_b, _request_b = _make_org_context("label-b")
    ws_a2 = Workspace.objects.create(
        name="WS label-a-2", organization=org_a, is_default=False
    )
    project_a2 = Project.objects.create(
        name="Project label-a-2",
        organization=org_a,
        workspace=ws_a2,
        model_type="Numeric",
        trace_type="observe",
    )

    valid = AnnotationsLabelsSerializer(
        data={
            "name": "Quality",
            "type": AnnotationTypeChoices.TEXT,
            "project": str(project_a.id),
            "settings": _TEXT_SETTINGS,
        },
        context={"request": request_a},
    )
    assert valid.is_valid(), valid.errors

    cross_org = AnnotationsLabelsSerializer(
        data={
            "name": "CrossOrg",
            "type": AnnotationTypeChoices.TEXT,
            "project": str(project_b.id),
            "settings": _TEXT_SETTINGS,
        },
        context={"request": request_a},
    )
    assert not cross_org.is_valid()
    assert "project" in cross_org.errors

    other_ws_request = SimpleNamespace(
        user=request_a.user, organization=org_a, workspace=ws_a2
    )
    cross_ws = AnnotationsLabelsSerializer(
        data={
            "name": "CrossWs",
            "type": AnnotationTypeChoices.TEXT,
            "project": str(project_a.id),
            "settings": _TEXT_SETTINGS,
        },
        context={"request": other_ws_request},
    )
    assert not cross_ws.is_valid()
    assert "project" in cross_ws.errors

    same_ws = AnnotationsLabelsSerializer(
        data={
            "name": "SameWs",
            "type": AnnotationTypeChoices.TEXT,
            "project": str(project_a2.id),
            "settings": _TEXT_SETTINGS,
        },
        context={"request": other_ws_request},
    )
    assert same_ws.is_valid(), same_ws.errors


@pytest.mark.django_db
def test_queue_item_serializer_rejects_cross_org_user_references():
    org_a, ws_a, user_a, _project_a, request_a = _make_org_context("qi-a")
    _org_b, _ws_b, user_b, _project_b, _request_b = _make_org_context("qi-b")

    queue = AnnotationQueue.objects.create(
        name="Queue A",
        organization=org_a,
        workspace=ws_a,
        created_by=user_a,
    )
    item = QueueItem.objects.create(
        queue=queue,
        source_type="trace",
        trace_id=uuid.uuid4(),
        organization=org_a,
        workspace=ws_a,
        order=0,
    )

    valid = QueueItemSerializer(
        instance=item,
        data={
            "assigned_to": str(user_a.id),
            "reserved_by": str(user_a.id),
            "reviewed_by": str(user_a.id),
        },
        partial=True,
        context={"request": request_a},
    )
    assert valid.is_valid(), valid.errors

    for field_name in ("assigned_to", "reserved_by", "reviewed_by"):
        invalid = QueueItemSerializer(
            instance=item,
            data={field_name: str(user_b.id)},
            partial=True,
            context={"request": request_a},
        )
        assert not invalid.is_valid(), f"expected {field_name} to reject cross-org user"
        assert field_name in invalid.errors
