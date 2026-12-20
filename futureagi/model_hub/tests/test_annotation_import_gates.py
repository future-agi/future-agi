"""Queue gates on the annotation import endpoint.

POST /model-hub/annotation-queues/{queue_id}/items/{id}/annotations/import/
applies the same queue checks as submit: queue status, queue role, the
pending-review gate (with the open-rework exception) and targeted rework.
Imports are always stored with score_source "imported".

Real Postgres test DB, real DRF client, EE gates bypassed. Synthetic data only.
"""

import importlib.util
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from conftest import WorkspaceAwareAPIClient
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

QUEUE_URL = "/model-hub/annotation-queues/"
PENDING_REVIEW_MESSAGE = "This item is waiting for review."


@pytest.fixture(autouse=True)
def allow_import_gate_entitlements():
    """Bypass EE feature + quota gates so tests focus on queue behavior."""
    with ExitStack() as stack:
        stack.enter_context(patch("tfc.ee_gating.check_ee_can_create"))
        stack.enter_context(patch("tfc.ee_gating.check_ee_feature"))
        try:
            entitlements_available = (
                importlib.util.find_spec("ee.usage.services.entitlements") is not None
            )
        except (ModuleNotFoundError, ValueError):
            # ValueError: OSS stub in root conftest has __spec__=None.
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


# ---------------------------------------------------------------------------
# Helpers (self-contained; sibling test modules are not importable)
# ---------------------------------------------------------------------------


def _import_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotations/import/"


