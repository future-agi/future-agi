"""End-to-end KB binding for AgentEvaluator instance creation."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from evaluations.engine.instance import create_eval_instance
from model_hub.models.develop_dataset import KnowledgeBaseFile
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _agent_template(*, organization, workspace, kb_id):
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner="user",
        name="agent-kb-binding",
        eval_type="agent",
        criteria="Check accuracy",
        user_id=None,
        organization=organization,
        organization_id=organization.id,
        workspace=workspace,
        workspace_id=workspace.id,
        choices=None,
        choice_scores=None,
        pass_threshold=0.5,
        multi_choice=False,
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Check accuracy",
            "output": "Pass/Fail",
            "knowledge_bases": [kb_id, "", kb_id],
            "knowledge_base_id": kb_id,
            "required_keys": ["conversation"],
        },
    )


@pytest.fixture
def agent_kb_scope():
    organization = Organization.objects.create(name="Agent KB Binding Org")
    user = User.objects.create(
        email=f"agent-kb-{uuid.uuid4().hex[:8]}@example.com",
        is_active=True,
    )
    workspace = Workspace.objects.create(
        name="Agent KB Binding Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.MEMBER.value,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=workspace,
        level=Level.ADMIN,
    )
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Agent KB Binding KB",
        organization=organization,
        workspace=workspace,
        created_by=str(user.id),
    )
    return user, organization, workspace, kb


@pytest.mark.django_db
def test_create_eval_instance_builds_trusted_agent_kb_binding(agent_kb_scope):
    user, organization, workspace, kb = agent_kb_scope
    template = _agent_template(
        organization=organization,
        workspace=workspace,
        kb_id=str(kb.id),
    )

    instance, _ = create_eval_instance(
        eval_class=AgentEvaluator,
        eval_template=template,
        config={"kb_binding": {"actor_id": "spoofed-actor"}},
        model="gpt-4o",
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
        actor_user_id=str(user.id),
    )

    assert instance.kb_binding == {
        "actor_id": str(user.id),
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id),
        "approved_kb_ids": [str(kb.id)],
    }
    assert instance.kb_binding["actor_id"] != "spoofed-actor"


@pytest.mark.django_db
def test_create_eval_instance_strips_spoofed_binding_and_warns_without_actor(
    agent_kb_scope,
):
    _user, organization, workspace, kb = agent_kb_scope
    template = _agent_template(
        organization=organization,
        workspace=workspace,
        kb_id=str(kb.id),
    )

    with patch("evaluations.engine.instance.logger.warning") as warning:
        instance, _ = create_eval_instance(
            eval_class=AgentEvaluator,
            eval_template=template,
            config={
                "kb_binding": {
                    "actor_id": "spoofed-actor",
                    "approved_kb_ids": [str(kb.id)],
                }
            },
            model="gpt-4o",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            actor_user_id=None,
        )

    assert instance.kb_binding is None
    assert any(
        call.args[0] == "agent_eval_kb_binding_not_built"
        for call in warning.call_args_list
    )
