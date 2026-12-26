"""
Phase 1B – Annotation Queue CRUD API Tests.

Tests cover:
- List queues (with filters, search, counts, ordering)
- Create queues (with/without labels/annotators, validation)
- Retrieve queue
- Update queue (name, labels, annotators, status)
- Archive (soft delete) & Restore
- Status transitions
"""

import uuid
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.serializers.annotation_queues import AnnotationQueueSerializer
from model_hub.views.annotation_queues import _related_count_subquery
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import EEResource, FeatureUnavailable
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.project import Project

QUEUE_URL = "/model-hub/annotation-queues/"
LABEL_URL = "/model-hub/annotations-labels/"
FULL_ACCESS_ROLES = {
    AnnotatorRole.MANAGER.value,
    AnnotatorRole.REVIEWER.value,
    AnnotatorRole.ANNOTATOR.value,
}


def queue_detail_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/"


def queue_restore_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/restore/"


def queue_status_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/update-status/"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def create_queue(auth_client, **overrides):
    # A queue must have at least one label (enforced by the serializer), so
    # default to a freshly-created label when the caller doesn't specify one.
    if "label_ids" not in overrides:
        overrides["label_ids"] = [
            str(create_label_for_queue(auth_client, name="Default Queue Label"))
        ]
    payload = {
        "name": overrides.pop("name", "Test Queue"),
        **overrides,
    }
    return auth_client.post(QUEUE_URL, payload, format="json")


