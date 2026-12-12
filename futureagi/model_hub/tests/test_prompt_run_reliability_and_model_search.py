"""Tests for prompt run reliability (no-version is_run, persistence/reaper, safe errors)
and gateway-qualified eval model search."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from model_hub.utils.run_prompt_errors import (
    SAFE_PROMPT_RUN_GENERIC_ERROR,
    SAFE_PROMPT_RUN_STALE_ERROR,
    SAFE_PROMPT_RUN_TIMEOUT_ERROR,
    safe_prompt_run_error,
)
from model_hub.views.prompt_template import (
    _PROMPT_RUN_STATE_KEY,
    PromptTemplateViewSet,
    _mark_prompt_run_started,
)

pytestmark = pytest.mark.django_db


def _org_headers(organization, workspace):
    return {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }


def _seed_prompt_version(prompt_version, *, is_draft: bool = True):
    prompt_version.prompt_config_snapshot = {
        "messages": [{"role": "user", "content": "Hi {{name}}"}],
        "configuration": {"model": "gpt-4o-mini"},
    }
    prompt_version.variable_names = {"name": ["Alice"]}
    prompt_version.output = []
    prompt_version.is_draft = is_draft
    prompt_version.save(
        update_fields=[
            "prompt_config_snapshot",
            "variable_names",
            "output",
            "is_draft",
        ]
    )
    return prompt_version.original_template


def test_run_template_with_is_run_true_and_no_version_dispatches_and_persists_state(
    auth_client, organization, workspace, prompt_version
):
    template = _seed_prompt_version(prompt_version, is_draft=True)
    headers = _org_headers(organization, workspace)
    cache.clear()

    with patch("model_hub.views.prompt_template.submit_with_retry") as mock_submit:
        resp = auth_client.post(
            f"/model-hub/prompt-templates/{template.id}/run_template/",
            {
                "prompt_config": [
                    {
                        "messages": [{"role": "user", "content": "Hi {{name}}"}],
                        "configuration": {"model": "gpt-4o-mini"},
                    }
                ],
                "variable_names": {"name": ["Alice"]},
                "is_run": True,
            },
            format="json",
            **headers,
        )

    assert resp.status_code == 200, resp.content
    mock_submit.assert_called_once()
    prompt_version.refresh_from_db()
    assert isinstance(prompt_version.metadata, dict)
    assert prompt_version.metadata[_PROMPT_RUN_STATE_KEY]["status"] == "running"
    assert prompt_version.is_draft is False


def test_get_run_status_reaps_stale_running_prompt_and_persists_failure(
    settings, auth_client, organization, workspace, prompt_version
):
    settings.PROMPT_RUN_STALE_TIMEOUT_SECONDS = 60
    template = _seed_prompt_version(prompt_version, is_draft=False)
    headers = _org_headers(organization, workspace)
    cache.clear()

    _mark_prompt_run_started(prompt_version)
    stale_time = (timezone.now() - timedelta(seconds=180)).isoformat()
    prompt_version.metadata[_PROMPT_RUN_STATE_KEY]["started_at"] = stale_time
    prompt_version.save(update_fields=["metadata"])

    resp = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/"
        f"?template_version={prompt_version.template_version}",
        **headers,
    )
    assert resp.status_code == 200, resp.content
    result = resp.json()["result"]
    assert result["status"] == "failed"
    assert result["error_message"] == SAFE_PROMPT_RUN_STALE_ERROR

    prompt_version.refresh_from_db()
    assert prompt_version.metadata[_PROMPT_RUN_STATE_KEY]["status"] == "failed"
    assert prompt_version.metadata[_PROMPT_RUN_STATE_KEY]["reaped"] is True


def test_run_outer_exception_persists_safe_error_surviving_cache_clear(
    auth_client, organization, workspace, prompt_version
):
    template = _seed_prompt_version(prompt_version, is_draft=False)
    headers = _org_headers(organization, workspace)
    cache.clear()

    view = PromptTemplateViewSet()
    fake_ws = MagicMock()
    with (
        patch("model_hub.views.prompt_template.close_old_connections"),
        patch(
            "model_hub.views.prompt_template.parse_placeholder_bindings",
            side_effect=RuntimeError("psql://secret:pass@db.internal/prod"),
        ),
    ):
        view.run(
            template=template,
            execution=prompt_version,
            organization_id=str(organization.id),
            version_to_run=prompt_version.template_version,
            is_run=True,
            is_sdk=False,
            workspace=workspace,
            ws_manager=fake_ws,
        )

    # Clear Redis cache to verify durable DB persistence
    cache.clear()
    resp = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/"
        f"?template_version={prompt_version.template_version}",
        **headers,
    )
    assert resp.status_code == 200, resp.content
    result = resp.json()["result"]
    assert result["status"] == "failed"
    assert result["error_message"] == SAFE_PROMPT_RUN_GENERIC_ERROR
    assert "db.internal" not in result["error_message"]
    assert "secret:pass" not in result["error_message"]


def test_safe_prompt_run_error_never_leaks_raw_exceptions():
    assert safe_prompt_run_error(
        TimeoutError("upstream socket 10.0.0.5 timed out")
    ) == (SAFE_PROMPT_RUN_TIMEOUT_ERROR)
    msg = safe_prompt_run_error(ValueError("Bearer sk-secret-token failed at 10.1.2.3"))
    assert msg == SAFE_PROMPT_RUN_GENERIC_ERROR
    assert "sk-secret-token" not in msg
    assert "10.1.2.3" not in msg


def test_eval_model_list_search_matches_gateway_qualified_openai_model(
    auth_client, organization, workspace
):
    headers = _org_headers(organization, workspace)
    fake_models = [
        {
            "model_name": "gpt-4o-mini",
            "providers": "openai",
            "mode": "chat",
            "max_tokens": 16384,
            "is_custom": False,
        },
        {
            "model_name": "claude-sonnet-4-5",
            "providers": "anthropic",
            "mode": "chat",
            "max_tokens": 8192,
            "is_custom": False,
        },
    ]

    with (
        patch("model_hub.views.run_prompt.one_time_model_providers_update"),
        patch(
            "model_hub.views.run_prompt.LiteLLMModelManager",
            return_value=MagicMock(models=fake_models),
        ),
    ):
        resp = auth_client.get(
            "/model-hub/api/models_list/?search=openai/gpt-4o-mini&model_type=llm",
            **headers,
        )

    assert resp.status_code == 200, resp.content
    results = resp.json()["results"]
    assert len(results) == 1
    assert results[0]["model_name"] == "gpt-4o-mini"
    assert results[0]["providers"] == "openai"
