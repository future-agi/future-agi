"""Two-connection concurrency tests for dataset export scope row locking.

Verifies that when a membership revocation or workspace deactivation is held
open in a transaction on one database connection, ``verify_export_scope`` with
``lock=True`` on a second connection waits until that transaction commits and
then refuses the chunk without writing any dataset rows.
"""

from __future__ import annotations

import threading
import uuid

import pytest
from django.db import connections, transaction

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset, Row
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.services.dataset_export_scope import (
    SCOPE_VERSION,
    is_export_refusal,
    verify_export_scope,
)

pytestmark = [pytest.mark.django_db(transaction=True)]


def _seed_export_fixture():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"Export Lock Org {suffix}")
    user = User.objects.create_user(
        email=f"export-lock-{suffix}@example.com",
        password="testpassword123",
        name="Export Lock User",
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    workspace = Workspace.objects.create(
        name=f"Private Workspace {suffix}",
        organization=org,
        is_default=False,
        created_by=user,
    )
    ws_membership = WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    project = Project.no_workspace_objects.create(
        name=f"Export Lock Project {suffix}",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"Export Lock Dataset {suffix}",
        organization=org,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    scope = {
        "v": SCOPE_VERSION,
        "organization_id": str(org.id),
        "workspace_id": str(workspace.id),
        "org_wide": False,
        "user_id": str(user.id),
    }
    return org, workspace, ws_membership, project, dataset, scope


def _run_two_connection_lock_check(lock_and_update, scope, dataset, project, org):
    """Hold a row-level update open on thread 1 while thread 2 runs verify_export_scope."""
    # Positive control: scope is valid before the concurrent update commits.
    with transaction.atomic(using="default"):
        verify_export_scope(
            scope,
            dataset_id=dataset.id,
            project_id=project.id,
            org_id=org.id,
            lock=True,
        )

    revoke_locked = threading.Event()
    release_revoke = threading.Event()
    chunk_started = threading.Event()
    chunk_done = threading.Event()
    revoke_errors: list[BaseException] = []
    chunk_errors: list[BaseException] = []

    def _revoke_worker():
        try:
            with transaction.atomic(using="default"):
                lock_and_update()
                revoke_locked.set()
                assert release_revoke.wait(timeout=10), "revoke worker timed out"
        except BaseException as exc:
            revoke_errors.append(exc)
            revoke_locked.set()
        finally:
            connections.close_all()

    def _chunk_worker():
        try:
            assert revoke_locked.wait(timeout=10), "chunk worker timed out waiting"
            chunk_started.set()
            with transaction.atomic(using="default"):
                verify_export_scope(
                    scope,
                    dataset_id=dataset.id,
                    project_id=project.id,
                    org_id=org.id,
                    lock=True,
                )
                Row.no_workspace_objects.create(dataset=dataset, order=1)
        except BaseException as exc:
            chunk_errors.append(exc)
        finally:
            chunk_done.set()
            connections.close_all()

    t_revoke = threading.Thread(target=_revoke_worker, daemon=True)
    t_chunk = threading.Thread(target=_chunk_worker, daemon=True)
    t_revoke.start()
    t_chunk.start()

    try:
        assert chunk_started.wait(timeout=10), "chunk worker never started"
        # While the update transaction holds its row lock, the chunk must wait.
        assert not chunk_done.wait(timeout=0.25), (
            "chunk completed before the held update transaction committed"
        )
    finally:
        release_revoke.set()
        t_revoke.join(timeout=10)
        t_chunk.join(timeout=10)

    assert not revoke_errors, f"revoke worker failed: {revoke_errors!r}"
    assert len(chunk_errors) == 1, f"expected 1 refusal, got {chunk_errors!r}"
    assert is_export_refusal(chunk_errors[0])
    assert Row.no_workspace_objects.filter(dataset=dataset).count() == 0
    return chunk_errors[0]


def test_concurrent_workspace_membership_revoke_blocks_and_refuses_chunk():
    org, _workspace, ws_membership, project, dataset, scope = _seed_export_fixture()

    def _revoke_membership():
        locked = list(
            WorkspaceMembership._base_manager.using("default")
            .select_for_update()
            .filter(pk=ws_membership.pk)
            .values_list("pk", flat=True)
        )
        assert locked == [ws_membership.pk]
        WorkspaceMembership._base_manager.using("default").filter(
            pk=ws_membership.pk
        ).update(is_active=False)

    refusal = _run_two_connection_lock_check(
        _revoke_membership, scope, dataset, project, org
    )
    assert "actor_not_allowed" in str(refusal)


def test_concurrent_workspace_deactivation_blocks_and_refuses_chunk():
    org, workspace, _ws_membership, project, dataset, scope = _seed_export_fixture()

    def _deactivate_workspace():
        locked = list(
            Workspace.no_workspace_objects.using("default")
            .select_for_update()
            .filter(pk=workspace.pk)
            .values_list("pk", flat=True)
        )
        assert locked == [workspace.pk]
        Workspace.no_workspace_objects.using("default").filter(pk=workspace.pk).update(
            is_active=False
        )

    refusal = _run_two_connection_lock_check(
        _deactivate_workspace, scope, dataset, project, org
    )
    assert "workspace_not_found" in str(refusal)
