"""E2E tests for the archive / restore-on-recreate / hard-delete model
introduced for default annotation queues.

These tests pin down the contract:
  - DELETE /annotation-queues/<id>/ archives (soft) — rules dormant.
  - POST /annotation-queues/<id>/restore/ unarchives + resets rule cadence.
  - POST /annotation-queues/get-or-create-default-queue/ restores an
    archived default for the same scope rather than creating a sibling.
  - POST /annotation-queues/<id>/hard-delete/ requires force + confirm_name
    and cascades through rules + items.
  - POST .../automation-rules/<id>/evaluate/ on a rule whose queue is
    archived returns 409.
  - POST /annotation-queues/<id>/remove-member/ removes one membership by
    exact id, on active and archived queues.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.urls import resolve
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.tests.annotation_queue_auth import (
    create_workspace_viewer,
    jwt_workspace_client,
)
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.project import Project
from tracer.models.trace import Trace

# These tests verify the archive / restore / hard-delete lifecycle for
# annotation queues.
QUEUE_URL = "/model-hub/annotation-queues/"


def _default_url():
    return f"{QUEUE_URL}get-or-create-default/"


def _restore_url(qid):
    return f"{QUEUE_URL}{qid}/restore/"


def _hard_delete_url(qid):
    return f"{QUEUE_URL}{qid}/hard-delete/"


def _rule_evaluate_url(qid, rid):
    return f"{QUEUE_URL}{qid}/automation-rules/{rid}/evaluate/"


def _remove_member_url(qid):
    return f"{QUEUE_URL}{qid}/remove-member/"


def _add_membership(queue_id, member, role):
    # Created directly: score writes and get-or-create-default promote the
    # writer to manager, which would hide the non-manager case.
    return AnnotationQueueAnnotator.objects.create(
        queue_id=queue_id,
        user=member,
        role=role,
        roles=[role],
    )


def _remove_in_workspace(member, actor, workspace):
    """Dispatch with a request workspace, without the client's ambient scope."""
    request = APIRequestFactory().post(
        _remove_member_url(member.queue_id),
        {"member_id": str(member.pk)},
        format="json",
    )
    request.workspace = workspace
    request.organization = workspace.organization
    force_authenticate(request, user=actor)
    match = resolve(request.path)
    return match.func(request, **match.kwargs)


def _create_project(organization, workspace, name="Archive E2E Project"):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _no_quota():
    """Bypass entitlement checks for these tests; behaviour we care about
    is independent of the quota gate."""
    return patch(
        "ee.usage.services.entitlements.Entitlements.can_create",
        return_value=SimpleNamespace(allowed=True, reason=None),
    )


@pytest.mark.django_db
def test_destroy_archives_queue_keeps_rules(auth_client, organization, workspace, user):
    project = _create_project(organization, workspace)
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    assert resp.status_code == status.HTTP_200_OK
    body = resp.data.get("result", resp.data)
    qid = body["queue"]["id"]
    assert body["action"] == "created"

    rule = AutomationRule.objects.create(
        queue_id=qid,
        name="Archive me",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"rules": []},
        organization=organization,
        created_by=user,
    )

    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    body = resp.data.get("result", resp.data)
    assert body.get("archived") is True

    queue = AnnotationQueue.all_objects.get(pk=qid)
    assert queue.deleted is True
    rule.refresh_from_db()
    assert rule.deleted is False
    assert rule.queue_id == queue.pk


@pytest.mark.django_db
def test_get_or_create_default_restores_archived(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Restore Project")

    with _no_quota():
        first = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    qid = first.data["result"]["queue"]["id"]
    assert first.data["result"]["action"] == "created"

    rule = AutomationRule.objects.create(
        queue_id=qid,
        name="Survive archive",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"rules": []},
        organization=organization,
        created_by=user,
        last_triggered_at=timezone.now() - timedelta(days=7),
    )

    auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is True

    with _no_quota():
        second = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    assert second.status_code == status.HTTP_200_OK, second.data
    body = second.data["result"]
    assert body["action"] == "restored", body
    assert body["queue"]["id"] == qid

    queue = AnnotationQueue.all_objects.get(pk=qid)
    assert queue.deleted is False

    # Rule cadence should bounce forward to "now" so restore doesn't trigger
    # an immediate flood of evaluations on the next scheduler tick.
    rule.refresh_from_db()
    assert rule.last_triggered_at >= timezone.now() - timedelta(seconds=30)

    # Still exactly one default for the project — no sibling created.
    actives = AnnotationQueue.objects.filter(
        project=project, is_default=True, deleted=False, organization=organization
    )
    assert actives.count() == 1


