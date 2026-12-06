from unittest.mock import AsyncMock, Mock

import pytest

from ee.agenthub.prompt_generate_agent import prompt_generate


@pytest.mark.asyncio
async def test_improvement_uses_one_change_plan(monkeypatch):
    plan = "Describe the shape in a single sentence."
    improved_prompt = "In one sentence, describe {{shape}}."
    responses = {
        "generate_planning": "The user wants a shorter description.",
        "validate_planning": plan,
        "generate_refined_prompt": improved_prompt,
    }
    completion = AsyncMock(side_effect=lambda **kw: responses[kw["current_activity"]])
    llm = Mock(_get_completion_content_async=completion)
    monkeypatch.setattr(prompt_generate, "LLM", Mock(return_value=llm))
    monkeypatch.setattr(prompt_generate, "count_text_tokens", Mock(return_value=10))
    ws_manager = AsyncMock()

    await prompt_generate.PromptGenerator()._improve_prompt_async(
        original_prompt="Describe {{shape}}.",
        improvement_suggestions="Limit the answer to one sentence.",
        improve_id="example-improvement",
        ws_manager=ws_manager,
    )

    requests = [call.kwargs for call in completion.await_args_list]
    assert [request["current_activity"] for request in requests] == [
        "generate_planning",
        "validate_planning",
        "generate_refined_prompt",
    ]
    assert plan in requests[-1]["messages"][0]["content"]
    ws_manager.send_improve_prompt_completed_message.assert_awaited_once_with(
        improve_id="example-improvement", prompt=improved_prompt
    )
