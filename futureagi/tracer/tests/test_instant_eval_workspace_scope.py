"""Instant eval project lookup must respect workspace scoping when no workspace resolves."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.project import Project
from tracer.services.instant_eval_rows import RUN_MARKER
from tracer.tests.test_instant_eval_scale import (
    EXPORT,
    ROWS,
    SUMMARY,
    _answer,
    _question,
)
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)

RUNS = "/tracer/instant-eval/runs/"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_managed_activation(monkeypatch):
    monkeypatch.setattr("ee.licensing.activation_client._activate", lambda: None)


class _NoWorkspaceAPIClient(APIClient):
    def __init__(self, organization):
        super().__init__()
        self._organization = organization

    def generic(self, *args, **kwargs):
        orig_initial = APIView.initial
        org = self._organization

        def _bind_no_workspace(view_self, request, *a, **kw):
            request.organization = org
            request.workspace = None
            return orig_initial(view_self, request, *a, **kw)

        with patch.object(APIView, "initial", _bind_no_workspace):
            return super().generic(*args, **kwargs)


def _client_without_workspace(organization, *, org_role, org_level):
    account = User.objects.create_user(
        email=f"ws-scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Scope Tester",
        organization=organization,
        organization_role=org_role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=account,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    clear_workspace_context()
    client = _NoWorkspaceAPIClient(organization)
    client.force_authenticate(user=account)
    client.credentials(HTTP_X_ORGANIZATION_ID=str(organization.id))
    return client


def _paused_run_with_stale_answer(organization, owner, template):
    private_ws = Workspace.objects.create(
        name=f"Private WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        created_by=owner,
    )
    project = Project.objects.create(
        name="Private Instant Eval Project",
        organization=organization,
        workspace=private_ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    cfg = _question(project, template, "Did it answer?")
    task = EvalTask.objects.create(
        project=project,
        name="Instant eval · Did it answer?",
        filters={RUN_MARKER: True},
        row_type=RowType.SESSIONS,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.PAUSED,
    )
    task.evals.add(cfg)
    run = InstantEvalRun.objects.create(
        eval_task=task,
        project=project,
        organization=organization,
        created_by=owner,
        unit="sessions",
        row_type=RowType.SESSIONS,
        population=1,
        rows_requested=1,
        sample_size=1,
        date_from=datetime(2026, 10, 1, tzinfo=UTC),
        date_to=datetime(2026, 10, 15, tzinfo=UTC),
        answers_synced=False,
    )
    row_id = str(uuid.uuid4())
    row = InstantEvalRow.objects.create(
        task=task,
        row_id=row_id,
        unit="sessions",
        time=datetime(2026, 10, 2, tzinfo=UTC),
        excerpt="sample message",
    )
    answer = InstantEvalAnswer.objects.create(
        task=task,
        row=row,
        config_id=cfg.id,
        label="Yes",
        time=row.time,
    )
    _answer(task, cfg, row_id, "No").save()
    return project, task, run, answer


def test_workspaceless_member_gets_404_on_rows_and_does_not_reconcile_answers(
    organization, user, eval_template, instant_eval_enabled
):
    project, task, run, answer = _paused_run_with_stale_answer(
        organization, user, eval_template
    )
    version_before = run.answers_version
    member_client = _client_without_workspace(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )

    resp = member_client.get(
        ROWS,
        {"project_id": str(project.id), "eval_task_id": str(task.id)},
    )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    answer.refresh_from_db()
    run.refresh_from_db()
    assert answer.label == "Yes"
    assert run.answers_version == version_before


def test_workspaceless_member_gets_404_on_export_and_does_not_reconcile_answers(
    organization, user, eval_template, instant_eval_enabled
):
    project, task, run, answer = _paused_run_with_stale_answer(
        organization, user, eval_template
    )
    version_before = run.answers_version
    member_client = _client_without_workspace(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )

    resp = member_client.get(
        EXPORT,
        {"project_id": str(project.id), "eval_task_id": str(task.id)},
    )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    answer.refresh_from_db()
    run.refresh_from_db()
    assert answer.label == "Yes"
    assert run.answers_version == version_before


def test_workspaceless_member_gets_404_on_summary_and_runs_history(
    organization, user, eval_template, instant_eval_enabled
):
    project, task, run, _ = _paused_run_with_stale_answer(
        organization, user, eval_template
    )
    version_before = run.answers_version
    member_client = _client_without_workspace(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )

    summary_resp = member_client.get(
        SUMMARY,
        {"project_id": str(project.id), "eval_task_id": str(task.id)},
    )
    runs_resp = member_client.get(
        RUNS,
        {"project_id": str(project.id)},
    )

    assert summary_resp.status_code == status.HTTP_404_NOT_FOUND
    assert runs_resp.status_code == status.HTTP_404_NOT_FOUND
    run.refresh_from_db()
    assert run.answers_version == version_before


def test_workspaceless_org_admin_can_still_read_rows_and_export(
    organization, user, eval_template, instant_eval_enabled
):
    project, task, _, _ = _paused_run_with_stale_answer(
        organization, user, eval_template
    )
    admin_client = _client_without_workspace(
        organization,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
    )

    rows_resp = admin_client.get(
        ROWS,
        {"project_id": str(project.id), "eval_task_id": str(task.id)},
    )
    export_resp = admin_client.get(
        EXPORT,
        {"project_id": str(project.id), "eval_task_id": str(task.id)},
    )

    assert rows_resp.status_code == status.HTTP_200_OK
    assert export_resp.status_code == status.HTTP_200_OK
