"""Contract shapes for prompt-config fields (TH-6029).

A bare ``DictField()`` is documented as a flat string map
(``additionalProperties: {type: string}``). Stored model params, prompt
configuration and messages hold numbers, lists and nested objects, so the
generated contract rejected real payloads. These fields are typed as open
objects whose values are any JSON value (``x-json-value``) instead.
"""

import pytest
from rest_framework import serializers

from model_hub.serializers.eval_runner import ExperimentPreviewSerializer
from model_hub.serializers.experiments import InlinePromptConfigOutputSerializer
from tfc.utils.serializer_fields import JsonValueField

MESSAGES = [
    {"role": "system", "content": "Be brief.", "name": None},
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "Describe {{image}}"},
            {"type": "image_url", "image_url": {"url": "{{image}}"}},
        ],
    },
]


def _open_object_child(field):
    """The value field of a DictField, unwrapping a ListField first."""
    if isinstance(field, serializers.ListField):
        field = field.child
    assert isinstance(field, serializers.DictField), type(field)
    return field.child


@pytest.mark.parametrize("name", ["model_params", "configuration", "messages"])
def test_inline_prompt_config_fields_are_open_json_objects(name):
    field = InlinePromptConfigOutputSerializer().fields[name]
    child = _open_object_child(field)
    assert isinstance(child, JsonValueField)
    assert child.allow_null


def test_inline_prompt_config_output_keeps_stored_values():
    entry = {
        "name": "prompt-1",
        "prompt_index": 0,
        "model": "gpt-4o-mini",
        "model_display_name": None,
        "model_params": {"temperature": 0.2, "max_tokens": 256, "stop": ["\n"]},
        "configuration": {
            "tools": [{"type": "function", "function": {"name": "lookup"}}],
            "tool_choice": None,
        },
        "output_format": "string",
        "messages": MESSAGES,
    }

    data = InlinePromptConfigOutputSerializer(entry).data

    assert data["model_params"] == entry["model_params"]
    assert data["configuration"] == entry["configuration"]
    assert data["messages"] == MESSAGES


def test_experiment_preview_messages_are_open_json_objects():
    field = ExperimentPreviewSerializer().fields["messages"]
    child = _open_object_child(field)
    assert isinstance(child, JsonValueField)
    assert child.allow_null


def test_experiment_preview_accepts_content_parts_and_null_values():
    field = ExperimentPreviewSerializer().fields["messages"]
    assert field.run_validation(MESSAGES) == MESSAGES
    assert field.run_validation(None) is None


@pytest.mark.parametrize("bad", ["hello", [1], [["role", "user"]], ["user"]])
def test_experiment_preview_rejects_messages_that_are_not_objects(bad):
    field = ExperimentPreviewSerializer().fields["messages"]
    with pytest.raises(serializers.ValidationError):
        field.run_validation(bad)
