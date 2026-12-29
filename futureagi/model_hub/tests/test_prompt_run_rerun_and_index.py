"""Regression tests for prompt version reruns and indexed first-run execution."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import close_old_connections

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.views.prompt_template import PromptTemplateViewSet

pytestmark = [pytest.mark.django_db(transaction=True)]


def _make_template_and_version(
    organization, workspace, user, *, output=None, variable_names=None
):
    template = PromptTemplate.no_workspace_objects.create(
        name="prompt-rerun-test",
        organization=organization,
        workspace=workspace,
        variable_names=variable_names
        if variable_names is not None
        else {"color": ["red"]},
        placeholders={},
    )
    version = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
        is_draft=output is None,
        prompt_config_snapshot={
            "messages": [{"role": "user", "content": "Pick {{color}}"}],
            "configuration": {"model": "gpt-4o-mini"},
        },
        variable_names=variable_names
        if variable_names is not None
        else {"color": ["red"]},
        placeholders={},
        output=output,
        metadata=[{"usage": {"total_tokens": 5}}] if output else None,
    )
    return template, version


def test_rerun_reports_running_until_worker_saves_new_output(
    auth_client, organization, workspace, user
):
    """A same-size rerun of a completed version must not report completed with the
    previous run's output while the new worker has not yet saved."""
    template, version = _make_template_and_version(
        organization,
        workspace,
        user,
        output=["answer-for-red"],
        variable_names={"color": ["red"]},
    )
    barrier = threading.Event()
    worker_started = threading.Event()
    worker_done = threading.Event()
    captured_call: list[tuple] = []

    def stub_submit(executor, fn, *args, **kwargs):
        captured_call.append((fn, args, kwargs))

        def _run_behind_barrier():
            worker_started.set()
            barrier.wait(timeout=10)
            try:
                fn(*args, **kwargs)
            finally:
                close_old_connections()
                worker_done.set()

        t = threading.Thread(target=_run_behind_barrier, daemon=True)
        t.start()
        return MagicMock()

    with (
        patch(
            "model_hub.views.prompt_template.submit_with_retry",
            side_effect=stub_submit,
        ),
        patch(
            "model_hub.views.prompt_template.RunPrompt.litellm_response",
            return_value=(
                "answer-for-blue",
                {"metadata": {"usage": {"total_tokens": 7}}},
            ),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=None,
        ),
    ):
        submit_resp = auth_client.post(
            f"/model-hub/prompt-templates/{template.id}/run_template/",
            {
                "name": template.name,
                "version": "v1",
                "is_run": "prompt",
                "variable_names": {"color": ["blue"]},
            },
            format="json",
        )
        assert submit_resp.status_code == 200, submit_resp.content
        assert worker_started.wait(timeout=5)

        # While the worker is blocked behind the barrier, polling status must NOT
        # report completed with the stale "answer-for-red" output.
        mid_poll = auth_client.get(
            f"/model-hub/prompt-templates/{template.id}/get-run-status/",
            {"template_version": "v1"},
        )
        assert mid_poll.status_code == 200, mid_poll.content
        mid_result = mid_poll.json()["result"]
        assert mid_result["status"] != "completed"
        assert "answer-for-red" not in (
            mid_result["executions_result"].get("output") or []
        )

        barrier.set()
        assert worker_done.wait(timeout=10)

        done_poll = auth_client.get(
            f"/model-hub/prompt-templates/{template.id}/get-run-status/",
            {"template_version": "v1"},
        )
        assert done_poll.status_code == 200, done_poll.content
        done_result = done_poll.json()["result"]
        assert done_result["status"] == "completed"
        assert done_result["executions_result"]["output"] == ["answer-for-blue"]


