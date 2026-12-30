"""Prompt configuration failures keep their actionable run-boundary messages."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from asgiref.sync import async_to_sync
from structlog.testing import capture_logs

from agentic_eval.core_evals.run_prompt import litellm_response as prompt_module
from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
    unavailable_model_message,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.utils.async_prompt_runner import run_template_async
from model_hub.views import run_prompt as views
from model_hub.views.prompt_template import PromptTemplateViewSet

pytestmark = pytest.mark.django_db


def preview_payload(dataset):
    return {
        "dataset_id": str(dataset.id),
        "name": "configuration-preview",
        "first_n_rows": 50,
        "config": {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Say hello"}],
        },
    }


def _running_ws_manager():
    """A socket manager of a run that nobody stops."""
    ws = AsyncMock(stop_seen=False)
    ws.is_streaming_stopped.return_value = False
    return ws


@pytest.fixture
def dataset(organization, workspace):
    dataset = Dataset.objects.create(
        name="configuration-preview", organization=organization, workspace=workspace
    )
    Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(50)])
    return dataset


@pytest.mark.parametrize("empty_record", [False, True])
def test_preview_preflights_fifty_rows(
    auth_client, organization, workspace, dataset, monkeypatch, empty_record
):
    if empty_record:
        ApiKey.objects.create(
            organization=organization, workspace=workspace, provider="openai"
        )
    invoke = MagicMock(side_effect=MissingProviderKeyError("openai"))
    populate = MagicMock(return_value=[{"role": "user", "content": "Hello"}])
    monkeypatch.setattr(views.RunPrompt, "litellm_response", invoke)
    monkeypatch.setattr(views, "populate_placeholders", populate)
    with capture_logs() as logs:
        response = auth_client.post(
            "/model-hub/develops/preview_run_prompt_column/",
            preview_payload(dataset),
            format="json",
        )
    assert response.status_code == 400
    assert "openai" in str(response.data)
    assert "settings" in str(response.data)
    invoke.assert_not_called()
    populate.assert_not_called()
    assert not [
        e for e in logs if e.get("log_level") in {"error", "exception", "critical"}
    ]
    assert (
        len(
            [
                e
                for e in logs
                if e.get("event") == "prompt_preview_configuration_invalid"
            ]
        )
        == 1
    )


@pytest.mark.parametrize("org_fallback", [False, True])
def test_configured_preview_keeps_results_and_scope(
    auth_client, organization, workspace, dataset, monkeypatch, org_fallback
):
    ApiKey.objects.create(
        organization=organization,
        workspace=None if org_fallback else workspace,
        provider="openai",
        key="synthetic-provider-key",
    )
    constructor = MagicMock()
    constructor.return_value.litellm_response.return_value = (
        "Generated text",
        {"metadata": {"usage": {}, "cost": {}}},
    )
    monkeypatch.setattr(views, "RunPrompt", constructor)
    monkeypatch.setattr(
        views,
        "populate_placeholders",
        lambda *a, **kw: [{"role": "user", "content": "Hello"}],
    )
    response = auth_client.post(
        "/model-hub/develops/preview_run_prompt_column/",
        preview_payload(dataset),
        format="json",
    )
    assert response.status_code == 200
    assert response.data["result"]["responses"] == ["Generated text"] * 50
    assert constructor.call_count == 50
    assert constructor.call_args.kwargs["workspace_id"] == workspace.id
    assert constructor.call_args.kwargs["organization_id"] == organization.id


def test_empty_workspace_entry_still_masks_org_key(organization, workspace):
    ApiKey.objects.create(
        organization=organization, provider="openai", key="synthetic-org-key"
    )
    ApiKey.objects.create(
        organization=organization, workspace=workspace, provider="openai"
    )
    with pytest.raises(MissingProviderKeyError):
        LiteLLMModelManager("gpt-4o-mini").get_api_key(organization.id, workspace.id)


def test_other_workspace_key_is_not_used(organization, workspace, user):
    from accounts.models.workspace import Workspace

    other = Workspace.objects.create(
        name="Other fixture", organization=organization, created_by=user
    )
    ApiKey.objects.create(
        organization=organization,
        workspace=other,
        provider="openai",
        key="synthetic-other-key",
    )
    with pytest.raises(MissingProviderKeyError):
        LiteLLMModelManager("gpt-4o-mini").get_api_key(organization.id, workspace.id)


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("provider", ["openai", "turing"])
def test_prompt_wrapper_preserves_missing_key_type(monkeypatch, async_mode, provider):
    manager = MagicMock()
    manager.get_provider.return_value = provider
    error = MissingProviderKeyError(provider)
    manager.get_api_key.side_effect = error
    monkeypatch.setattr(prompt_module, "LiteLLMModelManager", lambda *a, **kw: manager)
    create_handler = MagicMock()
    monkeypatch.setattr(
        prompt_module.ModelHandlerFactory, "create_handler", create_handler
    )
    prompt = prompt_module.RunPrompt(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id=None,
        output_format="string",
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=[],
    )
    with capture_logs() as logs:
        with pytest.raises(MissingProviderKeyError) as raised:
            if async_mode:
                asyncio.run(prompt._litellm_response_async_new())
            else:
                prompt._litellm_response_new()
    assert raised.value is error
    create_handler.assert_not_called()
    assert not [
        e
        for e in logs
        if e.get("log_level") in {"warning", "error", "exception", "critical"}
    ]


@pytest.mark.parametrize("async_mode", [False, True])
def test_unexpected_prompt_failure_retains_one_error(monkeypatch, async_mode):
    manager = MagicMock()
    manager.get_provider.side_effect = RuntimeError("provider unavailable")
    monkeypatch.setattr(prompt_module, "LiteLLMModelManager", lambda *a, **kw: manager)
    prompt = prompt_module.RunPrompt(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id=None,
        output_format="string",
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=[],
    )
    with capture_logs() as logs:
        with pytest.raises(Exception, match="provider unavailable"):
            if async_mode:
                asyncio.run(prompt._litellm_response_async_new())
            else:
                prompt._litellm_response_new()
    errors = [
        e for e in logs if e.get("log_level") in {"error", "exception", "critical"}
    ]
    assert len(errors) == 1
    assert "[NEW]" not in errors[0]["event"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("new_handlers", [False, True], ids=["legacy", "handlers"])
def test_template_catalog_miss_reports_actionable_selection_once(
    prompt_template, prompt_version, workspace, async_mode, new_handlers, monkeypatch
):
    model = "synthetic-retired-prompt-model"
    prompt_version.prompt_config_snapshot["configuration"]["model"] = model
    prompt_version.save(update_fields=["prompt_config_snapshot"])
    monkeypatch.setattr(prompt_module, "USE_NEW_RUNPROMPT_HANDLERS", new_handlers)
    ws = _running_ws_manager() if async_mode else MagicMock()
    run = (
        async_to_sync(run_template_async) if async_mode else PromptTemplateViewSet().run
    )

    with capture_logs() as logs:
        run(
            template=prompt_template,
            execution=prompt_version,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=None,
            workspace=workspace,
            ws_manager=ws,
        )

    expected_message = unavailable_model_message(model)
    if async_mode:
        ws.send_error_message.assert_awaited_once_with(
            template_id=str(prompt_template.id),
            version=prompt_version.template_version,
            error=expected_message,
            result_index=0,
            num_results=1,
            output_format="string",
        )
    else:
        ws.send_error_message.assert_called_once_with(
            template_id=str(prompt_template.id),
            version=prompt_version.template_version,
            error=expected_message,
            result_index=0,
            num_results=1,
        )
    assert f"Model '{model}' is not available" in expected_message
    assert "choose a supported model" in expected_message
    prompt_version.refresh_from_db()
    assert prompt_version.output == [expected_message]
    warnings = [e["event"] for e in logs if e["log_level"] == "warning"]
    assert warnings.count("prompt_model_unavailable") == 1
    assert not any(e["log_level"] in {"error", "exception", "critical"} for e in logs)


@pytest.mark.django_db(transaction=True)
def test_sync_indexed_first_run_saves_unavailable_model_guidance_once(
    prompt_template, prompt_version, workspace
):
    model = "synthetic-retired-prompt-model"
    prompt_version.prompt_config_snapshot["configuration"]["model"] = model
    prompt_version.output = None
    prompt_version.metadata = None
    prompt_version.variable_names = {"topic": ["first"]}
    prompt_version.save(
        update_fields=["prompt_config_snapshot", "output", "metadata", "variable_names"]
    )
    ws = MagicMock()

    with capture_logs() as logs:
        PromptTemplateViewSet().run(
            template=prompt_template,
            execution=prompt_version,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=0,
            workspace=workspace,
            ws_manager=ws,
        )

    expected_message = unavailable_model_message(model)
    ws.send_error_message.assert_called_once_with(
        template_id=str(prompt_template.id),
        version=prompt_version.template_version,
        error=expected_message,
        result_index=0,
        num_results=1,
    )
    prompt_version.refresh_from_db()
    assert prompt_version.output == [expected_message]
    warnings = [e["event"] for e in logs if e["log_level"] == "warning"]
    assert warnings.count("prompt_model_unavailable") == 1
    assert not any(e["log_level"] in {"error", "exception", "critical"} for e in logs)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("run_index", [None, 1], ids=["all_rows", "added_row"])
def test_async_rerun_with_expanded_rows_reports_and_persists_guidance(
    prompt_template, prompt_version, workspace, run_index
):
    model = "synthetic-retired-prompt-model"
    prompt_version.prompt_config_snapshot["configuration"]["model"] = model
    prompt_version.output = ["prior row 0"]
    prompt_version.metadata = [{"usage": {"total_tokens": 5}}]
    prompt_version.variable_names = {"topic": ["row-0", "row-1"]}
    prompt_version.save(
        update_fields=["prompt_config_snapshot", "output", "metadata", "variable_names"]
    )
    ws = _running_ws_manager()

    with capture_logs() as logs:
        async_to_sync(run_template_async)(
            template=prompt_template,
            execution=prompt_version,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=run_index,
            workspace=workspace,
            ws_manager=ws,
        )

    expected_message = unavailable_model_message(model)
    prompt_version.refresh_from_db()
    warnings = [e["event"] for e in logs if e["log_level"] == "warning"]
    if run_index is None:
        assert ws.send_error_message.await_args_list == [
            call(
                template_id=str(prompt_template.id),
                version=prompt_version.template_version,
                error=expected_message,
                result_index=0,
                num_results=2,
                output_format="string",
            ),
            call(
                template_id=str(prompt_template.id),
                version=prompt_version.template_version,
                error=expected_message,
                result_index=1,
                num_results=2,
                output_format="string",
            ),
        ]
        assert prompt_version.output == [expected_message, expected_message]
        assert warnings.count("prompt_model_unavailable") == 2
    else:
        ws.send_error_message.assert_awaited_once_with(
            template_id=str(prompt_template.id),
            version=prompt_version.template_version,
            error=expected_message,
            result_index=1,
            num_results=2,
            output_format="string",
        )
        assert prompt_version.output == ["prior row 0", expected_message]
        assert warnings.count("prompt_model_unavailable") == 1
    assert not any(e["log_level"] in {"error", "exception", "critical"} for e in logs)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_image_template_unavailable_model_reports_guidance_without_fetching_image(
    prompt_template, prompt_version, workspace, async_mode, monkeypatch
):
    model = "synthetic-retired-prompt-model"
    prompt_version.prompt_config_snapshot = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://example.com/photo.png"},
                    },
                ],
            }
        ],
        "configuration": {"model": model},
    }
    prompt_version.save(update_fields=["prompt_config_snapshot"])
    fetch_image = MagicMock(side_effect=AssertionError("image fetch should not run"))
    monkeypatch.setattr(
        "model_hub.views.prompt_template.convert_image_from_url_to_base64",
        fetch_image,
    )
    ws = _running_ws_manager() if async_mode else MagicMock()
    run = (
        async_to_sync(run_template_async) if async_mode else PromptTemplateViewSet().run
    )

    with capture_logs() as logs:
        run(
            template=prompt_template,
            execution=prompt_version,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=None,
            workspace=workspace,
            ws_manager=ws,
        )

    expected_message = unavailable_model_message(model)
    fetch_image.assert_not_called()
    if async_mode:
        ws.send_error_message.assert_awaited_once_with(
            template_id=str(prompt_template.id),
            version=prompt_version.template_version,
            error=expected_message,
            result_index=0,
            num_results=1,
            output_format="string",
        )
    else:
        ws.send_error_message.assert_called_once_with(
            template_id=str(prompt_template.id),
            version=prompt_version.template_version,
            error=expected_message,
            result_index=0,
            num_results=1,
        )
    prompt_version.refresh_from_db()
    assert prompt_version.output == [expected_message]
    warnings = [e["event"] for e in logs if e["log_level"] == "warning"]
    assert warnings.count("prompt_model_unavailable") == 1
    assert not any(e["log_level"] in {"error", "exception", "critical"} for e in logs)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_image_template_non_vision_catalog_model_preserves_modality_error(
    prompt_template, prompt_version, workspace, async_mode, monkeypatch
):
    model = "gpt-6.2-astra"
    monkeypatch.setattr(
        "model_hub.views.prompt_template.litellm.utils.supports_vision",
        lambda model: False,
    )
    prompt_version.prompt_config_snapshot = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://example.com/photo.png"},
                    },
                ],
            }
        ],
        "configuration": {"model": model},
    }
    prompt_version.save(update_fields=["prompt_config_snapshot"])
    fetch_image = MagicMock(side_effect=AssertionError("image fetch should not run"))
    monkeypatch.setattr(
        "model_hub.views.prompt_template.convert_image_from_url_to_base64",
        fetch_image,
    )
    ws = _running_ws_manager() if async_mode else MagicMock()
    run = (
        async_to_sync(run_template_async) if async_mode else PromptTemplateViewSet().run
    )

    with capture_logs() as logs:
        run(
            template=prompt_template,
            execution=prompt_version,
            organization_id=workspace.organization_id,
            version_to_run=prompt_version.template_version,
            is_run="prompt",
            run_index=None,
            workspace=workspace,
            ws_manager=ws,
        )

    expected_error = f"Model {model} does not support image input."
    fetch_image.assert_not_called()
    if async_mode:
        ws.send_error_message.assert_awaited_once_with(
            template_id=str(prompt_template.id),
            version=prompt_version.template_version,
            error=expected_error,
            result_index=0,
            num_results=1,
            output_format="string",
        )
    else:
        ws.send_error_message.assert_called_once_with(
            template_id=str(prompt_template.id),
            version=prompt_version.template_version,
            error=expected_error,
            result_index=0,
            num_results=1,
        )
    prompt_version.refresh_from_db()
    assert prompt_version.output == [expected_error]
    assert not any(e.get("event") == "prompt_model_unavailable" for e in logs)
