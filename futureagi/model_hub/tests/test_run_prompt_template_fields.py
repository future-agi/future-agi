"""Run prompt f-string templates render from named fields; formats are known values."""

import pytest
from rest_framework import serializers

from model_hub.serializers.experiments import PromptConfigurationSerializer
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
    ["{row.__init__}", "{row._raw}", "{question!r}", "{question:{question}}"],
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
