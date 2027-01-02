"""Approved annotation queue items reopen for review when answers change."""

import uuid

import pytest
from rest_framework import status

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    PairwiseAnnotation,
    QueueItem,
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
from model_hub.services.annotation_review_reopen import (
    is_changed_answer,
    reopen_approved_item,
)
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)

QUEUE_URL = "/model-hub/annotation-queues/"


def _submit_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotations/submit/"


def _import_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotations/import/"


def _complete_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/complete/"


def _review_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/review/"


def _discussion_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/discussion/"


def _add_label_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/add-label/"


def _pairwise_submit_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/pairwise/submit/"


def _review_state(item):
    item.refresh_from_db()
    return (item.status, item.review_status, item.reviewed_by_id, item.reviewed_at)


def _create_label(organization, workspace, name="Sentiment", *, allow_notes=True):
    return AnnotationsLabels.objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        type="categorical",
        allow_notes=allow_notes,
        organization=organization,
        workspace=workspace,
        settings={
            "options": [{"label": "positive"}, {"label": "negative"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )


def _add_role(queue, member, *roles):
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=member,
        role=roles[0],
        roles=list(roles),
    )


def _create_review_queue(
    organization,
    workspace,
    manager,
    *,
    item_count=1,
    requires_review=True,
    mode="standard",
):
    dataset = Dataset.objects.create(
        name=f"Approved Reopen DS {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )
    queue = AnnotationQueue.objects.create(
        name=f"Approved Reopen Queue {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        created_by=manager,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        requires_review=requires_review,
        auto_assign=True,
        mode=mode,
    )
    label = None
    if mode == "standard":
        label = _create_label(organization, workspace)
        AnnotationQueueLabel.objects.create(
            queue=queue,
            label=label,
            order=0,
            required=True,
        )

    items = []
    for idx in range(item_count):
        if mode == "pairwise":
            row_a = Row.objects.create(
                dataset=dataset,
                order=idx * 2,
                metadata={"output": f"A-{idx}"},
            )
            row_b = Row.objects.create(
                dataset=dataset,
                order=idx * 2 + 1,
                metadata={"output": f"B-{idx}"},
            )
            item = QueueItem.objects.create(
                queue=queue,
                source_type="pairwise",
                source_a={
                    "source_type": QueueItemSourceType.DATASET_ROW.value,
                    "source_id": str(row_a.id),
                },
                source_b={
                    "source_type": QueueItemSourceType.DATASET_ROW.value,
                    "source_id": str(row_b.id),
                },
                organization=organization,
                workspace=workspace,
                status=QueueItemStatus.PENDING.value,
            )
        else:
            row = Row.objects.create(
                dataset=dataset,
                order=idx,
                metadata={"input": f"row-{idx}"},
            )
            item = QueueItem.objects.create(
                queue=queue,
                source_type=QueueItemSourceType.DATASET_ROW.value,
                dataset_row=row,
                organization=organization,
                workspace=workspace,
                status=QueueItemStatus.PENDING.value,
            )
        items.append(item)
    return queue, items, label


def _submit_complete_and_approve(
    queue,
    item,
    label,
    annotator_client,
    reviewer_client,
    value="positive",
):
    submit_resp = annotator_client.post(
        _submit_url(queue.id, item.id),
        {"annotations": [{"label_id": str(label.id), "value": value}]},
        format="json",
    )
    assert submit_resp.status_code == status.HTTP_200_OK, submit_resp.data

    complete_resp = annotator_client.post(
        _complete_url(queue.id, item.id),
        format="json",
    )
    assert complete_resp.status_code == status.HTTP_200_OK, complete_resp.data

    review_resp = reviewer_client.post(
        _review_url(queue.id, item.id),
        {"action": "approve", "notes": "Verified."},
        format="json",
    )
    assert review_resp.status_code == status.HTTP_200_OK, review_resp.data
    item.refresh_from_db()
    assert item.status == QueueItemStatus.COMPLETED.value
    assert item.review_status == "approved"


def test_is_changed_answer_handles_empty_equal_and_type_distinct_values():
    assert is_changed_answer([], "positive") is True
    assert is_changed_answer(["positive"], "positive") is False
    assert is_changed_answer(["positive"], "negative") is True
    assert is_changed_answer([1], True) is True
    assert is_changed_answer([True], 1) is True
    assert is_changed_answer([1], 1) is False


@pytest.mark.django_db
class TestApprovedItemReopen:
    def test_submit_changed_answer_reopens_approved_item_in_completed_queue(
        self, organization, workspace, user
    ):
        queue, [item], label = _create_review_queue(organization, workspace, user)
        annotator = create_workspace_member(
            organization, workspace, email_prefix="approved-ann"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="approved-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)

        _submit_complete_and_approve(queue, item, label, ann_client, rev_client)
        queue.refresh_from_db()
        assert queue.status == AnnotationQueueStatusChoices.COMPLETED.value

        edit_resp = ann_client.post(
            _submit_url(queue.id, item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )

        assert edit_resp.status_code == status.HTTP_200_OK, edit_resp.data
        score = Score.objects.get(
            queue_item=item, label=label, annotator=annotator, deleted=False
        )
        assert score.value == "negative"
        assert _review_state(item) == (
            QueueItemStatus.IN_PROGRESS.value,
            "pending_review",
            None,
            None,
        )

        # Reviewer can re-approve the reopened item cleanly.
        reapprove_resp = rev_client.post(
            _review_url(queue.id, item.id),
            {"action": "approve", "notes": "Re-verified."},
            format="json",
        )
        assert reapprove_resp.status_code == status.HTTP_200_OK, reapprove_resp.data
        item.refresh_from_db()
        assert item.status == QueueItemStatus.COMPLETED.value
        assert item.review_status == "approved"
        assert item.reviewed_by_id == reviewer.id

    def test_submit_same_answer_or_note_only_keeps_approval(
        self, organization, workspace, user
    ):
        queue, [item], label = _create_review_queue(organization, workspace, user)
        annotator = create_workspace_member(
            organization, workspace, email_prefix="same-ann"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="same-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)

        _submit_complete_and_approve(queue, item, label, ann_client, rev_client)
        before = _review_state(item)

        same_resp = ann_client.post(
            _submit_url(queue.id, item.id),
            {
                "annotations": [
                    {
                        "label_id": str(label.id),
                        "value": "positive",
                        "notes": "Clarified note without changing answer.",
                    }
                ],
                "item_notes": "Item-level note only.",
            },
            format="json",
        )

        assert same_resp.status_code == status.HTTP_200_OK, same_resp.data
        assert _review_state(item) == before

    def test_submit_new_score_from_other_annotator_or_manager_reopens_approved_item(
        self, organization, workspace, user
    ):
        queue, [approved_item, open_item], label = _create_review_queue(
            organization, workspace, user, item_count=2
        )
        annotator = create_workspace_member(
            organization, workspace, email_prefix="active-ann1"
        )
        other_annotator = create_workspace_member(
            organization, workspace, email_prefix="active-ann2"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="active-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, other_annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        other_client = jwt_workspace_client(other_annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)
        mgr_client = jwt_workspace_client(user, organization, workspace)

        _submit_complete_and_approve(
            queue, approved_item, label, ann_client, rev_client
        )
        queue.refresh_from_db()
        assert queue.status == AnnotationQueueStatusChoices.ACTIVE.value

        # Second annotator submitting a brand-new answer reopens the item.
        other_resp = other_client.post(
            _submit_url(queue.id, approved_item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )
        assert other_resp.status_code == status.HTTP_200_OK, other_resp.data
        assert _review_state(approved_item) == (
            QueueItemStatus.IN_PROGRESS.value,
            "pending_review",
            None,
            None,
        )

        # Re-approve, then verify manager submitting a new answer also reopens it.
        reapprove = rev_client.post(
            _review_url(queue.id, approved_item.id),
            {"action": "approve"},
            format="json",
        )
        assert reapprove.status_code == status.HTTP_200_OK, reapprove.data
        mgr_resp = mgr_client.post(
            _submit_url(queue.id, approved_item.id),
            {"annotations": [{"label_id": str(label.id), "value": "positive"}]},
            format="json",
        )
        assert mgr_resp.status_code == status.HTTP_200_OK, mgr_resp.data
        assert _review_state(approved_item) == (
            QueueItemStatus.IN_PROGRESS.value,
            "pending_review",
            None,
            None,
        )

        # Sibling unapproved item remains untouched and editable.
        open_resp = ann_client.post(
            _submit_url(queue.id, open_item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )
        assert open_resp.status_code == status.HTTP_200_OK, open_resp.data

    def test_import_changed_answer_reopens_and_same_answer_keeps_approval(
        self, organization, workspace, user
    ):
        queue, [item], label = _create_review_queue(organization, workspace, user)
        annotator = create_workspace_member(
            organization, workspace, email_prefix="import-ann"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="import-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)
        mgr_client = jwt_workspace_client(user, organization, workspace)

        _submit_complete_and_approve(queue, item, label, ann_client, rev_client)
        before = _review_state(item)

        # Importing the identical value preserves approval.
        same_resp = ann_client.post(
            _import_url(queue.id, item.id),
            {
                "annotations": [
                    {
                        "label_id": str(label.id),
                        "value": "positive",
                        "notes": "Imported note only.",
                    }
                ]
            },
            format="json",
        )
        assert same_resp.status_code == status.HTTP_200_OK, same_resp.data
        assert _review_state(item) == before

        # Self-import with a changed value reopens the item for review.
        changed_resp = ann_client.post(
            _import_url(queue.id, item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )
        assert changed_resp.status_code == status.HTTP_200_OK, changed_resp.data
        assert _review_state(item) == (
            QueueItemStatus.IN_PROGRESS.value,
            "pending_review",
            None,
            None,
        )

        # Re-approve, then verify manager-delegated import with a changed value
        # also reopens the approved item.
        reapprove = rev_client.post(
            _review_url(queue.id, item.id),
            {"action": "approve"},
            format="json",
        )
        assert reapprove.status_code == status.HTTP_200_OK, reapprove.data
        del_resp = mgr_client.post(
            _import_url(queue.id, item.id),
            {
                "annotator_id": str(annotator.id),
                "annotations": [{"label_id": str(label.id), "value": "positive"}],
            },
            format="json",
        )
        assert del_resp.status_code == status.HTTP_200_OK, del_resp.data
        assert _review_state(item) == (
            QueueItemStatus.IN_PROGRESS.value,
            "pending_review",
            None,
            None,
        )
        score = Score.objects.get(
            queue_item=item, label=label, annotator=annotator, deleted=False
        )
        assert score.value == "positive"

    def test_requires_review_off_drops_approval_without_setting_pending_review(
        self, organization, workspace, user
    ):
        queue, [item], label = _create_review_queue(organization, workspace, user)
        annotator = create_workspace_member(
            organization, workspace, email_prefix="toggle-ann"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="toggle-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)

        _submit_complete_and_approve(queue, item, label, ann_client, rev_client)
        AnnotationQueue.objects.filter(pk=queue.id).update(requires_review=False)

        resp = ann_client.post(
            _submit_url(queue.id, item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert _review_state(item) == (
            QueueItemStatus.COMPLETED.value,
            None,
            None,
            None,
        )

    def test_approved_item_short_of_required_coverage_reopens_without_pending_review(
        self, organization, workspace, user
    ):
        queue, [item], label = _create_review_queue(organization, workspace, user)
        second_label = _create_label(organization, workspace, name="Clarity")
        AnnotationQueueLabel.objects.create(
            queue=queue,
            label=second_label,
            order=1,
            required=False,
        )
        annotator = create_workspace_member(
            organization, workspace, email_prefix="cov-ann"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="cov-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)

        _submit_complete_and_approve(queue, item, label, ann_client, rev_client)
        AnnotationQueueLabel.objects.filter(queue=queue, label=second_label).update(
            required=True
        )

        resp = ann_client.post(
            _submit_url(queue.id, item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert _review_state(item) == (
            QueueItemStatus.IN_PROGRESS.value,
            None,
            None,
            None,
        )

    def test_pairwise_revote_on_approved_item_still_reopens_for_review(
        self, organization, workspace, user
    ):
        queue, [item], _ = _create_review_queue(
            organization, workspace, user, mode="pairwise"
        )
        voter = create_workspace_member(organization, workspace, email_prefix="pw-ann")
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="pw-rev"
        )
        _add_role(queue, voter, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        voter_client = jwt_workspace_client(voter, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)

        vote_resp = voter_client.post(
            _pairwise_submit_url(queue.id, item.id),
            {"choice": "A", "comment": "Initial"},
            format="json",
        )
        assert vote_resp.status_code == status.HTTP_200_OK, vote_resp.data

        approve_resp = rev_client.post(
            _review_url(queue.id, item.id),
            {"action": "approve"},
            format="json",
        )
        assert approve_resp.status_code == status.HTTP_200_OK, approve_resp.data

        edit_resp = voter_client.post(
            _pairwise_submit_url(queue.id, item.id),
            {"choice": "B", "comment": "Updated preference"},
            format="json",
        )
        assert edit_resp.status_code == status.HTTP_200_OK, edit_resp.data

        vote = PairwiseAnnotation.no_workspace_objects.get(
            queue_item=item, annotator=voter, deleted=False
        )
        assert vote.choice == "B"
        assert vote.comment == "Updated preference"
        item.refresh_from_db()
        assert item.status == QueueItemStatus.IN_PROGRESS.value
        assert item.review_status == "pending_review"

    def test_role_check_still_returns_403_for_reviewer_only_on_approved_item(
        self, organization, workspace, user
    ):
        queue, [item], label = _create_review_queue(organization, workspace, user)
        annotator = create_workspace_member(
            organization, workspace, email_prefix="role-ann"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="role-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)

        _submit_complete_and_approve(queue, item, label, ann_client, rev_client)

        submit_resp = rev_client.post(
            _submit_url(queue.id, item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )
        assert submit_resp.status_code == status.HTTP_403_FORBIDDEN, submit_resp.data

        import_resp = rev_client.post(
            _import_url(queue.id, item.id),
            {"annotations": [{"label_id": str(label.id), "value": "negative"}]},
            format="json",
        )
        assert import_resp.status_code == status.HTTP_403_FORBIDDEN, import_resp.data

    def test_reviewer_comments_required_label_reopen_and_noop_helper(
        self, organization, workspace, user, monkeypatch
    ):
        monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_, **__: None)
        queue, [item], label = _create_review_queue(organization, workspace, user)
        annotator = create_workspace_member(
            organization, workspace, email_prefix="reopen-ann"
        )
        reviewer = create_workspace_member(
            organization, workspace, email_prefix="reopen-rev"
        )
        _add_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        _add_role(queue, reviewer, AnnotatorRole.REVIEWER.value)
        ann_client = jwt_workspace_client(annotator, organization, workspace)
        rev_client = jwt_workspace_client(reviewer, organization, workspace)
        mgr_client = jwt_workspace_client(user, organization, workspace)

        # Shared helper safely ignores None and non-approved items.
        reopen_approved_item(None)
        reopen_approved_item(item)
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

        _submit_complete_and_approve(queue, item, label, ann_client, rev_client)

        review_comment = rev_client.post(
            _review_url(queue.id, item.id),
            {"action": "comment", "notes": "Post-approval audit note."},
            format="json",
        )
        assert review_comment.status_code == status.HTTP_200_OK, review_comment.data

        disc_comment = rev_client.post(
            _discussion_url(queue.id, item.id),
            {"comment": "Follow-up discussion note."},
            format="json",
        )
        assert disc_comment.status_code == status.HTTP_200_OK, disc_comment.data

        new_label = _create_label(organization, workspace, name="Tone")
        add_resp = mgr_client.post(
            _add_label_url(queue.id),
            {"label_id": str(new_label.id), "required": True},
            format="json",
        )
        assert add_resp.status_code == status.HTTP_200_OK, add_resp.data
        assert add_resp.data["result"]["reopened_items"] == 1
        item.refresh_from_db()
        assert item.status == QueueItemStatus.IN_PROGRESS.value
        assert item.review_status is None
