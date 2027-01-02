"""Regression coverage for synchronous prompt rendering in async runs."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from model_hub.utils.async_prompt_runner import run_template_async


def test_blocking_variable_replacement_does_not_block_event_loop(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    config = {
        "messages": [{"role": "user", "content": "Hello {{name}}"}],
        "configuration": {"model": "gpt-4o-mini"},
    }
    execution = SimpleNamespace(
        id="execution-1",
        template_version="v1",
        prompt_config_snapshot=config,
        variable_names={"name": ["Ada"]},
        output=[],
        metadata=[],
        is_draft=True,
        updated_at=None,
        save=MagicMock(),
    )
    template = SimpleNamespace(id="template-1")
    workspace = SimpleNamespace(id="workspace-1")
    ws_manager = SimpleNamespace(
        stop_seen=False,
        is_streaming_stopped=AsyncMock(return_value=False),
        notify_process_started=AsyncMock(),
        send_error_message=AsyncMock(),
        send_all_completed_message=AsyncMock(),
    )
    fake_runner = MagicMock()
    fake_runner.litellm_response_async = AsyncMock(
        return_value=("answer", {"metadata": {"usage": {"total_tokens": 1}}})
    )

    def blocking_replace_variables(*args, **kwargs):
        started.set()
        if not release.wait(timeout=5):
            raise AssertionError("replacement worker was not released")
        return [
            {
                "role": "user",
                "content": [{"type": "text", "text": "Hello Ada"}],
            }
        ]

    monkeypatch.setattr(
        "model_hub.views.prompt_template.replace_variables",
        blocking_replace_variables,
    )

    async def run_and_check_progress():
        with (
            patch(
                "model_hub.utils.async_prompt_runner.Organization.objects.get",
                return_value=SimpleNamespace(id="org-1"),
            ),
            patch(
                "model_hub.utils.async_prompt_runner.RunPrompt",
                return_value=fake_runner,
            ),
            patch(
                "model_hub.utils.async_prompt_runner."
                "log_and_deduct_cost_for_api_request",
                None,
            ),
            patch("model_hub.utils.async_prompt_runner.close_old_connections"),
            patch("channels.db.close_old_connections"),
        ):
            runner_task = asyncio.create_task(
                run_template_async(
                    template=template,
                    execution=execution,
                    organization_id="org-1",
                    version_to_run="v1",
                    is_run="prompt",
                    run_index=0,
                    workspace=workspace,
                    ws_manager=ws_manager,
                )
            )
            assert await asyncio.to_thread(started.wait, 5)
            progress_task = asyncio.create_task(asyncio.sleep(0, result="progress"))
            assert await asyncio.wait_for(progress_task, timeout=0.5) == "progress"
            release.set()
            await runner_task
            assert execution.output == ["answer"]
            ws_manager.send_error_message.assert_not_awaited()
            ws_manager.send_all_completed_message.assert_awaited_once()

    asyncio.run(run_and_check_progress())
