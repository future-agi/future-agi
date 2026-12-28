"""Tests disabling automation rules whose dataset or source project was deleted."""

import uuid

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    AutomationRuleTriggerFrequency,
    DatasetSourceChoices,
    DataTypeChoices,
    QueueItemSourceType,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

QUEUE_URL = "/model-hub/annotation-queues/"


def _seed_queue_and_project():
    clear_workspace_context()
    org = Organization.objects.create(name=f"org-{uuid.uuid4().hex[:8]}")
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Owner",
        organization=org,
    )
    workspace = Workspace.no_workspace_objects.create(
        name=f"ws-{uuid.uuid4().hex[:8]}",
        organization=org,
        created_by=owner,
        is_default=True,
    )
    manager = create_workspace_member(org, workspace, email_prefix="mgr")
    project = Project.objects.create(
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    queue = AnnotationQueue.objects.create(
        name=f"queue-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        created_by=manager,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )
    AnnotationQueueAnnotator.objects.update_or_create(
        queue=queue,
        user=manager,
        defaults={
            "role": AnnotatorRole.MANAGER.value,
            "roles": [
                AnnotatorRole.ANNOTATOR.value,
                AnnotatorRole.REVIEWER.value,
                AnnotatorRole.MANAGER.value,
            ],
        },
    )
    client = jwt_workspace_client(manager, org, workspace)
    return org, workspace, project, queue, client


def test_disable_dataset_rule_succeeds_after_dataset_deleted():
    org, workspace, project, queue, client = _seed_queue_and_project()
    dataset = Dataset.objects.create(
        name="Target Dataset",
        source=DatasetSourceChoices.BUILD.value,
        organization=org,
        workspace=workspace,
    )
    column = Column.objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        status=StatusType.COMPLETED.value,
    )
    rule = AutomationRule.objects.create(
        queue=queue,
        project=project,
        organization=org,
        name="Dataset Rule",
        source_type=QueueItemSourceType.TRACE.value,
        destination="dataset",
        dataset=dataset,
        column_span_mapping=[
            {"column_id": str(column.id), "span_field": "input.value"}
        ],
        conditions={"scope": {"project_id": str(project.id)}, "rules": []},
        trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
        enabled=True,
    )
    dataset.deleted = True
    dataset.save(update_fields=["deleted"])

    url = f"{QUEUE_URL}{queue.id}/automation-rules/{rule.id}/"

    # Switching off only enabled=False succeeds even though dataset is deleted.
    resp = client.patch(url, {"enabled": False}, format="json")
    assert resp.status_code == status.HTTP_200_OK
    rule.refresh_from_db()
    assert rule.enabled is False

    # Re-enabling still fails because the destination dataset is deleted.
    re_enable = client.patch(url, {"enabled": True}, format="json")
    assert re_enable.status_code == status.HTTP_400_BAD_REQUEST

    # Mutating other fields alongside enabled=False still runs full scope check.
    mutate = client.patch(url, {"enabled": False, "name": "Other"}, format="json")
    assert mutate.status_code == status.HTTP_400_BAD_REQUEST


def test_disable_webhook_rule_succeeds_after_source_project_deleted():
    org, workspace, project, queue, client = _seed_queue_and_project()
    rule = AutomationRule.objects.create(
        queue=queue,
        project=project,
        organization=org,
        name="Webhook Rule",
        source_type=QueueItemSourceType.TRACE.value,
        destination="webhook",
        webhook_url="https://example.com/hook",
        webhook_secret="test-webhook-signing-secret",
        conditions={"scope": {"project_id": str(project.id)}, "rules": []},
        trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
        enabled=True,
    )
    project.deleted = True
    project.save(update_fields=["deleted"])

    url = f"{QUEUE_URL}{queue.id}/automation-rules/{rule.id}/"

    resp = client.patch(url, {"enabled": False}, format="json")
    assert resp.status_code == status.HTTP_200_OK
    rule.refresh_from_db()
    assert rule.enabled is False

    re_enable = client.patch(url, {"enabled": True}, format="json")
    assert re_enable.status_code == status.HTTP_400_BAD_REQUEST
