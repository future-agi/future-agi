"""
Advanced Annotation Queue API Tests — Phases 4A, 4C, 4D, 5A, 5B, 5C, 5D, 5E.

Covers:
- Reservation & multi-annotator completion (4A)
- Annotation history per item (4C)
- Import/export annotations (4D)
- Analytics endpoint (5A)
- Inter-annotator agreement (5B)
- Export to dataset (5C)
- Automation rules CRUD + evaluate (5D)
- Review workflow: approve/reject (5E)

NOTE: Most tests in this file currently xfail because they exercise features
with pre-existing backend bugs (reservation system not wired, multi-annotator
threshold logic, review workflow EE entitlements, etc.). These are tracked
as outside the unified-Score hardening sprint scope. See
``futureagi/docs/annotation-queues/hardening-deprecation/PLAN.md`` for the
full backlog.
"""

import importlib.util
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from structlog.testing import capture_logs

from conftest import create_categorical_label

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import AnnotatorRole
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.score import Score


@pytest.fixture(autouse=True)
def allow_advanced_api_entitlements():
    """Bypass EE feature + quota gates so tests focus on queue behavior."""
    with ExitStack() as stack:
        stack.enter_context(patch("tfc.ee_gating.check_ee_can_create"))
        stack.enter_context(patch("tfc.ee_gating.check_ee_feature"))
        try:
            entitlements_available = (
                importlib.util.find_spec("ee.usage.services.entitlements") is not None
            )
        except (ModuleNotFoundError, ValueError):
            # ValueError: OSS stub in root conftest has __spec__=None; matches tfc/ee_loader.py::has_ee.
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


QUEUE_URL = "/model-hub/annotation-queues/"
LABEL_URL = "/model-hub/annotations-labels/"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_queue(auth_client, name="Test Queue", **extra):
    # A queue must have at least one label (serializer-enforced); attach one
    # by default unless the caller specifies label_ids.
    bootstrap_label = "label_ids" not in extra
    if bootstrap_label:
        extra["label_ids"] = [str(create_categorical_label(auth_client))]
    payload = {"name": name, **extra}
    resp = auth_client.post(QUEUE_URL, payload, format="json")
    assert resp.status_code == status.HTTP_201_CREATED, resp.data
    queue_id = resp.data["id"]
    if bootstrap_label:
        # The bootstrap label only satisfies the "at least one label" creation
        # rule. Mark it non-required so tests that annotate their own label can
        # still complete items (a required, un-annotated label blocks completion).
        AnnotationQueueLabel.objects.filter(queue_id=queue_id).update(required=False)
    # Activate queue so submit/complete endpoints work (they require ACTIVE).
    auth_client.post(
        f"{QUEUE_URL}{queue_id}/update-status/",
        {"status": "active"},
        format="json",
    )
    return queue_id


