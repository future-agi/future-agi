"""Tests for the code-only ``ui`` block of template definitions."""

import pytest

from agent_playground.management.commands.seed_node_templates import (
    seed_node_templates,
)
from agent_playground.models.choices import PortMode
from agent_playground.models.node import validate_config_schema
from agent_playground.models.node_template import NodeTemplate
from agent_playground.templates import _registry as template_registry
from agent_playground.templates import get_all_templates

UI_TEMPLATE = {
    "name": "ui_seed_test",
    "display_name": "UI Seed Test",
    "description": "Template with a ui block",
    "icon": None,
    "categories": ["test"],
    "input_definition": [],
    "output_definition": [{"key": "result", "data_schema": {}}],
    "input_mode": PortMode.DYNAMIC,
    "output_mode": PortMode.STRICT,
    "config_schema": {"type": "object"},
    "ui": {
        "presentation": {"icon": "code", "palette_order": 40},
        "form": {"default_config": {"x": 1}},
        "available": lambda request: {
            "palette": True,
            "editable": True,
            "reason": None,
        },
    },
}


@pytest.mark.unit
class TestSeedStripsUi:
    def test_create_and_update_store_no_ui(self, db, monkeypatch):
        monkeypatch.setitem(
            template_registry._TEMPLATE_REGISTRY, "ui_seed_test", UI_TEMPLATE
        )

        created = seed_node_templates(NodeTemplate, template_filter="ui_seed_test")
        updated = seed_node_templates(NodeTemplate, template_filter="ui_seed_test")

        assert created == {"created": 1, "updated": 0}
        assert updated == {"created": 0, "updated": 1}
        row = NodeTemplate.no_workspace_objects.get(name="ui_seed_test")
        stored = {
            field.name: getattr(row, field.name) for field in NodeTemplate._meta.fields
        }
        assert "ui" not in stored
        for key, value in UI_TEMPLATE.items():
            if key != "ui":
                assert stored[key] == value
        assert "palette_order" not in str(stored)


def _form_templates() -> dict:
    # No registered template serves a form today (llm_prompt and http_request
    # are override-rendered); the test fixture keeps the check running.
    return {
        name: definition
        for name, definition in sorted(get_all_templates().items())
        if "form" in definition.get("ui", {})
    }


@pytest.mark.unit
def test_default_config_valid_against_db_and_form_schema(db, monkeypatch):
    # UI_TEMPLATE keeps the check running while no real template has a form.
    monkeypatch.setitem(
        template_registry._TEMPLATE_REGISTRY, UI_TEMPLATE["name"], UI_TEMPLATE
    )
    cases = _form_templates()
    assert cases, "no template with a form to check"

    for name, definition in cases.items():
        seed_node_templates(NodeTemplate, template_filter=name)
        stored_schema = NodeTemplate.no_workspace_objects.get(name=name).config_schema
        form = definition["ui"]["form"]
        default_config = form.get("default_config", {})

        validate_config_schema(default_config, stored_schema)
        validate_config_schema(default_config, form.get("config_schema", stored_schema))
