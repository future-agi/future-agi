"""Tests for the eval node template definition and helper."""

from __future__ import annotations

import jsonschema
import pytest
from django.core.exceptions import ValidationError

from agent_playground.models.choices import NodeType
from agent_playground.models.node import Node
from agent_playground.templates import get_all_templates
from agent_playground.services.engine.utils.eval_node_config import config_errors
from agent_playground.templates.eval_node import (
    EVAL_TEMPLATE,
    MAX_EVALUATORS,
    PASSTHROUGH_PORT,
    is_eval_node,
)


@pytest.mark.unit
class TestEvalTemplateDefinition:
    def test_registered(self):
        assert get_all_templates()["eval"] is EVAL_TEMPLATE

    def test_modes_and_no_template_ports(self):
        assert EVAL_TEMPLATE["input_mode"] == "dynamic"
        assert EVAL_TEMPLATE["output_mode"] == "dynamic"
        assert EVAL_TEMPLATE["input_definition"] == []
        assert EVAL_TEMPLATE["output_definition"] == []

    def test_config_schema_is_frozen_shape(self):
        assert EVAL_TEMPLATE["config_schema"] == {
            "type": "object",
            "properties": {
                "evaluators": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["key", "eval_template_id"],
                        "properties": {
                            "key": {"type": "string"},
                            "eval_template_id": {"type": "string"},
                            "version_number": {"type": ["integer", "null"]},
                            "mapping": {"type": ["object", "null"]},
                            "model": {"type": ["string", "null"]},
                            "params": {"type": ["object", "null"]},
                            "pass_threshold": {"type": ["number", "null"]},
                        },
                    },
                }
            },
        }

    def test_config_schema_is_valid_draft7(self):
        jsonschema.Draft7Validator.check_schema(EVAL_TEMPLATE["config_schema"])


@pytest.mark.django_db
class TestEvalConfigSchema:
    def test_partial_accepts_half_filled_entry(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="E",
            config={"evaluators": [{}]},
        )
        node._validate_config_schema(partial=True)
        with pytest.raises(ValidationError, match="Invalid config"):
            node._validate_config_schema(partial=False)

    def test_full_accepts_unknown_keys(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="E",
            config={
                "evaluators": [
                    {
                        "key": "a",
                        "eval_template_id": "x",
                        "name": "Free text",
                        "eval_group": "g",
                    }
                ]
            },
        )
        node._validate_config_schema(partial=False)

    def test_wrong_types_rejected_on_drafts(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="E",
            config={"evaluators": [{"key": 1}]},
        )
        with pytest.raises(ValidationError):
            node._validate_config_schema(partial=True)


@pytest.mark.django_db
class TestIsEvalNode:
    def test_true_for_eval_node(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="Eval",
            config={},
        )
        assert is_eval_node(node) is True

    def test_false_for_other_template(self, node):
        assert is_eval_node(node) is False

    def test_false_for_none(self):
        assert is_eval_node(None) is False

    def test_false_without_template(self, subgraph_node):
        assert is_eval_node(subgraph_node) is False


def _form_schema():
    return EVAL_TEMPLATE["ui"]["form"]["config_schema"]


def _evaluator(**overrides):
    return {
        "key": "is_json",
        "eval_template_id": "00000000-0000-0000-0000-000000000001",
        **overrides,
    }


@pytest.mark.unit
class TestEvalTemplateUi:
    def test_presentation_and_run_output(self):
        presentation = EVAL_TEMPLATE["ui"]["presentation"]
        assert presentation["icon"] == "eval"
        assert presentation["output_handles"] == "single"
        assert presentation["run_output"]["layout"] == "columns"
        assert presentation["run_output"]["ports"] == {
            "*": "eval-result",
            PASSTHROUGH_PORT: "hidden",
        }

    def test_form_picks_evaluators_with_the_eval_picker(self):
        form = EVAL_TEMPLATE["ui"]["form"]
        assert form["ui_schema"] == {"evaluators": {"ui:widget": "eval-picker"}}
        assert form["default_config"] == {"evaluators": []}
        assert config_errors(form["default_config"], strict=False) == []

    def test_form_schema_is_valid_draft7(self):
        jsonschema.Draft7Validator.check_schema(_form_schema())

    def test_form_schema_accepts_what_the_handler_accepts(self):
        config = {"evaluators": [_evaluator(version_number=2, pass_threshold=0.5)]}
        assert config_errors(config, strict=False) == []
        jsonschema.validate(config, _form_schema())

    @pytest.mark.parametrize(
        "config",
        [
            pytest.param(
                {"evaluators": [_evaluator(key=f"k{i}") for i in range(11)]},
                id="too-many",
            ),
            pytest.param({"evaluators": [_evaluator(key="Bad-Key")]}, id="key"),
            pytest.param(
                {"evaluators": [_evaluator(key=PASSTHROUGH_PORT)]}, id="reserved"
            ),
            pytest.param(
                {"evaluators": [_evaluator(pass_threshold=1.5)]}, id="threshold"
            ),
            pytest.param(
                {"evaluators": [_evaluator(version_number=0)]}, id="version"
            ),
        ],
    )
    def test_form_schema_rejects_what_the_handler_rejects(self, config):
        assert config_errors(config, strict=False)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(config, _form_schema())

    def test_form_limit_is_the_handler_limit(self):
        evaluators = _form_schema()["properties"]["evaluators"]
        assert evaluators["maxItems"] == MAX_EVALUATORS
