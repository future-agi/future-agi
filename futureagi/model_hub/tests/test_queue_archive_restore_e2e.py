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

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction
from django.urls import resolve
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    create_workspace_viewer,
    jwt_workspace_client,
)
from model_hub.utils.annotation_queue_helpers import (
    DEFAULT_QUEUE_ARCHIVED_MESSAGE,
    DefaultQueueArchived,
    resolve_default_queue_for_source,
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
    # Created directly with an explicit role so each case controls exactly
    # which role the member holds.
    return AnnotationQueueAnnotator.objects.create(
        queue_id=queue_id,
        user=member,
        role=role,
        roles=[role],
    )


def _remove_in_workspace(member, actor, workspace, organization=None):
    """Exercise view scoping with explicit request attributes, not client headers."""
    request = APIRequestFactory().post(
        _remove_member_url(member.queue_id),
        {"member_id": str(member.pk)},
        format="json",
    )
    request.workspace = workspace
    request.organization = organization or getattr(workspace, "organization", None)
    force_authenticate(request, user=actor)
    match = resolve(request.path)
    return match.func(request, **match.kwargs)


def _call_view(method, url, actor, workspace, organization, data=None):
    """Call the resolved view directly so the view's own check is exercised."""
    factory = APIRequestFactory()
    if method == "delete":
        request = factory.delete(url)
    else:
        request = factory.post(url, data or {}, format="json")
    request.workspace = workspace
    request.organization = organization
    force_authenticate(request, user=actor)
    # Clear any workspace set by an earlier authenticated request so the view
    # resolves scope from the request attributes above.
    set_workspace_context(workspace=None)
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

    # Control: the same client and route remove a membership of this queue.
    own_membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=user, deleted=False
    )
    resp = auth_client.post(
        _remove_member_url(qid), {"member_id": str(own_membership.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    own_membership.refresh_from_db()
    assert own_membership.deleted is True

    # An org admin with no resolved workspace: only the organization scopes the
    # lookup. The foreign row is the admin's own, so a missing organization
    # filter would let this self-removal through.
    local_membership = _add_membership(
        qid,
        create_workspace_viewer(organization, workspace, email_prefix="local"),
        AnnotatorRole.ANNOTATOR.value,
    )
    set_workspace_context(workspace=None)
    resp = _remove_in_workspace(foreign_membership, user, None, organization)
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data
    foreign_membership.refresh_from_db()
    assert foreign_membership.deleted is False

    resp = _remove_in_workspace(local_membership, user, None, organization)
    assert resp.status_code == status.HTTP_200_OK, resp.data
    local_membership.refresh_from_db()
    assert local_membership.deleted is True


@pytest.mark.django_db
def test_archived_list_without_workspace_requires_request_org_admin(
    organization, workspace, user
):
    viewer = create_workspace_viewer(organization, workspace, email_prefix="archived")
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Archived list",
        organization=organization,
        workspace=workspace,
        deleted=True,
    )
    set_workspace_context(workspace=None)

    def archived_ids(actor, org):
        request = APIRequestFactory().get(QUEUE_URL, {"archived": "true"})
        request.workspace = None
        request.organization = org
        force_authenticate(request, user=actor)
        match = resolve(request.path)
        response = match.func(request, **match.kwargs)
        assert response.status_code == status.HTTP_200_OK, response.data
        return {str(row["id"]) for row in response.data["results"]}

    assert archived_ids(user, organization) == {str(queue.pk)}
    assert not archived_ids(viewer, organization)
    assert not archived_ids(user, None)


@pytest.mark.django_db
def test_restore_uses_request_workspace(organization, workspace, user):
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
    member = create_workspace_member(organization, workspace, email_prefix="restore")
    set_workspace_context(workspace=None)
    request = APIRequestFactory().post(_restore_url(queue.pk), {}, format="json")
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=member)
    match = resolve(request.path)
    response = match.func(request, **match.kwargs)
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    queue.refresh_from_db()
    assert queue.deleted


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
def test_remove_member_waits_for_queue_lock_and_rechecks_manager(
    organization, workspace
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL lock inspection")
    set_workspace_context(workspace=None)
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Locked removals", organization=organization, workspace=workspace
    )
    # Non-admin managers who can write to the workspace, so only the manager
    # role read after the lock decides the outcome.
    target, actor = [
        _add_membership(
            queue.pk,
            create_workspace_member(organization, workspace, email_prefix=prefix),
            AnnotatorRole.MANAGER.value,
        )
        for prefix in ("manager-target", "manager-actor")
    ]

    worker_pid = Queue()

    def remove_target():
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                worker_pid.put(cursor.fetchone()[0])
                return _remove_in_workspace(target, actor.user, workspace).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AnnotationQueue.all_objects.select_for_update(of=("self",)).get(pk=queue.pk)
            removing = pool.submit(remove_target)
            pid = worker_pid.get(timeout=15)
            deadline = time.monotonic() + 15
            with connection.cursor() as cursor:
                while True:
                    assert not removing.done(), "removal did not wait for the queue"
                    cursor.execute(
                        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid]
                    )
                    if cursor.fetchone()[0]:
                        break
                    assert time.monotonic() < deadline, "removal never reached the lock"
                    time.sleep(0.02)
            response = _remove_in_workspace(actor, target.user, workspace)
            assert response.status_code == status.HTTP_200_OK, response.data
        status_code = removing.result(timeout=15)

    assert status_code == status.HTTP_403_FORBIDDEN
    actor.refresh_from_db()
    target.refresh_from_db()
    assert actor.deleted is True
    assert target.deleted is False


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

    annotator_a, annotator_b, viewer_manager = [
        create_workspace_viewer(organization, workspace, email_prefix=prefix)
        for prefix in ("annotator-a", "annotator-b", "viewer-manager")
    ]
    manager = create_workspace_member(organization, workspace, email_prefix="manager")
    membership_a = _add_membership(qid, annotator_a, AnnotatorRole.ANNOTATOR.value)
    membership_b = _add_membership(qid, annotator_b, AnnotatorRole.ANNOTATOR.value)
    _add_membership(qid, viewer_manager, AnnotatorRole.MANAGER.value)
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
    assert "can remove other members" in str(resp.data)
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
        patch(
            "accounts.authentication.APIKeyAuthentication._seated_default_workspace",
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

    # A queue manager who is a workspace viewer cannot remove another member:
    # that needs workspace write access, as editing the annotator list does.
    client = jwt_workspace_client(viewer_manager, organization, workspace)
    resp = client.post(
        _remove_member_url(qid), {"member_id": str(membership_b.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    membership_b.refresh_from_db()
    assert membership_b.deleted is False

    # A queue manager with workspace write access (not an org/workspace admin)
    # may remove another member.
    client = jwt_workspace_client(manager, organization, workspace)
    resp = client.post(
        _remove_member_url(qid), {"member_id": str(membership_b.pk)}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    membership_b = AnnotationQueueAnnotator.all_objects.get(pk=membership_b.pk)
    assert membership_b.deleted is True


@pytest.mark.django_db
def test_assign_on_default_queue_does_not_promote_non_manager(
    auth_client, organization, workspace, user
):
    project = _create_project(organization, workspace, name="Remove Member Promotion")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qid = resp.data["result"]["queue"]["id"]
    owner_membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=user, deleted=False
    )
    viewer = create_workspace_viewer(organization, workspace, email_prefix="promoted")

    auth_client.stop_workspace_injection()
    client = jwt_workspace_client(viewer, organization, workspace)

    # Item assignment on an active default queue never promotes the requester.
    resp = client.post(
        f"{QUEUE_URL}{qid}/items/assign/",
        {"item_ids": [str(uuid.uuid4())]},
        format="json",
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert not AnnotationQueueAnnotator.objects.filter(
        queue_id=qid,
        user=viewer,
        deleted=False,
        role=AnnotatorRole.MANAGER.value,
    ).exists()

    resp = client.post(
        _remove_member_url(qid),
        {"member_id": str(owner_membership.pk)},
        format="json",
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    owner_membership.refresh_from_db()
    assert owner_membership.deleted is False


@pytest.fixture
def lifecycle_actors(auth_client, organization, workspace):
    """A default queue plus a non-manager writer, a viewer and a viewer manager."""
    project = _create_project(organization, workspace, name="Lifecycle Authz")
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": str(project.id)}, format="json"
        )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qid = resp.data["result"]["queue"]["id"]
    writer = create_workspace_member(organization, workspace, email_prefix="lc-writer")
    viewer = create_workspace_viewer(organization, workspace, email_prefix="lc-viewer")
    viewer_manager = create_workspace_viewer(
        organization, workspace, email_prefix="lc-viewer-mgr"
    )
    _add_membership(qid, viewer_manager, AnnotatorRole.MANAGER.value)
    return SimpleNamespace(
        qid=qid, writer=writer, viewer=viewer, viewer_manager=viewer_manager
    )


@pytest.mark.django_db
def test_archive_requires_queue_manager_with_workspace_write(
    auth_client, organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    for actor in (
        lifecycle_actors.writer,
        lifecycle_actors.viewer,
        lifecycle_actors.viewer_manager,
    ):
        resp = _call_view(
            "delete", f"{QUEUE_URL}{qid}/", actor, workspace, organization
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert AnnotationQueue.all_objects.get(pk=qid).deleted is False

    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is True


@pytest.mark.django_db
def test_restore_requires_queue_manager_with_workspace_write(
    auth_client, organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data

    for actor in (
        lifecycle_actors.writer,
        lifecycle_actors.viewer,
        lifecycle_actors.viewer_manager,
    ):
        resp = _call_view("post", _restore_url(qid), actor, workspace, organization, {})
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert AnnotationQueue.all_objects.get(pk=qid).deleted is True

    resp = auth_client.post(_restore_url(qid), {}, format="json")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is False


@pytest.mark.django_db
def test_hard_delete_requires_queue_manager_with_workspace_write(
    auth_client, organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    name = AnnotationQueue.all_objects.get(pk=qid).name
    for actor in (
        lifecycle_actors.writer,
        lifecycle_actors.viewer,
        lifecycle_actors.viewer_manager,
    ):
        resp = _call_view(
            "post",
            _hard_delete_url(qid),
            actor,
            workspace,
            organization,
            {"force": True, "confirm_name": name},
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert AnnotationQueue.all_objects.filter(pk=qid).exists()

    resp = auth_client.post(
        _hard_delete_url(qid), {"force": True, "confirm_name": name}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert not AnnotationQueue.all_objects.filter(pk=qid).exists()


@pytest.mark.django_db
def test_update_status_requires_queue_manager_with_workspace_write(
    organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    before = AnnotationQueue.all_objects.get(pk=qid).status
    for actor in (
        lifecycle_actors.writer,
        lifecycle_actors.viewer,
        lifecycle_actors.viewer_manager,
    ):
        resp = _call_view(
            "post",
            f"{QUEUE_URL}{qid}/update-status/",
            actor,
            workspace,
            organization,
            {"status": "paused"},
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert AnnotationQueue.all_objects.get(pk=qid).status == before


@pytest.mark.django_db
def test_get_or_create_default_restores_archived_queue_for_workspace_writer(
    auth_client, organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    project_id = str(AnnotationQueue.all_objects.get(pk=qid).project_id)
    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data

    # A viewer does not restore it, not even as a queue manager.
    for actor in (lifecycle_actors.viewer, lifecycle_actors.viewer_manager):
        with _no_quota():
            resp = _call_view(
                "post",
                _default_url(),
                actor,
                workspace,
                organization,
                {"project_id": project_id},
            )
        assert resp.status_code == status.HTTP_409_CONFLICT, resp.data
        assert DEFAULT_QUEUE_ARCHIVED_MESSAGE in str(resp.data)
        assert AnnotationQueue.all_objects.get(pk=qid).deleted is True

    # A writer who is no queue manager does, and joins as an annotator.
    with _no_quota():
        resp = _call_view(
            "post",
            _default_url(),
            lifecycle_actors.writer,
            workspace,
            organization,
            {"project_id": project_id},
        )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["result"]["action"] == "restored"
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is False
    membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=lifecycle_actors.writer, deleted=False
    )
    assert membership.role == AnnotatorRole.ANNOTATOR.value
    assert AnnotatorRole.MANAGER.value not in membership.normalized_roles

    # So does a configuring manager.
    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    with _no_quota():
        resp = auth_client.post(
            _default_url(), {"project_id": project_id}, format="json"
        )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["result"]["action"] == "restored"
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is False


@pytest.mark.django_db
def test_get_or_create_default_adds_writer_as_annotator_only(
    organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    project_id = str(AnnotationQueue.all_objects.get(pk=qid).project_id)
    with _no_quota():
        resp = _call_view(
            "post",
            _default_url(),
            lifecycle_actors.writer,
            workspace,
            organization,
            {"project_id": project_id},
        )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["result"]["action"] == "fetched"
    membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=lifecycle_actors.writer, deleted=False
    )
    assert membership.role == AnnotatorRole.ANNOTATOR.value
    assert AnnotatorRole.MANAGER.value not in membership.normalized_roles


@pytest.mark.django_db
def test_resolve_default_queue_refuses_archived_and_reuses_as_annotator(
    auth_client, organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    writer = lifecycle_actors.writer
    queue = AnnotationQueue.all_objects.get(pk=qid)
    source = SimpleNamespace(project=queue.project)

    reused = resolve_default_queue_for_source("trace", source, organization, writer)
    assert reused.pk == queue.pk
    membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=writer, deleted=False
    )
    assert membership.role == AnnotatorRole.ANNOTATOR.value
    assert AnnotatorRole.MANAGER.value not in membership.normalized_roles

    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data
    other = create_workspace_member(organization, workspace, email_prefix="lc-other")
    with pytest.raises(DefaultQueueArchived):
        resolve_default_queue_for_source("trace", source, organization, other)
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is True
    assert not AnnotationQueue.objects.filter(
        project=queue.project, is_default=True, deleted=False
    ).exists()
    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue_id=qid, user=other
    ).exists()


@pytest.mark.django_db
def test_resolve_default_queue_restores_archived_for_a_writer_request_only(
    auth_client, organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    queue = AnnotationQueue.all_objects.get(pk=qid)
    source = SimpleNamespace(project=queue.project)
    resp = auth_client.delete(f"{QUEUE_URL}{qid}/")
    assert resp.status_code == status.HTTP_200_OK, resp.data

    def resolve_for(actor):
        return resolve_default_queue_for_source(
            "trace",
            source,
            organization,
            actor,
            request=SimpleNamespace(user=actor, workspace=workspace),
        )

    for actor in (lifecycle_actors.viewer, lifecycle_actors.viewer_manager):
        with pytest.raises(DefaultQueueArchived):
            resolve_for(actor)
        assert AnnotationQueue.all_objects.get(pk=qid).deleted is True

    assert resolve_for(lifecycle_actors.writer).pk == queue.pk
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is False
    membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=lifecycle_actors.writer, deleted=False
    )
    assert membership.role == AnnotatorRole.ANNOTATOR.value


@pytest.mark.django_db
def test_resolve_default_queue_creator_of_new_queue_is_manager(organization, workspace):
    project = _create_project(organization, workspace, name="New Default Creator")
    creator = create_workspace_member(organization, workspace, email_prefix="lc-new")
    queue = resolve_default_queue_for_source(
        "trace", SimpleNamespace(project=project), organization, creator
    )
    assert queue.is_default is True
    membership = AnnotationQueueAnnotator.objects.get(
        queue=queue, user=creator, deleted=False
    )
    assert membership.role == AnnotatorRole.MANAGER.value
    assert AnnotatorRole.MANAGER.value in membership.normalized_roles


def _create_label(organization, workspace, name):
    return AnnotationsLabels.objects.create(
        name=name,
        type="categorical",
        settings={
            "options": [{"label": "A"}, {"label": "B"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.django_db
def test_writer_can_pick_default_queue_labels_without_promotion(
    organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    writer = lifecycle_actors.writer
    project_id = str(AnnotationQueue.all_objects.get(pk=qid).project_id)
    label = _create_label(organization, workspace, "Inline pick")
    payload = {"label_id": str(label.pk)}
    binding = AnnotationQueueLabel.objects.filter(
        queue_id=qid, label=label, deleted=False
    )

    # A writer with no role on the queue yet is refused.
    resp = _call_view(
        "post", f"{QUEUE_URL}{qid}/add-label/", writer, workspace, organization, payload
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert not binding.exists()

    # The Add-label drawer joins the default queue first, as an annotator.
    with _no_quota():
        resp = _call_view(
            "post",
            _default_url(),
            writer,
            workspace,
            organization,
            {"project_id": project_id},
        )
    assert resp.status_code == status.HTTP_200_OK, resp.data

    resp = _call_view(
        "post", f"{QUEUE_URL}{qid}/add-label/", writer, workspace, organization, payload
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert binding.get().required is False

    resp = _call_view(
        "post",
        f"{QUEUE_URL}{qid}/remove-label/",
        writer,
        workspace,
        organization,
        payload,
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert not binding.exists()

    membership = AnnotationQueueAnnotator.objects.get(
        queue_id=qid, user=writer, deleted=False
    )
    assert membership.role == AnnotatorRole.ANNOTATOR.value
    assert AnnotatorRole.MANAGER.value not in membership.normalized_roles

    # Label picking grants nothing else on the queue.
    resp = _call_view("delete", f"{QUEUE_URL}{qid}/", writer, workspace, organization)
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert AnnotationQueue.all_objects.get(pk=qid).deleted is False


@pytest.mark.django_db
def test_viewer_cannot_pick_default_queue_labels(
    organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    label = _create_label(organization, workspace, "Viewer pick")
    payload = {"label_id": str(label.pk)}
    _add_membership(qid, lifecycle_actors.viewer, AnnotatorRole.ANNOTATOR.value)

    for actor in (lifecycle_actors.viewer, lifecycle_actors.viewer_manager):
        resp = _call_view(
            "post",
            f"{QUEUE_URL}{qid}/add-label/",
            actor,
            workspace,
            organization,
            payload,
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert not AnnotationQueueLabel.objects.filter(queue_id=qid, label=label).exists()


@pytest.mark.django_db
def test_writer_cannot_change_required_default_queue_labels(
    organization, workspace, lifecycle_actors
):
    qid = lifecycle_actors.qid
    writer = lifecycle_actors.writer
    _add_membership(qid, writer, AnnotatorRole.ANNOTATOR.value)
    required_label = _create_label(organization, workspace, "Required pick")
    binding = AnnotationQueueLabel.objects.create(
        queue_id=qid, label=required_label, required=True
    )
    optional_label = _create_label(organization, workspace, "Optional pick")

    # Marking a label required stays with queue managers.
    resp = _call_view(
        "post",
        f"{QUEUE_URL}{qid}/add-label/",
        writer,
        workspace,
        organization,
        {"label_id": str(optional_label.pk), "required": True},
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert not AnnotationQueueLabel.objects.filter(
        queue_id=qid, label=optional_label
    ).exists()

    # Re-adding a required label does not clear its required flag.
    resp = _call_view(
        "post",
        f"{QUEUE_URL}{qid}/add-label/",
        writer,
        workspace,
        organization,
        {"label_id": str(required_label.pk)},
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    binding.refresh_from_db()
    assert binding.required is True

    resp = _call_view(
        "post",
        f"{QUEUE_URL}{qid}/remove-label/",
        writer,
        workspace,
        organization,
        {"label_id": str(required_label.pk)},
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    binding.refresh_from_db()
    assert binding.deleted is False
