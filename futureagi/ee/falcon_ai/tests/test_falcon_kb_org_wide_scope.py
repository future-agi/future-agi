"""Falcon sets ToolContext.organization_wide for org-wide no-workspace runs,
and kb_search honours that flag through knowledge_base_scope."""

import uuid
from unittest.mock import AsyncMock, Mock, patch

import pytest
from asgiref.sync import async_to_sync

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.tools.web.kb_search import kb_visible_to_context
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from tfc.constants.levels import Level

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_ee]


def _org_user(organization, *, role: str, level: int) -> User:
    suffix = uuid.uuid4().hex[:8]
    account = User.objects.create_user(
        email=f"falcon-kb-{role.lower()}-{suffix}@example.invalid",
        password="Synthetic-falcon-kb-password",
        name=f"Synthetic {role}",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    return User.objects.get(pk=account.pk)


def _side_workspace(organization, owner, name: str) -> Workspace:
    return Workspace.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )


def _capture_tool_context(account, organization, active_workspace) -> ToolContext:
    conversation = Conversation.no_workspace_objects.create(
        user=account,
        organization=organization,
        workspace=active_workspace,
        title="KB Scope Test",
    )
    consumer = FalconAIConsumer()
    consumer.user = account
    consumer.scope = {"type": "websocket", "user": account}
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = active_workspace
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()

    with (
        patch("ee.falcon_ai.consumers.StreamBuffer"),
        patch("ee.falcon_ai.consumers.AgentLoop") as agent_loop,
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=Mock(allowed=False, reason="stop after ToolContext"),
        ),
    ):
        async_to_sync(consumer._run_agent)(str(conversation.id), "search kb", "")

    assert agent_loop.call_count == 1
    return agent_loop.call_args.kwargs["tool_context"]


def test_falcon_sets_organization_wide_for_admin_without_workspace(
    user, organization, workspace
):
    side = _side_workspace(organization, user, "Side KB")
    kb = KnowledgeBaseFile.objects.create(
        name="Side Notes",
        organization=organization,
        workspace=side,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    admin = _org_user(organization, role="Admin", level=Level.ADMIN)

    captured = _capture_tool_context(admin, organization, None)

    assert captured.workspace is None
    assert captured.organization_wide is True
    assert kb_visible_to_context(str(kb.id), captured) is True

    plain = ToolContext(user=admin, organization=organization, workspace=None)
    assert plain.organization_wide is False
    assert kb_visible_to_context(str(kb.id), plain) is False


def test_falcon_keeps_organization_wide_false_when_workspace_is_set(
    user, organization, workspace
):
    side_a = _side_workspace(organization, user, "Side A")
    side_b = _side_workspace(organization, user, "Side B")
    kb = KnowledgeBaseFile.objects.create(
        name="Side B Notes",
        organization=organization,
        workspace=side_b,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    admin = _org_user(organization, role="Admin", level=Level.ADMIN)

    captured = _capture_tool_context(admin, organization, side_a)

    assert captured.workspace == side_a
    assert captured.organization_wide is False
    assert kb_visible_to_context(str(kb.id), captured) is False


def test_falcon_keeps_organization_wide_false_for_non_admin_without_workspace(
    user, organization, workspace
):
    side = _side_workspace(organization, user, "Member Side")
    kb = KnowledgeBaseFile.objects.create(
        name="Private Notes",
        organization=organization,
        workspace=side,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    member = _org_user(organization, role="Member", level=Level.MEMBER)

    captured = _capture_tool_context(member, organization, None)

    assert captured.workspace is None
    assert captured.organization_wide is False
    assert kb_visible_to_context(str(kb.id), captured) is False
