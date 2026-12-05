"""The agent evaluator's tool context carries only what the run names."""

import pytest

from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]


def _evaluator(**ids):
    return AgentEvaluator(
        rule_prompt="check that the response is correct",
        model="turing_large",
        output_type="Pass/Fail",
        **ids,
    )


def test_a_run_without_a_user_borrows_none_from_the_organization(
    organization, workspace, user
):
    # The organization has a member, but the run names no user.
    assert user.organization_id == organization.id

    context = _evaluator(
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )._build_tool_context()

    assert context.user is None
    assert context.organization == organization
    assert context.workspace == workspace


def test_a_run_that_names_its_user_keeps_it(organization, workspace, user):
    context = _evaluator(
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
        user_id=str(user.id),
    )._build_tool_context()

    assert context.user == user