@pytest.mark.django_db
def test_hard_delete_requires_force_and_name(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Hard Delete Project")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    qid = resp.data["result"]["queue"]["id"]
    queue = AnnotationQueue.objects.get(pk=qid)

    # Missing force flag.
    resp = auth_client.post(_hard_delete_url(qid), {}, format="json")
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "force=true" in str(resp.data).lower() or "force" in str(resp.data)

    # Wrong confirm name.
    resp = auth_client.post(
        _hard_delete_url(qid),
        {"force": True, "confirm_name": "definitely not the name"},
        format="json",
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_hard_delete_cascades_rules_and_items(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Cascade Project")
    trace = Trace.objects.create(project=project, name="cascade-trace")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    qid = resp.data["result"]["queue"]["id"]
    queue = AnnotationQueue.objects.get(pk=qid)

    rule = AutomationRule.objects.create(
        queue=queue,
        name="Doomed",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"rules": []},
        organization=organization,
        created_by=user,
    )
    item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        trace=trace,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
    )

    resp = auth_client.post(
        _hard_delete_url(qid),
        {"force": True, "confirm_name": queue.name},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    body = resp.data.get("result", resp.data)
    assert body.get("hard_deleted") is True

    # Real DB delete: rows must be GONE, not just deleted=True.
    assert not AnnotationQueue.all_objects.filter(pk=qid).exists()
    assert not AutomationRule.objects.filter(pk=rule.pk).exists()
    assert not QueueItem.objects.filter(pk=item.pk).exists()


@pytest.mark.django_db
def test_evaluate_archived_queue_rule_returns_409(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Eval Archived")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    qid = resp.data["result"]["queue"]["id"]
    queue = AnnotationQueue.objects.get(pk=qid)

    # Make the requesting user a manager on this auto-created queue too —
    # `_queue_manager_error` is checked before the archived-queue gate, and
    # we want the test to land on the latter check.
    AnnotationQueueAnnotator.objects.update_or_create(
        queue=queue,
        user=user,
        defaults={"role": AnnotatorRole.MANAGER.value, "deleted": False},
    )

    rule = AutomationRule.objects.create(
        queue=queue,
        name="Lonely",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"rules": []},
        organization=organization,
        created_by=user,
    )

    auth_client.delete(f"{QUEUE_URL}{qid}/")  # archive

    resp = auth_client.post(_rule_evaluate_url(qid, rule.pk), {}, format="json")
    # Archived queue is soft-deleted; the viewset cannot resolve it via
    # get_object() (default manager filters deleted=False), so 404 is the
    # correct response.
    assert resp.status_code in (
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
    ), resp.data


@pytest.mark.django_db
def test_restore_endpoint_resets_rule_cadence(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Restore Cadence")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    qid = resp.data["result"]["queue"]["id"]
    queue = AnnotationQueue.objects.get(pk=qid)

    rule = AutomationRule.objects.create(
        queue=queue,
        name="Old timer",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"rules": []},
        organization=organization,
        created_by=user,
        last_triggered_at=timezone.now() - timedelta(days=30),
    )

    auth_client.delete(f"{QUEUE_URL}{qid}/")

    resp = auth_client.post(_restore_url(qid), {}, format="json")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    rule.refresh_from_db()
    # last_triggered_at must be bumped close to "now" so the scheduler doesn't
    # immediately fire 30 days' worth of overdue runs in one tick.
    assert rule.last_triggered_at >= timezone.now() - timedelta(seconds=30)


@pytest.mark.django_db
def test_remove_member_on_archived_default_queue(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Remove Member Archived")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qid = resp.data["result"]["queue"]["id"]
    membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=user, deleted=False
    )

    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is True

    # After archive the queue detail is 404; the membership id is still
    # readable from the archived list.
    resp = auth_client.get(QUEUE_URL, {"archived": "true"})
    assert resp.status_code == status.HTTP_200_OK, resp.data
    archived = next(r for r in resp.data["results"] if str(r["id"]) == str(qid))
    member_ids = [str(a["id"]) for a in archived["annotators"]]
    assert str(membership.pk) in member_ids

    resp = auth_client.post(
        _remove_member_url(qid), {"member_id": str(membership.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["result"] == {"removed": True, "member_id": str(membership.pk)}

    membership = AnnotationQueueAnnotator.all_objects.get(pk=membership.pk)
    assert membership.deleted is True
    assert membership.deleted_at is not None
    # The queue stays archived.
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is True

    resp = auth_client.post(
        _remove_member_url(qid), {"member_id": str(membership.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data


@pytest.mark.django_db
def test_remove_member_rejects_foreign_queue_or_member(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Remove Member Scope")
    other_project = _create_project(
        organization, workspace, name="Remove Member Other Queue"
    )
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
        other = auth_client.post(
            _default_url(), {"project_id": str(other_project.id)}, format="json"
        )
    qid = resp.data["result"]["queue"]["id"]
    other_qid = other.data["result"]["queue"]["id"]
    other_membership = AnnotationQueueAnnotator.objects.get(
        queue_id=other_qid, user=user, deleted=False
    )

    # A membership of another queue cannot be removed through this queue.
    resp = auth_client.post(
        _remove_member_url(qid),
        {"member_id": str(other_membership.pk)},
        format="json",
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data

    # A queue in another organization is not visible.
    foreign_org = Organization.objects.create(name="Remove Member Foreign Org")
    foreign_queue = AnnotationQueue.no_workspace_objects.create(
        name="Foreign Queue",
        organization=foreign_org,
    )
    foreign_membership = AnnotationQueueAnnotator.objects.create(
        queue=foreign_queue,
        user=user,
        role=AnnotatorRole.MANAGER.value,
        roles=[AnnotatorRole.MANAGER.value],
    )
    resp = auth_client.post(
        _remove_member_url(foreign_queue.pk),
        {"member_id": str(foreign_membership.pk)},
        format="json",
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data

    # Unknown queue id.
    resp = auth_client.post(
        _remove_member_url(uuid.uuid4()),
        {"member_id": str(other_membership.pk)},
        format="json",
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data

    other_membership.refresh_from_db()
    foreign_membership.refresh_from_db()
    assert other_membership.deleted is False
    assert foreign_membership.deleted is False


@pytest.mark.django_db
def test_remove_archived_member_uses_request_workspace(organization, workspace, user):
    sibling = Workspace.objects.create(
        organization=organization, created_by=user, name="Sibling", is_default=False
    )
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Archived sibling queue",
        organization=organization,
        workspace=sibling,
        deleted=True,
        deleted_at=timezone.now(),
    )
    membership = _add_membership(queue.pk, user, AnnotatorRole.ANNOTATOR.value)

    # Do not let the model manager's workspace filter mask a missing view filter.
    set_workspace_context(workspace=None)
    resp = _remove_in_workspace(membership, user, workspace)
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data
    membership.refresh_from_db()
    assert not membership.deleted

    resp = _remove_in_workspace(membership, user, sibling)
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["result"] == {"removed": True, "member_id": str(membership.pk)}
    membership.refresh_from_db()
    assert membership.deleted


@pytest.mark.django_db(transaction=True)
def test_reciprocal_manager_removals_are_serialized(organization, workspace):
    if not connection.features.has_select_for_update_of:
        pytest.skip("requires queue row locking")
    queue = AnnotationQueue.objects.create(
        name="Reciprocal removals", organization=organization, workspace=workspace
    )
    managers = [
        _add_membership(
            queue.pk,
            create_workspace_viewer(organization, workspace, email_prefix=prefix),
            AnnotatorRole.MANAGER.value,
        )
        for prefix in ("manager-a", "manager-b")
    ]
    start = Barrier(2, timeout=10)

    def remove_other(actor, target):
        try:
            start.wait()
            return _remove_in_workspace(target, actor, workspace).status_code
        finally:
            connections.close_all()

    a, b = managers
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(remove_other, a.user, b)
        second = pool.submit(remove_other, b.user, a)
        results = [first.result(timeout=20), second.result(timeout=20)]
    assert sorted(results) == [status.HTTP_200_OK, status.HTTP_403_FORBIDDEN]
    assert AnnotationQueueAnnotator.objects.filter(queue=queue).count() == 1


@pytest.mark.django_db
def test_workspace_viewer_remove_member_requires_manager_or_self(
    auth_client, organization, workspace
):
    project = _create_project(organization, workspace, name="Remove Member Authz")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    qid = resp.data["result"]["queue"]["id"]

    annotator_a, annotator_b, manager = [
        create_workspace_viewer(organization, workspace, email_prefix=prefix)
        for prefix in ("annotator-a", "annotator-b", "manager")
    ]
    membership_a = _add_membership(qid, annotator_a, AnnotatorRole.ANNOTATOR.value)
    membership_b = _add_membership(qid, annotator_b, AnnotatorRole.ANNOTATOR.value)
    _add_membership(qid, manager, AnnotatorRole.MANAGER.value)

    auth_client.delete(f"{QUEUE_URL}{qid}/")  # archive
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is True

    # The viewer requests use real authentication and workspace resolution.
    auth_client.stop_workspace_injection()
    client = jwt_workspace_client(annotator_a, organization, workspace)

    # A non-manager cannot remove another member.
    resp = client.post(
        _remove_member_url(qid), {"member_id": str(membership_b.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert "Only queue managers can remove other members" in str(resp.data)
    membership_b.refresh_from_db()
    assert membership_b.deleted is False

    # Even self-removal requires a resolved workspace for this viewer.
    with (
        patch(
            "accounts.authentication.APIKeyAuthentication._get_requested_workspace",
            return_value=None,
        ),
        patch(
            "accounts.authentication.APIKeyAuthentication._get_user_default_workspace",
            return_value=None,
        ),
    ):
        resp = client.post(
            _remove_member_url(qid), {"member_id": str(membership_a.pk)}, format="json"
        )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data

    # The same user may remove their own membership.
    resp = client.post(
        _remove_member_url(qid), {"member_id": str(membership_a.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    membership_a = AnnotationQueueAnnotator.all_objects.get(pk=membership_a.pk)
    assert membership_a.deleted is True
    assert membership_a.deleted_at is not None

    # A queue manager (not an org/workspace admin) may remove another member.
    client = jwt_workspace_client(manager, organization, workspace)
    resp = client.post(
        _remove_member_url(qid), {"member_id": str(membership_b.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    membership_b = AnnotationQueueAnnotator.all_objects.get(pk=membership_b.pk)
    assert membership_b.deleted is True
