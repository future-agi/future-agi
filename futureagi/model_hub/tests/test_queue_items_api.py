"""
Phase 2A – Queue Items API Tests.

Tests cover:
- Add items to queue (dataset rows, duplicates, invalid sources)
- List items with filters
- Remove items (single + bulk)
- Model validation (source_type / FK consistency)
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from conftest import create_categorical_label
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    QueueItem,
    QueueItemAssignment,
    QueueItemReviewThread,
)
from model_hub.models.choices import AnnotatorRole
from model_hub.models.develop_dataset import Dataset, Row
from tfc.middleware.workspace_context import set_workspace_context

QUEUE_URL = "/model-hub/annotation-queues/"
LABEL_URL = "/model-hub/annotations-labels/"


def items_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/items/"


def add_items_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/items/add-items/"


def bulk_remove_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/items/bulk-remove/"


def assign_items_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/items/assign/"


def item_detail_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/"


def demote_queue_creator_to_annotator(queue_id, user):
    membership = AnnotationQueueAnnotator.objects.get(queue_id=queue_id, user=user)
    membership.role = AnnotatorRole.ANNOTATOR.value
    membership.roles = [AnnotatorRole.ANNOTATOR.value]
    membership.save(update_fields=["role", "roles", "updated_at"])


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def queue(auth_client):
    """Create a queue and return its ID."""
    # A queue must have at least one label (serializer-enforced).
    label_id = create_categorical_label(auth_client, name="Item Test Label")
    resp = auth_client.post(
        QUEUE_URL,
        {"name": "Item Test Queue", "label_ids": [str(label_id)]},
        format="json",
    )
    return resp.data["id"]


@pytest.fixture
def dataset_with_rows(organization, workspace):
    """Create a dataset with 3 rows."""
    set_workspace_context(workspace=workspace, organization=organization)
    ds = Dataset.objects.create(
        name="Test Dataset",
        organization=organization,
        workspace=workspace,
    )
    rows = []
    for i in range(3):
        rows.append(Row.objects.create(dataset=ds, order=i))
    return ds, rows


# ---------------------------------------------------------------------------
# 2A.1 – Add Items
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAddItems:
    def test_add_dataset_rows(self, auth_client, queue, dataset_with_rows, workspace):
        """TC-1: Add dataset rows to queue."""
        _, rows = dataset_with_rows
        items = [{"source_type": "dataset_row", "source_id": str(r.id)} for r in rows]
        resp = auth_client.post(add_items_url(queue), {"items": items}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["added"] == 3
        assert set(
            QueueItem.objects.filter(queue_id=queue).values_list(
                "workspace_id", flat=True
            )
        ) == {workspace.id}

    def test_add_trace_session_item(self, auth_client, queue, organization, workspace):
        """Explicit trace_session sources persist with workspace/org scope."""
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project
        from tracer.models.trace_session import TraceSession
        from tracer.tests._ch_seed import seed_ch_trace_sessions

        project = Project.objects.create(
            name=f"Session Add Project {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        session = TraceSession.objects.create(
            project=project,
            name="queue-session-source",
        )
        # Tracer sources resolve CH-native — mirror the session into ClickHouse.
        seed_ch_trace_sessions([session])

        resp = auth_client.post(
            add_items_url(queue),
            {
                "items": [
                    {
                        "source_type": "trace_session",
                        "source_id": str(session.id),
                    }
                ]
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["added"] == 1
        assert result["errors"] == []
        item = QueueItem.objects.get(
            queue_id=queue,
            source_type="trace_session",
            trace_session=session,
            deleted=False,
        )
        assert item.organization_id == organization.id
        assert item.workspace_id == workspace.id

    def test_add_duplicate_items(self, auth_client, queue, dataset_with_rows):
        """TC-3: Adding duplicate items reports duplicates."""
        _, rows = dataset_with_rows
        items = [{"source_type": "dataset_row", "source_id": str(rows[0].id)}]
        # Add first time
        auth_client.post(add_items_url(queue), {"items": items}, format="json")
        # Add again
        resp = auth_client.post(add_items_url(queue), {"items": items}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["duplicates"] == 1
        assert result["added"] == 0

    def test_create_duplicate_item_returns_validation_error(
        self, auth_client, queue, dataset_with_rows
    ):
        """Direct nested create returns 400 instead of leaking DB IntegrityError."""
        _, rows = dataset_with_rows
        payload = {"source_type": "dataset_row", "source_id": str(rows[0].id)}

        first = auth_client.post(items_url(queue), payload, format="json")
        assert first.status_code == status.HTTP_201_CREATED

        duplicate = auth_client.post(items_url(queue), payload, format="json")

        assert duplicate.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            QueueItem.objects.filter(
                queue_id=queue,
                dataset_row=rows[0],
                deleted=False,
            ).count()
            == 1
        )

    def test_add_invalid_source_type(self, auth_client, queue):
        """TC-4: Invalid source_type returns 400."""
        resp = auth_client.post(
            add_items_url(queue),
            {"items": [{"source_type": "invalid", "source_id": str(uuid.uuid4())}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_nonexistent_source(self, auth_client, queue):
        """TC-5: Non-existent source_id reports error."""
        resp = auth_client.post(
            add_items_url(queue),
            {"items": [{"source_type": "dataset_row", "source_id": str(uuid.uuid4())}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data.get("status") is False
        result = resp.data.get("result", resp.data)
        assert len(result["errors"]) == 1
        assert isinstance(result["errors"][0], dict)
        assert result["errors"][0]["source_type"] == "dataset_row"
        assert result["errors"][0]["code"] == "not_found"
        assert "Not found" in result["errors"][0]["error"]
        assert result["added"] == 0

    def test_add_to_nonexistent_queue(self, auth_client):
        """TC-6: Add to non-existent queue returns 404."""
        resp = auth_client.post(
            add_items_url(uuid.uuid4()),
            {"items": [{"source_type": "dataset_row", "source_id": str(uuid.uuid4())}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_add_items_requires_queue_manager(
        self, queue, dataset_with_rows, organization, workspace
    ):
        """Annotators can work items, but only managers can add items."""
        from accounts.models.user import User
        from conftest import WorkspaceAwareAPIClient
        from tfc.constants.roles import OrganizationRoles

        _, rows = dataset_with_rows
        annotator_user = User.objects.create_user(
            email=f"queue-add-annotator-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Queue Add Annotator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue,
            user=annotator_user,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )

        annotator_client = WorkspaceAwareAPIClient()
        annotator_client.force_authenticate(user=annotator_user)
        annotator_client.set_workspace(workspace)
        resp = annotator_client.post(
            add_items_url(queue),
            {"items": [{"source_type": "dataset_row", "source_id": str(rows[0].id)}]},
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        annotator_client.stop_workspace_injection()

    def test_enabling_auto_assign_backfills_existing_items(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        """Toggling auto-assign assigns existing items to all annotator members."""
        _, rows = dataset_with_rows
        items = [{"source_type": "dataset_row", "source_id": str(r.id)} for r in rows]
        auth_client.post(add_items_url(queue), {"items": items}, format="json")
        # Auto-assign reaches only active members of the queue's organization
        # and workspace.
        auto_assigned_user = _create_org_member(organization, workspace)
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue,
            user=auto_assigned_user,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )

        resp = auth_client.patch(
            f"{QUEUE_URL}{queue}/", {"auto_assign": True}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK
        item_ids = list(
            QueueItem.objects.filter(queue_id=queue).values_list("id", flat=True)
        )
        assert QueueItemAssignment.objects.filter(
            queue_item_id__in=item_ids,
            user=auto_assigned_user,
            deleted=False,
        ).count() == len(item_ids)

    def test_add_call_execution_with_agent_workspace_fallback(
        self, auth_client, queue, organization, workspace
    ):
        """Simulation calls can be added when only the agent carries workspace."""
        from simulate.models.agent_definition import AgentDefinition
        from simulate.models.run_test import RunTest
        from simulate.models.scenarios import Scenarios
        from simulate.models.test_execution import CallExecution, TestExecution

        agent = AgentDefinition.objects.create(
            agent_name="Workspace Agent",
            agent_type="voice",
            inbound=False,
            description="Agent with workspace ownership",
            organization=organization,
            workspace=workspace,
        )
        run_test = RunTest.objects.create(
            name="Run without workspace",
            agent_definition=agent,
            organization=organization,
            workspace=None,
        )
        scenario = Scenarios.objects.create(
            name="Workspace Scenario",
            source="hello",
            agent_definition=agent,
            organization=organization,
            workspace=None,
        )
        execution = TestExecution.objects.create(
            run_test=run_test,
            agent_definition=agent,
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
        )

        resp = auth_client.post(
            add_items_url(queue),
            {"items": [{"source_type": "call_execution", "source_id": str(call.id)}]},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["added"] == 1
        assert result["errors"] == []
        assert QueueItem.objects.filter(
            queue_id=queue,
            source_type="call_execution",
            call_execution=call,
            deleted=False,
        ).exists()


# ---------------------------------------------------------------------------
# 2A.2 – List Items
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestListItems:
    def _add_rows(self, auth_client, queue, rows):
        items = [{"source_type": "dataset_row", "source_id": str(r.id)} for r in rows]
        auth_client.post(add_items_url(queue), {"items": items}, format="json")

    def test_list_all_items(self, auth_client, queue, dataset_with_rows):
        """TC-7: List all items in queue."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        resp = auth_client.get(items_url(queue))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3

    def test_filter_by_status(self, auth_client, queue, dataset_with_rows):
        """TC-8: Filter by status=pending."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        resp = auth_client.get(items_url(queue), {"status": "pending"})
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3  # All are pending by default
        assert resp.data["results"][0]["workflow_status"] == "pending"
        assert resp.data["results"][0]["workflow_status_label"] == (
            "Pending Annotation"
        )

    def test_filter_by_in_review_workflow_status(
        self, auth_client, queue, dataset_with_rows
    ):
        """status=in_review maps to review_status=pending_review."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        item = QueueItem.objects.filter(queue_id=queue).order_by("order").first()
        item.status = "in_progress"
        item.review_status = "pending_review"
        item.save(update_fields=["status", "review_status", "updated_at"])

        resp = auth_client.get(items_url(queue), {"status": "in_review"})

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 1
        assert resp.data["results"][0]["workflow_status"] == "in_review"
        assert resp.data["results"][0]["workflow_status_label"] == "In Review"

    def test_filter_by_resubmitted_workflow_status(
        self, auth_client, queue, dataset_with_rows, user, organization
    ):
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        item = QueueItem.objects.filter(queue_id=queue).order_by("order").first()
        item.status = "in_progress"
        item.review_status = "pending_review"
        item.save(update_fields=["status", "review_status", "updated_at"])
        QueueItemReviewThread.objects.create(
            queue_item=item,
            created_by=user,
            action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
            scope=QueueItemReviewThread.SCOPE_ITEM,
            blocking=True,
            status=QueueItemReviewThread.STATUS_ADDRESSED,
            organization=organization,
        )

        resp = auth_client.get(items_url(queue), {"status": "resubmitted"})

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 1
        assert resp.data["results"][0]["workflow_status"] == "resubmitted"
        assert resp.data["results"][0]["workflow_status_label"] == "Resubmitted"

    def test_workflow_status_resolves_without_the_queryset_annotation(
        self, auth_client, queue, dataset_with_rows, user, organization
    ):
        """TH-7211: the un-annotated fallback must still say ``resubmitted``.

        ``_has_addressed_review`` is annotated by ``QueueItemViewSet.get_queryset``,
        but next-item / navigation responses serialize an item they fetched
        themselves and so carry no annotation. That path has to fall back to the
        lookup rather than read a missing attribute as "no addressed review".
        """
        from model_hub.serializers.annotation_queues import QueueItemSerializer

        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        item = QueueItem.objects.filter(queue_id=queue).order_by("order").first()
        item.status = "in_progress"
        item.review_status = "pending_review"
        item.save(update_fields=["status", "review_status", "updated_at"])
        QueueItemReviewThread.objects.create(
            queue_item=item,
            created_by=user,
            action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
            scope=QueueItemReviewThread.SCOPE_ITEM,
            blocking=True,
            status=QueueItemReviewThread.STATUS_ADDRESSED,
            organization=organization,
        )

        fresh = QueueItem.objects.get(pk=item.pk)
        assert not hasattr(fresh, "_has_addressed_review")

        data = QueueItemSerializer(fresh).data
        assert data["workflow_status"] == "resubmitted"
        assert data["workflow_status_label"] == "Resubmitted"

    def test_status_all_does_not_filter_items(
        self, auth_client, queue, dataset_with_rows
    ):
        """The UI sends status=all for All Statuses; treat it as no filter."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        resp = auth_client.get(items_url(queue), {"status": "all"})
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3

    def test_filter_by_multiple_statuses(self, auth_client, queue, dataset_with_rows):
        """The item list accepts repeated status params from the multi-select UI."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        first_item = QueueItem.objects.filter(queue_id=queue).order_by("order").first()
        first_item.status = "completed"
        first_item.save(update_fields=["status", "updated_at"])

        resp = auth_client.get(items_url(queue), {"status": ["pending", "completed"]})

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3

    def test_filter_by_source_type(self, auth_client, queue, dataset_with_rows):
        """TC-9: Filter by source_type."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        resp = auth_client.get(items_url(queue), {"source_type": "dataset_row"})
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3

    def test_filter_by_multiple_source_types(
        self, auth_client, queue, dataset_with_rows
    ):
        """The item list accepts repeated source_type params from the multi-select UI."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)

        resp = auth_client.get(
            items_url(queue), {"source_type": ["dataset_row", "trace"]}
        )

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3

    def test_order_items_by_added_at(self, auth_client, queue, dataset_with_rows):
        """Queue item list supports whole-queue sorting by Added."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)

        created_items = list(QueueItem.objects.filter(queue_id=queue).order_by("order"))
        base_time = timezone.now()
        for index, item in enumerate(created_items):
            QueueItem.objects.filter(id=item.id).update(
                created_at=base_time + timedelta(minutes=index)
            )

        desc_resp = auth_client.get(items_url(queue), {"ordering": "-created_at"})
        assert desc_resp.status_code == status.HTTP_200_OK
        assert [row["id"] for row in desc_resp.data["results"]] == [
            str(item.id) for item in reversed(created_items)
        ]

        default_resp = auth_client.get(items_url(queue))
        assert default_resp.status_code == status.HTTP_200_OK
        assert [row["id"] for row in default_resp.data["results"]] == [
            str(item.id) for item in reversed(created_items)
        ]

        asc_resp = auth_client.get(items_url(queue), {"ordering": "created_at"})
        assert asc_resp.status_code == status.HTTP_200_OK
        assert [row["id"] for row in asc_resp.data["results"]] == [
            str(item.id) for item in created_items
        ]

    def test_list_items_accepts_pagination_with_ordering(
        self, auth_client, queue, dataset_with_rows
    ):
        """DRF owns page/limit while the query serializer owns business params."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)

        resp = auth_client.get(
            items_url(queue),
            {
                "ordering": "-created_at",
                "page": 1,
                "limit": 2,
            },
        )

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3
        assert len(resp.data["results"]) == 2

    def test_list_items_includes_assignee_email_for_stable_initials(
        self, auth_client, queue, dataset_with_rows, organization
    ):
        """Assignee identity includes email so the frontend does not infer initials."""
        from accounts.models.user import User
        from tfc.constants.roles import OrganizationRoles

        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)
        item = QueueItem.objects.filter(queue_id=queue).order_by("order").first()
        assignee = User.objects.create_user(
            email=f"nikhil-initials-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        QueueItemAssignment.objects.create(queue_item=item, user=assignee)

        resp = auth_client.get(items_url(queue))

        assert resp.status_code == status.HTTP_200_OK
        assigned_users = next(
            row["assigned_users"]
            for row in resp.data["results"]
            if row["id"] == str(item.id)
        )
        assert assigned_users == [
            {
                "id": str(assignee.id),
                "name": "",
                "email": assignee.email,
            }
        ]

    def test_list_items_accepts_page_size_query_param(
        self, auth_client, queue, dataset_with_rows
    ):
        """SDK 0.9.0 sends page_size instead of limit; paginate cleanly without 400."""
        _, rows = dataset_with_rows
        self._add_rows(auth_client, queue, rows)

        resp = auth_client.get(f"{items_url(queue)}?page=1&page_size=2")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["count"] == len(rows)
        assert len(resp.data["results"]) == 2

    def test_list_items_rejects_invalid_page_size(self, auth_client, queue):
        resp = auth_client.get(f"{items_url(queue)}?page=1&page_size=0")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------------------
# 2A.3 – Remove Items
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRemoveItems:
    def _add_and_get_item_ids(self, auth_client, queue, rows):
        items = [{"source_type": "dataset_row", "source_id": str(r.id)} for r in rows]
        auth_client.post(add_items_url(queue), {"items": items}, format="json")
        resp = auth_client.get(items_url(queue))
        return [r["id"] for r in resp.data["results"]]

    def test_remove_single_item(self, auth_client, queue, dataset_with_rows):
        """TC-11: Remove single item via DELETE."""
        _, rows = dataset_with_rows
        item_ids = self._add_and_get_item_ids(auth_client, queue, rows)
        resp = auth_client.delete(item_detail_url(queue, item_ids[0]))
        assert resp.status_code in (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT)

    def test_bulk_remove_items(self, auth_client, queue, dataset_with_rows):
        """TC-12: Bulk remove items."""
        _, rows = dataset_with_rows
        item_ids = self._add_and_get_item_ids(auth_client, queue, rows)
        resp = auth_client.post(
            bulk_remove_url(queue),
            {"item_ids": item_ids[:2]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        # Verify remaining
        list_resp = auth_client.get(items_url(queue))
        assert list_resp.data["count"] == 1

    def test_annotator_cannot_self_claim_unassigned_item_or_manage_items(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        """Only managers can assign items, including assigning to self."""
        from accounts.models.user import User
        from conftest import WorkspaceAwareAPIClient
        from tfc.constants.roles import OrganizationRoles

        _, rows = dataset_with_rows
        item_ids = self._add_and_get_item_ids(auth_client, queue, rows)
        annotator_user = User.objects.create_user(
            email=f"queue-self-claim-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Queue Self Claim Annotator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue,
            user=annotator_user,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )

        annotator_client = WorkspaceAwareAPIClient()
        annotator_client.force_authenticate(user=annotator_user)
        annotator_client.set_workspace(workspace)

        delete_resp = annotator_client.delete(item_detail_url(queue, item_ids[0]))
        bulk_resp = annotator_client.post(
            bulk_remove_url(queue),
            {"item_ids": item_ids[:1]},
            format="json",
        )
        assign_other_resp = annotator_client.post(
            assign_items_url(queue),
            {
                "item_ids": item_ids[:1],
                "user_ids": [str(uuid.uuid4())],
                "action": "set",
            },
            format="json",
        )
        self_assign_resp = annotator_client.post(
            assign_items_url(queue),
            {
                "item_ids": item_ids[:1],
                "user_ids": [str(annotator_user.id)],
                "action": "set",
            },
            format="json",
        )

        assert delete_resp.status_code == status.HTTP_403_FORBIDDEN
        assert bulk_resp.status_code == status.HTTP_403_FORBIDDEN
        assert assign_other_resp.status_code == status.HTTP_403_FORBIDDEN
        assert self_assign_resp.status_code == status.HTTP_403_FORBIDDEN
        item = QueueItem.objects.get(pk=item_ids[0])
        assert item.assigned_to_id is None
        assert not QueueItemAssignment.objects.filter(
            queue_item_id=item_ids[0],
            user=annotator_user,
            deleted=False,
        ).exists()
        annotator_client.stop_workspace_injection()

    def test_annotator_cannot_self_assign_item_owned_by_another_user(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        """Self-claim is only for unassigned items; managers handle reassignment."""
        from accounts.models.user import User
        from conftest import WorkspaceAwareAPIClient
        from tfc.constants.roles import OrganizationRoles

        _, rows = dataset_with_rows
        item_ids = self._add_and_get_item_ids(auth_client, queue, rows)
        annotator_user = User.objects.create_user(
            email=f"queue-claim-denied-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Queue Claim Denied Annotator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        other_user = User.objects.create_user(
            email=f"queue-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Queue Owner",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue,
            user=annotator_user,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue,
            user=other_user,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        QueueItemAssignment.objects.create(
            queue_item_id=item_ids[0],
            user=other_user,
        )
        QueueItem.objects.filter(pk=item_ids[0]).update(assigned_to=other_user)

        annotator_client = WorkspaceAwareAPIClient()
        annotator_client.force_authenticate(user=annotator_user)
        annotator_client.set_workspace(workspace)
        resp = annotator_client.post(
            assign_items_url(queue),
            {
                "item_ids": item_ids[:1],
                "user_ids": [str(annotator_user.id)],
                "action": "add",
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert not QueueItemAssignment.objects.filter(
            queue_item_id=item_ids[0],
            user=annotator_user,
            deleted=False,
        ).exists()
        annotator_client.stop_workspace_injection()


# ---------------------------------------------------------------------------
# 2A.3b – Generic item updates
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestQueueItemGenericUpdate:
    def _add_item(self, auth_client, queue, rows):
        resp = auth_client.post(
            add_items_url(queue),
            {"items": [{"source_type": "dataset_row", "source_id": str(rows[0].id)}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        return QueueItem.objects.get(queue_id=queue, dataset_row=rows[0], deleted=False)

    def _annotator_client(self, queue, organization, workspace):
        from accounts.models.user import User
        from conftest import WorkspaceAwareAPIClient
        from tfc.constants.roles import OrganizationRoles

        annotator_user = User.objects.create_user(
            email=f"queue-update-annotator-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Queue Update Annotator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue,
            user=annotator_user,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=annotator_user)
        client.set_workspace(workspace)
        return client

    def test_annotator_cannot_set_review_fields(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)
        annotator_client = self._annotator_client(queue, organization, workspace)

        resp = annotator_client.patch(
            item_detail_url(queue, item.id),
            {"review_status": "approved"},
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        item.refresh_from_db()
        assert item.review_status is None
        assert item.reviewed_by_id is None
        assert item.reviewed_at is None
        annotator_client.stop_workspace_injection()

    def test_annotator_cannot_update_item_status(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)
        original_status = item.status
        annotator_client = self._annotator_client(queue, organization, workspace)

        patch_resp = annotator_client.patch(
            item_detail_url(queue, item.id),
            {"status": "completed"},
            format="json",
        )
        put_resp = annotator_client.put(
            item_detail_url(queue, item.id),
            {"source_type": "dataset_row", "status": "completed"},
            format="json",
        )

        assert patch_resp.status_code == status.HTTP_403_FORBIDDEN
        assert put_resp.status_code == status.HTTP_403_FORBIDDEN
        item.refresh_from_db()
        assert item.status == original_status
        assert original_status != "completed"
        annotator_client.stop_workspace_injection()

    def test_manager_cannot_write_review_fields_directly(
        self, auth_client, queue, dataset_with_rows, user
    ):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)

        resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"review_status": "approved", "reviewed_by": str(user.id)},
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "review_status" in str(resp.data)
        item.refresh_from_db()
        assert item.review_status is None
        assert item.reviewed_by_id is None
        assert item.reviewed_at is None

    def test_manager_cannot_write_reservation_fields_directly(
        self, auth_client, queue, dataset_with_rows, user
    ):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)

        resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {
                "reserved_by": str(user.id),
                "reservation_expires_at": (
                    timezone.now() + timedelta(hours=1)
                ).isoformat(),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        item.refresh_from_db()
        assert item.reserved_by_id is None
        assert item.reservation_expires_at is None

    def test_manager_can_update_priority(self, auth_client, queue, dataset_with_rows):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)

        resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"priority": 3},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["priority"] == 3
        item.refresh_from_db()
        assert item.priority == 3


# ---------------------------------------------------------------------------
# 2A.3c – User fields on generic item create/update
# ---------------------------------------------------------------------------

QUEUE_ITEM_USER_FIELDS = ("assigned_to", "reserved_by", "reviewed_by")


def _create_other_org_user():
    """An active member of a different organization and its workspace."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    outsider = User.objects.create_user(
        email=f"other-org-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Org Person",
        organization=other_org,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=outsider,
        organization=other_org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    other_workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=outsider,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=outsider,
        workspace=other_workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.MEMBER,
        is_active=True,
        organization_membership=org_membership,
    )
    return outsider


def _create_org_member(organization, workspace):
    """An active member of the queue's organization and workspace."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email=f"queue-org-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Queue Org Member",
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
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.MEMBER,
        is_active=True,
        organization_membership=org_membership,
    )
    return member


def _create_org_admin_without_workspace_row(organization):
    """An active organization Admin with no row in any workspace. Admins reach
    every workspace of the organization through global access."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    admin = User.objects.create_user(
        email=f"queue-org-admin-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Queue Org Admin",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=admin,
        organization=organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    assert admin.has_global_workspace_access(organization)
    assert not WorkspaceMembership.no_workspace_objects.filter(user=admin).exists()
    return admin


@pytest.mark.django_db
class TestQueueItemUserFieldMembership:
    def _add_item(self, auth_client, queue, rows):
        resp = auth_client.post(
            add_items_url(queue),
            {"items": [{"source_type": "dataset_row", "source_id": str(rows[0].id)}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        return QueueItem.objects.get(queue_id=queue, dataset_row=rows[0], deleted=False)

    def _create_payload(self, row, field, user_id):
        return {
            "source_type": "dataset_row",
            "source_id": str(row.id),
            field: str(user_id),
        }

    @pytest.mark.parametrize("field", QUEUE_ITEM_USER_FIELDS)
    def test_create_refuses_user_of_another_org(
        self, auth_client, queue, dataset_with_rows, field
    ):
        _, rows = dataset_with_rows
        outsider = _create_other_org_user()

        resp = auth_client.post(
            items_url(queue),
            self._create_payload(rows[0], field, outsider.id),
            format="json",
        )
        unknown_resp = auth_client.post(
            items_url(queue),
            self._create_payload(rows[0], field, uuid.uuid4()),
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
        # Same body for an unknown id and a user of another organization.
        assert resp.data == unknown_resp.data
        assert "Other Org Person" not in str(resp.data)
        assert not QueueItem.no_workspace_objects.filter(queue_id=queue).exists()

    @pytest.mark.parametrize("field", QUEUE_ITEM_USER_FIELDS)
    def test_create_accepts_org_member(
        self, auth_client, queue, dataset_with_rows, organization, workspace, field
    ):
        _, rows = dataset_with_rows
        member = _create_org_member(organization, workspace)

        resp = auth_client.post(
            items_url(queue),
            self._create_payload(rows[0], field, member.id),
            format="json",
        )

        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        item = QueueItem.no_workspace_objects.get(queue_id=queue, dataset_row=rows[0])
        assert getattr(item, f"{field}_id") == member.id

    def test_update_refuses_assignee_of_another_org(
        self, auth_client, queue, dataset_with_rows
    ):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)
        outsider = _create_other_org_user()

        resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"assigned_to": str(outsider.id)},
            format="json",
        )
        unknown_resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"assigned_to": str(uuid.uuid4())},
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data == unknown_resp.data
        assert "Other Org Person" not in str(resp.data)
        item.refresh_from_db()
        assert item.assigned_to_id is None

    def test_update_accepts_org_member_assignee(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)
        member = _create_org_member(organization, workspace)

        resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"assigned_to": str(member.id)},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        item.refresh_from_db()
        assert item.assigned_to_id == member.id

    def test_update_can_clear_assignee(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)
        member = _create_org_member(organization, workspace)
        QueueItem.no_workspace_objects.filter(pk=item.pk).update(assigned_to=member)

        resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"assigned_to": None},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        item.refresh_from_db()
        assert item.assigned_to_id is None

    def test_org_admin_without_workspace_row_accepted_by_every_item_writer(
        self, auth_client, queue, dataset_with_rows, organization
    ):
        """Item create, item PATCH and /assign use one rule: an active
        organization Admin counts as a member of every workspace."""
        _, rows = dataset_with_rows
        admin = _create_org_admin_without_workspace_row(organization)

        create_resp = auth_client.post(
            items_url(queue),
            self._create_payload(rows[0], "assigned_to", admin.id),
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        created = QueueItem.no_workspace_objects.get(
            queue_id=queue, dataset_row=rows[0]
        )
        assert created.assigned_to_id == admin.id

        item = self._add_item(auth_client, queue, rows[1:])
        patch_resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"assigned_to": str(admin.id)},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.data
        item.refresh_from_db()
        assert item.assigned_to_id == admin.id

        AnnotationQueueAnnotator.objects.create(
            queue_id=queue,
            user=admin,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        other = self._add_item(auth_client, queue, rows[2:])
        assign_resp = auth_client.post(
            assign_items_url(queue),
            {
                "item_ids": [str(other.id)],
                "user_ids": [str(admin.id)],
                "action": "add",
            },
            format="json",
        )
        assert assign_resp.status_code == status.HTTP_200_OK, assign_resp.data
        assert QueueItemAssignment.objects.filter(
            queue_item=other, user=admin, deleted=False
        ).exists()

    def _assert_refused_by_every_writer(self, auth_client, queue, rows, candidate):
        """Item create, item PATCH and /assign all refuse ``candidate``, who
        holds an annotator row on the queue."""
        AnnotationQueueAnnotator.objects.update_or_create(
            queue_id=queue,
            user=candidate,
            defaults={
                "role": AnnotatorRole.ANNOTATOR.value,
                "roles": [AnnotatorRole.ANNOTATOR.value],
            },
        )
        create_resp = auth_client.post(
            items_url(queue),
            self._create_payload(rows[0], "assigned_to", candidate.id),
            format="json",
        )
        assert create_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert not QueueItem.no_workspace_objects.filter(
            queue_id=queue, dataset_row=rows[0]
        ).exists()

        item = self._add_item(auth_client, queue, rows[1:])
        patch_resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"assigned_to": str(candidate.id)},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST
        assign_resp = auth_client.post(
            assign_items_url(queue),
            {
                "item_ids": [str(item.id)],
                "user_ids": [str(candidate.id)],
                "action": "add",
            },
            format="json",
        )
        assert assign_resp.status_code == status.HTTP_400_BAD_REQUEST
        item.refresh_from_db()
        assert item.assigned_to_id is None
        assert not QueueItemAssignment.objects.filter(
            queue_item=item, user=candidate
        ).exists()

    def test_pending_invite_refused_by_every_writer(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        """An invited user whose memberships are not active yet."""
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership

        _, rows = dataset_with_rows
        invitee = _create_org_member(organization, workspace)
        OrganizationMembership.no_workspace_objects.filter(user=invitee).update(
            is_active=False
        )
        WorkspaceMembership.no_workspace_objects.filter(user=invitee).update(
            is_active=False
        )

        self._assert_refused_by_every_writer(auth_client, queue, rows, invitee)

    def test_org_member_outside_queue_workspace_refused_by_every_writer(
        self, auth_client, queue, dataset_with_rows, organization, user
    ):
        """An active organization Member (not Admin) whose only workspace row
        is in another workspace of the same organization."""
        from accounts.models.workspace import Workspace

        _, rows = dataset_with_rows
        other_workspace = Workspace.objects.create(
            name="Other Workspace Same Org",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        outsider = _create_org_member(organization, other_workspace)

        self._assert_refused_by_every_writer(auth_client, queue, rows, outsider)

    def test_removed_member_refused_by_item_writers(
        self, auth_client, queue, dataset_with_rows, organization, workspace
    ):
        """A member removed from the organization is refused like an outsider."""
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership

        _, rows = dataset_with_rows
        item = self._add_item(auth_client, queue, rows)
        member = _create_org_member(organization, workspace)
        OrganizationMembership.no_workspace_objects.filter(
            user=member, organization=organization
        ).update(is_active=False)
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=workspace
        ).update(is_active=False)

        resp = auth_client.patch(
            item_detail_url(queue, item.id),
            {"assigned_to": str(member.id)},
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        item.refresh_from_db()
        assert item.assigned_to_id is None


# ---------------------------------------------------------------------------
# 2A.4 – Model Validation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestQueueItemModelValidation:
    def test_create_item_matching_fk(
        self, organization, workspace, queue, dataset_with_rows, auth_client
    ):
        """TC-19: source_type=dataset_row with dataset_row FK is valid."""
        _, rows = dataset_with_rows
        q = AnnotationQueue.objects.get(pk=queue)
        item = QueueItem(
            queue=q,
            source_type="dataset_row",
            dataset_row=rows[0],
            organization=organization,
        )
        item.full_clean()  # Should not raise
        item.save()
        assert QueueItem.objects.filter(pk=item.pk).exists()

    def test_create_item_mismatched_fk(
        self, organization, workspace, queue, auth_client
    ):
        """TC-20: source_type=dataset_row without dataset_row FK raises error."""
        from django.core.exceptions import ValidationError

        q = AnnotationQueue.objects.get(pk=queue)
        item = QueueItem(
            queue=q,
            source_type="dataset_row",
            organization=organization,
        )
        with pytest.raises(ValidationError):
            item.full_clean()


class TestItemsListQueryCount:
    """TH-7104: rendering the items list must not query per row."""

    def test_query_count_does_not_grow_with_page_size(
        self, auth_client, queue, organization, workspace
    ):
        """comment_count / open_feedback_count used to be a .count() each, per
        item — so a page cost 2N+12 queries and ?limit=1000 cost 2012. They are
        annotated onto the queryset now, which makes the cost flat.

        Asserting flatness rather than an absolute number: the constant is
        incidental, the scaling is the contract.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for i in range(30):
            QueueItem.objects.create(
                queue_id=queue,
                source_type="trace",
                trace_id=uuid.uuid4(),
                organization=organization,
                workspace=workspace,
                order=i,
            )

        def count_queries(limit):
            url = f"{items_url(queue)}?limit={limit}&page=1"
            auth_client.get(url)  # warm: auth/session lookups are one-offs
            with CaptureQueriesContext(connection) as ctx:
                resp = auth_client.get(url)
            assert resp.status_code == status.HTTP_200_OK
            assert len(resp.data["results"]) == limit
            return len(ctx.captured_queries)

        small = count_queries(5)
        large = count_queries(25)

        assert large == small, (
            f"items list ran {small} queries for 5 items and {large} for 25 — "
            f"{(large - small) / 20:.1f} extra queries per row. Something in the "
            "serializer is querying per item instead of reading an annotation "
            "(TH-7104)."
        )

    def test_query_count_is_flat_for_items_awaiting_review(
        self, auth_client, queue, organization, workspace
    ):
        """TH-7211: same flatness contract, for items in ``pending_review``.

        The test above leaves ``review_status`` NULL, which is the one state that
        short-circuits ``get_workflow_status`` before its review-thread lookup — so
        it passed while the list still queried twice per row (``workflow_status``
        and ``workflow_status_label`` each resolved the same lookup) for every item
        actually awaiting review. A queue in review is precisely when the grid is
        being used, so that is the state that has to be flat.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for i in range(30):
            QueueItem.objects.create(
                queue_id=queue,
                source_type="trace",
                trace_id=uuid.uuid4(),
                organization=organization,
                workspace=workspace,
                order=i,
                review_status="pending_review",
            )

        def count_queries(limit):
            url = f"{items_url(queue)}?limit={limit}&page=1"
            auth_client.get(url)  # warm: auth/session lookups are one-offs
            with CaptureQueriesContext(connection) as ctx:
                resp = auth_client.get(url)
            assert resp.status_code == status.HTTP_200_OK
            assert len(resp.data["results"]) == limit
            return len(ctx.captured_queries)

        small = count_queries(5)
        large = count_queries(25)

        assert large == small, (
            f"items list ran {small} queries for 5 pending-review items and "
            f"{large} for 25 — {(large - small) / 20:.1f} extra queries per row "
            "(TH-7211)."
        )