def _create_label(organization, workspace):
    return AnnotationsLabels.objects.create(
        name=f"Import Gate Label {uuid.uuid4().hex[:8]}",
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


def _create_queue_item(
    organization,
    workspace,
    creator,
    *,
    queue_status=AnnotationQueueStatusChoices.ACTIVE.value,
    item_status=QueueItemStatus.PENDING.value,
    requires_review=False,
    review_status=None,
):
    """Queue with one attached label and one dataset-row item, built via ORM.

    The creator gets no explicit queue role, so any access the test client
    has comes from its org/workspace level or from rows the test adds.
    """
    label = _create_label(organization, workspace)
    queue = AnnotationQueue.objects.create(
        name=f"Import Gate Queue {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        created_by=creator,
        status=queue_status,
        requires_review=requires_review,
    )
    # Saving a new queue makes its creator a manager; drop that row so the
    # creator starts with no queue role, as above.
    AnnotationQueueAnnotator._base_manager.filter(queue=queue, user=creator).delete()
    AnnotationQueueLabel.objects.create(
        queue=queue, label=label, order=0, required=False
    )
    dataset = Dataset.objects.create(
        name=f"Import Gate DS {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    row = Row.objects.create(dataset=dataset, order=1, metadata={"input": "hello"})
    item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        organization=organization,
        workspace=workspace,
        status=item_status,
        review_status=review_status,
    )
    return queue, item, label


def _workspace_member(organization, workspace):
    """An org member with plain workspace membership and no queue role."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email=f"import-gate-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Import Gate Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.get_or_create(
        workspace=workspace,
        user=member,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "organization_membership": org_membership,
        },
    )
    return member


def _add_queue_role(queue, member, role):
    return AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=member,
        role=role,
        roles=[role],
    )


def _payload(label, value="Positive", **entry_extra):
    entry = {"label_id": str(label.id), "value": value, **entry_extra}
    return {"annotations": [entry]}


def _scores(item, label, annotator=None):
    qs = Score.no_workspace_objects.filter(queue_item=item, label=label, deleted=False)
    if annotator is not None:
        qs = qs.filter(annotator=annotator)
    return qs


def _original_score(item, label, annotator):
    return Score.objects.create(
        source_type=item.source_type,
        dataset_row=item.dataset_row,
        label=label,
        annotator=annotator,
        value="Negative",
        score_source="human",
        queue_item=item,
        organization=item.organization,
        workspace=item.workspace,
    )


def _request_changes_thread(item, organization, workspace, created_by, target):
    return QueueItemReviewThread.objects.create(
        queue_item=item,
        blocking=True,
        status=QueueItemReviewThread.STATUS_OPEN,
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        target_annotator=target,
        organization=organization,
        workspace=workspace,
        created_by=created_by,
    )


def _legacy_request_changes_comment(item, organization, workspace, reviewer, target):
    return QueueItemReviewComment.objects.create(
        queue_item=item,
        thread=None,
        reviewer=reviewer,
        action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
        target_annotator=target,
        comment="Please rework this score.",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def client_for(workspace):
    """Build authenticated clients for extra users; stopped at teardown."""
    clients = []

    def _make(member):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=member)
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.stop_workspace_injection()


# ---------------------------------------------------------------------------
# Queue role
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImportQueueRole:
    @pytest.mark.parametrize("role", [None, AnnotatorRole.REVIEWER.value])
    def test_import_requires_annotator_or_manager(
        self, user, organization, workspace, client_for, role
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)
        member = _workspace_member(organization, workspace)
        if role is not None:
            _add_queue_role(queue, member, role)

        resp = client_for(member).post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert "Only queue annotators or managers can import annotations" in str(
            resp.data
        )
        assert not _scores(item, label).exists()

    def test_annotator_can_import_manual_item_after_assignment(
        self, user, organization, workspace, client_for
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)
        member = _workspace_member(organization, workspace)
        _add_queue_role(queue, member, AnnotatorRole.ANNOTATOR.value)
        client = client_for(member)
        url = _import_url(queue.id, item.id)

        denied = client.post(url, _payload(label), format="json")
        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.data
        assert "This item must be assigned before it can be annotated." in str(
            denied.data
        )
        assert not _scores(item, label).exists()

        item.assigned_to = member
        item.save(update_fields=["assigned_to"])
        resp = client.post(url, _payload(label), format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = _scores(item, label).get()
        assert score.annotator_id == member.id
        assert score.score_source == "imported"

    def test_queue_manager_can_import(self, user, organization, workspace, client_for):
        queue, item, label = _create_queue_item(organization, workspace, user)
        member = _workspace_member(organization, workspace)
        _add_queue_role(queue, member, AnnotatorRole.MANAGER.value)

        resp = client_for(member).post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = _scores(item, label).get()
        assert score.annotator_id == member.id
        assert score.score_source == "imported"

    def test_a_viewer_with_a_manager_row_cannot_import(
        self, user, organization, workspace
    ):
        from model_hub.tests.annotation_queue_auth import (
            create_workspace_viewer,
            jwt_workspace_client,
        )

        queue, item, label = _create_queue_item(organization, workspace, user)
        viewer = create_workspace_viewer(
            organization, workspace, email_prefix="import-viewer-manager"
        )
        _add_queue_role(queue, viewer, AnnotatorRole.MANAGER.value)
        # Real sign-in and workspace resolution: an import writes to the
        # workspace, so a viewer is turned away whatever their queue role.
        client = jwt_workspace_client(viewer, organization, workspace)

        resp = client.post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert "Write access denied to this workspace" in str(resp.data)
        assert not _scores(item, label).exists()

    def test_org_admin_without_explicit_role_can_import(
        self, auth_client, user, organization, workspace
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)
        assert not AnnotationQueueAnnotator.objects.filter(
            queue=queue, user=user, deleted=False
        ).exists()

        resp = auth_client.post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = _scores(item, label).get()
        assert score.annotator_id == user.id
        assert score.score_source == "imported"


# ---------------------------------------------------------------------------
# Queue status
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImportQueueStatus:
    @pytest.mark.parametrize(
        "queue_status",
        [
            AnnotationQueueStatusChoices.DRAFT.value,
            AnnotationQueueStatusChoices.PAUSED.value,
        ],
    )
    def test_non_active_queue_is_rejected(
        self, auth_client, user, organization, workspace, queue_status
    ):
        queue, item, label = _create_queue_item(
            organization, workspace, user, queue_status=queue_status
        )

        resp = auth_client.post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert "Annotations can only be imported when the queue is active" in str(
            resp.data
        )
        assert not _scores(item, label).exists()
        queue.refresh_from_db()
        assert queue.status == queue_status

    def test_completed_queue_with_completed_item_can_import(
        self, auth_client, user, organization, workspace
    ):
        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            queue_status=AnnotationQueueStatusChoices.COMPLETED.value,
            item_status=QueueItemStatus.COMPLETED.value,
        )

        resp = auth_client.post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert _scores(item, label).get().score_source == "imported"
        queue.refresh_from_db()
        assert queue.status == AnnotationQueueStatusChoices.COMPLETED.value

    def test_completed_queue_with_pending_item_is_rejected(
        self, auth_client, user, organization, workspace
    ):
        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            queue_status=AnnotationQueueStatusChoices.COMPLETED.value,
            item_status=QueueItemStatus.PENDING.value,
        )

        resp = auth_client.post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert not _scores(item, label).exists()

    def test_completed_queue_with_skipped_item_is_rejected_and_stays_completed(
        self, auth_client, user, organization, workspace
    ):
        """Unlike submit, import never retries a skipped item or reopens the queue."""
        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            queue_status=AnnotationQueueStatusChoices.COMPLETED.value,
            item_status=QueueItemStatus.SKIPPED.value,
        )

        resp = auth_client.post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert not _scores(item, label).exists()
        queue.refresh_from_db()
        assert queue.status == AnnotationQueueStatusChoices.COMPLETED.value


# ---------------------------------------------------------------------------
# Review gate and rework
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImportReviewGate:
    def test_pending_review_item_is_rejected(
        self, user, organization, workspace, client_for
    ):
        """Another annotator already scored the item and the importer has not.

        Submit lets that importer add a missing annotation; import does not.
        """
        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            requires_review=True,
            review_status="pending_review",
        )
        member = _workspace_member(organization, workspace)
        _add_queue_role(queue, member, AnnotatorRole.ANNOTATOR.value)
        earlier_annotator = _workspace_member(organization, workspace)
        _add_queue_role(queue, earlier_annotator, AnnotatorRole.ANNOTATOR.value)
        _original_score(item, label, earlier_annotator)

        resp = client_for(member).post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert PENDING_REVIEW_MESSAGE in str(resp.data)
        assert not _scores(item, label, annotator=member).exists()
        assert _scores(item, label).count() == 1

    def test_pending_review_item_with_open_rework_for_importer_can_import(
        self, user, organization, workspace, client_for
    ):
        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            requires_review=True,
            review_status="pending_review",
        )
        member = _workspace_member(organization, workspace)
        _add_queue_role(queue, member, AnnotatorRole.ANNOTATOR.value)
        _request_changes_thread(item, organization, workspace, user, target=member)

        resp = client_for(member).post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = _scores(item, label).get()
        assert score.annotator_id == member.id
        assert score.score_source == "imported"

    def test_pending_review_delegated_import_with_open_rework_for_target_can_import(
        self, user, organization, workspace, client_for
    ):
        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            requires_review=True,
            review_status="pending_review",
        )
        manager = _workspace_member(organization, workspace)
        _add_queue_role(queue, manager, AnnotatorRole.MANAGER.value)
        annotator = _workspace_member(organization, workspace)
        _add_queue_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        original = _original_score(item, label, annotator)
        _request_changes_thread(item, organization, workspace, user, target=annotator)

        resp = client_for(manager).post(
            _import_url(queue.id, item.id),
            {"annotator_id": str(annotator.id), **_payload(label)},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = _scores(item, label).get()
        assert score.pk == original.pk
        assert score.annotator_id == annotator.id
        assert score.value == "Positive"
        assert score.score_source == "imported"

    def test_pending_review_delegated_import_ignores_importer_rework(
        self, user, organization, workspace, client_for
    ):
        """Only the delegated annotator's open rework lifts the review hold.

        Here the open rework is addressed to the importing manager, not to
        the annotator the scores would be written for.
        """
        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            requires_review=True,
            review_status="pending_review",
        )
        manager = _workspace_member(organization, workspace)
        _add_queue_role(queue, manager, AnnotatorRole.MANAGER.value)
        annotator = _workspace_member(organization, workspace)
        _add_queue_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        original = _original_score(item, label, annotator)
        _request_changes_thread(item, organization, workspace, user, target=manager)

        resp = client_for(manager).post(
            _import_url(queue.id, item.id),
            {"annotator_id": str(annotator.id), **_payload(label)},
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert PENDING_REVIEW_MESSAGE in str(resp.data)
        score = _scores(item, label).get()
        assert score.pk == original.pk
        assert score.annotator_id == annotator.id
        assert score.value == "Negative"
        assert score.score_source == "human"

    def test_rework_targeted_at_another_annotator_is_forbidden(
        self, user, organization, workspace, client_for
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)
        member = _workspace_member(organization, workspace)
        _add_queue_role(queue, member, AnnotatorRole.ANNOTATOR.value)
        rework_target = _workspace_member(organization, workspace)
        _add_queue_role(queue, rework_target, AnnotatorRole.ANNOTATOR.value)
        _request_changes_thread(
            item, organization, workspace, user, target=rework_target
        )

        resp = client_for(member).post(
            _import_url(queue.id, item.id), _payload(label), format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert "sent back to a different annotator" in str(resp.data)
        assert not _scores(item, label).exists()

    @pytest.mark.parametrize("rework_kind", ["thread", "legacy_comment"])
    def test_delegated_import_for_excluded_annotator_is_forbidden(
        self, user, organization, workspace, rework_kind
    ):
        """A manager delegating an import must satisfy targeted-rework rules
        for the target annotator whose scores are written, not only for itself."""
        from model_hub.tests.annotation_queue_auth import (
            create_workspace_member,
            jwt_workspace_client,
        )

        queue, item, label = _create_queue_item(organization, workspace, user)
        manager = create_workspace_member(
            organization, workspace, email_prefix="import-rework-manager"
        )
        rework_target = create_workspace_member(
            organization, workspace, email_prefix="import-rework-target"
        )
        excluded_annotator = create_workspace_member(
            organization, workspace, email_prefix="import-rework-excluded"
        )
        _add_queue_role(queue, manager, AnnotatorRole.MANAGER.value)
        _add_queue_role(queue, rework_target, AnnotatorRole.ANNOTATOR.value)
        _add_queue_role(queue, excluded_annotator, AnnotatorRole.ANNOTATOR.value)
        item.assignments.create(user=rework_target)
        item.assignments.create(user=excluded_annotator)
        target_original = _original_score(item, label, rework_target)
        excluded_original = _original_score(item, label, excluded_annotator)

        if rework_kind == "thread":
            _request_changes_thread(
                item, organization, workspace, user, target=rework_target
            )
        else:
            _legacy_request_changes_comment(
                item, organization, workspace, user, target=rework_target
            )

        client = jwt_workspace_client(manager, organization, workspace)
        url = _import_url(queue.id, item.id)

        denied = client.post(
            url,
            {"annotator_id": str(excluded_annotator.id), **_payload(label)},
            format="json",
        )

        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.data
        assert "This item was sent back to a different annotator." in str(denied.data)
        excluded_score = _scores(item, label, annotator=excluded_annotator).get()
        assert excluded_score.pk == excluded_original.pk
        assert excluded_score.value == "Negative"
        assert excluded_score.score_source == "human"

        allowed = client.post(
            url,
            {"annotator_id": str(rework_target.id), **_payload(label)},
            format="json",
        )

        assert allowed.status_code == status.HTTP_200_OK, allowed.data
        target_score = _scores(item, label, annotator=rework_target).get()
        assert target_score.pk == target_original.pk
        assert target_score.value == "Positive"
        assert target_score.score_source == "imported"
        excluded_score.refresh_from_db()
        assert excluded_score.value == "Negative"
        assert excluded_score.score_source == "human"

    def test_delegated_import_for_excluded_manager_target_is_forbidden(
        self, user, organization, workspace
    ):
        """Targeted rework applies to the delegated target annotator without
        reviewer override even if that target also holds a manager queue role."""
        from model_hub.tests.annotation_queue_auth import (
            create_workspace_member,
            jwt_workspace_client,
        )

        queue, item, label = _create_queue_item(
            organization,
            workspace,
            user,
            requires_review=True,
            review_status="rejected",
        )
        rework_target = create_workspace_member(
            organization, workspace, email_prefix="import-rework-annotator"
        )
        other_manager = create_workspace_member(
            organization, workspace, email_prefix="import-rework-other-mgr"
        )
        _add_queue_role(queue, rework_target, AnnotatorRole.ANNOTATOR.value)
        _add_queue_role(queue, other_manager, AnnotatorRole.MANAGER.value)
        _request_changes_thread(
            item, organization, workspace, user, target=rework_target
        )

        admin_client = jwt_workspace_client(user, organization, workspace)
        url = _import_url(queue.id, item.id)

        denied = admin_client.post(
            url,
            {"annotator_id": str(other_manager.id), **_payload(label)},
            format="json",
        )

        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.data
        assert "This item was sent back to a different annotator." in str(denied.data)
        assert not _scores(item, label, annotator=other_manager).exists()

        allowed = admin_client.post(
            url,
            {"annotator_id": str(rework_target.id), **_payload(label)},
            format="json",
        )

        assert allowed.status_code == status.HTTP_200_OK, allowed.data
        score = _scores(item, label, annotator=rework_target).get()
        assert score.value == "Positive"
        assert score.score_source == "imported"

    def test_delegated_import_succeeds_when_global_rework_is_also_open(
        self, user, organization, workspace
    ):
        """An open whole-item rework thread keeps delegated import open to any
        queue annotator alongside a targeted thread."""
        from model_hub.tests.annotation_queue_auth import (
            create_workspace_member,
            jwt_workspace_client,
        )

        queue, item, label = _create_queue_item(organization, workspace, user)
        manager = create_workspace_member(
            organization, workspace, email_prefix="import-global-rework-mgr"
        )
        rework_target = create_workspace_member(
            organization, workspace, email_prefix="import-global-rework-t1"
        )
        other_annotator = create_workspace_member(
            organization, workspace, email_prefix="import-global-rework-t2"
        )
        _add_queue_role(queue, manager, AnnotatorRole.MANAGER.value)
        _add_queue_role(queue, rework_target, AnnotatorRole.ANNOTATOR.value)
        _add_queue_role(queue, other_annotator, AnnotatorRole.ANNOTATOR.value)
        _request_changes_thread(
            item, organization, workspace, user, target=rework_target
        )
        _request_changes_thread(item, organization, workspace, user, target=None)

        client = jwt_workspace_client(manager, organization, workspace)
        resp = client.post(
            _import_url(queue.id, item.id),
            {"annotator_id": str(other_annotator.id), **_payload(label)},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = _scores(item, label, annotator=other_annotator).get()
        assert score.value == "Positive"
        assert score.score_source == "imported"


# ---------------------------------------------------------------------------
# score_source
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImportScoreSource:
    @pytest.mark.parametrize("score_source", ["human", "auto", "api"])
    def test_non_imported_score_source_is_rejected(
        self, auth_client, user, organization, workspace, score_source
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)

        resp = auth_client.post(
            _import_url(queue.id, item.id),
            _payload(label, score_source=score_source),
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert "score_source must be 'imported' for imported annotations." in str(
            resp.data
        )
        assert not _scores(item, label).exists()

    def test_mixed_payload_with_one_bad_score_source_writes_nothing(
        self, auth_client, user, organization, workspace
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)

        resp = auth_client.post(
            _import_url(queue.id, item.id),
            {
                "annotations": [
                    {
                        "label_id": str(label.id),
                        "value": "Positive",
                        "score_source": "imported",
                    },
                    {
                        "label_id": str(label.id),
                        "value": "Negative",
                        "score_source": "human",
                    },
                ]
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert not _scores(item, label).exists()

    @pytest.mark.parametrize(
        "entry_extra",
        [{"score_source": "imported"}, {}, {"score_source": ""}],
        ids=["imported", "omitted", "blank"],
    )
    def test_imported_or_missing_score_source_is_stored_as_imported(
        self, auth_client, user, organization, workspace, entry_extra
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)

        resp = auth_client.post(
            _import_url(queue.id, item.id),
            _payload(label, **entry_extra),
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data.get("result", resp.data)["imported"] == 1
        assert _scores(item, label).get().score_source == "imported"


# ---------------------------------------------------------------------------
# Delegation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImportDelegation:
    @pytest.mark.parametrize("role", [None, AnnotatorRole.REVIEWER.value])
    def test_delegation_requires_annotator_or_manager_target(
        self, user, organization, workspace, client_for, role
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)
        manager = _workspace_member(organization, workspace)
        _add_queue_role(queue, manager, AnnotatorRole.MANAGER.value)
        target = _workspace_member(organization, workspace)
        if role is not None:
            _add_queue_role(queue, target, role)

        resp = client_for(manager).post(
            _import_url(queue.id, item.id),
            {"annotator_id": str(target.id), **_payload(label)},
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert "Annotator is not a member of this queue." in str(resp.data)
        assert not _scores(item, label).exists()

    @pytest.mark.parametrize(
        "assigned_to_target", [False, True], ids=["unassigned", "assigned-to-target"]
    )
    def test_manager_can_import_for_queue_annotator(
        self, user, organization, workspace, client_for, assigned_to_target
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)
        manager = _workspace_member(organization, workspace)
        _add_queue_role(queue, manager, AnnotatorRole.MANAGER.value)
        annotator = _workspace_member(organization, workspace)
        _add_queue_role(queue, annotator, AnnotatorRole.ANNOTATOR.value)
        if assigned_to_target:
            item.assigned_to = annotator
            item.save(update_fields=["assigned_to"])

        resp = client_for(manager).post(
            _import_url(queue.id, item.id),
            {"annotator_id": str(annotator.id), **_payload(label)},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = _scores(item, label).get()
        assert score.annotator_id == annotator.id
        assert score.score_source == "imported"

    @pytest.mark.parametrize("auto_assign", [False, True], ids=["manual", "auto"])
    def test_manager_cannot_delegate_item_assigned_to_third_annotator(
        self, user, organization, workspace, client_for, auto_assign
    ):
        queue, item, label = _create_queue_item(organization, workspace, user)
        queue.auto_assign = auto_assign
        queue.save(update_fields=["auto_assign"])
        manager = _workspace_member(organization, workspace)
        _add_queue_role(queue, manager, AnnotatorRole.MANAGER.value)
        target = _workspace_member(organization, workspace)
        _add_queue_role(queue, target, AnnotatorRole.ANNOTATOR.value)
        assignee = _workspace_member(organization, workspace)
        _add_queue_role(queue, assignee, AnnotatorRole.ANNOTATOR.value)
        item.assignments.create(user=assignee)

        resp = client_for(manager).post(
            _import_url(queue.id, item.id),
            {"annotator_id": str(target.id), **_payload(label)},
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert "This item is assigned to another annotator." in str(resp.data)
        assert not _scores(item, label).exists()
