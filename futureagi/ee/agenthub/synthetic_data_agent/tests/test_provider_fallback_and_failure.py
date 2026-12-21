"""Regression tests for self-hosted / BYOK synthetic-data provider fallback
and terminal failure reporting (no infinite 0% completed hang).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache

from ee.agenthub.synthetic_data_agent.provider_resolver import (
    MISSING_SYNTHETIC_CREDENTIALS_MESSAGE,
    SyntheticDataCredentialsError,
    resolve_synthetic_llm_config,
)
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager


@pytest.fixture(autouse=True)
def clean_provider_env(monkeypatch):
    for var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def test_uses_vertex_ai_when_platform_google_credentials_present(monkeypatch):
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/fake-gcp-sa.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "fake-gcp-project")

    resolved = resolve_synthetic_llm_config(
        model_name="vertex_ai/gemini-3.7-flash",
        provider="vertex_ai",
    )
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-3.7-flash"
    assert resolved.source == "vertex_env"


def test_falls_back_to_org_byok_openrouter_before_openai_and_anthropic():
    fake_keys = {
        "openrouter": "or-test-key-synthetic-placeholder",
        "openai": "oa-test-key-synthetic-placeholder",
    }

    def fake_lookup(provider, organization_id, workspace_id=None):
        assert organization_id == "org-123"
        return fake_keys.get(provider)

    with patch(
        "ee.agenthub.synthetic_data_agent.provider_resolver._lookup_org_byok_key",
        side_effect=fake_lookup,
    ):
        resolved = resolve_synthetic_llm_config(
            model_name="vertex_ai/gemini-3.7-flash",
            provider="vertex_ai",
            organization_id="org-123",
            workspace_id="ws-456",
        )

    assert resolved.provider == "openrouter"
    assert resolved.model_name == "openrouter/openai/gpt-4o-mini"
    assert resolved.api_key == "or-test-key-synthetic-placeholder"
    assert resolved.source == "org_byok_fallback"


def test_falls_back_to_org_byok_openai_and_anthropic_when_openrouter_absent():
    def fake_lookup_openai(provider, organization_id, workspace_id=None):
        return "oa-test-key-synthetic-placeholder" if provider == "openai" else None

    with patch(
        "ee.agenthub.synthetic_data_agent.provider_resolver._lookup_org_byok_key",
        side_effect=fake_lookup_openai,
    ):
        resolved_oa = resolve_synthetic_llm_config(
            model_name="vertex_ai/gemini-3.7-flash",
            provider="vertex_ai",
            organization_id="org-123",
        )
    assert resolved_oa.provider == "openai"
    assert resolved_oa.model_name == "gpt-4o-mini"
    assert resolved_oa.api_key == "oa-test-key-synthetic-placeholder"

    def fake_lookup_anthropic(provider, organization_id, workspace_id=None):
        return "ant-test-key-synthetic-placeholder" if provider == "anthropic" else None

    with patch(
        "ee.agenthub.synthetic_data_agent.provider_resolver._lookup_org_byok_key",
        side_effect=fake_lookup_anthropic,
    ):
        resolved_ant = resolve_synthetic_llm_config(
            model_name="vertex_ai/gemini-3.7-flash",
            provider="vertex_ai",
            organization_id="org-123",
        )
    assert resolved_ant.provider == "anthropic"
    assert resolved_ant.model_name.startswith("anthropic/claude-")
    assert resolved_ant.api_key == "ant-test-key-synthetic-placeholder"


def test_falls_back_to_env_provider_keys_on_self_hosted(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-openrouter-placeholder")
    resolved = resolve_synthetic_llm_config(
        model_name="vertex_ai/gemini-3.7-flash",
        provider="vertex_ai",
    )
    assert resolved.provider == "openrouter"
    assert resolved.api_key == "env-openrouter-placeholder"
    assert resolved.source == "env_fallback"


def test_raises_actionable_credentials_error_when_no_provider_configured():
    with pytest.raises(SyntheticDataCredentialsError) as exc_info:
        resolve_synthetic_llm_config(
            model_name="vertex_ai/gemini-3.7-flash",
            provider="vertex_ai",
        )
    assert str(exc_info.value) == MISSING_SYNTHETIC_CREDENTIALS_MESSAGE
    assert "OpenRouter" in str(exc_info.value)
    assert "OpenAI" in str(exc_info.value)
    assert "Anthropic" in str(exc_info.value)


def test_synthetic_task_manager_marks_failure_with_error_message(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"synthetic-fail-{uuid.uuid4()}",
        }
    }
    cache.clear()
    mgr = SyntheticTaskManager()
    ds_id = str(uuid.uuid4())
    req_id = mgr.start_task(ds_id)
    assert mgr.get_task_info(ds_id)["status"] == "running"

    ok = mgr.mark_failed(
        ds_id, error=MISSING_SYNTHETIC_CREDENTIALS_MESSAGE, request_uuid=req_id
    )
    assert ok is True
    info = mgr.get_task_info(ds_id)
    assert info["status"] == "failed"
    assert info["error"] == MISSING_SYNTHETIC_CREDENTIALS_MESSAGE


@pytest.mark.django_db
def test_create_synthetic_dataset_records_failure_and_stops_running_columns(
    settings, organization, workspace, user
):
    from model_hub.models.choices import (
        CellStatus,
        DatasetSourceChoices,
        DataTypeChoices,
        SourceChoices,
        StatusType,
    )
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.tasks import develop_dataset

    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"synthetic-task-err-{uuid.uuid4()}",
        }
    }
    cache.clear()
    dataset = Dataset.no_workspace_objects.create(
        name=f"synth-provider-fail-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        dataset_config={},
    )
    running_col = Column.no_workspace_objects.create(
        id=uuid.uuid4(),
        name="prompt",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
        status=StatusType.RUNNING.value,
    )
    row = Row.no_workspace_objects.create(id=uuid.uuid4(), dataset=dataset, order=0)
    running_cell = Cell.no_workspace_objects.create(
        id=uuid.uuid4(),
        dataset=dataset,
        column=running_col,
        row=row,
        value=None,
        status=CellStatus.RUNNING.value,
    )
    ds_id = str(dataset.id)

    with (
        patch.object(develop_dataset, "_dataset_knowledge_base_id", return_value=None),
        patch.object(
            develop_dataset,
            "SyntheticDataAgent",
            side_effect=SyntheticDataCredentialsError(
                MISSING_SYNTHETIC_CREDENTIALS_MESSAGE
            ),
        ),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
    ):
        mgr = SyntheticTaskManager()
        req_id = mgr.start_task(ds_id)
        with pytest.raises(SyntheticDataCredentialsError):
            develop_dataset.create_synthetic_dataset._original_func(
                validated_data={
                    "dataset": {"name": "t"},
                    "columns": [],
                    "num_rows": 10,
                },
                dataset_id=dataset.id,
                organization_id=organization.id,
                creating_synthetic_dataset=True,
                request_uuid=req_id,
            )

    dataset.refresh_from_db()
    running_col.refresh_from_db()
    running_cell.refresh_from_db()
    assert isinstance(dataset.dataset_config, dict)
    assert dataset.dataset_config["synthetic_generation_status"] == "failed"
    assert (
        dataset.dataset_config["synthetic_generation_error"]
        == MISSING_SYNTHETIC_CREDENTIALS_MESSAGE
    )
    assert running_col.status == StatusType.FAILED.value
    assert running_cell.status == CellStatus.ERROR.value
    assert running_cell.value_infos == {"reason": MISSING_SYNTHETIC_CREDENTIALS_MESSAGE}
    info = mgr.get_task_info(ds_id)
    assert info["status"] == "failed"
    assert info["error"] == MISSING_SYNTHETIC_CREDENTIALS_MESSAGE
