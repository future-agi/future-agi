"""Generated rows follow the properties the user named on a column.

A column's properties travel with the request as a name to value object. They
reach the model as constraints on that column, the length limits are checked
on what comes back, and a property that makes no sense is refused before any
model call.
"""

import json
from copy import deepcopy
from unittest.mock import Mock

import pytest
from rest_framework.exceptions import ValidationError

from model_hub.services import row_generation
from model_hub.services.row_generation import (
    GenerationOutputError,
    generate_batch,
    validate_append_config,
    validate_output,
)

CONFIG = {
    "generation_mode": "append",
    "model": "model-a",
    "num_rows": 2,
    "columns": [
        {
            "name": "reply",
            "data_type": "text",
            "description": "A support reply",
            "property": {"min_length": 5, "max_length": 12, "tone": "polite"},
        }
    ],
    "dataset": {
        "name": "Support",
        "description": "Support replies",
        "objective": "Support",
        "patterns": "Short",
    },
}


def config_with(property_value):
    config = deepcopy(CONFIG)
    config["columns"][0]["property"] = property_value
    return config


def test_named_properties_are_kept_on_the_validated_column():
    validated = validate_append_config(deepcopy(CONFIG))

    assert validated["columns"][0]["property"] == {
        "min_length": 5,
        "max_length": 12,
        "tone": "polite",
    }


@pytest.mark.parametrize("empty", [[], {}, None])
def test_a_column_without_properties_is_still_accepted(empty):
    assert validate_append_config(config_with(empty))["columns"][0]["name"] == "reply"


@pytest.mark.parametrize(
    "bad",
    [
        ["tone"],
        {"tone": ["polite"]},
        {"tone": {"deep": 1}},
        {"": "polite"},
        {"min_length": "many"},
        {"max_length": -1},
        {"min_length": 2.5},
        {"tone": True},
    ],
)
def test_properties_that_make_no_sense_are_refused(bad):
    with pytest.raises(ValidationError):
        validate_append_config(config_with(bad))


def test_the_model_is_asked_to_honour_each_columns_properties(monkeypatch):
    sent = {}

    class FakePrompt:
        def __init__(self, **kwargs):
            sent.update(kwargs)

        def litellm_response(self, streaming=False):
            return json.dumps({"rows": [{"reply": "hello there"}] * 2}), None

    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.litellm_response.RunPrompt", FakePrompt
    )
    dataset = Mock(organization_id="o", workspace_id=None)
    custom = Mock()
    custom.exists.return_value = False
    monkeypatch.setattr(
        row_generation.CustomAIModel.no_workspace_objects,
        "filter",
        lambda **kwargs: custom,
    )

    generate_batch(Mock(), dataset, validate_append_config(deepcopy(CONFIG)), {})

    system, user = sent["messages"]
    assert "property" in system["content"].lower()
    payload = json.loads(user["content"])
    assert payload["columns"][0]["property"]["tone"] == "polite"
    assert payload["columns"][0]["property"]["max_length"] == 12


def rows_json(*replies):
    return json.dumps({"rows": [{"reply": reply} for reply in replies]})


def test_values_inside_the_length_limits_are_accepted():
    config = validate_append_config(deepcopy(CONFIG))

    rows = validate_output(rows_json("hello", "twelve chars"), config)

    assert [row["reply"] for row in rows] == ["hello", "twelve chars"]


@pytest.mark.parametrize(
    "replies, word",
    [
        (("hi", "hello"), "shorter than 5"),
        (("hello", "this is far too long"), "longer than 12"),
    ],
)
def test_values_outside_the_length_limits_are_refused(replies, word):
    config = validate_append_config(deepcopy(CONFIG))

    with pytest.raises(GenerationOutputError) as refused:
        validate_output(rows_json(*replies), config)

    assert word in str(refused.value)
    assert "No rows were added" in str(refused.value)
