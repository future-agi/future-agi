"""Regression tests for annotation import follow-ups:

1. Delegated targeted-rework checks evaluate the target annotator whose scores
   are written, without a reviewer override.
2. Import batches are atomic: validation runs before any write and writes plus
   status updates execute inside one transaction.
3. Cross-workspace import requests (both workspace-A JWT members and
   workspace-A bound API keys) cannot write to workspace-B queues.
4. Successful imports move a PENDING item to IN_PROGRESS, matching ordinary
   annotation submission, while preserving COMPLETED and no-op PENDING items.

Real PostgreSQL DB, real JWT / API-key clients, EE gates bypassed.
"""

import importlib.util
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemReviewComment,
    QueueItemReviewThread,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)
from tfc.middleware.workspace_context import clear_workspace_context

QUEUE_URL = "/model-hub/annotation-queues/"


@pytest.fixture(autouse=True)
def allow_import_followup_entitlements():
    """Bypass EE feature and quota gates so tests focus on queue behavior."""
    with ExitStack() as stack:
        stack.enter_context(patch("tfc.ee_gating.check_ee_can_create"))
        stack.enter_context(patch("tfc.ee_gating.check_ee_feature"))
        try:
            entitlements_available = (
                importlib.util.find_spec("ee.usage.services.entitlements") is not None
            )
        except (ModuleNotFoundError, ValueError):
            entitlements_available = False
        if entitlements_available:
            stack.enter_context(
                patch(
                    "ee.usage.services.entitlements.Entitlements.check_feature",
                    return_value=SimpleNamespace(allowed=True, reason=None),
                )
            )
            stack.enter_context(
                patch(
                    "ee.usage.services.entitlements.Entitlements.can_create",
                    return_value=SimpleNamespace(allowed=True, reason=None),
                )
            )
        yield


def _import_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotations/import/"


