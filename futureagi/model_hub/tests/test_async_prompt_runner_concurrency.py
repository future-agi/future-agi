"""Tests for atomic row-slot merging during concurrent async prompt reruns."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync

from model_hub.models.run_prompt import PromptVersion
from model_hub.utils.async_prompt_runner import run_template_async

pytestmark = pytest.mark.django_db(transaction=True)


def _mock_ws_manager():
    ws = MagicMock(stop_seen=False)
    ws.is_streaming_stopped = AsyncMock(return_value=False)
    ws.notify_process_started = AsyncMock()
    ws.send_error_message = AsyncMock()
    ws.send_all_completed_message = AsyncMock()
    return ws


def test_concurrent_single_row_reruns_preserve_both_row_slots(
    prompt_template, prompt_version, workspace
):
    prompt_version.prompt_config_snapshot = {
        "messages": [{"role": "user", "content": "Summarize {{topic}}"}],
        "configuration": {"model": "gpt-4o-mini"},
    }
    prompt_version.variable_names = {"topic": ["alpha", "beta"]}
    prompt_version.output = ["old-0", "old-1"]
    prompt_version.metadata = [
        {"usage": {"total_tokens": 1}},
        {"usage": {"total_tokens": 2}},
    ]
    prompt_version.save(
        update_fields=["prompt_config_snapshot", "variable_names", "output", "metadata"]
    )

    # Both workers load the same pre-run snapshot before either finishes.
    stale_row_0 = PromptVersion.no_workspace_objects.get(pk=prompt_version.pk)
    stale_row_1 = PromptVersion.no_workspace_objects.get(pk=prompt_version.pk)

    runner_0 = MagicMock()
    runner_0.litellm_response_async = AsyncMock(
        return_value=("new-0", {"metadata": {"usage": {"total_tokens": 10}}})
    )
    runner_1 = MagicMock()
    runner_1.litellm_response_async = AsyncMock(
        return_value=("new-1", {"metadata": {"usage": {"total_tokens": 20}}})
    )

    with (
        patch(
            "model_hub.utils.async_prompt_runner.RunPrompt",
            side_effect=[runner_0, runner_1],
        ),
        patch(
            "model_hub.utils.async_prompt_runner.log_and_deduct_cost_for_api_request",
            None,
        ),
    ):
        async_to_sync(run_template_async)(
            template=prompt_template,
            execution=stale_row_0,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=0,
            workspace=workspace,
            ws_manager=_mock_ws_manager(),
        )
        async_to_sync(run_template_async)(
            template=prompt_template,
            execution=stale_row_1,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=1,
            workspace=workspace,
            ws_manager=_mock_ws_manager(),
        )

    prompt_version.refresh_from_db()
    assert prompt_version.output == ["new-0", "new-1"]
    assert prompt_version.metadata == [
        {"usage": {"total_tokens": 10}},
        {"usage": {"total_tokens": 20}},
    ]
    assert stale_row_1.output == ["new-0", "new-1"]
    assert stale_row_1.metadata == [
        {"usage": {"total_tokens": 10}},
        {"usage": {"total_tokens": 20}},
    ]


def test_single_row_rerun_pads_shorter_persisted_arrays(
    prompt_template, prompt_version, workspace
):
    prompt_version.prompt_config_snapshot = {
        "messages": [{"role": "user", "content": "Summarize {{topic}}"}],
        "configuration": {"model": "gpt-4o-mini"},
    }
    prompt_version.variable_names = {"topic": ["alpha", "beta"]}
    prompt_version.output = ["prior-0"]
    prompt_version.metadata = [{"usage": {"total_tokens": 3}}]
    prompt_version.save(
        update_fields=["prompt_config_snapshot", "variable_names", "output", "metadata"]
    )

    fake_runner = MagicMock()
    fake_runner.litellm_response_async = AsyncMock(
        return_value=("new-1", {"metadata": {"usage": {"total_tokens": 15}}})
    )

    with (
        patch(
            "model_hub.utils.async_prompt_runner.RunPrompt", return_value=fake_runner
        ),
        patch(
            "model_hub.utils.async_prompt_runner.log_and_deduct_cost_for_api_request",
            None,
        ),
    ):
        async_to_sync(run_template_async)(
            template=prompt_template,
            execution=prompt_version,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=1,
            workspace=workspace,
            ws_manager=_mock_ws_manager(),
        )

    prompt_version.refresh_from_db()
    assert prompt_version.output == ["prior-0", "new-1"]
    assert prompt_version.metadata == [
        {"usage": {"total_tokens": 3}},
        {"usage": {"total_tokens": 15}},
    ]


def test_concurrent_json_reruns_preserve_other_row_and_derived_variables(
    prompt_template, prompt_version, workspace
):
    prompt_version.prompt_config_snapshot = {
        "messages": [{"role": "user", "content": "Return JSON for {{topic}}"}],
        "configuration": {
            "model": "gpt-4o-mini",
            "response_format": {"type": "json_object"},
        },
    }
    prompt_version.variable_names = {"topic": ["alpha", "beta"]}
    prompt_version.output = ['{"city": "Old0"}', '{"city": "Old1"}']
    prompt_version.metadata = [
        {"usage": {"total_tokens": 1}},
        {"usage": {"total_tokens": 2}},
    ]
    prompt_version.save(
        update_fields=["prompt_config_snapshot", "variable_names", "output", "metadata"]
    )

    stale_row_0 = PromptVersion.no_workspace_objects.get(pk=prompt_version.pk)
    stale_row_1 = PromptVersion.no_workspace_objects.get(pk=prompt_version.pk)

    runner_0 = MagicMock()
    runner_0.litellm_response_async = AsyncMock(
        return_value=(
            '{"city": "Paris"}',
            {"metadata": {"usage": {"total_tokens": 11}}},
        )
    )
    runner_1 = MagicMock()
    runner_1.litellm_response_async = AsyncMock(
        return_value=(
            '{"city": "Tokyo"}',
            {"metadata": {"usage": {"total_tokens": 22}}},
        )
    )

    with (
        patch(
            "model_hub.utils.async_prompt_runner.RunPrompt",
            side_effect=[runner_0, runner_1],
        ),
        patch(
            "model_hub.utils.async_prompt_runner.log_and_deduct_cost_for_api_request",
            None,
        ),
    ):
        async_to_sync(run_template_async)(
            template=prompt_template,
            execution=stale_row_0,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=0,
            workspace=workspace,
            ws_manager=_mock_ws_manager(),
        )
        async_to_sync(run_template_async)(
            template=prompt_template,
            execution=stale_row_1,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=1,
            workspace=workspace,
            ws_manager=_mock_ws_manager(),
        )

    prompt_version.refresh_from_db()
    assert prompt_version.output == ['{"city": "Paris"}', '{"city": "Tokyo"}']
    assert prompt_version.metadata[0]["usage"] == {"total_tokens": 11}
    assert prompt_version.metadata[0]["derived_variables"]["output"]["is_json"] is True
    assert prompt_version.metadata[1] == {"usage": {"total_tokens": 22}}