def create_label_for_queue(auth_client, name="QL"):
    """Create a label via the labels API and return its ID."""
    payload = {
        "name": name,
        "type": "categorical",
        "settings": {
            "options": [{"label": "A"}, {"label": "B"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    }
    auth_client.post(LABEL_URL, payload, format="json")
    resp = auth_client.get(LABEL_URL, {"search": name})
    return resp.data["results"][0]["id"]


def get_queue_id(auth_client, name=None):
    """Get the first queue ID from the list, optionally filtered by name."""
    params = {}
    if name:
        params["search"] = name
    resp = auth_client.get(QUEUE_URL, params)
    return resp.data["results"][0]["id"]


def assert_default_queue_full_access(queue_id, user):
    membership = AnnotationQueueAnnotator.objects.get(
        queue_id=queue_id,
        user=user,
        deleted=False,
    )
    assert membership.role == AnnotatorRole.MANAGER.value
    assert set(membership.roles) == FULL_ACCESS_ROLES


def create_workspace_admin_user(organization, workspace):
    user = User.objects.create_user(
        email=f"workspace-admin-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Admin",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
        organization_membership=org_membership,
    )
    return user


def create_workspace_member_user(organization, workspace):
    user = User.objects.create_user(
        email=f"workspace-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.MEMBER,
        is_active=True,
        organization_membership=org_membership,
    )
    return user


def create_workspace_user_without_active_org_membership(
    organization,
    workspace,
    *,
    org_row,
    ws_level=Level.WORKSPACE_MEMBER,
    active_elsewhere=False,
):
    """An active workspace row whose org membership is ``inactive``,
    ``soft_deleted`` (an inactive row that was then soft-deleted) or ``none``
    (a legacy account: ``user.organization`` set, no org-membership row).

    With ``active_elsewhere`` the user also holds an active membership of a
    second organization, so only the organization filter refuses them.
    """
    legacy = org_row == "none"
    user = User.objects.create_user(
        email=f"no-active-org-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="No Active Org Membership",
        organization=organization if legacy else None,
        organization_role=OrganizationRoles.MEMBER,
    )
    if active_elsewhere:
        OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=Organization.objects.create(
                name=f"Second Org {uuid.uuid4().hex[:8]}"
            ),
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
    if not legacy:
        org_membership = OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )
        if org_row == "soft_deleted":
            org_membership.deleted = True
            org_membership.save(update_fields=["deleted"])
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
        is_active=True,
    )
    return user


# ---------------------------------------------------------------------------
# 1.1 – List Queues
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestListQueues:
    def test_list_all_queues_empty(self, auth_client):
        """TC-1: Empty list."""
        resp = auth_client.get(QUEUE_URL)
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 0

    def test_list_all_queues(self, auth_client):
        """TC-1: List populated queues."""
        create_queue(auth_client, name="Q1")
        create_queue(auth_client, name="Q2")
        resp = auth_client.get(QUEUE_URL)
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 2

    def test_filter_by_status(self, auth_client):
        """TC-2: Filter by status=draft."""
        create_queue(auth_client, name="Draft Q")
        resp = auth_client.get(QUEUE_URL, {"status": "draft"})
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 1

    def test_search_by_name(self, auth_client):
        """TC-3: Search by name."""
        create_queue(auth_client, name="Review Items")
        create_queue(auth_client, name="Other Queue")
        resp = auth_client.get(QUEUE_URL, {"search": "review"})
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 1
        assert resp.data["results"][0]["name"] == "Review Items"

    def test_include_counts(self, auth_client):
        """TC-4: include_counts=true adds count fields."""
        create_queue(auth_client, name="Counted")
        resp = auth_client.get(QUEUE_URL, {"include_counts": "true"})
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data["results"][0]
        assert "label_count" in result

    def test_include_counts_does_not_join_multivalued_relations(
        self, auth_client, organization, workspace, user
    ):
        """TH-7104: the counts must come from subqueries, not joins.

        Counting labels, annotators and items in one GROUP BY joins three
        multi-valued relations, so the row the aggregate runs over is their
        cartesian product — a voice queue's item count multiplied by every
        label and annotator. The COUNT(DISTINCT)s still return the right
        numbers, which is why correctness alone can't catch a regression
        here: the cost is the shape. Assert the shape.
        """
        create_queue(auth_client, name="Join Guard")
        queue = AnnotationQueue.objects.get(name="Join Guard")
        for i in range(3):
            label = AnnotationsLabels.objects.create(
                name=f"join-guard-label-{i}",
                type="categorical",
                organization=organization,
                workspace=workspace,
                settings={
                    "options": [{"label": "A"}, {"label": "B"}],
                    "multi_choice": False,
                    "rule_prompt": "",
                    "auto_annotate": False,
                    "strategy": None,
                },
            )
            AnnotationQueueLabel.objects.create(queue=queue, label=label, order=i)
        for i in range(2):
            member = User.objects.create_user(
                email=f"join-guard-{i}@example.com",
                password="pw",
                name=f"Join Guard {i}",
                organization=organization,
            )
            AnnotationQueueAnnotator.objects.create(queue=queue, user=member)
        for i in range(4):
            QueueItem.objects.create(
                queue=queue,
                source_type=QueueItemSourceType.TRACE.value,
                trace_id=uuid.uuid4(),
                organization=organization,
                workspace=workspace,
                status=(
                    QueueItemStatus.COMPLETED.value
                    if i < 2
                    else QueueItemStatus.PENDING.value
                ),
            )

        with CaptureQueriesContext(connection) as ctx:
            resp = auth_client.get(QUEUE_URL, {"include_counts": "true"})

        assert resp.status_code == status.HTTP_200_OK
        row = next(r for r in resp.data["results"] if r["name"] == "Join Guard")
        # creator is auto-added as an annotator alongside the 2 created here
        assert (row["label_count"], row["item_count"], row["completed_count"]) == (
            4,
            4,
            2,
        )
        assert row["annotator_count"] == 3

        listing = [
            q["sql"]
            for q in ctx.captured_queries
            if "label_count" in q["sql"] and "item_count" in q["sql"]
        ]
        assert listing, "did not capture the annotated queue-list query"
        for sql in listing:
            assert 'JOIN "model_hub_queueitem"' not in sql, (
                "include_counts joined model_hub_queueitem into the list query — "
                "that multiplies every queue row by its item count before the "
                "aggregate runs (TH-7104). Count via a correlated subquery.\n" + sql
            )

    def test_include_counts_ignores_ambient_workspace_context(
        self, organization, workspace, user
    ):
        """Counts must not shrink to the caller's workspace.

        ``BaseModelManager`` folds the thread-local workspace into every
        queryset, and ``QueueItem`` has a ``workspace`` FK — so counting
        through ``QueueItem.objects`` would drop items belonging to another
        workspace (or to none), which the joined ``Count()`` never did.

        The API test client deliberately leaves that thread-local unset
        (see conftest.WorkspaceAwareAPIClient), and so does manage.py — which
        is exactly why this class of bug survives both the suite and manual
        benchmarking. Set it explicitly here or the test proves nothing.
        """
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            set_workspace_context,
        )

        other_ws = Workspace.objects.create(
            name="th7104-other-ws",
            organization=organization,
            is_default=False,
            created_by=user,
        )
        queue = AnnotationQueue.objects.create(
            name="th7104-ws-scope",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        # one item per workspace-shape the manager filter discriminates on
        items = [
            QueueItem.objects.create(
                queue=queue,
                source_type=QueueItemSourceType.TRACE.value,
                trace_id=uuid.uuid4(),
                organization=organization,
                workspace=ws,
                status=QueueItemStatus.PENDING.value,
            )
            for ws in (workspace, other_ws, None)
        ]
        # a post_save signal backfills workspace from the ambient context, so the
        # third item only stays NULL if we blank it with an UPDATE afterwards
        QueueItem.all_objects.filter(pk=items[-1].pk).update(workspace=None)

        def count_under(ws):
            # no_workspace_objects on the OUTER query too: all_objects applies the
            # same ambient filter and would hide the queue itself.
            if ws is not None:
                set_workspace_context(workspace=ws, organization=organization)
            try:
                return (
                    AnnotationQueue.no_workspace_objects.filter(pk=queue.pk)
                    .annotate(
                        item_count=_related_count_subquery(
                            QueueItem.no_workspace_objects, "queue"
                        )
                    )
                    .first()
                    .item_count
                )
            finally:
                clear_workspace_context()

        unscoped = count_under(None)
        scoped = count_under(other_ws)

        assert unscoped == 3
        assert scoped == 3, (
            "item_count changed with the ambient workspace context "
            f"({scoped} vs {unscoped}). The count subquery is going through a "
            "workspace-filtering manager; use no_workspace_objects (TH-7104)."
        )

    def test_combined_filters(self, auth_client):
        """TC-5: Combined status + search."""
        create_queue(auth_client, name="Test Draft")
        create_queue(auth_client, name="Test Active")
        resp = auth_client.get(QUEUE_URL, {"status": "draft", "search": "test"})
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 2  # Both are draft by default

    def test_ordered_by_created_at_desc(self, auth_client):
        """TC-6: Most recent first."""
        create_queue(auth_client, name="First")
        create_queue(auth_client, name="Second")
        resp = auth_client.get(QUEUE_URL)
        results = resp.data["results"]
        assert results[0]["name"] == "Second"
        assert results[1]["name"] == "First"

    def test_list_accepts_page_size_alias(self, auth_client):
        """Annotation queue list accepts the dataset-grid page_size alias."""
        create_queue(auth_client, name="Page Size 1")
        create_queue(auth_client, name="Page Size 2")

        resp = auth_client.get(QUEUE_URL, {"page_size": 1})

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 2
        assert len(resp.data["results"]) == 1
        assert resp.data["total_pages"] == 2

    def test_list_limit_takes_precedence_over_page_size_alias(self, auth_client):
        """Existing limit behavior wins when both pagination params are present."""
        create_queue(auth_client, name="Limit Precedence 1")
        create_queue(auth_client, name="Limit Precedence 2")
        create_queue(auth_client, name="Limit Precedence 3")

        resp = auth_client.get(QUEUE_URL, {"limit": 2, "page_size": 1})

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 3
        assert len(resp.data["results"]) == 2


# ---------------------------------------------------------------------------
# 1.2 – Create Queue
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCreateQueue:
    def test_create_with_name_only(self, auth_client):
        """TC-7: Create with name only, defaults to draft."""
        resp = create_queue(auth_client, name="Simple Queue")
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.data["status"] == "draft"

    def test_create_gives_creator_all_roles(self, auth_client, user):
        """Creator can manage, annotate, and review the queue by default."""
        resp = create_queue(auth_client, name="Creator Roles Queue")
        assert resp.status_code == status.HTTP_201_CREATED

        creator = next(
            a for a in resp.data["annotators"] if str(a["user_id"]) == str(user.id)
        )
        assert creator["role"] == AnnotatorRole.MANAGER.value
        assert set(creator["roles"]) == {
            AnnotatorRole.MANAGER.value,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.ANNOTATOR.value,
        }

        membership = AnnotationQueueAnnotator.objects.get(
            queue_id=resp.data["id"],
            user=user,
            deleted=False,
        )
        assert membership.role == AnnotatorRole.MANAGER.value
        assert set(membership.roles) == set(creator["roles"])

    def test_create_persists_request_workspace_and_creator_roles(
        self, auth_client, user, workspace
    ):
        """Public queue create must keep active workspace scope."""
        resp = create_queue(auth_client, name="Workspace Scoped Queue")
        assert resp.status_code == status.HTTP_201_CREATED, resp.data

        queue = AnnotationQueue.objects.get(pk=resp.data["id"])
        assert queue.workspace_id == workspace.id
        assert queue.created_by_id == user.id
        assert_default_queue_full_access(queue.id, user)

    def test_model_create_gives_creator_all_roles(self, organization, workspace, user):
        """Non-serializer queue creation keeps creator permissions intact."""
        queue = AnnotationQueue.objects.create(
            name=f"Direct Creator Queue {uuid.uuid4()}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )

        assert_default_queue_full_access(queue.id, user)

    def test_create_with_labels_and_annotators(self, auth_client, user):
        """TC-8: Create with label_ids and annotator_ids."""
        label_id = create_label_for_queue(auth_client, name="Queue Label")
        resp = create_queue(
            auth_client,
            name="Full Queue",
            label_ids=[str(label_id)],
            annotator_ids=[str(user.id)],
        )
        assert resp.status_code == status.HTTP_201_CREATED
        # Verify nested data
        data = resp.data
        assert len(data.get("labels", [])) > 0

    def test_create_rejects_cross_workspace_label_id(
        self, auth_client, organization, workspace, user
    ):
        other_workspace = Workspace.objects.create(
            name="Other Label Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        label = AnnotationsLabels.all_objects.create(
            name=f"Other Workspace Label {uuid.uuid4()}",
            type="text",
            organization=organization,
            workspace=other_workspace,
        )

        resp = create_queue(
            auth_client,
            name="Cross Workspace Label Queue",
            label_ids=[str(label.id)],
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "label" in str(resp.data).lower()
        assert not AnnotationQueue.objects.filter(
            name="Cross Workspace Label Queue",
            workspace=workspace,
        ).exists()

    def test_create_rejects_annotator_without_workspace_membership(
        self, auth_client, organization, workspace
    ):
        user_without_workspace = User.objects.create_user(
            email=f"no-workspace-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="No Workspace Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=user_without_workspace,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        resp = create_queue(
            auth_client,
            name="Invalid Annotator Queue",
            annotator_ids=[str(user_without_workspace.id)],
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "annotator" in str(resp.data).lower()
        assert not AnnotationQueue.objects.filter(
            name="Invalid Annotator Queue",
            workspace=workspace,
        ).exists()

    @pytest.mark.parametrize("active_elsewhere", [False, True])
    @pytest.mark.parametrize("org_row", ["inactive", "soft_deleted", "none"])
    def test_create_rejects_annotator_without_active_org_membership(
        self, auth_client, organization, workspace, org_row, active_elsewhere
    ):
        stale = create_workspace_user_without_active_org_membership(
            organization,
            workspace,
            org_row=org_row,
            active_elsewhere=active_elsewhere,
        )

        resp = create_queue(
            auth_client,
            name="Stale Annotator Queue",
            annotator_ids=[str(stale.id)],
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "annotator" in str(resp.data).lower()
        assert not AnnotationQueue.objects.filter(
            name="Stale Annotator Queue",
            workspace=workspace,
        ).exists()
        assert not AnnotationQueueAnnotator.objects.filter(user=stale).exists()

    def test_create_accepts_active_member_annotator(
        self, auth_client, organization, workspace
    ):
        member = create_workspace_member_user(organization, workspace)

        resp = create_queue(
            auth_client,
            name="Active Annotator Queue",
            annotator_ids=[str(member.id)],
        )

        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        assert AnnotationQueueAnnotator.objects.filter(
            queue_id=resp.data["id"], user=member, deleted=False
        ).exists()

    def test_create_with_description_instructions(self, auth_client):
        """TC-9: Create with description + instructions."""
        resp = create_queue(
            auth_client,
            name="Detailed Queue",
            description="A detailed queue",
            instructions="Please annotate carefully",
        )
        assert resp.status_code == status.HTTP_201_CREATED

    def test_create_missing_name(self, auth_client):
        """TC-10: Missing name returns 400."""
        resp = auth_client.post(QUEUE_URL, {"description": "no name"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_queue_without_label_ids_returns_400(self, auth_client):
        """A queue requires >=1 label; omitting label_ids is rejected."""
        resp = auth_client.post(QUEUE_URL, {"name": "No Label Queue"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["type"] == "validation_error"
        assert resp.data["code"] == "invalid"

    def test_create_queue_with_empty_label_ids_returns_400(self, auth_client):
        """An explicit empty label_ids list is rejected."""
        resp = auth_client.post(
            QUEUE_URL,
            {"name": "Empty Label Queue", "label_ids": []},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["type"] == "validation_error"
        assert resp.data["code"] == "invalid"

    def test_create_duplicate_name(self, auth_client):
        """TC-11: Duplicate name returns 400."""
        create_queue(auth_client, name="Unique")
        resp = create_queue(auth_client, name="Unique")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_checks_queue_plan_limit(self, auth_client, organization, user):
        AnnotationQueue.objects.create(
            name="Existing Queue",
            organization=organization,
            created_by=user,
        )

        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch("tfc.ee_gating.check_ee_can_create") as check_can_create,
        ):
            resp = create_queue(auth_client, name="Plan Counted Queue")

        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        check_can_create.assert_called_once_with(
            EEResource.ANNOTATION_QUEUES,
            org_id=str(organization.id),
            current_count=1,
        )

    def test_create_checks_queue_plan_limit_against_org_wide_queue_count(
        self, auth_client, organization, user, workspace
    ):
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        AnnotationQueue.objects.create(
            name="Current Workspace Queue",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        AnnotationQueue.objects.create(
            name="Other Workspace Queue",
            organization=organization,
            workspace=other_workspace,
            created_by=user,
        )

        set_workspace_context(
            workspace=workspace,
            organization=organization,
            user=user,
        )
        try:
            with (
                patch("tfc.ee_gating.is_oss", return_value=False),
                patch("tfc.ee_gating.check_ee_can_create") as check_can_create,
            ):
                resp = create_queue(auth_client, name="Plan Counted Org Queue")
        finally:
            clear_workspace_context()

        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        check_can_create.assert_called_once_with(
            EEResource.ANNOTATION_QUEUES,
            org_id=str(organization.id),
            current_count=2,
        )

    def test_create_surfaces_queue_plan_limit_message(self, auth_client):
        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch(
                "tfc.ee_gating.check_ee_can_create",
                side_effect=FeatureUnavailable(
                    EEResource.ANNOTATION_QUEUES.value,
                    detail=(
                        "You've reached the 3 annotation queues limit "
                        "(3 existing). Archive unused queues or upgrade your plan."
                    ),
                    code="ENTITLEMENT_LIMIT",
                    metadata={
                        "resource": EEResource.ANNOTATION_QUEUES.value,
                        "current_usage": 3,
                        "limit": 3,
                    },
                ),
            ),
        ):
            resp = create_queue(auth_client, name="Denied Queue")

        assert resp.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "reached the 3 annotation queues limit" in str(resp.data)
        assert resp.data["error"]["code"] == "ENTITLEMENT_LIMIT"
        assert resp.data["error"]["detail"]["current_usage"] == 3
        assert resp.data["error"]["detail"]["limit"] == 3
        assert not AnnotationQueue.objects.filter(name="Denied Queue").exists()

    def test_plan_limit_blocks_multi_user_create_without_member_rows(
        self, auth_client, organization, workspace, user
    ):
        annotator = create_workspace_member_user(organization, workspace)

        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch(
                "tfc.ee_gating.check_ee_can_create",
                side_effect=FeatureUnavailable(
                    EEResource.ANNOTATION_QUEUES.value,
                    detail="You've reached the 1 annotation queues limit",
                    code="ENTITLEMENT_LIMIT",
                    metadata={
                        "resource": EEResource.ANNOTATION_QUEUES.value,
                        "current_usage": 1,
                        "limit": 1,
                    },
                ),
            ),
        ):
            resp = create_queue(
                auth_client,
                name="Denied Multi User Queue",
                annotator_ids=[str(user.id), str(annotator.id)],
                annotator_roles={
                    str(user.id): [
                        AnnotatorRole.MANAGER.value,
                        AnnotatorRole.REVIEWER.value,
                        AnnotatorRole.ANNOTATOR.value,
                    ],
                    str(annotator.id): [AnnotatorRole.ANNOTATOR.value],
                },
            )

        assert resp.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert resp.data["error"]["code"] == "ENTITLEMENT_LIMIT"
        assert not AnnotationQueue.objects.filter(
            name="Denied Multi User Queue"
        ).exists()
        assert not AnnotationQueueAnnotator.objects.filter(
            queue__name="Denied Multi User Queue"
        ).exists()

    def test_create_limit_message_explains_other_workspace_queues(
        self, auth_client, organization, user, workspace
    ):
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        AnnotationQueue.objects.create(
            name="Current Workspace Queue",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        AnnotationQueue.objects.create(
            name="Other Workspace Queue",
            organization=organization,
            workspace=other_workspace,
            created_by=user,
        )

        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch(
                "tfc.ee_gating.check_ee_can_create",
                side_effect=FeatureUnavailable(
                    EEResource.ANNOTATION_QUEUES.value,
                    detail="You've reached the 2 annotation queues limit",
                    code="ENTITLEMENT_LIMIT",
                    metadata={
                        "resource": EEResource.ANNOTATION_QUEUES.value,
                        "current_usage": 2,
                        "limit": 2,
                    },
                ),
            ),
        ):
            resp = create_queue(auth_client, name="Denied Cross Workspace Queue")

        assert resp.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "2 existing queues" in resp.data["error"]["message"]
        assert "1 in the current workspace" in resp.data["error"]["message"]
        assert "1 in other workspaces" in resp.data["error"]["message"]
        assert resp.data["error"]["detail"]["current_usage"] == 2
        assert resp.data["error"]["detail"]["workspace_usage"] == 1
        assert resp.data["error"]["detail"]["other_workspace_usage"] == 1
        assert not AnnotationQueue.objects.filter(
            name="Denied Cross Workspace Queue"
        ).exists()

    def test_get_or_create_default_checks_queue_plan_limit(
        self, auth_client, organization, workspace
    ):
        project = Project.objects.create(
            name="Default Queue Limit Project",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )

        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch("tfc.ee_gating.check_ee_can_create") as check_can_create,
        ):
            resp = auth_client.post(
                f"{QUEUE_URL}get-or-create-default/",
                {"project_id": str(project.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        check_can_create.assert_called_once_with(
            EEResource.ANNOTATION_QUEUES,
            org_id=str(organization.id),
            current_count=0,
        )

    def test_get_or_create_default_limit_message_explains_org_queue_count(
        self, auth_client, organization, user, workspace
    ):
        other_workspace = Workspace.objects.create(
            name="Other Default Queue Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        project = Project.objects.create(
            name="Default Queue Limit Message Project",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        AnnotationQueue.objects.create(
            name="Current Workspace Queue",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        AnnotationQueue.objects.create(
            name="Other Workspace Queue",
            organization=organization,
            workspace=other_workspace,
            created_by=user,
        )

        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch(
                "tfc.ee_gating.check_ee_can_create",
                side_effect=FeatureUnavailable(
                    EEResource.ANNOTATION_QUEUES.value,
                    detail="You've reached the 2 annotation queues limit",
                    code="ENTITLEMENT_LIMIT",
                    metadata={
                        "resource": EEResource.ANNOTATION_QUEUES.value,
                        "current_usage": 2,
                        "limit": 2,
                    },
                ),
            ),
        ):
            resp = auth_client.post(
                f"{QUEUE_URL}get-or-create-default/",
                {"project_id": str(project.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "2 existing queues" in resp.data["error"]["message"]
        assert "1 in the current workspace" in resp.data["error"]["message"]
        assert "1 in other workspaces" in resp.data["error"]["message"]
        assert resp.data["error"]["detail"]["current_usage"] == 2
        assert resp.data["error"]["detail"]["workspace_usage"] == 1
        assert resp.data["error"]["detail"]["other_workspace_usage"] == 1
        assert not AnnotationQueue.objects.filter(
            name__startswith="Default - Default Queue Limit Message Project"
        ).exists()

    def test_get_or_create_default_gives_requester_full_manager_access(
        self, auth_client, organization, workspace, user
    ):
        project = Project.objects.create(
            name="Default Queue Manager Project",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )

        with patch("tfc.ee_gating.is_oss", return_value=True):
            resp = auth_client.post(
                f"{QUEUE_URL}get-or-create-default/",
                {"project_id": str(project.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        queue_id = resp.data["result"]["queue"]["id"]
        assert resp.data["result"]["action"] == "created"
        assert_default_queue_full_access(queue_id, user)

    def test_get_or_create_default_adds_annotator_to_existing_queue(
        self, auth_client, organization, workspace, user
    ):
        project = Project.objects.create(
            name="Existing Default Queue Manager Project",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        queue = AnnotationQueue.objects.create(
            name="Existing Default Queue",
            description="Existing project default queue",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            organization=organization,
            workspace=workspace,
            project=project,
            is_default=True,
        )

        with patch("tfc.ee_gating.is_oss", return_value=True):
            resp = auth_client.post(
                f"{QUEUE_URL}get-or-create-default/",
                {"project_id": str(project.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["result"]["queue"]["id"] == str(queue.id)
        assert resp.data["result"]["action"] == "fetched"
        membership = AnnotationQueueAnnotator.objects.get(
            queue=queue, user=user, deleted=False
        )
        assert membership.role == AnnotatorRole.ANNOTATOR.value
        assert AnnotatorRole.MANAGER.value not in membership.normalized_roles


# ---------------------------------------------------------------------------
# 1.3 – Retrieve Queue
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRetrieveQueue:
    def test_get_queue_by_id(self, auth_client):
        """TC-12: Retrieve includes nested labels/annotators."""
        create_queue(auth_client, name="Retrievable")
        queue_id = get_queue_id(auth_client, "Retrievable")
        resp = auth_client.get(queue_detail_url(queue_id))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["name"] == "Retrievable"

    def test_get_nonexistent_queue(self, auth_client):
        """TC-13: Non-existent queue returns 404."""
        resp = auth_client.get(queue_detail_url(uuid.uuid4()))
        assert resp.status_code == status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# 1.4 – Update Queue
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestUpdateQueue:
    def test_update_name(self, auth_client):
        """TC-14: Update queue name."""
        create_queue(auth_client, name="Original")
        queue_id = get_queue_id(auth_client, "Original")
        resp = auth_client.patch(
            queue_detail_url(queue_id), {"name": "Updated"}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_update_labels(self, auth_client):
        """TC-15: Update labels (sync)."""
        label_id1 = create_label_for_queue(auth_client, name="L1")
        label_id2 = create_label_for_queue(auth_client, name="L2")
        create_queue(auth_client, name="Label Queue", label_ids=[str(label_id1)])
        queue_id = get_queue_id(auth_client, "Label Queue")
        # Replace label_ids
        resp = auth_client.patch(
            queue_detail_url(queue_id),
            {"label_ids": [str(label_id2)]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_update_with_empty_label_ids_returns_400(self, auth_client):
        """PATCH with an explicit empty label_ids is rejected.

        partial=True skips ``required``, but ``min_length`` still fires, so an
        API/SDK caller that toggles labels off via PATCH-with-empty gets 400.
        """
        label_id = create_label_for_queue(auth_client, name="L1")
        create_queue(auth_client, name="Empty Update Queue", label_ids=[str(label_id)])
        queue_id = get_queue_id(auth_client, "Empty Update Queue")
        resp = auth_client.patch(
            queue_detail_url(queue_id),
            {"label_ids": []},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["type"] == "validation_error"
        assert resp.data["code"] == "invalid"

    def test_update_omitting_label_ids_on_legacy_zero_label_queue_succeeds(
        self, auth_client, organization, workspace, user
    ):
        """Legacy zero-label queues (created before this rule) stay editable.

        A PATCH that omits ``label_ids`` must not be blocked by the new
        constraint (partial update skips ``required``), so prod rows that
        pre-date this PR aren't locked out of edits.
        """
        queue = AnnotationQueue.objects.create(
            name="Legacy Zero Label Queue",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        assert not AnnotationQueueLabel.objects.filter(
            queue=queue, deleted=False
        ).exists()

        resp = auth_client.patch(
            queue_detail_url(queue.id),
            {"name": "Legacy Renamed"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["name"] == "Legacy Renamed"

    def test_org_owner_can_manage_queue_without_queue_membership(
        self, auth_client, organization, workspace, user
    ):
        queue = AnnotationQueue.objects.create(
            name="Owner Managed Queue",
            organization=organization,
            workspace=workspace,
            created_by=None,
        )
        assert not AnnotationQueueAnnotator.objects.filter(
            queue=queue,
            user=user,
            deleted=False,
        ).exists()

        detail = auth_client.get(queue_detail_url(queue.id))
        assert detail.status_code == status.HTTP_200_OK, detail.data
        assert set(detail.data["viewer_roles"]) == FULL_ACCESS_ROLES

        resp = auth_client.patch(
            queue_detail_url(queue.id),
            {"name": "Owner Updated Queue"},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["name"] == "Owner Updated Queue"

    def test_workspace_admin_can_manage_queue_without_queue_membership(
        self, api_client, organization, workspace
    ):
        workspace_admin = create_workspace_admin_user(organization, workspace)
        api_client.force_authenticate(user=workspace_admin)
        api_client.set_workspace(workspace)
        queue = AnnotationQueue.objects.create(
            name="Workspace Admin Managed Queue",
            organization=organization,
            workspace=workspace,
            created_by=None,
        )

        detail = api_client.get(queue_detail_url(queue.id))
        assert detail.status_code == status.HTTP_200_OK, detail.data
        assert set(detail.data["viewer_roles"]) == FULL_ACCESS_ROLES

        resp = api_client.patch(
            queue_detail_url(queue.id),
            {"name": "Workspace Admin Updated Queue"},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["name"] == "Workspace Admin Updated Queue"

    @pytest.mark.parametrize("active_elsewhere", [False, True])
    @pytest.mark.parametrize("org_row", ["inactive", "soft_deleted", "none"])
    def test_workspace_admin_row_without_active_org_membership_is_not_queue_admin(
        self, organization, workspace, org_row, active_elsewhere
    ):
        from model_hub.models.annotation_queues import (
            annotation_queue_effective_roles,
            user_has_annotation_queue_admin_access,
        )

        stale_admin = create_workspace_user_without_active_org_membership(
            organization,
            workspace,
            org_row=org_row,
            ws_level=Level.WORKSPACE_ADMIN,
            active_elsewhere=active_elsewhere,
        )
        queue = AnnotationQueue.objects.create(
            name=f"Stale Admin Queue {org_row} {active_elsewhere}",
            organization=organization,
            workspace=workspace,
            created_by=None,
        )

        assert user_has_annotation_queue_admin_access(queue, stale_admin) is False
        assert annotation_queue_effective_roles(queue, stale_admin) == []

    def test_workspace_admin_with_active_org_membership_is_queue_admin(
        self, organization, workspace
    ):
        from model_hub.models.annotation_queues import (
            annotation_queue_effective_roles,
            user_has_annotation_queue_admin_access,
        )

        workspace_admin = create_workspace_admin_user(organization, workspace)
        queue = AnnotationQueue.objects.create(
            name="Active Admin Queue",
            organization=organization,
            workspace=workspace,
            created_by=None,
        )

        roles = set(annotation_queue_effective_roles(queue, workspace_admin))
        assert user_has_annotation_queue_admin_access(queue, workspace_admin) is True
        assert roles == FULL_ACCESS_ROLES

    def test_org_owner_keeps_manager_access_with_limited_queue_membership(
        self, auth_client, organization, workspace, user
    ):
        queue = AnnotationQueue.objects.create(
            name="Owner Limited Membership Queue",
            organization=organization,
            workspace=workspace,
            created_by=None,
        )
        AnnotationQueueAnnotator.objects.create(
            queue=queue,
            user=user,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )

        detail = auth_client.get(queue_detail_url(queue.id))
        assert detail.status_code == status.HTTP_200_OK, detail.data
        assert set(detail.data["viewer_roles"]) == FULL_ACCESS_ROLES

        resp = auth_client.patch(
            queue_detail_url(queue.id),
            {"name": "Owner Limited Membership Updated"},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["name"] == "Owner Limited Membership Updated"

    def test_update_annotators(self, auth_client, user):
        """TC-16: Update annotators."""
        create_queue(auth_client, name="Ann Queue")
        queue_id = get_queue_id(auth_client, "Ann Queue")
        resp = auth_client.patch(
            queue_detail_url(queue_id),
            {"annotator_ids": [str(user.id)]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_update_annotator_multiple_roles(self, auth_client, user):
        """Queue settings can store multiple roles for one member."""
        create_queue(auth_client, name="Multi Role Queue")
        queue_id = get_queue_id(auth_client, "Multi Role Queue")
        resp = auth_client.patch(
            queue_detail_url(queue_id),
            {
                "annotator_ids": [str(user.id)],
                "annotator_roles": {
                    str(user.id): [
                        AnnotatorRole.MANAGER.value,
                        AnnotatorRole.ANNOTATOR.value,
                    ]
                },
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        member = next(
            a for a in resp.data["annotators"] if str(a["user_id"]) == str(user.id)
        )
        assert member["role"] == AnnotatorRole.MANAGER.value
        assert member["roles"] == [
            AnnotatorRole.MANAGER.value,
            AnnotatorRole.ANNOTATOR.value,
        ]

    def test_update_status_via_patch(self, auth_client):
        """TC-17: Update status via PATCH (not transition endpoint)."""
        create_queue(auth_client, name="Status Queue")
        queue_id = get_queue_id(auth_client, "Status Queue")
        # PATCH status directly — this should work via serializer
        resp = auth_client.patch(
            queue_detail_url(queue_id),
            {"status": "active"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK


# ---------------------------------------------------------------------------
# 1.4b – Multi-role data backfill
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAnnotationQueueRoleBackfill:
    def test_backfill_command_upgrades_existing_creator_manager(
        self, organization, workspace, user
    ):
        queue = AnnotationQueue.objects.create(
            name=f"Legacy Creator Queue {uuid.uuid4()}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        membership = AnnotationQueueAnnotator.objects.get(queue=queue, user=user)
        membership.roles = []
        membership.save(update_fields=["roles", "updated_at"])

        out = StringIO()
        call_command("backfill_annotation_queue_roles", stdout=out)

        membership.refresh_from_db()
        assert membership.role == AnnotatorRole.MANAGER.value
        assert membership.roles == [
            AnnotatorRole.MANAGER.value,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.ANNOTATOR.value,
        ]
        assert "1 memberships updated" in out.getvalue()

    def test_backfill_command_creates_missing_creator_membership(
        self, organization, workspace, user
    ):
        queue = AnnotationQueue.objects.create(
            name=f"Missing Creator Membership Queue {uuid.uuid4()}",
            organization=organization,
            workspace=workspace,
        )
        AnnotationQueue.objects.filter(pk=queue.pk).update(created_by=user)
        queue.refresh_from_db()

        out = StringIO()
        call_command("backfill_annotation_queue_roles", stdout=out)

        membership = AnnotationQueueAnnotator.objects.get(
            queue=queue,
            user=user,
            deleted=False,
        )
        assert membership.role == AnnotatorRole.MANAGER.value
        assert membership.roles == [
            AnnotatorRole.MANAGER.value,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.ANNOTATOR.value,
        ]
        assert "1 creator memberships created" in out.getvalue()

    def test_backfill_command_preserves_non_creator_legacy_reviewer_role(
        self, organization, workspace, user
    ):
        reviewer = create_workspace_member_user(organization, workspace)
        queue = AnnotationQueue.objects.create(
            name=f"Legacy Reviewer Queue {uuid.uuid4()}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        membership = AnnotationQueueAnnotator.objects.create(
            queue=queue,
            user=reviewer,
            role=AnnotatorRole.REVIEWER.value,
            roles=[],
        )

        out = StringIO()
        call_command("backfill_annotation_queue_roles", stdout=out)

        membership.refresh_from_db()
        assert membership.role == AnnotatorRole.REVIEWER.value
        assert membership.roles == [AnnotatorRole.REVIEWER.value]
        assert "1 memberships updated" in out.getvalue()

    def test_backfill_command_dry_run_rolls_back_membership_updates(
        self, organization, workspace, user
    ):
        queue = AnnotationQueue.objects.create(
            name=f"Legacy Dry Run Queue {uuid.uuid4()}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        membership = AnnotationQueueAnnotator.objects.get(queue=queue, user=user)
        membership.roles = []
        membership.save(update_fields=["roles", "updated_at"])

        out = StringIO()
        call_command("backfill_annotation_queue_roles", "--dry-run", stdout=out)

        membership.refresh_from_db()
        assert membership.role == AnnotatorRole.MANAGER.value
        assert membership.roles == []
        assert "DRY RUN:" in out.getvalue()
        assert "1 memberships updated" in out.getvalue()


# ---------------------------------------------------------------------------
# 1.5 – Archive & Restore
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestArchiveAndRestoreQueue:
    def test_archive_queue(self, auth_client):
        """TC-18: Delete (archive) queue."""
        create_queue(auth_client, name="To Archive")
        queue_id = get_queue_id(auth_client, "To Archive")
        resp = auth_client.delete(queue_detail_url(queue_id))
        assert resp.status_code in (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT)

    def test_archived_queue_hidden(self, auth_client):
        """TC-19: Archived queue not in list."""
        create_queue(auth_client, name="Hidden Queue")
        queue_id = get_queue_id(auth_client, "Hidden Queue")
        auth_client.delete(queue_detail_url(queue_id))
        resp = auth_client.get(QUEUE_URL)
        ids = [str(r["id"]) for r in resp.data["results"]]
        assert str(queue_id) not in ids

    def test_archived_filter_lists_only_archived_queues(self, auth_client):
        create_queue(auth_client, name="Archived Queue")
        archived_queue_id = get_queue_id(auth_client, "Archived Queue")
        auth_client.delete(queue_detail_url(archived_queue_id))
        create_queue(auth_client, name="Active Queue")

        resp = auth_client.get(QUEUE_URL, {"archived": "true"})

        assert resp.status_code == status.HTTP_200_OK
        ids = [str(r["id"]) for r in resp.data["results"]]
        assert str(archived_queue_id) in ids
        assert all(r["deleted"] is True for r in resp.data["results"])

    def test_archived_filter_returns_no_rows_without_resolvable_organization(
        self, organization, workspace, user
    ):
        other_org = Organization.objects.create(
            name=f"Other Archived Org {uuid.uuid4().hex[:6]}"
        )
        other_ws = Workspace.no_workspace_objects.create(
            name=f"Other Archived Ws {uuid.uuid4().hex[:6]}",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        own_archived = AnnotationQueue.no_workspace_objects.create(
            name="Own Archived Queue",
            organization=organization,
            workspace=workspace,
            created_by=user,
            deleted=True,
        )
        AnnotationQueue.no_workspace_objects.create(
            name="Other Org Archived Queue",
            organization=other_org,
            workspace=other_ws,
            created_by=user,
            deleted=True,
        )
        AnnotationQueue.no_workspace_objects.create(
            name="Own Active Queue",
            organization=organization,
            workspace=workspace,
            created_by=user,
            deleted=False,
        )

        unset = object()

        def list_archived(actor, *, org=unset, ws=unset):
            clear_workspace_context()
            request = APIRequestFactory().get(QUEUE_URL, {"archived": "true"})
            if org is not unset:
                request.organization = org
            if ws is not unset:
                request.workspace = ws
            force_authenticate(request, user=actor)
            match = resolve(request.path)
            response = match.func(request, **match.kwargs)
            assert response.status_code == status.HTTP_200_OK, response.data
            return [str(row["id"]) for row in response.data["results"]]

        # Control: matching org + workspace lists only this org's archived queue.
        expected_ids = [str(own_archived.pk)]
        assert list_archived(user, org=organization, ws=workspace) == expected_ids

        # Missing or None request.organization always yields no archived rows,
        # even when request.workspace is set or the caller is an org owner.
        assert list_archived(user, org=None, ws=None) == []
        assert list_archived(user, org=None, ws=workspace) == []
        assert list_archived(user) == []
        assert list_archived(user, ws=workspace) == []

        # Mismatched workspace/organization yields no archived rows.
        assert list_archived(user, org=organization, ws=other_ws) == []

        # Deactivated org membership with legacy User.organization yields no rows.
        deactivated_owner = User.objects.create_user(
            email=f"deactivated-owner-{uuid.uuid4().hex[:6]}@example.test",
            password="testpassword123",
            name="Deactivated Owner",
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=deactivated_owner,
            organization=organization,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=False,
        )
        assert list_archived(deactivated_owner, org=organization, ws=None) == []

        # Full DRF client dispatch for an authenticated user with no organization.
        no_org_user = User.objects.create_user(
            email=f"no-org-{uuid.uuid4().hex[:6]}@example.test",
            password="testpassword123",
            name="No Org User",
        )
        client = APIClient()
        client.force_authenticate(user=no_org_user)
        clear_workspace_context()
        resp = client.get(QUEUE_URL, {"archived": "true"})
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["results"] == []

    def test_restore_archived_queue(self, auth_client):
        """TC-20: Restore archived queue."""
        create_queue(auth_client, name="Restorable")
        queue_id = get_queue_id(auth_client, "Restorable")
        auth_client.delete(queue_detail_url(queue_id))
        resp = auth_client.post(queue_restore_url(queue_id))
        assert resp.status_code == status.HTTP_200_OK

    def test_restore_nonexistent(self, auth_client):
        """TC-21: Restore non-existent returns 404."""
        resp = auth_client.post(queue_restore_url(uuid.uuid4()))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_remove_member_from_active_queue(
        self, auth_client, organization, workspace
    ):
        create_queue(auth_client, name="Remove Member Active")
        queue_id = get_queue_id(auth_client, "Remove Member Active")
        member = create_workspace_member_user(organization, workspace)
        membership = AnnotationQueueAnnotator.objects.create(
            queue_id=queue_id,
            user=member,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        remove_url = f"{QUEUE_URL}{queue_id}/remove-member/"

        # The membership id is required; a user id is not a membership id.
        resp = auth_client.post(
            remove_url, {"member_id": str(member.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND

        resp = auth_client.post(
            remove_url, {"member_id": str(membership.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["result"]["removed"] is True
        assert resp.data["result"]["member_id"] == str(membership.id)

        membership = AnnotationQueueAnnotator.all_objects.get(pk=membership.pk)
        assert membership.deleted is True
        assert membership.deleted_at is not None

        detail = auth_client.get(queue_detail_url(queue_id))
        assert detail.status_code == status.HTTP_200_OK
        assert str(member.id) not in [
            str(a["user_id"]) for a in detail.data["annotators"]
        ]


# ---------------------------------------------------------------------------
# 1.6 – Status Transitions
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestStatusTransitions:
    def _create_and_get_id(self, auth_client, name="Trans Q"):
        create_queue(auth_client, name=name)
        return get_queue_id(auth_client, name)

    def test_draft_to_active(self, auth_client):
        """TC-22: draft → active."""
        qid = self._create_and_get_id(auth_client, "D2A")
        resp = auth_client.post(
            queue_status_url(qid), {"status": "active"}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_annotator_cannot_change_queue_status(
        self,
        auth_client,
        api_client,
        organization,
        workspace,
    ):
        qid = self._create_and_get_id(auth_client, "Annotator Status Lock")
        annotator = create_workspace_member_user(organization, workspace)
        AnnotationQueueAnnotator.objects.create(
            queue_id=qid,
            user=annotator,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        api_client.force_authenticate(user=annotator)
        api_client.set_workspace(workspace)

        resp = api_client.post(
            queue_status_url(qid), {"status": "active"}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert "Only queue managers" in str(resp.data)

    def test_active_to_paused(self, auth_client):
        """TC-23: active → paused."""
        qid = self._create_and_get_id(auth_client, "A2P")
        auth_client.post(queue_status_url(qid), {"status": "active"}, format="json")
        resp = auth_client.post(
            queue_status_url(qid), {"status": "paused"}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_active_to_completed(self, auth_client):
        """TC-24: active → completed."""
        qid = self._create_and_get_id(auth_client, "A2C")
        auth_client.post(queue_status_url(qid), {"status": "active"}, format="json")
        resp = auth_client.post(
            queue_status_url(qid), {"status": "completed"}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_paused_to_active(self, auth_client):
        """TC-25: paused → active."""
        qid = self._create_and_get_id(auth_client, "P2A")
        auth_client.post(queue_status_url(qid), {"status": "active"}, format="json")
        auth_client.post(queue_status_url(qid), {"status": "paused"}, format="json")
        resp = auth_client.post(
            queue_status_url(qid), {"status": "active"}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_completed_to_active(self, auth_client):
        """TC-26: completed → active."""
        qid = self._create_and_get_id(auth_client, "C2A")
        auth_client.post(queue_status_url(qid), {"status": "active"}, format="json")
        auth_client.post(queue_status_url(qid), {"status": "completed"}, format="json")
        resp = auth_client.post(
            queue_status_url(qid), {"status": "active"}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_draft_to_paused_invalid(self, auth_client):
        """TC-27: draft → paused is invalid."""
        qid = self._create_and_get_id(auth_client, "D2P")
        resp = auth_client.post(
            queue_status_url(qid), {"status": "paused"}, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_draft_to_completed_invalid(self, auth_client):
        """TC-28: draft → completed is invalid."""
        qid = self._create_and_get_id(auth_client, "D2C")
        resp = auth_client.post(
            queue_status_url(qid), {"status": "completed"}, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_missing_status(self, auth_client):
        """TC-29: Missing status in request returns 400."""
        qid = self._create_and_get_id(auth_client, "No Status")
        resp = auth_client.post(queue_status_url(qid), {}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------------------
# Annotator ids on a request without a workspace
# ---------------------------------------------------------------------------


def _validate_annotators_without_workspace(user, organization, annotator_ids):
    request = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=None,
        data={},
    )
    serializer = AnnotationQueueSerializer(context={"request": request})
    return serializer.validate({"annotator_ids": annotator_ids})


@pytest.mark.django_db
class TestAnnotatorIdsWithoutWorkspace:
    def test_refuses_user_of_another_organization(self, user, organization):
        """Someone who left this organization for another one. Their
        ``User.organization`` still points here and their row here is
        inactive; only an active membership of this organization counts."""
        other_org = Organization.objects.create(
            name=f"Other Org {uuid.uuid4().hex[:8]}"
        )
        outsider = User.objects.create_user(
            email=f"other-org-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other Org User",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=outsider,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=outsider,
            organization=other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        with pytest.raises(ValidationError) as excinfo:
            _validate_annotators_without_workspace(user, organization, [outsider.id])

        assert "annotator_ids" in excinfo.value.detail

    def test_refuses_pending_invite(self, user, organization):
        """An invited user whose membership is not active yet."""
        invitee = User.objects.create_user(
            email=f"invitee-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Invitee",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=invitee,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )

        with pytest.raises(ValidationError) as excinfo:
            _validate_annotators_without_workspace(user, organization, [invitee.id])

        assert "annotator_ids" in excinfo.value.detail

    def test_refuses_legacy_user_without_org_membership_row(self, user, organization):
        legacy = User.objects.create_user(
            email=f"legacy-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Legacy User",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )

        with pytest.raises(ValidationError) as excinfo:
            _validate_annotators_without_workspace(user, organization, [legacy.id])

        assert "annotator_ids" in excinfo.value.detail

    def test_accepts_active_org_member(self, user, organization):
        member = User.objects.create_user(
            email=f"org-member-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Org Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=member,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        attrs = _validate_annotators_without_workspace(user, organization, [member.id])

        assert attrs["annotator_ids"] == [member.id]


def _org_user(organization, level, role):
    person = User.objects.create_user(
        email=f"scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Scope User",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    return person


@pytest.mark.django_db
class TestAnnotatorIdsGlobalWorkspaceAccess:
    def _validate(self, user, organization, workspace, annotator_ids):
        request = SimpleNamespace(
            user=user,
            organization=organization,
            workspace=workspace,
            data={},
        )
        serializer = AnnotationQueueSerializer(context={"request": request})
        return serializer.validate({"annotator_ids": annotator_ids})

    def test_accepts_org_admin_without_workspace_row(
        self, user, organization, workspace
    ):
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

        attrs = self._validate(user, organization, workspace, [admin.id])

        assert attrs["annotator_ids"] == [admin.id]

    def test_refuses_plain_org_member_without_workspace_row(
        self, user, organization, workspace
    ):
        member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)

        with pytest.raises(ValidationError) as excinfo:
            self._validate(user, organization, workspace, [member.id])

        assert "annotator_ids" in excinfo.value.detail

    def test_update_scopes_annotators_by_the_queues_workspace(
        self, user, organization, workspace
    ):
        """On update the queue's workspace decides, not the request's."""
        other_workspace = Workspace.objects.create(
            name=f"Other Ws {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        queue = AnnotationQueue.objects.create(
            name=f"Scope Queue {uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
        org_membership = OrganizationMembership.no_workspace_objects.get(
            user=member, organization=organization
        )
        # A row in the request's workspace only, not in the queue's.
        WorkspaceMembership.no_workspace_objects.create(
            workspace=other_workspace,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            organization_membership=org_membership,
            is_active=True,
        )
        request = SimpleNamespace(
            user=user,
            organization=organization,
            workspace=other_workspace,
            data={},
        )
        serializer = AnnotationQueueSerializer(
            instance=queue, context={"request": request}
        )

        with pytest.raises(ValidationError) as excinfo:
            serializer.validate({"annotator_ids": [member.id]})

        assert "annotator_ids" in excinfo.value.detail

        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            organization_membership=org_membership,
            is_active=True,
        )
        attrs = serializer.validate({"annotator_ids": [member.id]})

        assert attrs["annotator_ids"] == [member.id]
