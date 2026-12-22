"""Contract tests for PromptCreateDraftRequestSerializer and create_draft validation."""

from uuid import uuid4

from model_hub.serializers.prompt_requests import PromptCreateDraftRequestSerializer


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
