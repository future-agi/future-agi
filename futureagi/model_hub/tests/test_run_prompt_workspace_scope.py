"""Tests for workspace_id forwarding to LiteLLMModelManager in run_prompt views."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from model_hub.views.run_prompt import (
    LiteLLMModelVoicesView,
    PreviewRunPromptColumnView,
)


def test_preview_run_prompt_column_passes_workspace_id_to_model_manager():
    dataset = SimpleNamespace(
        id="ds-1",
        organization_id="org-1",
        workspace_id="ws-1",
    )
    row = SimpleNamespace(id="row-1", order=0)
    request = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1"),
        user=SimpleNamespace(is_authenticated=True),
        validated_data={
            "dataset_id": "ds-1",
            "first_n_rows": 1,
            "config": {
                "model": "custom-ws-model",
                "messages": [{"role": "user", "content": "hello"}],
            },
        },
    )

    orders_qs = MagicMock()
    orders_qs.order_by.return_value.values_list.return_value = [0]

    rows_qs = MagicMock()
    rows_qs.order_by.return_value = [row]

    dataset_qs = MagicMock()
    dataset_qs.first.return_value = dataset

    manager_instance = MagicMock()
    manager_instance.get_provider.return_value = "openai"

    run_prompt_instance = MagicMock()
    run_prompt_instance.litellm_response.return_value = (
        "preview reply",
        {"metadata": {"usage": {}, "cost": {}}},
    )

    fn = getattr(
        PreviewRunPromptColumnView.post,
        "__wrapped__",
        PreviewRunPromptColumnView.post,
    )

    with (
        patch(
            "model_hub.views.run_prompt.Row.objects.filter",
            side_effect=[orders_qs, rows_qs],
        ),
        patch(
            "model_hub.views.run_prompt.Dataset.objects.filter",
            return_value=dataset_qs,
        ),
        patch(
            "model_hub.views.run_prompt._resolve_tools_for_request",
            return_value=[],
        ),
        patch(
            "model_hub.views.run_prompt.LiteLLMModelManager",
            return_value=manager_instance,
        ) as mock_manager_cls,
        patch(
            "model_hub.views.run_prompt.populate_placeholders",
            return_value=[{"role": "user", "content": "hello"}],
        ),
        patch(
            "model_hub.views.run_prompt.remove_empty_text_from_messages",
            side_effect=lambda msgs: msgs,
        ),
        patch(
            "model_hub.views.run_prompt.RunPrompt",
            return_value=run_prompt_instance,
        ) as mock_run_prompt_cls,
    ):
        response = fn(PreviewRunPromptColumnView(), request)

    assert response.status_code == 200
    mock_manager_cls.assert_called_once_with(
        "custom-ws-model",
        organization_id="org-1",
        workspace_id="ws-1",
    )
    manager_instance.get_provider.assert_called_once_with(
        model_name="custom-ws-model",
        organization_id="org-1",
        workspace_id="ws-1",
    )
    manager_instance.get_api_key.assert_called_once_with(
        organization_id="org-1",
        workspace_id="ws-1",
        provider="openai",
    )
    assert mock_run_prompt_cls.call_args.kwargs["workspace_id"] == "ws-1"


def test_litellm_model_voices_view_passes_workspace_id_to_model_manager():
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-42")
    request = SimpleNamespace(
        organization=org,
        workspace=workspace,
        query_params={"model": "eleven-tts-ws"},
        user=SimpleNamespace(is_authenticated=True),
    )

    manager_instance = SimpleNamespace(
        models=[
            {
                "model_name": "eleven-tts-ws",
                "providers": "elevenlabs",
                "supported_voices": ["rachel"],
                "supported_formats": ["mp3"],
            }
        ]
    )

    with (
        patch(
            "model_hub.views.run_prompt.LiteLLMModelManager",
            return_value=manager_instance,
        ) as mock_manager_cls,
        patch(
            "model_hub.views.run_prompt.get_custom_voices",
            return_value=[],
        ) as mock_custom_voices,
    ):
        response = LiteLLMModelVoicesView().get(request)

    assert response.status_code == 200
    mock_manager_cls.assert_called_once_with(
        model_name="eleven-tts-ws",
        organization_id="org-1",
        workspace_id="ws-42",
    )
    mock_custom_voices.assert_called_once_with(
        organization=org,
        provider="elevenlabs",
        workspace=workspace,
    )


def test_litellm_model_voices_view_passes_none_workspace_id_when_unset():
    org = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        organization=org,
        workspace=None,
        query_params={"model": "tts-1"},
        user=SimpleNamespace(is_authenticated=True),
    )

    manager_instance = SimpleNamespace(
        models=[
            {
                "model_name": "tts-1",
                "providers": "openai",
                "supported_voices": ["alloy"],
                "supported_formats": ["mp3"],
            }
        ]
    )

    with (
        patch(
            "model_hub.views.run_prompt.LiteLLMModelManager",
            return_value=manager_instance,
        ) as mock_manager_cls,
        patch(
            "model_hub.views.run_prompt.get_custom_voices",
            return_value=[],
        ) as mock_custom_voices,
    ):
        response = LiteLLMModelVoicesView().get(request)

    assert response.status_code == 200
    mock_manager_cls.assert_called_once_with(
        model_name="tts-1",
        organization_id="org-1",
        workspace_id=None,
    )
    mock_custom_voices.assert_called_once_with(
        organization=org,
        provider="openai",
        workspace=None,
    )
