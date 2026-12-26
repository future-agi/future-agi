"""Membership checks for default-queue role assignment helpers."""

from __future__ import annotations

import uuid
from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.annotation_queues import (
    FULL_ACCESS_QUEUE_ROLES,
    AnnotationQueue,
    AnnotationQueueAnnotator,
    is_current_queue_scope_member,
)
from model_hub.models.choices import AnnotationQueueStatusChoices, AnnotatorRole
from model_hub.tests.annotation_queue_auth import create_workspace_member
from model_hub.utils.annotation_queue_helpers import (
    _ensure_default_queue_annotator,
    _ensure_default_queue_member_can_manage,
)
from model_hub.views.annotation_queues import (
    _ensure_default_queue_member_can_manage as view_ensure_default_queue_manager,
)

pytestmark = pytest.mark.django_db


def _create_default_queue(organization, workspace, created_by):
    suffix = uuid.uuid4().hex[:8]
    return AnnotationQueue.no_workspace_objects.create(
        is_default=True,
        name=f"Default - Membership Test {suffix}",
        description="Default queue for membership check tests",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        created_by=created_by,
    )


def test_former_org_member_not_granted_or_restored_default_queue_role(
    organization, workspace, user
):
    member = create_workspace_member(
        organization, workspace, email_prefix="former-org-member"
    )
    queue = _create_default_queue(organization, workspace, created_by=user)

    OrganizationMembership.no_workspace_objects.filter(
        user=member, organization=organization
    ).update(is_active=False)
    member = User.objects.get(pk=member.pk)

    assert _ensure_default_queue_member_can_manage(queue, member) is None
    assert _ensure_default_queue_annotator(queue, member) is None
    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=queue, user=member
    ).exists()

    soft_deleted = AnnotationQueueAnnotator.all_objects.create(
        queue=queue,
        user=member,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
        deleted=True,
    )

    assert _ensure_default_queue_member_can_manage(queue, member) is None
    assert _ensure_default_queue_annotator(queue, member) is None
    soft_deleted.refresh_from_db()
    assert soft_deleted.deleted is True
    assert soft_deleted.role == AnnotatorRole.ANNOTATOR.value


def test_removed_workspace_member_not_granted_or_restored_default_queue_role(
    organization, workspace, user
):
    member = create_workspace_member(
        organization, workspace, email_prefix="removed-ws-member"
    )
    queue = _create_default_queue(organization, workspace, created_by=user)

    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(is_active=False)
    member = User.objects.get(pk=member.pk)

    assert _ensure_default_queue_member_can_manage(queue, member) is None
    assert _ensure_default_queue_annotator(queue, member) is None
    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=queue, user=member
    ).exists()

    soft_deleted = AnnotationQueueAnnotator.all_objects.create(
        queue=queue,
        user=member,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
        deleted=True,
    )

    assert _ensure_default_queue_member_can_manage(queue, member) is None
    assert _ensure_default_queue_annotator(queue, member) is None
    soft_deleted.refresh_from_db()
    assert soft_deleted.deleted is True
    assert soft_deleted.role == AnnotatorRole.ANNOTATOR.value


def test_active_org_and_workspace_member_granted_default_queue_roles(
    organization, workspace, user
):
    manager_member = create_workspace_member(
        organization, workspace, email_prefix="active-queue-mgr"
    )
    annotator_member = create_workspace_member(
        organization, workspace, email_prefix="active-queue-ann"
    )
    queue = _create_default_queue(organization, workspace, created_by=user)

    manager_row = _ensure_default_queue_member_can_manage(queue, manager_member)
    assert manager_row is not None
    assert manager_row.deleted is False
    assert manager_row.role == AnnotatorRole.MANAGER.value
    assert manager_row.normalized_roles == FULL_ACCESS_QUEUE_ROLES

    annotator_row = _ensure_default_queue_annotator(queue, annotator_member)
    assert annotator_row is not None
    assert annotator_row.deleted is False
    assert annotator_row.role == AnnotatorRole.ANNOTATOR.value
    assert annotator_row.roles == [AnnotatorRole.ANNOTATOR.value]


def test_default_queue_create_skips_creator_membership_for_non_members(
    organization, workspace
):
    former_org_member = create_workspace_member(
        organization, workspace, email_prefix="create-former-org"
    )
    OrganizationMembership.no_workspace_objects.filter(
        user=former_org_member, organization=organization
    ).update(is_active=False)
    former_org_member = User.objects.get(pk=former_org_member.pk)

    removed_ws_member = create_workspace_member(
        organization, workspace, email_prefix="create-removed-ws"
    )
    WorkspaceMembership.no_workspace_objects.filter(
        user=removed_ws_member, workspace=workspace
    ).update(is_active=False)
    removed_ws_member = User.objects.get(pk=removed_ws_member.pk)

    active_member = create_workspace_member(
        organization, workspace, email_prefix="create-active-member"
    )

    former_queue = _create_default_queue(
        organization, workspace, created_by=former_org_member
    )
    removed_ws_queue = _create_default_queue(
        organization, workspace, created_by=removed_ws_member
    )
    active_queue = _create_default_queue(
        organization, workspace, created_by=active_member
    )

    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=former_queue, user=former_org_member
    ).exists()
    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=removed_ws_queue, user=removed_ws_member
    ).exists()

    active_row = AnnotationQueueAnnotator.objects.get(
        queue=active_queue, user=active_member, deleted=False
    )
    assert active_row.role == AnnotatorRole.MANAGER.value
    assert active_row.normalized_roles == FULL_ACCESS_QUEUE_ROLES


