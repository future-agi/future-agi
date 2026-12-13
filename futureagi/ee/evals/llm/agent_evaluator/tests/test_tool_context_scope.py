"""The eval's tool context uses only its recorded user and workspace."""

import uuid

import pytest

from ai_tools.base import ToolContext
from ai_tools.tests.fixtures import make_project
from ai_tools.tools.tracing._scope import project_scope_q
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from tracer.models.project import Project


def _evaluator(**ids):
    return AgentEvaluator(rule_prompt="Judge {{output}}", **ids)


def _reachable_projects(context):
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    return list(manager.filter(project_scope_q(context, project_prefix="")))


@pytest.mark.django_db
class TestEvalToolContextScope:
    def test_recorded_user_and_workspace_are_used(self, organization, user, workspace):
        project = make_project(
            ToolContext(user=user, organization=organization, workspace=workspace)
        )

        context = _evaluator(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            user_id=str(user.id),
        )._build_tool_context()

        assert context.user == user
        assert context.organization == organization
        assert context.workspace == workspace
        assert _reachable_projects(context) == [project]

    def test_unset_user_gives_no_fallback_user_and_no_projects(
        self, organization, user, workspace
    ):
        make_project(
            ToolContext(user=user, organization=organization, workspace=workspace)
        )

        context = _evaluator(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )._build_tool_context()

        assert context.user is None
        assert _reachable_projects(context) == []

    def test_unknown_workspace_gives_no_projects(self, organization, user, workspace):
        make_project(
            ToolContext(user=user, organization=organization, workspace=workspace)
        )

        context = _evaluator(
            organization_id=str(organization.id),
            workspace_id=str(uuid.uuid4()),
            user_id=str(user.id),
        )._build_tool_context()

        assert context.workspace is None
        assert _reachable_projects(context) == []

    def test_unset_workspace_gives_no_projects(self, organization, user, workspace):
        make_project(
            ToolContext(user=user, organization=organization, workspace=workspace)
        )

        context = _evaluator(
            organization_id=str(organization.id), user_id=str(user.id)
        )._build_tool_context()

        assert context.workspace is None
        assert _reachable_projects(context) == []