def _create_label(organization, workspace, *, name_prefix="Import Label"):
    return AnnotationsLabels.no_workspace_objects.create(
        name=f"{name_prefix} {uuid.uuid4().hex[:8]}",
        type="categorical",
        organization=organization,
        workspace=workspace,
        settings={
            "options": [{"label": "Positive"}, {"label": "Negative"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )


def _create_queue_and_item(
    organization,
    workspace,
    creator,
    *,
    label_count=1,
    item_status=QueueItemStatus.PENDING.value,
    requires_review=False,
    review_status=None,
):
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Import Followup Queue {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        created_by=creator,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        requires_review=requires_review,
        auto_assign=True,
    )
    AnnotationQueueAnnotator._base_manager.filter(queue=queue, user=creator).delete()
    labels = []
    for idx in range(label_count):
        label = _create_label(organization, workspace, name_prefix=f"Import L{idx + 1}")
        AnnotationQueueLabel.no_workspace_objects.create(
            queue=queue, label=label, order=idx, required=False
        )
        labels.append(label)
    dataset = Dataset.no_workspace_objects.create(
        name=f"Import Followup DS {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    row = Row.no_workspace_objects.create(
        dataset=dataset, order=1, metadata={"input": "hello"}
    )
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        organization=organization,
        workspace=workspace,
        status=item_status,
        review_status=review_status,
    )
    return queue, item, labels


def _add_role(queue, member, role):
    return AnnotationQueueAnnotator.no_workspace_objects.create(
        queue=queue, user=member, role=role, roles=[role]
    )


def _scores(item, *, label=None, annotator=None):
    qs = Score.no_workspace_objects.filter(queue_item=item, deleted=False)
    if label is not None:
        qs = qs.filter(label=label)
    if annotator is not None:
        qs = qs.filter(annotator=annotator)
    return qs


@pytest.mark.django_db
class TestDelegatedImportTargetedRework:
    @pytest.mark.parametrize("rework_kind", ["thread", "legacy_comment"])
    def test_delegated_import_checks_targeted_rework_against_target_annotator(
        self, user, organization, workspace, rework_kind
    ):
        queue, item, [label] = _create_queue_and_item(organization, workspace, user)
        manager = create_workspace_member(
            organization, workspace, email_prefix="followup-rework-mgr"
        )
        target = create_workspace_member(
            organization, workspace, email_prefix="followup-rework-target"
        )
        excluded = create_workspace_member(
            organization, workspace, email_prefix="followup-rework-excluded"
        )
        _add_role(queue, manager, AnnotatorRole.MANAGER.value)
        _add_role(queue, target, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, excluded, AnnotatorRole.ANNOTATOR.value)
        item.assignments.create(user=target)
        item.assignments.create(user=excluded)
        original_excluded = Score.no_workspace_objects.create(
            source_type=item.source_type,
            dataset_row=item.dataset_row,
            label=label,
            annotator=excluded,
            value="Negative",
            score_source="human",
            queue_item=item,
            organization=organization,
            workspace=workspace,
        )

        if rework_kind == "thread":
            QueueItemReviewThread.no_workspace_objects.create(
                queue_item=item,
                blocking=True,
                status=QueueItemReviewThread.STATUS_OPEN,
                action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
                target_annotator=target,
                organization=organization,
                workspace=workspace,
                created_by=user,
            )
        else:
            QueueItemReviewComment.no_workspace_objects.create(
                queue_item=item,
                thread=None,
                reviewer=user,
                action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
                target_annotator=target,
                comment="Rework required.",
                organization=organization,
                workspace=workspace,
            )

        client = jwt_workspace_client(manager, organization, workspace)
        url = _import_url(queue.id, item.id)

        denied = client.post(
            url,
            {
                "annotator_id": str(excluded.id),
                "annotations": [{"label_id": str(label.id), "value": "Positive"}],
            },
            format="json",
        )
        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.data
        assert "This item was sent back to a different annotator." in str(denied.data)
        original_excluded.refresh_from_db()
        assert original_excluded.value == "Negative"
        assert original_excluded.score_source == "human"
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

        allowed = client.post(
            url,
            {
                "annotator_id": str(target.id),
                "annotations": [{"label_id": str(label.id), "value": "Positive"}],
            },
            format="json",
        )
        assert allowed.status_code == status.HTTP_200_OK, allowed.data
        score = _scores(item, label=label, annotator=target).get()
        assert score.value == "Positive"
        assert score.score_source == "imported"

    def test_delegated_import_applies_targeted_rework_when_target_is_manager(
        self, user, organization, workspace
    ):
        queue, item, [label] = _create_queue_and_item(
            organization,
            workspace,
            user,
            requires_review=True,
            review_status="rejected",
        )
        target = create_workspace_member(
            organization, workspace, email_prefix="followup-mgr-target"
        )
        other_manager = create_workspace_member(
            organization, workspace, email_prefix="followup-other-mgr"
        )
        _add_role(queue, target, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, other_manager, AnnotatorRole.MANAGER.value)
        QueueItemReviewThread.no_workspace_objects.create(
            queue_item=item,
            blocking=True,
            status=QueueItemReviewThread.STATUS_OPEN,
            action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
            target_annotator=target,
            organization=organization,
            workspace=workspace,
            created_by=user,
        )

        admin_client = jwt_workspace_client(user, organization, workspace)
        url = _import_url(queue.id, item.id)

        denied = admin_client.post(
            url,
            {
                "annotator_id": str(other_manager.id),
                "annotations": [{"label_id": str(label.id), "value": "Positive"}],
            },
            format="json",
        )
        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.data
        assert not _scores(item, label=label, annotator=other_manager).exists()


@pytest.mark.django_db
class TestImportAtomicBatch:
    def test_invalid_later_entry_leaves_zero_scores_and_keeps_item_pending(
        self, user, organization, workspace
    ):
        queue, item, [label_1, label_2] = _create_queue_and_item(
            organization, workspace, user, label_count=2
        )
        annotator = create_workspace_member(
            organization, workspace, email_prefix="atomic-annotator"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        client = jwt_workspace_client(annotator, organization, workspace)
        url = _import_url(queue.id, item.id)

        rejected = client.post(
            url,
            {
                "annotations": [
                    {"label_id": str(label_1.id), "value": "Positive"},
                    {"label_id": str(label_2.id), "value": "NotAnOption"},
                ]
            },
            format="json",
        )

        assert rejected.status_code == status.HTTP_400_BAD_REQUEST, rejected.data
        assert not _scores(item).exists()
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

        accepted = client.post(
            url,
            {
                "annotations": [
                    {"label_id": str(label_1.id), "value": "Positive"},
                    {"label_id": str(label_2.id), "value": "Negative"},
                ]
            },
            format="json",
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.data
        body = accepted.data.get("result", accepted.data)
        assert body["imported"] == 2
        score_1 = _scores(item, label=label_1, annotator=annotator).get()
        score_2 = _scores(item, label=label_2, annotator=annotator).get()
        assert score_1.value == "Positive"
        assert score_2.value == "Negative"
        item.refresh_from_db()
        assert item.status == QueueItemStatus.IN_PROGRESS.value

    def test_database_error_mid_batch_rolls_back_earlier_score_and_status(
        self, user, organization, workspace
    ):
        queue, item, [label_1, label_2] = _create_queue_and_item(
            organization, workspace, user, label_count=2
        )
        annotator = create_workspace_member(
            organization, workspace, email_prefix="atomic-db-err"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        client = jwt_workspace_client(annotator, organization, workspace)
        url = _import_url(queue.id, item.id)

        # The write names its database, so it goes through the queryset.
        score_rows = type(Score.no_workspace_objects.all())
        original_upsert = score_rows.update_or_create
        calls = {"count": 0}

        def fail_on_second(rows, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise DatabaseError("simulated write failure")
            return original_upsert(rows, *args, **kwargs)

        with patch.object(score_rows, "update_or_create", fail_on_second):
            with pytest.raises(DatabaseError, match="simulated write failure"):
                client.post(
                    url,
                    {
                        "annotations": [
                            {"label_id": str(label_1.id), "value": "Positive"},
                            {"label_id": str(label_2.id), "value": "Negative"},
                        ]
                    },
                    format="json",
                )

        assert calls["count"] == 2
        assert not _scores(item).exists()
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value


@pytest.mark.django_db
class TestCrossWorkspaceImportIsolation:
    def test_workspace_a_member_cannot_import_into_workspace_b_queue(
        self, user, organization, workspace
    ):
        workspace_a = workspace
        workspace_b = Workspace.no_workspace_objects.create(
            name=f"Import Sibling B {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        queue_b, item_b, [label_b] = _create_queue_and_item(
            organization, workspace_b, user
        )
        member_a = create_workspace_member(
            organization, workspace_a, email_prefix="ws-a-member"
        )
        member_b = create_workspace_member(
            organization, workspace_b, email_prefix="ws-b-member"
        )
        # Even with a direct queue role row on queue_b, member_a has no seat in
        # workspace_b and cannot reach queue_b from workspace_a.
        _add_role(queue_b, member_a, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue_b, member_b, AnnotatorRole.ANNOTATOR.value)

        url = _import_url(queue_b.id, item_b.id)
        payload = {"annotations": [{"label_id": str(label_b.id), "value": "Positive"}]}

        client_a = jwt_workspace_client(member_a, organization, workspace_a)
        clear_workspace_context()
        resp_from_a = client_a.post(url, payload, format="json")
        assert resp_from_a.status_code == status.HTTP_404_NOT_FOUND, resp_from_a.data
        assert not _scores(item_b).exists()
        item_b.refresh_from_db()
        assert item_b.status == QueueItemStatus.PENDING.value

        # Forging X-Workspace-Id to workspace_b is rejected at workspace auth.
        forged_client = jwt_workspace_client(member_a, organization, workspace_b)
        clear_workspace_context()
        resp_forged = forged_client.post(url, payload, format="json")
        assert resp_forged.status_code == status.HTTP_403_FORBIDDEN, resp_forged.data
        assert not _scores(item_b).exists()

        # Positive control: member of workspace_b succeeds on queue_b.
        client_b = jwt_workspace_client(member_b, organization, workspace_b)
        clear_workspace_context()
        resp_b = client_b.post(url, payload, format="json")
        assert resp_b.status_code == status.HTTP_200_OK, resp_b.data
        assert _scores(item_b, label=label_b, annotator=member_b).count() == 1

    def test_workspace_a_bound_api_key_cannot_import_into_workspace_b_queue(
        self, user, organization, workspace
    ):
        workspace_a = workspace
        workspace_b = Workspace.no_workspace_objects.create(
            name=f"Import Key Sibling B {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        queue_b, item_b, [label_b] = _create_queue_and_item(
            organization, workspace_b, user
        )
        member_b = create_workspace_member(
            organization, workspace_b, email_prefix="ws-b-key-member"
        )
        _add_role(queue_b, member_b, AnnotatorRole.ANNOTATOR.value)

        key_a = OrgApiKey.no_workspace_objects.create(
            name="Workspace A Bound Import Key",
            organization=organization,
            workspace=workspace_a,
            user=user,
            type="user",
        )
        key_b = OrgApiKey.no_workspace_objects.create(
            name="Workspace B Bound Import Key",
            organization=organization,
            workspace=workspace_b,
            user=member_b,
            type="user",
        )
        url = _import_url(queue_b.id, item_b.id)
        payload = {"annotations": [{"label_id": str(label_b.id), "value": "Positive"}]}

        client_key_a = APIClient()
        client_key_a.credentials(
            HTTP_X_API_KEY=key_a.api_key, HTTP_X_SECRET_KEY=key_a.secret_key
        )
        clear_workspace_context()
        resp_key_a = client_key_a.post(url, payload, format="json")
        assert resp_key_a.status_code == status.HTTP_404_NOT_FOUND, resp_key_a.data
        assert not _scores(item_b).exists()
        item_b.refresh_from_db()
        assert item_b.status == QueueItemStatus.PENDING.value

        client_key_b = APIClient()
        client_key_b.credentials(
            HTTP_X_API_KEY=key_b.api_key, HTTP_X_SECRET_KEY=key_b.secret_key
        )
        clear_workspace_context()
        resp_key_b = client_key_b.post(url, payload, format="json")
        assert resp_key_b.status_code == status.HTTP_200_OK, resp_key_b.data
        assert _scores(item_b, label=label_b, annotator=member_b).count() == 1


@pytest.mark.django_db
class TestImportStatusTransition:
    def test_import_moves_pending_to_in_progress_and_preserves_noop_and_completed(
        self, user, organization, workspace
    ):
        queue, pending_item, [label] = _create_queue_and_item(
            organization, workspace, user
        )
        unattached_label = _create_label(
            organization, workspace, name_prefix="Unattached"
        )
        annotator = create_workspace_member(
            organization, workspace, email_prefix="status-annotator"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        client = jwt_workspace_client(annotator, organization, workspace)

        # No-op import (label not on queue -> imported=0) leaves PENDING item pending.
        noop_entry = {"label_id": str(unattached_label.id), "value": "Positive"}
        noop_resp = client.post(
            _import_url(queue.id, pending_item.id),
            {"annotations": [noop_entry]},
            format="json",
        )
        assert noop_resp.status_code == status.HTTP_200_OK, noop_resp.data
        assert noop_resp.data.get("result", noop_resp.data)["imported"] == 0
        pending_item.refresh_from_db()
        assert pending_item.status == QueueItemStatus.PENDING.value

        # Successful import moves PENDING -> IN_PROGRESS, matching submit_annotations.
        ok_resp = client.post(
            _import_url(queue.id, pending_item.id),
            {"annotations": [{"label_id": str(label.id), "value": "Positive"}]},
            format="json",
        )
        assert ok_resp.status_code == status.HTTP_200_OK, ok_resp.data
        assert ok_resp.data.get("result", ok_resp.data)["imported"] == 1
        pending_item.refresh_from_db()
        assert pending_item.status == QueueItemStatus.IN_PROGRESS.value

        # Editing an already COMPLETED item preserves COMPLETED status.
        completed_queue, completed_item, [completed_label] = _create_queue_and_item(
            organization,
            workspace,
            user,
            item_status=QueueItemStatus.COMPLETED.value,
        )
        _add_role(completed_queue, annotator, AnnotatorRole.ANNOTATOR.value)
        completed_entry = {"label_id": str(completed_label.id), "value": "Negative"}
        completed_resp = client.post(
            _import_url(completed_queue.id, completed_item.id),
            {"annotations": [completed_entry]},
            format="json",
        )
        assert completed_resp.status_code == status.HTTP_200_OK, completed_resp.data
        completed_item.refresh_from_db()
        assert completed_item.status == QueueItemStatus.COMPLETED.value
