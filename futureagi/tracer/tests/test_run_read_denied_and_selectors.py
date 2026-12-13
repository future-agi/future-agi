"""Regression tests for run_read_denied and workspace-withheld selector guards."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db.models import Q

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.selectors.error_localizer import (
    list_error_localizer_tasks_for_call_execution,
)
from model_hub.selectors.eval_list_charts import read_eval_list_charts
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.test_execution import TestExecution
from simulate.selectors.agent_environments import in_scope
from simulate.views.run_policy import _resolve_org_and_workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS, no_rows_q
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    retrieve_trace_detail_ch,
)
from tracer.services.simulation_project import run_read_denied

pytestmark = pytest.mark.django_db


def _member_in_workspace(organization, workspace, email):
    member = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="run-scope-member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_mem = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
            organization_membership=org_mem,
        )
    return member


def test_run_read_denied_distinguishes_denied_from_readable_run(
    organization, user, workspace
):
    clear_workspace_context()
    ws_a = Workspace.no_workspace_objects.create(
        name="Run Scope A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Run Scope B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    member_a = _member_in_workspace(organization, ws_a, "run-scope-a@example.com")
    member_b = _member_in_workspace(organization, ws_b, "run-scope-b@example.com")

    agent_b = AgentDefinition.no_workspace_objects.create(
        agent_name="Workspace B Agent",
        agent_type="voice",
        inbound=True,
        organization=organization,
        workspace=ws_b,
    )
    run_b = RunTest.no_workspace_objects.create(
        name="Workspace B Run",
        organization=organization,
        workspace=ws_b,
        agent_definition=agent_b,
    )
    exec_b = TestExecution.no_workspace_objects.create(
        run_test=run_b,
        agent_definition=agent_b,
        total_scenarios=1,
        total_calls=1,
        completed_calls=0,
    )

    req_a = SimpleNamespace(user=member_a, organization=organization, workspace=ws_a)
    req_b = SimpleNamespace(user=member_b, organization=organization, workspace=ws_b)

    assert run_read_denied(req_a, test_execution_id=exec_b.id) is True
    assert run_read_denied(req_b, test_execution_id=exec_b.id) is False
    assert run_read_denied(req_a) is False
    assert (
        run_read_denied(req_a, test_execution_id=exec_b.id, call_execution_id=exec_b.id)
        is False
    )

    captured = {}

    def fake_read_trace_detail(*args, **kwargs):
        from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailNotFound

        proj_ids = kwargs.get(
            "authorized_project_ids", args[2] if len(args) > 2 else []
        )
        captured["authorized_project_ids"] = list(proj_ids)
        raise TraceDetailNotFound("trace not found")

    from tracer.models.trace import Trace

    with (
        patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
            side_effect=fake_read_trace_detail,
        ),
        pytest.raises(Trace.DoesNotExist),
    ):
        retrieve_trace_detail_ch(
            SimpleNamespace(),
            req_a,
            "trace-denied-run",
            SimpleNamespace(),
            test_execution_id=exec_b.id,
        )

    assert captured.get("authorized_project_ids", []) == []


def test_selectors_and_run_policy_withhold_rows_without_workspace(
    organization, user, workspace
):
    clear_workspace_context()
    try:
        assert in_scope(None) == Q(workspace__isnull=True)
        set_workspace_context(
            organization=organization,
            workspace=None,
            user=user,
            no_workspace_access=True,
        )
        assert in_scope(None) == no_rows_q()
        assert in_scope(workspace) == Q(workspace=workspace)

        task = ErrorLocalizerTask.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source="simulate",
            metadata={"call_execution_id": "call-123"},
        )
        assert task.pk is not None
        assert (
            list_error_localizer_tasks_for_call_execution(
                "call-123", source="simulate", workspace=None
            ).count()
            == 0
        )

        with patch("model_hub.selectors.eval_list_charts.cache.get") as cache_get:
            chart_result = read_eval_list_charts(
                organization=organization,
                workspace=None,
                template_ids=["tpl-1"],
            )
        cache_get.assert_not_called()
        assert chart_result["query_complete"] is True
        assert "tpl-1" in chart_result["charts"]

        req = SimpleNamespace(user=user, organization=organization, workspace=None)
        setattr(req, NO_WORKSPACE_ACCESS, True)
        resolved_org, resolved_ws = _resolve_org_and_workspace(req)
        assert resolved_org == organization
        assert resolved_ws is None
    finally:
        clear_workspace_context()
