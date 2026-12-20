import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status


def assert_unknown_field(response, field_name):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["details"][field_name] == ["Unknown field."]


def prompt_config():
    return {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "Answer {{input}}"}],
        "output_format": "string",
    }


# ────────────────────────────────────────────────────────────────────────
# Endpoint × (canonical field, legacy camel-alias) matrix.
# Each case: (id, url_factory, payload, legacy_alias)
# url_factory is a callable so per-test UUIDs are fresh.
_REJECT_UNKNOWN_FIELD_CASES = [
    (
        "litellm_run_prompt",
        lambda: "/model-hub/run-prompt/",
        {
            "dataset_id": str(uuid.uuid4()),
            "model": "gpt-4o",
            "name": "prompt-column",
            "messages": [{"role": "user", "content": "Answer {{input}}"}],
            "modelName": "legacy camel alias",
        },
        "modelName",
    ),
    (
        "add_run_prompt_column",
        lambda: "/model-hub/develops/add_run_prompt_column/",
        {
            "dataset_id": str(uuid.uuid4()),
            "name": "prompt-column",
            "config": prompt_config(),
            "datasetId": "legacy camel alias",
        },
        "datasetId",
    ),
    (
        "preview_run_prompt_column",
        lambda: "/model-hub/develops/preview_run_prompt_column/",
        {
            "dataset_id": str(uuid.uuid4()),
            "name": "prompt-column",
            "config": prompt_config(),
            "first_n_rows": 1,
            "firstNRows": 1,
        },
        "firstNRows",
    ),
    (
        "edit_run_prompt_column",
        lambda: "/model-hub/develops/edit_run_prompt_column/",
        {
            "dataset_id": str(uuid.uuid4()),
            "column_id": str(uuid.uuid4()),
            "name": "prompt-column",
            "config": prompt_config(),
            "columnId": "legacy camel alias",
        },
        "columnId",
    ),
    (
        "run_prompt_for_rows",
        lambda: "/model-hub/run-prompt-for-rows/",
        {
            "run_prompt_ids": [str(uuid.uuid4())],
            "row_ids": [str(uuid.uuid4())],
            "selected_all_rows": False,
            "selectedAllRows": True,
        },
        "selectedAllRows",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_factory,payload,legacy_alias",
    [case[1:] for case in _REJECT_UNKNOWN_FIELD_CASES],
    ids=[case[0] for case in _REJECT_UNKNOWN_FIELD_CASES],
)
def test_endpoint_rejects_unknown_request_field(
    auth_client, url_factory, payload, legacy_alias
):
    response = auth_client.post(url_factory(), payload, format="json")
    assert_unknown_field(response, legacy_alias)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("run_prompt_config", "expected_format"),
    [
        ({"template_format": "jinja2"}, "jinja2"),
        ({"template_format": "mustache"}, "mustache"),
        ({"template_format": "f-string"}, "f-string"),
        ({}, None),
    ],
)
def test_preview_passes_saved_template_format_to_placeholder_renderer(
    auth_client, user, workspace, run_prompt_config, expected_format
):
    from model_hub.models.develop_dataset import Dataset, Row

    dataset = Dataset.objects.create(
        name="Preview template format dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
    )
    Row.objects.create(dataset=dataset, order=0)

    config = {**prompt_config(), "run_prompt_config": run_prompt_config}
    mock_runner = MagicMock()
    mock_runner.litellm_response.return_value = (
        "ok",
        {"metadata": {"usage": {}, "cost": {}}},
    )

    with (
        patch("model_hub.views.run_prompt.LiteLLMModelManager") as mock_mgr_cls,
        patch(
            "model_hub.views.run_prompt.populate_placeholders",
            return_value=[{"role": "user", "content": "rendered"}],
        ) as mock_populate,
        patch("model_hub.views.run_prompt.RunPrompt", return_value=mock_runner),
    ):
        mock_mgr = mock_mgr_cls.return_value
        mock_mgr.get_provider.return_value = "openai"
        mock_mgr.get_api_key.return_value = "test-key"

        response = auth_client.post(
            "/model-hub/develops/preview_run_prompt_column/",
            {
                "dataset_id": str(dataset.id),
                "name": "prompt-column",
                "config": config,
                "first_n_rows": 1,
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    mock_populate.assert_called_once()
    assert mock_populate.call_args.kwargs["template_format"] == expected_format
