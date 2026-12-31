"""Regression tests for async prompt run output/metadata list padding."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from model_hub.utils.async_prompt_runner import run_template_async


def test_async_prompt_runner_pads_existing_output_when_input_row_added():
    config = {
        "messages": [{"role": "user", "content": "Tell me about {{topic}}"}],
        "configuration": {"model": "gpt-4o-mini"},
    }
    execution = SimpleNamespace(
        id="exec-1",
        template_version="v1",
        prompt_config_snapshot=config,
        placeholders=None,
        variable_names={"topic": ["first", "second"]},
        output=["existing-answer-0"],
        metadata=[{"usage": {"total_tokens": 5}}],
        is_draft=False,
        updated_at=None,
        save=MagicMock(),
    )
    template = SimpleNamespace(id="tpl-1")
    org = SimpleNamespace(id="org-1")
    ws_manager = SimpleNamespace(
        stop_seen=False,
        is_streaming_stopped=AsyncMock(return_value=False),
        notify_process_started=AsyncMock(),
        send_error_message=AsyncMock(),
        send_all_completed_message=AsyncMock(),
    )
    fake_runner = MagicMock()
    fake_runner.litellm_response_async = AsyncMock(
        side_effect=[
            ("answer-0", {"metadata": {"usage": {"total_tokens": 10}}}),
            ("answer-1", {"metadata": {"usage": {"total_tokens": 12}}}),
        ]
    )

    with (
        patch(
            "model_hub.utils.async_prompt_runner.Organization.objects.get",
            return_value=org,
        ),
        patch(
            "model_hub.utils.async_prompt_runner.RunPrompt", return_value=fake_runner
        ),
        patch(
            "model_hub.utils.async_prompt_runner.log_and_deduct_cost_for_api_request",
            None,
        ),
        patch("model_hub.utils.async_prompt_runner.close_old_connections"),
        patch("channels.db.close_old_connections"),
    ):
        asyncio.run(
            run_template_async(
                template=template,
                execution=execution,
                organization_id="org-1",
                version_to_run="v1",
                is_run="prompt",
                run_index=None,
                workspace=None,
                ws_manager=ws_manager,
            )
        )

    assert execution.output == ["answer-0", "answer-1"]
    assert execution.metadata == [
        {"usage": {"total_tokens": 10}},
        {"usage": {"total_tokens": 12}},
    ]
    execution.save.assert_called_once()
    ws_manager.send_error_message.assert_not_awaited()
    ws_manager.send_all_completed_message.assert_awaited_once()
