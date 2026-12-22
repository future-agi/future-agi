"""Contract tests for PromptCreateDraftRequestSerializer and create_draft validation."""

from uuid import uuid4

import pytest
from rest_framework import status as http_status

from model_hub.serializers.prompt_requests import (
    PromptCreateDraftRequestSerializer,
    PromptCreateDraftResponseSerializer,
)


def test_create_draft_serializer_accepts_minimal_prompt_config():
    serializer = PromptCreateDraftRequestSerializer(
        data={"prompt_config": [{"messages": [{"role": "user", "content": "hi"}]}]}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["name"] == ""
    assert serializer.validated_data["is_draft"] is True
    assert serializer.validated_data["variable_names"] == {}
    assert serializer.validated_data["description"] == ""
    assert serializer.validated_data["metadata"] == {}
    assert serializer.validated_data["prompt_base_template"] is None
    assert serializer.validated_data["prompt_folder"] is None


def test_create_draft_serializer_accepts_full_payload_and_nullable_optionals():
    base_id = uuid4()
    folder_id = uuid4()
    serializer = PromptCreateDraftRequestSerializer(
        data={
            "prompt_config": [{"messages": []}],
            "name": "Support prompt",
            "is_draft": False,
            "variable_names": {"topic": "billing"},
            "description": "Draft description",
            "metadata": {"source": "workbench"},
            "prompt_base_template": str(base_id),
            "prompt_folder": str(folder_id),
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["prompt_base_template"] == base_id
    assert serializer.validated_data["prompt_folder"] == folder_id


def test_create_draft_serializer_rejects_missing_or_empty_prompt_config():
    missing = PromptCreateDraftRequestSerializer(data={"name": "Draft"})
    assert not missing.is_valid()
    assert "prompt_config" in missing.errors

    empty = PromptCreateDraftRequestSerializer(data={"prompt_config": []})
    assert not empty.is_valid()
    assert "prompt_config" in empty.errors


def test_create_draft_serializer_rejects_invalid_uuid_fields():
    serializer = PromptCreateDraftRequestSerializer(
        data={
            "prompt_config": [{"messages": []}],
            "prompt_folder": "not-a-uuid",
        }
    )

    assert not serializer.is_valid()
    assert "prompt_folder" in serializer.errors


def test_create_draft_serializer_keeps_open_json_values():
    serializer = PromptCreateDraftRequestSerializer(
        data={
            "prompt_config": [{"messages": []}],
            "variable_names": {"topic": ["billing"]},
            "metadata": {"tags": ["a", "b"]},
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["variable_names"] == {"topic": ["billing"]}
    assert serializer.validated_data["metadata"] == {"tags": ["a", "b"]}


def test_create_draft_serializer_validates_concrete_prompt_config_and_keeps_extras():
    serializer = PromptCreateDraftRequestSerializer(
        data={
            "prompt_config": [
                {
                    "messages": [
                        {"role": "system", "content": "Be concise.", "id": "msg-1"},
                        {
                            "role": "user",
                            "content": [{"type": "text", "text": "Hi {{name}}"}],
                        },
                    ],
                    "configuration": {
                        "model": "gpt-4o-mini",
                        "temperature": 0.2,
                        "top_p": None,
                        "provider_custom_flag": True,
                    },
                    "client_extra": "preserved",
                }
            ]
        }
    )

    assert serializer.is_valid(), serializer.errors
    entry = serializer.validated_data["prompt_config"][0]
    assert entry["messages"][0]["id"] == "msg-1"
    assert entry["configuration"]["model"] == "gpt-4o-mini"
    assert entry["configuration"]["temperature"] == 0.2
    assert entry["configuration"]["top_p"] is None
    assert entry["configuration"]["provider_custom_flag"] is True
    assert entry["client_extra"] == "preserved"


@pytest.mark.parametrize(
    "bad_entry",
    [
        "not-an-object",
        {"messages": "not-a-list"},
        {"messages": [{"role": "user", "content": 42}]},
        {"configuration": "not-an-object"},
        {"configuration": {"temperature": "hot"}},
        {"configuration": {"model": 123}},
    ],
)
def test_create_draft_serializer_rejects_malformed_prompt_config_entry(bad_entry):
    serializer = PromptCreateDraftRequestSerializer(data={"prompt_config": [bad_entry]})

    assert not serializer.is_valid()
    assert "prompt_config" in serializer.errors


@pytest.mark.django_db
def test_create_draft_success_response_matches_declared_contract(auth_client):
    response = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        {
            "name": "create-draft-contract",
            "prompt_config": [
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "text", "text": "Hi {{name}}"}],
                        }
                    ],
                    "configuration": {"model": "gpt-4o-mini"},
                }
            ],
            "variable_names": {"name": ["Ada"]},
            "metadata": {"source": "contract-test"},
        },
        format="json",
    )

    assert response.status_code == http_status.HTTP_200_OK
    body = response.json()
    validator = PromptCreateDraftResponseSerializer(data=body)
    assert validator.is_valid(), validator.errors
    assert body["result"]["id"] == body["result"]["root_template"]
    assert body["result"]["created_version"] == "v1"
