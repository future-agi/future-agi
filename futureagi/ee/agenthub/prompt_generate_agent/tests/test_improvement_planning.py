from unittest.mock import AsyncMock, Mock

import pytest

from ee.agenthub.prompt_generate_agent import prompt_generate


@pytest.fixture
def completion(monkeypatch):
    completion = AsyncMock()
    llm = Mock(_get_completion_content_async=completion)
    monkeypatch.setattr(prompt_generate, "LLM", Mock(return_value=llm))
    monkeypatch.setattr(prompt_generate, "count_text_tokens", Mock(return_value=10))
    return completion


@pytest.mark.asyncio
async def test_improvement_uses_one_change_plan(completion):
    plan = "Describe the shape in a single sentence.\nVariables to add: {{audience}}"
    improved_prompt = "In one sentence, describe {{shape}} to {{audience}}."
    completion.side_effect = [
        "The user wants a shorter description for a specific audience.",
        plan,
        "In one sentence, describe {{shape}}.",
        improved_prompt,
    ]
    ws_manager = AsyncMock()

    await prompt_generate.PromptGenerator()._improve_prompt_async(
        original_prompt="Describe {{shape}}.",
        improvement_suggestions="Use one sentence tailored to the audience.",
        improve_id="example-improvement",
        ws_manager=ws_manager,
    )

    requests = [call.kwargs for call in completion.await_args_list]
    assert [request["current_activity"] for request in requests] == [
        "generate_planning",
        "validate_planning",
        "generate_refined_prompt",
        "generate_refined_prompt",
    ]
    draft, retry = [request["messages"][0]["content"] for request in requests[2:]]
    assert plan in draft
    assert plan in retry
    assert "missing required template variables: {{audience}}" in retry
    ws_manager.send_improve_prompt_completed_message.assert_awaited_once_with(
        improve_id="example-improvement", prompt=improved_prompt
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["", " \n\t"])
async def test_improvement_rejects_empty_change_plan(completion, plan):
    completion.side_effect = ["The user wants a shorter description.", plan]
    ws_manager = AsyncMock()

    with pytest.raises(ValueError, match=r"^The change plan is empty\.$"):
        await prompt_generate.PromptGenerator()._improve_prompt_async(
            original_prompt="Describe {{shape}}.",
            improvement_suggestions="Limit the answer to one sentence.",
            improve_id="example-improvement",
            ws_manager=ws_manager,
        )

    assert [call.kwargs["current_activity"] for call in completion.await_args_list] == [
        "generate_planning",
        "validate_planning",
    ]
    ws_manager.send_improve_prompt_error_message.assert_awaited_once_with(
        improve_id="example-improvement", error="The change plan is empty."
    )
    ws_manager.send_improve_prompt_completed_message.assert_not_awaited()


@pytest.mark.parametrize("plan", ["", " \n\t"])
def test_sync_improvement_rejects_empty_change_plan(monkeypatch, plan):
    generator = prompt_generate.PromptGenerator()
    monkeypatch.setattr(
        generator, "_understand_intention", Mock(return_value="Shorter, please.")
    )
    monkeypatch.setattr(
        generator, "_identify_changes_preservation", Mock(return_value=plan)
    )
    refine = Mock()
    monkeypatch.setattr(generator, "_execute_improvement", refine)
    sent = Mock()
    monkeypatch.setattr(prompt_generate, "call_websocket", sent)

    generator._improve_prompt(
        original_prompt="Describe {{shape}}.",
        improvement_suggestions="Limit the answer to one sentence.",
        improve_id="example-improvement",
        organization_id="org-1",
    )

    messages = [call.kwargs["message"] for call in sent.call_args_list]
    assert messages[-1] == {
        "improve_id": "example-improvement",
        "status": "error",
        "type": "improve_prompt",
        "error": "The change plan is empty.",
    }
    assert not any(message.get("status") == "completed" for message in messages)
    refine.assert_not_called()
