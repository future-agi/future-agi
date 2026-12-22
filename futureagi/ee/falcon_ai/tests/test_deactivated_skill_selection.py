from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation, Skill
from ee.falcon_ai.prompt_builder import PromptBuilder


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_deactivated_custom_skill_not_applied_by_id_or_slash(
    user, organization, workspace, monkeypatch
):
    """Positive control: an active custom skill selected by ID contributes its
    instructions to the system prompt. Once deactivated (is_active=False),
    neither selecting by retained ID nor invoking by slash command applies
    the skill to a fresh turn."""
    skill = await Skill.no_workspace_objects.acreate(
        organization=organization,
        workspace=workspace,
        name="Checklist Formatter",
        slug="checklist-formatter",
        description="Format notes as checklists",
        instructions="Format the answer as a checklist.",
        is_builtin=False,
        is_active=True,
    )
    conversation = await Conversation.no_workspace_objects.acreate(
        organization=organization,
        workspace=workspace,
        user=user,
        title="Skill selection test",
    )

    captured_prompts: list[str] = []

    async def fake_run(self, *args, skill=None, **kwargs):
        prompt = PromptBuilder().build(
            mode=None,
            skill=skill,
            memories=[],
            tools=[],
            context={},
            workspace_name=workspace.name,
            user_email=user.email,
        )
        captured_prompts.append(prompt)
        return SimpleNamespace(
            content="ok",
            tool_calls=[],
            token_usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            cost_usd=0.0,
        )

    from ee.falcon_ai import agent as agent_module

    monkeypatch.setattr(agent_module.AgentLoop, "run", fake_run)

    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = workspace
    consumer.scope = {"user": user, "support_session": False}
    consumer.send_json = AsyncMock()
    consumer._get_conversation_and_history = AsyncMock(return_value=(conversation, []))
    consumer._save_message = AsyncMock()
    consumer._emit_chat_usage = lambda *a, **k: None
    consumer._emit_chat_usage_from_cost = lambda *a, **k: None
    consumer._check_turn_access = AsyncMock(return_value=True)
    consumer._load_user_memories = AsyncMock(return_value=[])
    consumer._load_workspace_memories = AsyncMock(return_value=[])

    # 1. Positive control: active skill selected by ID appears in system prompt.
    await consumer._run_agent(
        conversation_id=str(conversation.id),
        user_message_content="Summarize this note.",
        context_page=None,
        file_context=None,
        skill_id=str(skill.id),
    )
    assert len(captured_prompts) == 1
    assert f"ACTIVE SKILL: {skill.name}" in captured_prompts[0]
    assert "Format the answer as a checklist." in captured_prompts[0]

    # 2. Deactivate the custom skill.
    await Skill.no_workspace_objects.filter(id=skill.id).aupdate(is_active=False)

    # 3. Fresh turn selected by retained ID must NOT apply the deactivated skill.
    await consumer._run_agent(
        conversation_id=str(conversation.id),
        user_message_content="Summarize this note.",
        context_page=None,
        file_context=None,
        skill_id=str(skill.id),
    )
    assert len(captured_prompts) == 2
    assert "ACTIVE SKILL:" not in captured_prompts[1]
    assert "Format the answer as a checklist." not in captured_prompts[1]

    # 4. Fresh turn invoked by slash command must also NOT resolve the deactivated skill.
    slash_match = await Skill.no_workspace_objects.filter(
        organization=organization,
        slug=skill.slug,
        is_active=True,
    ).afirst()
    assert slash_match is None
    await consumer._run_agent(
        conversation_id=str(conversation.id),
        user_message_content=f"/{skill.slug} Summarize this note.",
        context_page=None,
        file_context=None,
        skill_id=None,
    )
    assert len(captured_prompts) == 3
    assert "ACTIVE SKILL:" not in captured_prompts[2]
    assert "Format the answer as a checklist." not in captured_prompts[2]