def test_rerun_cache_write_failure_does_not_abort_submission(
    auth_client, organization, workspace, user
):
    """A cache failure when writing the pending-run marker must not abort the run."""
    template, _ = _make_template_and_version(
        organization,
        workspace,
        user,
        output=["old-answer"],
        variable_names={"color": ["red"]},
    )
    submitted = []

    with (
        patch(
            "model_hub.views.prompt_template.cache.set",
            side_effect=RuntimeError("cache down"),
        ),
        patch(
            "model_hub.views.prompt_template.submit_with_retry",
            side_effect=lambda *args, **kwargs: submitted.append(args),
        ),
    ):
        resp = auth_client.post(
            f"/model-hub/prompt-templates/{template.id}/run_template/",
            {
                "name": template.name,
                "version": "v1",
                "is_run": "prompt",
                "variable_names": {"color": ["green"]},
            },
            format="json",
        )

    assert resp.status_code == 200, resp.content
    assert len(submitted) == 1
    # Even without cache, stale output was cleared so status is not falsely completed.
    poll = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/",
        {"template_version": "v1"},
    )
    assert poll.status_code == 200, poll.content
    assert poll.json()["result"]["status"] == "running"


@pytest.mark.parametrize(
    "initial_output", [None, []], ids=["null-output", "empty-output"]
)
def test_indexed_first_run_saves_output_without_index_error(
    organization, workspace, user, initial_output
):
    """Running run_index=0 on a version with no saved output saves output[0] and
    records usage once instead of raising IndexError."""
    template, version = _make_template_and_version(
        organization,
        workspace,
        user,
        output=initial_output,
        variable_names={"color": ["blue"]},
    )
    viewset = PromptTemplateViewSet()
    fake_ws = MagicMock()

    with (
        patch(
            "model_hub.views.prompt_template.RunPrompt.litellm_response",
            return_value=("blue-answer", {"metadata": {"usage": {"total_tokens": 11}}}),
        ) as provider_call,
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=None,
        ) as usage_call,
    ):
        result = viewset.run(
            template=template,
            execution=version,
            organization_id=organization.id,
            version_to_run="v1",
            is_run="prompt",
            is_sdk=True,
            run_index=0,
            workspace=workspace,
            ws_manager=fake_ws,
        )

    assert "error" not in result
    assert provider_call.call_count == 1
    assert usage_call.call_count == 1
    version.refresh_from_db()
    assert version.output == ["blue-answer"]
    assert version.is_draft is False


def test_indexed_first_run_error_path_does_not_raise_index_error(
    organization, workspace, user
):
    """If the provider raises on an indexed first run with output=None, the error
    handler persists the error message at index 0 instead of raising IndexError."""
    template, version = _make_template_and_version(
        organization,
        workspace,
        user,
        output=None,
        variable_names={"color": ["blue"]},
    )
    viewset = PromptTemplateViewSet()
    fake_ws = MagicMock()

    with patch(
        "model_hub.views.prompt_template.RunPrompt.litellm_response",
        side_effect=RuntimeError("provider boom"),
    ):
        result = viewset.run(
            template=template,
            execution=version,
            organization_id=organization.id,
            version_to_run="v1",
            is_run="prompt",
            is_sdk=True,
            run_index=0,
            workspace=workspace,
            ws_manager=fake_ws,
        )

    assert "error" not in result
    version.refresh_from_db()
    assert version.output == [
        "The prompt run failed due to an unexpected error. Please try again."
    ]
    assert version.is_draft is False


def test_pending_run_cleanup_does_not_clear_newer_run_marker(
    organization, workspace, user
):
    """An older worker's finally block must not delete a newer submission's marker."""
    template, version = _make_template_and_version(
        organization,
        workspace,
        user,
        output=[],
        variable_names={"color": ["blue"]},
    )
    pending_key = f"prompt_template_{template.id}_v1_pending_run"
    cache.set(pending_key, "newer-run-token", timeout=3600)
    viewset = PromptTemplateViewSet()
    fake_ws = MagicMock()

    with (
        patch(
            "model_hub.views.prompt_template.RunPrompt.litellm_response",
            return_value=("older-answer", {"metadata": {"usage": {"total_tokens": 3}}}),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=None,
        ),
    ):
        viewset.run(
            template=template,
            execution=version,
            organization_id=organization.id,
            version_to_run="v1",
            is_run="prompt",
            is_sdk=True,
            run_index=None,
            workspace=workspace,
            ws_manager=fake_ws,
            pending_run_id="older-run-token",
        )

    assert cache.get(pending_key) == "newer-run-token"
    cache.delete(pending_key)
