"""Tests for cleanup_mismatched_default_queues command and helper."""

import json
from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.management.commands.cleanup_mismatched_default_queues import (
    cleanup_mismatched_default_queues,
)
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueStatusChoices,
    QueueItem,
)
from model_hub.models.choices import QueueItemSourceType, QueueItemStatus
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.utils.annotation_queue_helpers import (
    resolve_default_queue_item_for_source,
)

pytestmark = pytest.mark.django_db


def _make_org_bundle(suffix: str):
    org = Organization.objects.create(name=f"Org {suffix}")
    ws = Workspace.objects.create(name=f"WS {suffix}", organization=org)
    user = User.objects.create_user(
        email=f"queue-cleanup-{suffix}@example.com",
        password="testpassword123",
        organization=org,
    )
    return org, ws, user


def test_dry_run_reports_mismatched_default_queue_and_item_without_mutating():
    org_a, ws_a, user_a = _make_org_bundle("dry-a")
    org_b, ws_b, _ = _make_org_bundle("dry-b")
    dataset_a = Dataset.no_workspace_objects.create(
        name="Dataset A",
        organization=org_a,
        workspace=ws_a,
        user=user_a,
    )
    row_a = Row.no_workspace_objects.create(dataset=dataset_a, order=1)

    bad_queue = AnnotationQueue.no_workspace_objects.create(
        name="Default - Dataset A",
        is_default=True,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=org_b,
        workspace=ws_b,
        dataset=dataset_a,
    )
    bad_item = QueueItem.no_workspace_objects.create(
        queue=bad_queue,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row_a,
        organization=org_b,
        workspace=ws_b,
        status=QueueItemStatus.PENDING.value,
    )

    out = StringIO()
    call_command("cleanup_mismatched_default_queues", stdout=out)
    report = json.loads(out.getvalue())

    assert report["apply"] is False
    assert report["mismatched_default_queues"] == 1
    assert report["mismatched_queue_items"] == 1
    assert report["queue_ids"] == [str(bad_queue.pk)]
    assert report["item_ids"] == [str(bad_item.pk)]
    assert report["cleaned_queues"] == 0
    assert report["cleaned_items"] == 0

    bad_queue.refresh_from_db()
    bad_item.refresh_from_db()
    assert bad_queue.deleted is False
    assert bad_item.deleted is False


def test_apply_cleans_mismatched_default_queue_and_unblocks_default_resolution():
    org_a, ws_a, user_a = _make_org_bundle("apply-a")
    org_b, ws_b, _ = _make_org_bundle("apply-b")
    dataset_a = Dataset.no_workspace_objects.create(
        name="Dataset A Apply",
        organization=org_a,
        workspace=ws_a,
        user=user_a,
    )
    row_a = Row.no_workspace_objects.create(dataset=dataset_a, order=1)
    good_dataset = Dataset.no_workspace_objects.create(
        name="Dataset A Good",
        organization=org_a,
        workspace=ws_a,
        user=user_a,
    )

    bad_queue = AnnotationQueue.no_workspace_objects.create(
        name="Default - Dataset A Apply",
        is_default=True,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=org_b,
        workspace=ws_b,
        dataset=dataset_a,
    )
    bad_item = QueueItem.no_workspace_objects.create(
        queue=bad_queue,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row_a,
        organization=org_b,
        workspace=ws_b,
        status=QueueItemStatus.PENDING.value,
    )
    good_queue = AnnotationQueue.no_workspace_objects.create(
        name="Default - Dataset A Good",
        is_default=True,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=org_a,
        workspace=ws_a,
        dataset=good_dataset,
    )

    report = cleanup_mismatched_default_queues(apply=True)

    assert report["apply"] is True
    assert report["cleaned_queues"] == 1
    assert report["cleaned_items"] == 1

    bad_queue.refresh_from_db()
    bad_item.refresh_from_db()
    good_queue.refresh_from_db()
    assert bad_queue.deleted is True
    assert bad_item.deleted is True
    assert good_queue.deleted is False

    # After cleanup, resolving a default queue item for dataset_a succeeds in org_a.
    resolved_item = resolve_default_queue_item_for_source(
        QueueItemSourceType.DATASET_ROW.value,
        row_a,
        org_a,
        user_a,
    )
    assert resolved_item is not None
    assert resolved_item.organization_id == org_a.pk
    assert resolved_item.queue.organization_id == org_a.pk
    assert resolved_item.queue.dataset_id == dataset_a.pk
