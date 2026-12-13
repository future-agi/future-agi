"""Connector tools load only for the eval's resolved org, user and workspace."""

import uuid
from unittest.mock import patch

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from ee.evals.llm.agent_evaluator.evaluator import EMPTY_SCOPE_NOTE, AgentEvaluator
from ee.falcon_ai.llm_client import FalconLLMClient

CONNECTOR_ID = "00000000-0000-4000-8000-0000000000c1"


async def _verdict_model(client, messages, tools=None):
    verdict = '{"result": "Pass", "explanation": "ok"}'
    yield {"choices": [{"delta": {"content": verdict}, "finish_reason": "stop"}]}


def _run(**ids):
    evaluator = AgentEvaluator(
        rule_prompt="Judge the answer.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        tools={"connectors": [CONNECTOR_ID]},
        **ids,
    )
    with (
        patch.object(FalconLLMClient, "stream_completion", _verdict_model),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch("ee.falcon_ai.mcp_tools.load_mcp_tools", return_value=[]) as load,
    ):
        load.eval_result = evaluator.run()
    return load


@pytest.mark.django_db
class TestEmptyScopeIsReported:
    def test_actorless_run_says_its_tools_had_no_scope(self, organization, workspace):
        load = _run(
            organization_id=str(organization.id), workspace_id=str(workspace.id)
        )

        reason = load.eval_result.eval_results[0]["reason"]
        assert EMPTY_SCOPE_NOTE in reason
        assert reason.startswith("ok")

    def test_resolved_run_carries_no_scope_note(self, organization, user, workspace):
        load = _run(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            user_id=str(user.id),
        )

        assert EMPTY_SCOPE_NOTE not in load.eval_result.eval_results[0]["reason"]


@pytest.mark.django_db
class TestEvalMcpScope:
    def test_resolved_eval_loads_tools_for_its_own_workspace(
        self, organization, user, workspace
    ):
        load = _run(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            user_id=str(user.id),
        )

        load.assert_called_once()
        # The tools load as the member the eval runs as.
        assert load.call_args.kwargs == {
            "organization": organization,
            "workspace": workspace,
            "user": user,
        }

    @pytest.mark.parametrize(
        "workspace_id",
        [None, str(uuid.uuid4()), "not-a-uuid"],
        ids=["unset", "unknown", "malformed"],
    )
    def test_unresolved_workspace_loads_no_tools(
        self, organization, user, workspace, workspace_id
    ):
        load = _run(
            organization_id=str(organization.id),
            workspace_id=workspace_id,
            user_id=str(user.id),
        )

        load.assert_not_called()

    @pytest.mark.parametrize("user_id", [None, "unknown"])
    def test_unresolved_user_loads_no_tools(
        self, organization, user, workspace, user_id
    ):
        load = _run(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            user_id=str(uuid.uuid4()) if user_id else None,
        )

        load.assert_not_called()

    def test_user_without_workspace_access_loads_no_tools(
        self, organization, user, workspace
    ):
        with patch.object(User, "can_access_workspace", return_value=False):
            load = _run(
                organization_id=str(organization.id),
                workspace_id=str(workspace.id),
                user_id=str(user.id),
            )

        load.assert_not_called()


@pytest.mark.django_db
class TestEvalUserMembership:
    def _context(self, organization, workspace, user):
        return AgentEvaluator(
            rule_prompt="Judge {{output}}",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            user_id=str(user.id),
        )._build_tool_context()

    def test_inactive_user_gives_empty_context(self, organization, user, workspace):
        User.objects.filter(pk=user.pk).update(is_active=False)

        context = self._context(organization, workspace, user)

        assert (context.user, context.organization, context.workspace) == (
            None,
            None,
            None,
        )

    def test_inactive_membership_gives_empty_context(
        self, organization, user, workspace
    ):
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

        context = self._context(organization, workspace, user)

        assert (context.user, context.organization, context.workspace) == (
            None,
            None,
            None,
        )

    def test_user_without_workspace_access_gives_empty_context(
        self, organization, user, workspace
    ):
        with patch.object(User, "can_access_workspace", return_value=False):
            context = self._context(organization, workspace, user)

        assert context.organization is None
        assert context.workspace is None

    @pytest.mark.parametrize("field", ["workspace_id", "user_id", "organization_id"])
    def test_malformed_id_gives_empty_context(
        self, organization, user, workspace, field
    ):
        ids = {
            "organization_id": str(organization.id),
            "workspace_id": str(workspace.id),
            "user_id": str(user.id),
        }
        ids[field] = "not-a-uuid"

        context = AgentEvaluator(
            rule_prompt="Judge {{output}}", **ids
        )._build_tool_context()

        assert context.organization is None
        assert context.workspace is None
        assert context.user is None