def test_backfill_annotation_queue_roles_skips_non_member_creators(
    organization, workspace
):
    former_org_member = create_workspace_member(
        organization, workspace, email_prefix="backfill-former-org"
    )
    OrganizationMembership.no_workspace_objects.filter(
        user=former_org_member, organization=organization
    ).update(is_active=False)
    former_org_member = User.objects.get(pk=former_org_member.pk)

    removed_ws_member = create_workspace_member(
        organization, workspace, email_prefix="backfill-removed-ws"
    )
    WorkspaceMembership.no_workspace_objects.filter(
        user=removed_ws_member, workspace=workspace
    ).update(is_active=False)
    removed_ws_member = User.objects.get(pk=removed_ws_member.pk)

    active_member = create_workspace_member(
        organization, workspace, email_prefix="backfill-active-member"
    )

    default_former_queue = _create_default_queue(
        organization, workspace, created_by=former_org_member
    )
    default_removed_ws_queue = _create_default_queue(
        organization, workspace, created_by=removed_ws_member
    )
    custom_former_queue = AnnotationQueue.no_workspace_objects.create(
        is_default=False,
        name=f"Custom - Backfill Test {uuid.uuid4().hex[:8]}",
        description="Non-default queue for backfill membership test",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        created_by=former_org_member,
    )
    AnnotationQueueAnnotator.all_objects.filter(
        queue=custom_former_queue, user=former_org_member
    ).delete()

    active_queue = _create_default_queue(
        organization, workspace, created_by=active_member
    )
    AnnotationQueueAnnotator.all_objects.filter(
        queue=active_queue, user=active_member
    ).delete()

    out = StringIO()
    call_command("backfill_annotation_queue_roles", stdout=out)

    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=default_former_queue, user=former_org_member
    ).exists()
    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=default_removed_ws_queue, user=removed_ws_member
    ).exists()
    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=custom_former_queue, user=former_org_member
    ).exists()

    active_row = AnnotationQueueAnnotator.objects.get(
        queue=active_queue, user=active_member, deleted=False
    )
    assert active_row.role == AnnotatorRole.MANAGER.value
    assert active_row.normalized_roles == FULL_ACCESS_QUEUE_ROLES


def test_backfill_existing_memberships_skips_upgrade_for_non_member_creators(
    organization, workspace
):
    former_org_member = create_workspace_member(
        organization, workspace, email_prefix="backfill-existing-former-org"
    )
    removed_ws_member = create_workspace_member(
        organization, workspace, email_prefix="backfill-existing-removed-ws"
    )
    active_member = create_workspace_member(
        organization, workspace, email_prefix="backfill-existing-active"
    )

    former_org_queue = _create_default_queue(
        organization, workspace, created_by=former_org_member
    )
    removed_ws_queue = _create_default_queue(
        organization, workspace, created_by=removed_ws_member
    )
    active_queue = _create_default_queue(
        organization, workspace, created_by=active_member
    )

    former_org_row = AnnotationQueueAnnotator.objects.get(
        queue=former_org_queue, user=former_org_member
    )
    removed_ws_row = AnnotationQueueAnnotator.objects.get(
        queue=removed_ws_queue, user=removed_ws_member
    )
    active_row = AnnotationQueueAnnotator.objects.get(
        queue=active_queue, user=active_member
    )

    for row in (former_org_row, removed_ws_row, active_row):
        row.role = AnnotatorRole.ANNOTATOR.value
        row.roles = [AnnotatorRole.ANNOTATOR.value]
        row.save(update_fields=["role", "roles", "updated_at"])

    OrganizationMembership.no_workspace_objects.filter(
        user=former_org_member, organization=organization
    ).update(is_active=False)
    WorkspaceMembership.no_workspace_objects.filter(
        user=removed_ws_member, workspace=workspace
    ).update(is_active=False)

    out = StringIO()
    call_command("backfill_annotation_queue_roles", stdout=out)

    former_org_row.refresh_from_db()
    removed_ws_row.refresh_from_db()
    active_row.refresh_from_db()

    assert former_org_row.role == AnnotatorRole.ANNOTATOR.value
    assert former_org_row.roles == [AnnotatorRole.ANNOTATOR.value]
    assert removed_ws_row.role == AnnotatorRole.ANNOTATOR.value
    assert removed_ws_row.roles == [AnnotatorRole.ANNOTATOR.value]
    assert active_row.role == AnnotatorRole.MANAGER.value
    assert active_row.normalized_roles == FULL_ACCESS_QUEUE_ROLES


def test_inactive_user_not_granted_default_queue_roles(organization, workspace, user):
    inactive_member = create_workspace_member(
        organization, workspace, email_prefix="inactive-user"
    )
    queue = _create_default_queue(organization, workspace, created_by=user)

    inactive_member.is_active = False
    inactive_member.save(update_fields=["is_active"])
    inactive_member = User.objects.get(pk=inactive_member.pk)

    assert inactive_member.can_access_organization(organization) is True
    assert inactive_member.can_access_workspace(workspace) is True
    assert is_current_queue_scope_member(queue, inactive_member) is False
    assert view_ensure_default_queue_manager is _ensure_default_queue_member_can_manage
    assert _ensure_default_queue_member_can_manage(queue, inactive_member) is None
    assert view_ensure_default_queue_manager(queue, inactive_member) is None
    assert _ensure_default_queue_annotator(queue, inactive_member) is None
    assert not AnnotationQueueAnnotator.all_objects.filter(
        queue=queue, user=inactive_member
    ).exists()
