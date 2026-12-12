"""Tests for prompt run reliability (no-version is_run, persistence/reaper, safe errors)
and gateway-qualified eval model search."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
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


def _setup_org_user_template():
    org = Organization.objects.create(name="Prompt Reliability Org")
    user = User.objects.create(
        email="prompt-reliability@example.com",
        first_name="Prompt",
        last_name="Tester",
        organization=org,
    )
    ws = Workspace.objects.create(name="Default WS", organization=org, created_by=user)
    template = PromptTemplate.objects.create(
        name="Reliability Prompt",
        organization=org,
        workspace=ws,
        prompt_config=[
            {
                "messages": [{"role": "user", "content": "Hi {{name}}"}],
                "configuration": {"model": "gpt-4o-mini"},
            }
        ],
        variable_names={"name": ["Alice"]},
    )
    version = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=template.prompt_config[0],
        variable_names={"name": ["Alice"]},
        output=[],
        is_draft=True,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(org.id),
        "HTTP_X_WORKSPACE_ID": str(ws.id),
    }
    return org, ws, user, template, version, client, headers


def test_run_template_with_is_run_true_and_no_version_dispatches_and_persists_state():
    _org, _ws, _user, template, version, client, headers = _setup_org_user_template()
    cache.clear()

    with patch("model_hub.views.prompt_template.submit_with_retry") as mock_submit:
        resp = client.post(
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
    version.refresh_from_db()
    assert isinstance(version.metadata, dict)
    assert version.metadata[_PROMPT_RUN_STATE_KEY]["status"] == "running"
    assert version.is_draft is False


def test_get_run_status_reaps_stale_running_prompt_and_persists_failure(settings):
    settings.PROMPT_RUN_STALE_TIMEOUT_SECONDS = 60
    _org, _ws, _user, template, version, client, headers = _setup_org_user_template()
    cache.clear()

    _mark_prompt_run_started(version)
    stale_time = (timezone.now() - timedelta(seconds=180)).isoformat()
    version.metadata[_PROMPT_RUN_STATE_KEY]["started_at"] = stale_time
    version.save(update_fields=["metadata"])

    resp = client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/"
        f"?template_version={version.template_version}",
        **headers,
    )
    assert resp.status_code == 200, resp.content
    result = resp.json()["result"]
    assert result["status"] == "failed"
    assert result["error_message"] == SAFE_PROMPT_RUN_STALE_ERROR

    version.refresh_from_db()
    assert version.metadata[_PROMPT_RUN_STATE_KEY]["status"] == "failed"
    assert version.metadata[_PROMPT_RUN_STATE_KEY]["reaped"] is True


def test_run_outer_exception_persists_safe_error_surviving_cache_clear():
    org, ws, _user, template, version, client, headers = _setup_org_user_template()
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
            execution=version,
            organization_id=str(org.id),
            version_to_run=version.template_version,
            is_run=True,
            is_sdk=False,
            workspace=ws,
            ws_manager=fake_ws,
        )

    # Clear Redis cache to verify durable DB persistence
    cache.clear()
    resp = client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/"
        f"?template_version={version.template_version}",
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


def test_eval_model_list_search_matches_gateway_qualified_openai_model():
    _org, _ws, _user, _template, _version, client, headers = _setup_org_user_template()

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
        resp = client.get(
            "/model-hub/api/models_list/?search=openai/gpt-4o-mini&model_type=llm",
            **headers,
        )

    assert resp.status_code == 200, resp.content
    results = resp.json()["results"]
    assert len(results) == 1
    assert results[0]["model_name"] == "gpt-4o-mini"
    assert results[0]["providers"] == "openai"
