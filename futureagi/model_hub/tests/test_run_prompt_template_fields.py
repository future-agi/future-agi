"""Run prompt f-string templates render from named fields; formats are known values."""

import pytest
from rest_framework import serializers

from model_hub.serializers.experiments import (
    ExperimentsTableSerializer,
    ExperimentsTableUpdateSerializer,
    PromptConfigurationSerializer,
)
from model_hub.serializers.prompt_requests import PromptRunRequestSerializer
from model_hub.serializers.run_prompt import PromptConfigSerializer
from model_hub.views.run_prompt import JsonStr, render_template
from tfc.utils.named_field_template import TemplateFieldNotAllowed


def test_fstring_template_renders_named_fields():
    context = {"question": "What is 2+2?", "row": JsonStr({"k": "v"}, '{"k": "v"}')}

    assert render_template("Q: {question}", context, "f-string") == "Q: What is 2+2?"
    assert render_template("{row[k]}", context, "f-string") == "v"
    assert render_template("{row}", context, "f-string") == '{"k": "v"}'


@pytest.mark.parametrize(
    "template",
    ["{row._raw}", "{row.keys}", "{question!r}", "{question:{question}}"],
)
def test_fstring_template_refuses_fields_that_are_not_plain_names(template):
    context = {"question": "q", "row": JsonStr({"k": "v"}, '{"k": "v"}')}

    with pytest.raises(TemplateFieldNotAllowed):
        render_template(template, context, "f-string")


@pytest.mark.parametrize(
    "template_format", ["f-string", "mustache", "jinja2", "jinja", "", None]
)
def test_known_template_formats_are_accepted(template_format):
    config = {"template_format": template_format}

    assert PromptConfigSerializer().validate_run_prompt_config(config) == config


def test_blank_template_format_renders_with_the_default():
    assert render_template("Hello {{name}}", {"name": "Sam"}, "") == "Hello Sam"


def test_workbench_accepts_an_explicitly_unset_template_format():
    config = [{"configuration": {"template_format": None}}]
    serializer = PromptRunRequestSerializer(data={"prompt_config": config})

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["prompt_config"] == config


@pytest.mark.parametrize(
    "serializer_class", [ExperimentsTableSerializer, ExperimentsTableUpdateSerializer]
)
def test_legacy_experiment_checks_the_template_format_in_each_entry(serializer_class):
    entry = {
        "name": "Example",
        "model": ["example-model"],
        "messages": [{"role": "user", "content": "Hello"}],
        "configuration": {"template_format": "jinja"},
    }
    valid = serializer_class(data={"prompt_config": [entry]}, partial=True)
    assert valid.is_valid(), valid.errors

    unknown = {**entry, "configuration": {"template_format": "python"}}
    invalid = serializer_class(data={"prompt_config": [entry, unknown]}, partial=True)
    assert not invalid.is_valid()
    assert "template_format" in str(invalid.errors["prompt_config"])


def test_an_unknown_run_prompt_template_format_is_refused():
    with pytest.raises(serializers.ValidationError):
        PromptConfigSerializer().validate_run_prompt_config(
            {"template_format": "python"}
        )


def test_an_unknown_experiment_template_format_is_refused():
    serializer = PromptConfigurationSerializer()

    assert serializer.validate_template_format("jinja") == "jinja"
    with pytest.raises(serializers.ValidationError):
        serializer.validate_template_format("python")