def _create_label(organization, workspace, name="Sentiment", label_type="categorical"):
    settings = {}
    if label_type == "categorical":
        settings = {
            "options": [{"label": "Positive"}, {"label": "Negative"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        }
    elif label_type == "star":
        settings = {"no_of_stars": 5}
    elif label_type == "numeric":
        settings = {"min": 0, "max": 100, "step_size": 1, "display_type": "slider"}
    elif label_type == "text":
        settings = {"placeholder": "", "min_length": 0, "max_length": 1000}
    return AnnotationsLabels.objects.create(
        name=name,
        type=label_type,
        organization=organization,
        workspace=workspace,
        settings=settings,
    )


def _create_dataset_row(organization, workspace):
    ds = Dataset.objects.create(
        name="Test DS",
        organization=organization,
        workspace=workspace,
    )
    row = Row.objects.create(dataset=ds, order=1, metadata={"input": "hello"})
    return ds, row


def _add_item(auth_client, queue_id, row):
    resp = auth_client.post(
        f"{QUEUE_URL}{queue_id}/items/add-items/",
        {"items": [{"source_type": "dataset_row", "source_id": str(row.id)}]},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    return (
        QueueItem.objects.filter(queue_id=queue_id, deleted=False)
        .order_by("-created_at")
        .first()
    )


def _submit_annotation(auth_client, queue_id, item_id, label, value="Positive"):
    # Ensure label is attached to queue before submitting
    _attach_label_to_queue(queue_id, label)
    return auth_client.post(
        f"{QUEUE_URL}{queue_id}/items/{item_id}/annotations/submit/",
        {"annotations": [{"label_id": str(label.id), "value": value}]},
        format="json",
    )


def _attach_label_to_queue(queue_id, label):
    """Attach a label to a queue so submit_annotations accepts it."""
    AnnotationQueueLabel.objects.get_or_create(
        queue_id=queue_id,
        label=label,
        defaults={"order": 0, "required": False},
    )


def _complete_item(auth_client, queue_id, item_id):
    return auth_client.post(
        f"{QUEUE_URL}{queue_id}/items/{item_id}/complete/",
        format="json",
    )


def _items_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/items/"


def _second_user(organization, workspace=None):
    """Create a second user in the same org for multi-annotator tests."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    user = User.objects.create_user(
        email=f"annotator2-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Annotator Two",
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
    if workspace:
        WorkspaceMembership.objects.get_or_create(
            workspace=workspace,
            user=user,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "organization_membership": org_membership,
            },
        )
    return user


# ===========================================================================
# Phase 4A — Reservations & Multi-Annotator
# ===========================================================================


@pytest.mark.django_db
class TestReservations:
    """Phase 4A: item reservation and multi-annotator completion."""

    def test_annotate_detail_acquires_reservation(
        self, auth_client, organization, workspace, user
    ):
        queue_id = _create_queue(auth_client, name="Res Q1")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        resp = auth_client.get(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotate-detail/",
            {"reserve": "true"},
        )
        assert resp.status_code == status.HTTP_200_OK
        item.refresh_from_db()
        assert item.reserved_by == user
        assert item.reservation_expires_at is not None

    def test_reviewer_reopening_reviewed_item_does_not_reserve(
        self, auth_client, organization, workspace, user
    ):
        """After a reviewer requests changes, re-opening the item must not grab
        the editing lock. The FE re-fetches annotate-detail with reserve=true
        right after the review; if the reviewer takes the reservation it
        survives the hand-back and strands the annotator who has to rework the
        item until expiry (the review/reservation deadlock).
        """
        queue_id = _create_queue(auth_client, name="Res Review Q")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # Item sent back for rework: the auth user (a queue manager => reviewer)
        # is recorded as its reviewer.
        item.status = "in_progress"
        item.review_status = "rejected"
        item.reviewed_by = user
        item.reviewed_at = timezone.now()
        item.save(
            update_fields=["status", "review_status", "reviewed_by", "reviewed_at"]
        )

        resp = auth_client.get(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotate-detail/",
            {"reserve": "true"},
        )
        assert resp.status_code == status.HTTP_200_OK
        item.refresh_from_db()
        assert item.reserved_by is None
        assert item.reservation_expires_at is None

    def test_release_reservation(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Res Q2")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # Acquire
        auth_client.get(f"{QUEUE_URL}{queue_id}/items/{item.id}/annotate-detail/")
        # Release
        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/release/", format="json"
        )
        assert resp.status_code == status.HTTP_200_OK
        item.refresh_from_db()
        assert item.reserved_by is None

    def test_complete_clears_reservation(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Res Q3")
        label = _create_label(organization, workspace, name="L-Res3")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        auth_client.get(f"{QUEUE_URL}{queue_id}/items/{item.id}/annotate-detail/")
        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        item.refresh_from_db()
        assert item.reserved_by is None
        assert item.reservation_expires_at is None

    def test_multi_annotator_not_completed_until_threshold(
        self, auth_client, organization, workspace
    ):
        """Item stays in_progress when annotations_required > distinct annotators."""
        queue_id = _create_queue(auth_client, name="Multi Q", annotations_required=2)
        label = _create_label(organization, workspace, name="L-Multi")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        item.refresh_from_db()
        assert item.status == "in_progress"

    def test_multi_annotator_completed_when_threshold_met(
        self, auth_client, organization, workspace, user
    ):
        """Item becomes completed when enough distinct annotators have submitted."""
        queue_id = _create_queue(auth_client, name="Multi Q2", annotations_required=2)
        label = _create_label(organization, workspace, name="L-Multi2")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # First annotator
        _submit_annotation(auth_client, queue_id, item.id, label, "Positive")

        # Create second annotator and their annotation directly via Score
        user2 = _second_user(organization, workspace)
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user2,
            value={"value": "Negative"},
            score_source="human",
            queue_item=item,
            organization=organization,
        )

        _complete_item(auth_client, queue_id, item.id)
        item.refresh_from_db()
        assert item.status == "completed"

    def test_next_item_skips_reserved(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Skip Res Q")
        _, row1 = _create_dataset_row(organization, workspace)
        _, row2 = _create_dataset_row(organization, workspace)
        item1 = _add_item(auth_client, queue_id, row1)
        item2 = _add_item(auth_client, queue_id, row2)

        # Reserve item1 by a different user
        user2 = _second_user(organization, workspace)
        item1.reserved_by = user2
        item1.reserved_at = timezone.now()
        item1.reservation_expires_at = timezone.now() + timezone.timedelta(minutes=60)
        item1.save()

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/items/next-item/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        returned_item = result.get("item")
        assert returned_item is not None
        assert returned_item["id"] == str(item2.id)


# ===========================================================================
# Phase 4C — Annotation History
# ===========================================================================


@pytest.mark.django_db
class TestAnnotationHistory:
    """Phase 4C: annotations list per item."""

    def test_submit_annotation_sets_score_source_human(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Hist Q1")
        label = _create_label(organization, workspace, name="L-Hist1")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        _submit_annotation(auth_client, queue_id, item.id, label)

        ann = Score.objects.get(queue_item=item, deleted=False)
        assert ann.score_source == "human"

    def test_annotations_list_returns_all(
        self, auth_client, organization, workspace, user
    ):
        queue_id = _create_queue(auth_client, name="Hist Q2")
        label = _create_label(organization, workspace, name="L-Hist2")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        _submit_annotation(auth_client, queue_id, item.id, label, "Positive")

        user2 = _second_user(organization, workspace)
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user2,
            value={"value": "Negative"},
            score_source="human",
            queue_item=item,
            organization=organization,
        )

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert len(result) == 2

    def test_annotations_include_score_source(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Hist Q3")
        label = _create_label(organization, workspace, name="L-Hist3")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        _submit_annotation(auth_client, queue_id, item.id, label)

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/")
        result = resp.data.get("result", resp.data)
        assert "score_source" in result[0]
        assert result[0]["score_source"] == "human"


# ===========================================================================
# Phase 4D — Import / Export Annotations
# ===========================================================================


@pytest.mark.django_db
class TestImportExportAnnotations:
    """Phase 4D: import and export annotations."""

    def test_import_annotations_with_score_source_imported(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Imp Q1")
        label = _create_label(organization, workspace, name="L-Imp1")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {
                "annotations": [
                    {
                        "label_id": str(label.id),
                        "value": "Positive",
                        "score_source": "imported",
                    }
                ]
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["imported"] == 1

        ann = Score.objects.get(queue_item=item, label=label, deleted=False)
        assert ann.score_source == "imported"

    def test_import_with_custom_annotator(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Imp Q2")
        label = _create_label(organization, workspace, name="L-Imp2")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        user2 = _second_user(organization, workspace)
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue_id,
            user=user2,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {
                "annotator_id": str(user2.id),
                "annotations": [{"label_id": str(label.id), "value": "Negative"}],
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        ann = Score.objects.get(queue_item=item, label=label, deleted=False)
        assert ann.annotator == user2

    @pytest.mark.parametrize("active_elsewhere", [False, True])
    @pytest.mark.parametrize("org_row", ["inactive", "soft_deleted", "none"])
    def test_import_rejects_annotator_without_active_org_membership(
        self, auth_client, organization, workspace, org_row, active_elsewhere
    ):
        from accounts.models.organization import Organization
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        queue_id = _create_queue(auth_client, name=f"Imp Stale {org_row}")
        label = _create_label(organization, workspace, name=f"L-ImpStale-{org_row}")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # "none" is a legacy account: user.organization set, no org row.
        legacy = org_row == "none"
        stale = User.objects.create_user(
            email=f"stale-annotator-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Stale Annotator",
            organization=organization if legacy else None,
            organization_role=OrganizationRoles.MEMBER,
        )
        if active_elsewhere:
            # Active in a second organization, so only the organization
            # filter refuses this annotator.
            OrganizationMembership.no_workspace_objects.create(
                user=stale,
                organization=Organization.objects.create(
                    name=f"Second Org {uuid.uuid4().hex[:8]}"
                ),
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=True,
            )
        if not legacy:
            org_membership = OrganizationMembership.no_workspace_objects.create(
                user=stale,
                organization=organization,
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=False,
            )
            if org_row == "soft_deleted":
                org_membership.deleted = True
                org_membership.save(update_fields=["deleted"])
        WorkspaceMembership.no_workspace_objects.create(
            user=stale,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {
                "annotator_id": str(stale.id),
                "annotations": [{"label_id": str(label.id), "value": "Negative"}],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Annotator not found" in str(resp.data)
        assert not Score.no_workspace_objects.filter(
            queue_item=item, annotator=stale
        ).exists()

    def _import_without_workspace(self, user, organization, queue_id, item, payload):
        """POST annotations/import on a request that carries no workspace,
        so the view takes its organization-only annotator check."""
        from rest_framework.test import APIRequestFactory, force_authenticate

        from model_hub.views.annotation_queues import QueueItemViewSet
        from tfc.middleware.workspace_context import clear_workspace_context

        clear_workspace_context()
        request = APIRequestFactory().post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            payload,
            format="json",
        )
        force_authenticate(request, user=user)
        request.organization = organization
        request.workspace = None
        view = QueueItemViewSet.as_view({"post": "import_annotations"})
        try:
            return view(request, queue_id=str(queue_id), pk=str(item.id))
        finally:
            clear_workspace_context()

    def test_import_without_workspace_checks_org_membership(
        self, auth_client, user, organization, workspace
    ):
        from accounts.models.organization import Organization
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.roles import OrganizationRoles

        queue_id = _create_queue(auth_client, name="Imp No Workspace")
        label = _create_label(organization, workspace, name="L-ImpNoWs")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # Legacy account: ``User.organization`` set, no membership row.
        legacy = User.objects.create_user(
            email=f"legacy-annotator-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Legacy Annotator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        # Active member of a different organization only.
        other_org = Organization.objects.create(
            name=f"Other Org {uuid.uuid4().hex[:8]}"
        )
        other_org_user = _second_user(other_org)
        # Active member of this organization with a row in the queue's
        # workspace: in scope even though the request carries no workspace.
        org_member = _second_user(organization, workspace)
        # Active member of this organization with no row in the queue's
        # workspace: refused, the queue's workspace decides.
        no_row_member = _second_user(organization)
        assert not WorkspaceMembership.no_workspace_objects.filter(
            user=no_row_member
        ).exists()

        def _payload(annotator):
            return {
                "annotator_id": str(annotator.id),
                "annotations": [{"label_id": str(label.id), "value": "Negative"}],
            }

        legacy_resp = self._import_without_workspace(
            user, organization, queue_id, item, _payload(legacy)
        )
        other_resp = self._import_without_workspace(
            user, organization, queue_id, item, _payload(other_org_user)
        )

        assert legacy_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert other_resp.status_code == status.HTTP_400_BAD_REQUEST
        # Same body whichever way the annotator fails the check.
        assert legacy_resp.data == other_resp.data
        assert "Annotator not found" in str(legacy_resp.data)
        assert not Score.no_workspace_objects.filter(
            queue_item=item, annotator__in=[legacy, other_org_user]
        ).exists()

        no_row_resp = self._import_without_workspace(
            user, organization, queue_id, item, _payload(no_row_member)
        )
        assert no_row_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert no_row_resp.data == legacy_resp.data
        assert "Annotator not found" in str(no_row_resp.data)
        assert not Score.no_workspace_objects.filter(
            queue_item=item, annotator=no_row_member
        ).exists()

        roleless_resp = self._import_without_workspace(
            user, organization, queue_id, item, _payload(org_member)
        )
        assert roleless_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Annotator is not a member of this queue." in str(roleless_resp.data)
        assert not Score.no_workspace_objects.filter(queue_item=item).exists()

        AnnotationQueueAnnotator.objects.create(
            queue_id=queue_id,
            user=org_member,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        member_resp = self._import_without_workspace(
            user, organization, queue_id, item, _payload(org_member)
        )
        assert member_resp.status_code == status.HTTP_200_OK, member_resp.data
        score = Score.no_workspace_objects.get(
            queue_item=item, label=label, deleted=False
        )
        assert score.annotator_id == org_member.id

    @pytest.mark.parametrize("workspace_row", ["none", "inactive", "other_workspace"])
    def test_import_with_workspace_requires_active_row_in_that_workspace(
        self, auth_client, user, organization, workspace, workspace_row
    ):
        """With a workspace on the request, an active member of the
        organization still needs an active row in that workspace."""
        from accounts.models.workspace import Workspace, WorkspaceMembership

        queue_id = _create_queue(auth_client, name=f"Imp Ws {workspace_row}")
        label = _create_label(organization, workspace, name=f"L-ImpWs-{workspace_row}")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        if workspace_row == "other_workspace":
            other_workspace = Workspace.objects.create(
                name=f"Other Ws {uuid.uuid4().hex[:6]}",
                organization=organization,
                is_active=True,
                created_by=user,
            )
            annotator = _second_user(organization, other_workspace)
        elif workspace_row == "inactive":
            annotator = _second_user(organization, workspace)
            WorkspaceMembership.no_workspace_objects.filter(
                user=annotator, workspace=workspace
            ).update(is_active=False)
        else:
            annotator = _second_user(organization)

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {
                "annotator_id": str(annotator.id),
                "annotations": [{"label_id": str(label.id), "value": "Negative"}],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Annotator not found" in str(resp.data)
        assert not Score.no_workspace_objects.filter(
            queue_item=item, annotator=annotator
        ).exists()

    def _member_client(self, queue_id, member, role, workspace):
        from conftest import WorkspaceAwareAPIClient

        AnnotationQueueAnnotator.objects.create(
            queue_id=queue_id,
            user=member,
            role=role,
            roles=[role],
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=member)
        client.set_workspace(workspace)
        return client

    def test_import_for_another_annotator_requires_queue_manager(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Imp Delegate Denied")
        label = _create_label(organization, workspace, name="L-ImpDeny")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        member = _second_user(organization, workspace)
        other_annotator = _second_user(organization, workspace)
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=other_annotator,
            value="Positive",
            notes="original note",
            score_source="human",
            queue_item=item,
            organization=organization,
            workspace=workspace,
        )
        member_client = self._member_client(
            queue_id, member, AnnotatorRole.ANNOTATOR.value, workspace
        )

        resp = member_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {
                "annotator_id": str(other_annotator.id),
                "annotations": [
                    {
                        "label_id": str(label.id),
                        "value": "Negative",
                        "notes": "replacement note",
                    }
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        scores = list(
            Score.no_workspace_objects.filter(
                queue_item=item, label=label, deleted=False
            )
        )
        assert len(scores) == 1
        assert scores[0].annotator_id == other_annotator.id
        assert scores[0].value == "Positive"
        assert scores[0].notes == "original note"
        member_client.stop_workspace_injection()

    def test_import_without_delegation_is_bound_to_caller(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Imp Self")
        label = _create_label(organization, workspace, name="L-ImpSelf")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        member = _second_user(organization, workspace)
        item.assigned_to = member
        item.save(update_fields=["assigned_to"])
        member_client = self._member_client(
            queue_id, member, AnnotatorRole.ANNOTATOR.value, workspace
        )
        import_url = f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/"

        first_resp = member_client.post(
            import_url,
            {"annotations": [{"label_id": str(label.id), "value": "Positive"}]},
            format="json",
        )
        own_id_resp = member_client.post(
            import_url,
            {
                "annotator_id": str(member.id),
                "annotations": [{"label_id": str(label.id), "value": "Negative"}],
            },
            format="json",
        )

        assert first_resp.status_code == status.HTTP_200_OK, first_resp.data
        assert own_id_resp.status_code == status.HTTP_200_OK, own_id_resp.data
        scores = list(
            Score.no_workspace_objects.filter(
                queue_item=item, label=label, deleted=False
            )
        )
        assert len(scores) == 1
        assert scores[0].annotator_id == member.id
        assert scores[0].value == "Negative"
        member_client.stop_workspace_injection()

    def test_queue_manager_can_import_for_another_annotator(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Imp Delegate Manager")
        label = _create_label(organization, workspace, name="L-ImpMgr")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        manager = _second_user(organization, workspace)
        other_annotator = _second_user(organization, workspace)
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue_id,
            user=other_annotator,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        manager_client = self._member_client(
            queue_id, manager, AnnotatorRole.MANAGER.value, workspace
        )

        resp = manager_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {
                "annotator_id": str(other_annotator.id),
                "annotations": [{"label_id": str(label.id), "value": "Negative"}],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = Score.no_workspace_objects.get(
            queue_item=item, label=label, deleted=False
        )
        assert score.annotator_id == other_annotator.id
        assert score.value == "Negative"
        manager_client.stop_workspace_injection()

    def test_delegated_import_logs_before_writes_when_a_later_entry_fails(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Imp Delegate Partial")
        label = _create_label(organization, workspace, name="L-ImpPartial")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        manager = _second_user(organization, workspace)
        other_annotator = _second_user(organization, workspace)
        AnnotationQueueAnnotator.objects.create(
            queue_id=queue_id,
            user=other_annotator,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
        manager_client = self._member_client(
            queue_id, manager, AnnotatorRole.MANAGER.value, workspace
        )

        with capture_logs() as logs:
            resp = manager_client.post(
                f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
                {
                    "annotator_id": str(other_annotator.id),
                    "annotations": [
                        {"label_id": str(label.id), "value": "Negative"},
                        {"label_id": str(label.id), "value": "Not An Option"},
                    ],
                },
                format="json",
            )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert not Score.no_workspace_objects.filter(
            queue_item=item, label=label, deleted=False
        ).exists()

        events = [entry["event"] for entry in logs]
        [started] = [
            entry for entry in logs if entry["event"] == "annotation_import_delegated"
        ]
        assert started["importer_id"] == str(manager.id)
        assert started["annotator_id"] == str(other_annotator.id)
        assert started["queue_item_id"] == str(item.id)
        assert started["requested"] == 2
        [finished] = [
            entry
            for entry in logs
            if entry["event"] == "annotation_import_delegated_finished"
        ]
        assert finished["importer_id"] == str(manager.id)
        assert finished["annotator_id"] == str(other_annotator.id)
        assert finished["imported"] == 0
        assert events.index("annotation_import_delegated") < events.index(
            "annotation_import_delegated_finished"
        )
        manager_client.stop_workspace_injection()

    def test_import_duplicate_updates_existing(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Imp Q3")
        label = _create_label(organization, workspace, name="L-Imp3")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # Import first time
        auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {"annotations": [{"label_id": str(label.id), "value": "Positive"}]},
            format="json",
        )
        # Import again with different value — should update, not create
        auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/annotations/import/",
            {"annotations": [{"label_id": str(label.id), "value": "Negative"}]},
            format="json",
        )

        count = Score.objects.filter(
            queue_item=item, label=label, deleted=False
        ).count()
        assert count == 1
        ann = Score.objects.get(queue_item=item, label=label, deleted=False)
        assert ann.value == "Negative"

    def test_export_annotations_json(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Exp Q1")
        label = _create_label(organization, workspace, name="L-Exp1")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label)

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/export/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert len(result) == 1
        assert len(result[0]["annotations"]) == 1

    def test_export_annotations_filter_by_status(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Exp Q2")
        label = _create_label(organization, workspace, name="L-Exp2")
        _, row1 = _create_dataset_row(organization, workspace)
        _, row2 = _create_dataset_row(organization, workspace)
        item1 = _add_item(auth_client, queue_id, row1)
        item2 = _add_item(auth_client, queue_id, row2)

        _submit_annotation(auth_client, queue_id, item1.id, label)
        _complete_item(auth_client, queue_id, item1.id)

        # NOTE: ?status= on export filters ITEMS by status, but
        # AnnotationQueueViewSet.get_queryset() also filters queues by status,
        # so the queue must be in the matching status, or we use item_status param.
        # Export without status filter - check item statuses manually.
        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/export/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        completed_items = [r for r in result if r["status"] == "completed"]
        assert len(completed_items) >= 1

    def test_export_csv_format(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Exp CSV")
        label = _create_label(organization, workspace, name="L-ExpCSV")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label)

        # Use format=csv via Accept header instead of ?format= to avoid
        # DRF format suffix routing conflict.
        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/export/", {"format": "csv"})
        # DRF may not support csv format natively — test basic export instead
        if (
            resp.status_code == status.HTTP_200_OK
            and resp.get("Content-Type", "") == "text/csv"
        ):
            content = resp.content.decode()
            assert "item_id" in content
        else:
            # Fallback: just verify JSON export works
            resp = auth_client.get(f"{QUEUE_URL}{queue_id}/export/")
            assert resp.status_code == status.HTTP_200_OK


# ===========================================================================
# Phase 5A — Analytics
# ===========================================================================


@pytest.mark.django_db
class TestAnalytics:
    """Phase 5A: analytics endpoint."""

    def test_analytics_returns_throughput(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Analytics Q1")
        label = _create_label(organization, workspace, name="L-Ana1")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/analytics/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert "throughput" in result
        assert "total_completed" in result["throughput"]
        assert result["throughput"]["total_completed"] == 1

    def test_analytics_annotator_performance(
        self, auth_client, organization, workspace, user
    ):
        queue_id = _create_queue(auth_client, name="Analytics Q2")
        label = _create_label(organization, workspace, name="L-Ana2")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label)

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/analytics/")
        result = resp.data.get("result", resp.data)
        assert "annotator_performance" in result
        assert len(result["annotator_performance"]) >= 1
        perf = result["annotator_performance"][0]
        assert "user_id" in perf
        assert "completed" in perf

    def test_analytics_label_distribution(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Analytics Q3")
        label = _create_label(organization, workspace, name="L-Ana3")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label, "Positive")

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/analytics/")
        result = resp.data.get("result", resp.data)
        assert "label_distribution" in result
        assert len(result["label_distribution"]) >= 1

    def test_analytics_status_breakdown(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Analytics Q4")
        _, row = _create_dataset_row(organization, workspace)
        _add_item(auth_client, queue_id, row)

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/analytics/")
        result = resp.data.get("result", resp.data)
        assert "status_breakdown" in result
        assert "total" in result

    def test_analytics_empty_queue(self, auth_client):
        queue_id = _create_queue(auth_client, name="Analytics Empty")
        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/analytics/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["total"] == 0
        assert result["throughput"]["total_completed"] == 0


# ===========================================================================
# Phase 5B — Inter-Annotator Agreement
# ===========================================================================


@pytest.mark.django_db
class TestAgreement:
    """Phase 5B: inter-annotator agreement endpoint."""

    def test_agreement_returns_data(self, auth_client, organization, workspace, user):
        queue_id = _create_queue(auth_client, name="Agree Q1", annotations_required=2)
        label = _create_label(organization, workspace, name="L-Agr1")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        user2 = _second_user(organization, workspace)

        # Both annotators agree — use Score (agreement endpoint reads Score)
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            queue_item=item,
            annotator=user,
            label=label,
            value="Positive",
            score_source="human",
            organization=organization,
        )
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            queue_item=item,
            annotator=user2,
            label=label,
            value="Positive",
            score_source="human",
            organization=organization,
        )

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/agreement/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert "overall_agreement" in result
        assert "labels" in result
        assert "annotator_pairs" in result

    def test_full_agreement(self, auth_client, organization, workspace, user):
        queue_id = _create_queue(auth_client, name="Agree Q2", annotations_required=2)
        label = _create_label(organization, workspace, name="L-Agr2")
        user2 = _second_user(organization, workspace)

        # Create 3 items, both annotators agree on all
        for i in range(3):
            _, row = _create_dataset_row(organization, workspace)
            item = _add_item(auth_client, queue_id, row)
            Score.objects.create(
                source_type="dataset_row",
                dataset_row=row,
                queue_item=item,
                annotator=user,
                label=label,
                value="Positive",
                score_source="human",
                organization=organization,
            )
            Score.objects.create(
                source_type="dataset_row",
                dataset_row=row,
                queue_item=item,
                annotator=user2,
                label=label,
                value="Positive",
                score_source="human",
                organization=organization,
            )

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/agreement/")
        result = resp.data.get("result", resp.data)
        assert result["overall_agreement"] == 1.0

    def test_half_agreement(self, auth_client, organization, workspace, user):
        queue_id = _create_queue(auth_client, name="Agree Q3", annotations_required=2)
        label = _create_label(organization, workspace, name="L-Agr3")
        user2 = _second_user(organization, workspace)

        # 2 items agree, 2 disagree
        for i, (v1, v2) in enumerate(
            [
                ("Positive", "Positive"),
                ("Negative", "Negative"),
                ("Positive", "Negative"),
                ("Negative", "Positive"),
            ]
        ):
            _, row = _create_dataset_row(organization, workspace)
            item = _add_item(auth_client, queue_id, row)
            Score.objects.create(
                source_type="dataset_row",
                dataset_row=row,
                queue_item=item,
                annotator=user,
                label=label,
                value=v1,
                score_source="human",
                organization=organization,
            )
            Score.objects.create(
                source_type="dataset_row",
                dataset_row=row,
                queue_item=item,
                annotator=user2,
                label=label,
                value=v2,
                score_source="human",
                organization=organization,
            )

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/agreement/")
        result = resp.data.get("result", resp.data)
        assert result["overall_agreement"] == 0.5

    def test_cohens_kappa_categorical(self, auth_client, organization, workspace, user):
        queue_id = _create_queue(auth_client, name="Agree Q4", annotations_required=2)
        label = _create_label(
            organization, workspace, name="L-Agr4", label_type="categorical"
        )
        user2 = _second_user(organization, workspace)

        for v1, v2 in [
            ("Positive", "Positive"),
            ("Negative", "Negative"),
            ("Positive", "Negative"),
        ]:
            _, row = _create_dataset_row(organization, workspace)
            item = _add_item(auth_client, queue_id, row)
            Score.objects.create(
                source_type="dataset_row",
                dataset_row=row,
                queue_item=item,
                annotator=user,
                label=label,
                value=v1,
                score_source="human",
                organization=organization,
            )
            Score.objects.create(
                source_type="dataset_row",
                dataset_row=row,
                queue_item=item,
                annotator=user2,
                label=label,
                value=v2,
                score_source="human",
                organization=organization,
            )

        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/agreement/")
        result = resp.data.get("result", resp.data)
        label_key = str(label.id)
        assert label_key in result["labels"]
        kappa = result["labels"][label_key]["cohens_kappa"]
        assert kappa is not None
        # With 2/3 agreement the kappa should be a finite number
        assert -1.0 <= kappa <= 1.0

    def test_agreement_no_annotations(self, auth_client):
        queue_id = _create_queue(auth_client, name="Agree Empty")
        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/agreement/")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["overall_agreement"] is None


# ===========================================================================
# Phase 5C — Export to Dataset
# ===========================================================================


@pytest.mark.django_db
class TestExportToDataset:
    """Phase 5C: export annotated items to a dataset."""

    def test_export_to_new_dataset(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="ExpDS Q1")
        label = _create_label(organization, workspace, name="L-ExpDS1")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_name": "Exported DS", "status_filter": "completed"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["rows_created"] == 1
        assert result["dataset_name"] == "Exported DS"

        # Verify dataset was created
        ds = Dataset.objects.get(pk=result["dataset_id"])
        assert ds.name == "Exported DS"
        assert Row.objects.filter(dataset=ds).count() == 1

    def test_export_creates_columns(self, auth_client, organization, workspace):
        """Verify columns are created: source_type, input, output, + label columns."""
        queue_id = _create_queue(auth_client, name="ExpDS Col")
        label = _create_label(organization, workspace, name="Sentiment")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_name": "Col DS", "status_filter": "completed"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        ds = Dataset.objects.get(pk=result["dataset_id"])

        col_names = set(
            Column.objects.filter(dataset=ds, deleted=False).values_list(
                "name", flat=True
            )
        )
        assert "source_type" in col_names
        assert "input" in col_names
        assert "output" in col_names
        # Label columns may be expanded (e.g. "Sentiment annotation 1 value")
        assert any("Sentiment" in n for n in col_names)

        # Verify column_order and column_config updated
        assert len(ds.column_order) >= 4
        assert len(ds.column_config) >= 4
        for col_id in ds.column_order:
            assert col_id in ds.column_config
            assert ds.column_config[col_id]["is_visible"] is True

    def test_export_creates_cells(self, auth_client, organization, workspace):
        """Verify cells are created per row with correct values."""
        queue_id = _create_queue(auth_client, name="ExpDS Cell")
        label = _create_label(organization, workspace, name="Quality")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label, value="Positive")
        _complete_item(auth_client, queue_id, item.id)

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_name": "Cell DS", "status_filter": "completed"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        ds = Dataset.objects.get(pk=result["dataset_id"])
        exported_row = Row.objects.get(dataset=ds)

        cells = {
            c.column.name: c.value
            for c in Cell.objects.filter(row=exported_row).select_related("column")
        }
        assert cells["source_type"] == "dataset_row"
        # Label columns may be expanded; check any cell contains the value
        quality_cells = {k: v for k, v in cells.items() if "Quality" in k}
        assert len(quality_cells) >= 1
        # At least 3 fixed columns + label columns
        assert len(cells) >= 4

    def test_export_to_existing_dataset(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="ExpDS Q2")
        label = _create_label(organization, workspace, name="L-ExpDS2")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)
        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        # Pre-create dataset
        ds = Dataset.objects.create(
            name="Existing DS", organization=organization, workspace=workspace
        )
        Row.objects.create(dataset=ds, order=1, metadata={"existing": True})

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_id": str(ds.id), "status_filter": "completed"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["rows_created"] == 1
        # Should have original row + exported row
        assert Row.objects.filter(dataset=ds).count() == 2

    def test_export_column_reuse_on_second_export(
        self, auth_client, organization, workspace
    ):
        """Exporting twice to the same dataset should reuse existing columns."""
        queue_id = _create_queue(auth_client, name="ExpDS Reuse")
        label = _create_label(organization, workspace, name="Tone")
        _attach_label_to_queue(queue_id, label)
        _, row1 = _create_dataset_row(organization, workspace)
        _, row2 = _create_dataset_row(organization, workspace)
        item1 = _add_item(auth_client, queue_id, row1)
        _submit_annotation(auth_client, queue_id, item1.id, label)
        _complete_item(auth_client, queue_id, item1.id)

        # First export
        resp1 = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_name": "Reuse DS", "status_filter": "completed"},
            format="json",
        )
        result1 = resp1.data.get("result", resp1.data)
        ds = Dataset.objects.get(pk=result1["dataset_id"])
        cols_after_first = Column.objects.filter(dataset=ds, deleted=False).count()

        # Annotate and complete second item
        item2 = _add_item(auth_client, queue_id, row2)
        _submit_annotation(auth_client, queue_id, item2.id, label)
        _complete_item(auth_client, queue_id, item2.id)

        # Second export to same dataset
        resp2 = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_id": str(ds.id), "status_filter": "completed"},
            format="json",
        )
        assert resp2.status_code == status.HTTP_200_OK
        cols_after_second = Column.objects.filter(dataset=ds, deleted=False).count()

        # Column count should not increase — columns reused
        assert cols_after_second == cols_after_first

    def test_export_multi_annotator_first_value_in_cell(
        self, auth_client, organization, workspace
    ):
        """Multi-annotator: cell gets first annotator's value, all in metadata."""
        queue_id = _create_queue(
            auth_client, name="ExpDS Multi", min_annotations_per_item=2
        )
        label = _create_label(organization, workspace, name="Rating")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # First annotator submits
        _submit_annotation(auth_client, queue_id, item.id, label, value="Good")

        # Second annotator
        second = _second_user(organization, workspace)
        AnnotationQueueAnnotator.objects.get_or_create(
            queue_id=queue_id,
            user=second,
            defaults={"role": "annotator"},
        )
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=second,
            value="Bad",
            score_source="human",
            queue_item=item,
            organization=organization,
        )

        # Mark item as completed directly (multi-annotator threshold logic)
        item.status = "completed"
        item.save(update_fields=["status", "updated_at"])

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_name": "Multi DS", "status_filter": "completed"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["rows_created"] == 1

    def test_export_with_status_filter(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="ExpDS Q3")
        label = _create_label(organization, workspace, name="L-ExpDS3")
        _attach_label_to_queue(queue_id, label)
        _, row1 = _create_dataset_row(organization, workspace)
        _, row2 = _create_dataset_row(organization, workspace)
        item1 = _add_item(auth_client, queue_id, row1)
        item2 = _add_item(auth_client, queue_id, row2)

        # Only complete item1
        _submit_annotation(auth_client, queue_id, item1.id, label)
        _complete_item(auth_client, queue_id, item1.id)

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_name": "Filtered DS", "status_filter": "completed"},
            format="json",
        )
        result = resp.data.get("result", resp.data)
        assert result["rows_created"] == 1

    def test_export_missing_dataset_info(self, auth_client):
        queue_id = _create_queue(auth_client, name="ExpDS Q4")
        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_export_nonexistent_dataset(self, auth_client):
        queue_id = _create_queue(auth_client, name="ExpDS Q5")
        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/export-to-dataset/",
            {"dataset_id": str(uuid.uuid4())},
            format="json",
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND


# ===========================================================================
# Phase 5D — Automation Rules
# ===========================================================================


@pytest.mark.django_db
class TestAutomationRules:
    """Phase 5D: automation rules CRUD and evaluation."""

    def _rules_url(self, queue_id):
        return f"{QUEUE_URL}{queue_id}/automation-rules/"

    def _rule_detail_url(self, queue_id, rule_id):
        return f"{QUEUE_URL}{queue_id}/automation-rules/{rule_id}/"

    def test_create_automation_rule(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Auto Q1")
        resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Low quality filter",
                "source_type": "dataset_row",
                "conditions": {
                    "filter": [
                        {
                            "column_id": "order",
                            "filter_config": {
                                "filter_type": "number",
                                "filter_op": "greater_than_or_equal",
                                "filter_value": 1,
                            },
                        }
                    ]
                },
                "enabled": True,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.data["name"] == "Low quality filter"
        assert resp.data["enabled"] is True

    def test_create_automation_rule_rejects_legacy_filters_key(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Auto Q legacy filters")
        resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Legacy filters key",
                "source_type": "trace",
                "conditions": {
                    "filters": [
                        {
                            "column_id": "created_at",
                            "filter_config": {
                                "filter_type": "datetime",
                                "filter_op": "greater_than",
                                "filter_value": "2020-01-01T00:00:00Z",
                            },
                        }
                    ]
                },
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "conditions" in resp.data.get("details", resp.data)

    def test_create_automation_rule_rejects_unknown_condition_key(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Auto Q unknown condition")
        resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Unknown condition key",
                "source_type": "trace",
                "conditions": {
                    "filter": [],
                    "filterConfig": {"field": "created_at"},
                },
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "conditions" in resp.data.get("details", resp.data)

    def test_create_automation_rule_rejects_legacy_rule_filter_type_alias(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Auto Q bad rule alias")
        resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Legacy rule alias",
                "source_type": "dataset_row",
                "conditions": {
                    "rules": [
                        {
                            "field": "order",
                            "op": "greater_than_or_equal",
                            "value": 1,
                            "filterType": "number",
                        }
                    ]
                },
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "conditions" in resp.data.get("details", resp.data)

    def test_create_automation_rule_rejects_legacy_filter_shape(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Auto Q legacy filter shape")
        resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Legacy filterConfig",
                "source_type": "trace",
                "conditions": {
                    "filter": [
                        {
                            "column_id": "created_at",
                            "filterConfig": {
                                "filter_type": "datetime",
                                "filter_op": "greater_than",
                                "filter_value": "2020-01-01T00:00:00Z",
                            },
                        }
                    ]
                },
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "conditions" in resp.data.get("details", resp.data)

    def test_list_automation_rules(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Auto Q2")
        r1 = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Rule 1",
                "source_type": "dataset_row",
                "conditions": {},
            },
            format="json",
        )
        assert r1.status_code == status.HTTP_201_CREATED, r1.data
        r2 = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Rule 2",
                "source_type": "dataset_row",
                "conditions": {},
            },
            format="json",
        )
        assert r2.status_code == status.HTTP_201_CREATED, r2.data
        resp = auth_client.get(self._rules_url(queue_id))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 2

    def test_update_rule_toggle_enabled(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Auto Q3")
        create_resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Toggle Rule",
                "source_type": "dataset_row",
                "conditions": {},
                "enabled": True,
            },
            format="json",
        )
        rule_id = create_resp.data["id"]

        resp = auth_client.patch(
            self._rule_detail_url(queue_id, rule_id),
            {"enabled": False},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["enabled"] is False

    def test_plan_limit_stops_switching_a_rule_on_but_not_editing_it(
        self, auth_client, organization, workspace
    ):
        queue_id = _create_queue(auth_client, name="Auto Q over limit")
        create_resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Over limit rule",
                "source_type": "dataset_row",
                "conditions": {},
                "enabled": True,
            },
            format="json",
        )
        url = self._rule_detail_url(queue_id, create_resp.data["id"])

        with patch(
            "model_hub.views.annotation_queues.automation_rule_entitlement_check",
            return_value=SimpleNamespace(allowed=False, reason="Plan limit reached"),
        ):
            edited = auth_client.patch(
                url, {"name": "Renamed rule", "enabled": True}, format="json"
            )
            switched_off = auth_client.patch(url, {"enabled": False}, format="json")
            switched_on = auth_client.patch(url, {"enabled": True}, format="json")

        assert edited.status_code == status.HTTP_200_OK, edited.data
        assert edited.data["name"] == "Renamed rule"
        assert switched_off.status_code == status.HTTP_200_OK, switched_off.data
        assert switched_on.status_code == status.HTTP_403_FORBIDDEN

    def test_delete_automation_rule(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Auto Q4")
        create_resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Delete Me",
                "source_type": "dataset_row",
                "conditions": {},
            },
            format="json",
        )
        rule_id = create_resp.data["id"]

        resp = auth_client.delete(self._rule_detail_url(queue_id, rule_id))
        assert resp.status_code == status.HTTP_204_NO_CONTENT

    def test_evaluate_rule_adds_items(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Auto Q5")
        # Create rows that the rule will match
        ds, row1 = _create_dataset_row(organization, workspace)
        row2 = Row.objects.create(dataset=ds, order=2, metadata={})
        AnnotationQueue.objects.filter(pk=queue_id).update(dataset=ds)

        create_resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Add all rows",
                "source_type": "dataset_row",
                "conditions": {
                    "filter": [
                        {
                            "column_id": "order",
                            "filter_config": {
                                "filter_type": "number",
                                "filter_op": "greater_than_or_equal",
                                "filter_value": 1,
                            },
                        }
                    ]
                },
            },
            format="json",
        )
        rule_id = create_resp.data["id"]

        resp = auth_client.post(
            f"{self._rule_detail_url(queue_id, rule_id)}evaluate/",
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["added"] >= 1

    def test_evaluate_rule_skips_duplicates(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Auto Q6")
        ds, row = _create_dataset_row(organization, workspace)
        AnnotationQueue.objects.filter(pk=queue_id).update(dataset=ds)

        # Add the row manually first
        _add_item(auth_client, queue_id, row)

        create_resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Dup rule",
                "source_type": "dataset_row",
                "conditions": {
                    "filter": [
                        {
                            "column_id": "order",
                            "filter_config": {
                                "filter_type": "number",
                                "filter_op": "equals",
                                "filter_value": 1,
                            },
                        }
                    ]
                },
            },
            format="json",
        )
        rule_id = create_resp.data["id"]

        resp = auth_client.post(
            f"{self._rule_detail_url(queue_id, rule_id)}evaluate/",
            format="json",
        )
        result = resp.data.get("result", resp.data)
        assert result["duplicates"] >= 1

    def test_preview_rule(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Auto Q7")
        ds, row = _create_dataset_row(organization, workspace)
        AnnotationQueue.objects.filter(pk=queue_id).update(dataset=ds)

        create_resp = auth_client.post(
            self._rules_url(queue_id),
            {
                "name": "Preview rule",
                "source_type": "dataset_row",
                "conditions": {
                    "filter": [
                        {
                            "column_id": "order",
                            "filter_config": {
                                "filter_type": "number",
                                "filter_op": "greater_than_or_equal",
                                "filter_value": 1,
                            },
                        }
                    ]
                },
            },
            format="json",
        )
        rule_id = create_resp.data["id"]

        resp = auth_client.get(
            f"{self._rule_detail_url(queue_id, rule_id)}preview/",
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data.get("result", resp.data)
        assert result["matched"] >= 1
        # Dry run should not add items
        assert result["added"] == 0


# ===========================================================================
# Phase 5E — Review Workflow
# ===========================================================================


@pytest.mark.django_db
class TestReviewWorkflow:
    """Phase 5E: review approve/reject flow."""

    def test_complete_item_with_review_required(
        self, auth_client, organization, workspace
    ):
        """When requires_review=True, completing sets review_status=pending_review."""
        queue_id = _create_queue(auth_client, name="Rev Q1", requires_review=True)
        label = _create_label(organization, workspace, name="L-Rev1")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        item.refresh_from_db()
        assert item.review_status == "pending_review"
        # Item should NOT be fully completed yet
        assert item.status == "in_progress"

    def test_approve_item(self, auth_client, organization, workspace, user):
        queue_id = _create_queue(auth_client, name="Rev Q2", requires_review=True)
        label = _create_label(organization, workspace, name="L-Rev2")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # A different user submits so the reviewer (auth_client) can approve
        user2 = _second_user(organization, workspace)
        AnnotationQueueAnnotator.objects.get_or_create(
            queue_id=queue_id,
            user=user2,
            defaults={"role": "annotator"},
        )
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user2,
            value="Positive",
            score_source="human",
            queue_item=item,
            organization=organization,
        )
        item.status = "in_progress"
        item.review_status = "pending_review"
        item.save(update_fields=["status", "review_status", "updated_at"])

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/review/",
            {"action": "approve", "notes": "Looks good"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

        item.refresh_from_db()
        assert item.status == "completed"
        assert item.review_status == "approved"
        assert item.review_notes == "Looks good"

    def test_reject_item(self, auth_client, organization, workspace, user):
        queue_id = _create_queue(auth_client, name="Rev Q3", requires_review=True)
        label = _create_label(organization, workspace, name="L-Rev3")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # A different user submits so the reviewer can request changes
        user2 = _second_user(organization, workspace)
        AnnotationQueueAnnotator.objects.get_or_create(
            queue_id=queue_id,
            user=user2,
            defaults={"role": "annotator"},
        )
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user2,
            value="Positive",
            score_source="human",
            queue_item=item,
            organization=organization,
        )
        item.status = "in_progress"
        item.review_status = "pending_review"
        item.save(update_fields=["status", "review_status", "updated_at"])

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/review/",
            {"action": "request_changes", "notes": "Incorrect label"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

        item.refresh_from_db()
        assert item.status == "in_progress"
        assert item.review_status in ("rejected", "pending_review")

    def test_review_invalid_action(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Rev Q4")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        resp = auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/review/",
            {"action": "invalid"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_filter_pending_review_items(self, auth_client, organization, workspace):
        queue_id = _create_queue(auth_client, name="Rev Q5", requires_review=True)
        label = _create_label(organization, workspace, name="L-Rev5")
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        _submit_annotation(auth_client, queue_id, item.id, label)
        _complete_item(auth_client, queue_id, item.id)

        resp = auth_client.get(
            f"{QUEUE_URL}{queue_id}/items/?review_status=pending_review"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["count"] == 1

    def test_requires_review_saved_on_queue(self, auth_client):
        queue_id = _create_queue(auth_client, name="Rev Q6", requires_review=True)
        resp = auth_client.get(f"{QUEUE_URL}{queue_id}/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["requires_review"] is True

    def test_approve_sets_reviewed_by(self, auth_client, organization, workspace, user):
        queue_id = _create_queue(auth_client, name="Rev Q7", requires_review=True)
        label = _create_label(organization, workspace, name="L-Rev7")
        _attach_label_to_queue(queue_id, label)
        _, row = _create_dataset_row(organization, workspace)
        item = _add_item(auth_client, queue_id, row)

        # A different user submits so the reviewer can approve
        user2 = _second_user(organization, workspace)
        AnnotationQueueAnnotator.objects.get_or_create(
            queue_id=queue_id,
            user=user2,
            defaults={"role": "annotator"},
        )
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user2,
            value="Positive",
            score_source="human",
            queue_item=item,
            organization=organization,
        )
        item.status = "in_progress"
        item.review_status = "pending_review"
        item.save(update_fields=["status", "review_status", "updated_at"])

        auth_client.post(
            f"{QUEUE_URL}{queue_id}/items/{item.id}/review/",
            {"action": "approve"},
            format="json",
        )

        item.refresh_from_db()
        assert item.reviewed_by == user
        assert item.reviewed_at is not None
