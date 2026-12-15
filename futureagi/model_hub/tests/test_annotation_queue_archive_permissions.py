"""Tests for _can_configure_queue enforcement on queue archive, restore, hard-delete, and update-status."""

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
)
from model_hub.views.annotation_queues import AnnotationQueueViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


def _setup_queue_and_users():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"aq-perm-org-{suffix}")
    ws = Workspace.no_workspace_objects.create(
        name=f"ws-{suffix}",
        organization=org,
        is_default=True,
        is_active=True,
    )

    def make_user(prefix, org_level, org_role, ws_level, ws_role):
        u = User.objects.create(
            email=f"{prefix}-{suffix}@example.com",
            name=f"{prefix} User",
            organization=org,
            is_active=True,
        )
        om = OrganizationMembership.all_objects.create(
            user=u,
            organization=org,
            level=org_level,
            role=org_role,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=u,
            workspace=ws,
            organization_membership=om,
            level=ws_level,
            role=ws_role,
            is_active=True,
        )
        return u

    manager = make_user(
        "mgr",
        Level.MEMBER,
        OrganizationRoles.MEMBER,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
    )
    non_manager_writer = make_user(
        "writer",
        Level.MEMBER,
        OrganizationRoles.MEMBER,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
    )
    viewer_with_manager_row = make_user(
        "viewer",
        Level.VIEWER,
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.WORKSPACE_VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
    )

    queue = AnnotationQueue.all_objects.create(
        name=f"Queue {suffix}",
        organization=org,
        workspace=ws,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        created_by=manager,
    )
    AnnotationQueueAnnotator.objects.update_or_create(
        queue=queue,
        user=manager,
        defaults={"role": AnnotatorRole.MANAGER.value},
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=non_manager_writer,
        role=AnnotatorRole.ANNOTATOR.value,
    )
    # Even if a workspace viewer holds a manager row (e.g. default queue),
    # _can_configure_queue must refuse because viewers cannot write to the workspace.
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=viewer_with_manager_row,
        role=AnnotatorRole.MANAGER.value,
    )
    return org, ws, queue, manager, non_manager_writer, viewer_with_manager_row


def _call_view(action_map, method, path, user, org, ws, *, data=None, pk=None):
    factory = APIRequestFactory()
    req_fn = getattr(factory, method)
    request = req_fn(path, data or {}, format="json")
    force_authenticate(request, user=user)
    request.organization = org
    request.workspace = ws
    view = AnnotationQueueViewSet.as_view(action_map)
    set_workspace_context(workspace=ws, organization=org, user=user)
    try:
        return view(request, pk=str(pk))
    finally:
        clear_workspace_context()


@pytest.mark.django_db
def test_non_manager_writer_gets_403_on_archive_restore_hard_delete_and_status():
    org, ws, queue, _manager, writer, _viewer = _setup_queue_and_users()

    resp_del = _call_view(
        {"delete": "destroy"},
        "delete",
        f"/model-hub/annotation-queues/{queue.pk}/",
        writer,
        org,
        ws,
        pk=queue.pk,
    )
    assert resp_del.status_code == status.HTTP_403_FORBIDDEN

    resp_status = _call_view(
        {"post": "update_status"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/update-status/",
        writer,
        org,
        ws,
        data={"status": AnnotationQueueStatusChoices.PAUSED.value},
        pk=queue.pk,
    )
    assert resp_status.status_code == status.HTTP_403_FORBIDDEN

    resp_hd = _call_view(
        {"post": "hard_delete"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/hard-delete/",
        writer,
        org,
        ws,
        data={"force": True, "confirm_name": queue.name},
        pk=queue.pk,
    )
    assert resp_hd.status_code == status.HTTP_403_FORBIDDEN

    queue.delete()
    resp_restore = _call_view(
        {"post": "restore"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/restore/",
        writer,
        org,
        ws,
        pk=queue.pk,
    )
    assert resp_restore.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_viewer_direct_view_call_gets_403_on_archive_restore_hard_delete_and_status():
    org, ws, queue, _manager, _writer, viewer = _setup_queue_and_users()

    resp_del = _call_view(
        {"delete": "destroy"},
        "delete",
        f"/model-hub/annotation-queues/{queue.pk}/",
        viewer,
        org,
        ws,
        pk=queue.pk,
    )
    assert resp_del.status_code == status.HTTP_403_FORBIDDEN

    resp_status = _call_view(
        {"post": "update_status"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/update-status/",
        viewer,
        org,
        ws,
        data={"status": AnnotationQueueStatusChoices.PAUSED.value},
        pk=queue.pk,
    )
    assert resp_status.status_code == status.HTTP_403_FORBIDDEN

    resp_hd = _call_view(
        {"post": "hard_delete"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/hard-delete/",
        viewer,
        org,
        ws,
        data={"force": True, "confirm_name": queue.name},
        pk=queue.pk,
    )
    assert resp_hd.status_code == status.HTTP_403_FORBIDDEN

    queue.delete()
    resp_restore = _call_view(
        {"post": "restore"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/restore/",
        viewer,
        org,
        ws,
        pk=queue.pk,
    )
    assert resp_restore.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_queue_manager_with_workspace_write_can_configure_archive_restore_and_hard_delete():
    org, ws, queue, manager, _writer, _viewer = _setup_queue_and_users()

    resp_status = _call_view(
        {"post": "update_status"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/update-status/",
        manager,
        org,
        ws,
        data={"status": AnnotationQueueStatusChoices.PAUSED.value},
        pk=queue.pk,
    )
    assert resp_status.status_code == status.HTTP_200_OK

    resp_del = _call_view(
        {"delete": "destroy"},
        "delete",
        f"/model-hub/annotation-queues/{queue.pk}/",
        manager,
        org,
        ws,
        pk=queue.pk,
    )
    assert resp_del.status_code == status.HTTP_200_OK

    resp_restore = _call_view(
        {"post": "restore"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/restore/",
        manager,
        org,
        ws,
        pk=queue.pk,
    )
    assert resp_restore.status_code == status.HTTP_200_OK

    resp_hd = _call_view(
        {"post": "hard_delete"},
        "post",
        f"/model-hub/annotation-queues/{queue.pk}/hard-delete/",
        manager,
        org,
        ws,
        data={"force": True, "confirm_name": queue.name},
        pk=queue.pk,
    )
    assert resp_hd.status_code == status.HTTP_200_OK
    assert not AnnotationQueue.all_objects.filter(pk=queue.pk).exists()
