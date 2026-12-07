"""Tests for the template registry."""

import importlib
import importlib.abc
import importlib.util
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from agent_playground.services.engine.node_runner import (
    BaseNodeRunner,
    register_runner,
)
from agent_playground.templates._registry import (
    _TEMPLATE_REGISTRY,
    TemplateDefinition,
    get_all_templates,
    register_template,
)


@pytest.mark.unit
class TestGetAllTemplates:
    """Tests for get_all_templates."""

    def test_returns_llm_prompt(self):
        templates = get_all_templates()
        assert "llm_prompt" in templates

    def test_returns_copy(self):
        """Modifying the returned dict does not affect the registry."""
        templates = get_all_templates()
        templates.pop("llm_prompt", None)
        assert "llm_prompt" in get_all_templates()


@pytest.mark.unit
class TestRegisterTemplate:
    """Tests for register_template."""

    def test_duplicate_registration_skips_silently(self):
        """Registering the same name twice is silently ignored."""
        # llm_prompt is already registered by get_all_templates import chain
        templates_before = get_all_templates()
        original = templates_before["llm_prompt"]

        # Re-registering with a different display_name should be a no-op
        register_template(
            TemplateDefinition(
                name="llm_prompt",
                display_name="Duplicate",
                description="dup",
                icon=None,
                categories=[],
                input_definition=[],
                output_definition=[],
                input_mode="dynamic",
                output_mode="dynamic",
                config_schema={},
            )
        )

        # Original entry is unchanged
        assert get_all_templates()["llm_prompt"] == original

    def test_register_new_template(self):
        """Registering a new name succeeds."""
        test_name = "_test_registry_temp"
        try:
            register_template(
                TemplateDefinition(
                    name=test_name,
                    display_name="Temp",
                    description="temp",
                    icon=None,
                    categories=[],
                    input_definition=[],
                    output_definition=[],
                    input_mode="dynamic",
                    output_mode="dynamic",
                    config_schema={},
                )
            )
            assert test_name in _TEMPLATE_REGISTRY
        finally:
            _TEMPLATE_REGISTRY.pop(test_name, None)


def _templates_without_runner(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Templates without a runner registered by importing `runners/__init__.py`."""
    import agent_playground.services.engine.runners as runners_pkg
    from agent_playground.services.engine import node_runner

    monkeypatch.setattr(node_runner, "_runners", {})
    prefix = f"{runners_pkg.__name__}."
    for name in [n for n in sys.modules if n.startswith(prefix)]:
        monkeypatch.delitem(sys.modules, name)
        parent, _, child = name.rpartition(".")
        if parent == runners_pkg.__name__:
            monkeypatch.delattr(runners_pkg, child, raising=False)
    importlib.reload(runners_pkg)
    return set(get_all_templates()) - set(node_runner.list_runners())


class _RegisterRunnerLoader(importlib.abc.Loader):
    """Loader whose module registers a runner for `template_name` on exec."""

    def __init__(self, template_name: str) -> None:
        self.template_name = template_name

    def exec_module(self, module: ModuleType) -> None:
        register_runner(self.template_name, MagicMock(spec=BaseNodeRunner))


def _temp_template(name: str) -> TemplateDefinition:
    return TemplateDefinition(
        name=name,
        display_name="No Runner",
        description="temp template without runner",
        icon=None,
        categories=[],
        input_definition=[],
        output_definition=[],
        input_mode="dynamic",
        output_mode="dynamic",
        config_schema={},
    )


@pytest.mark.unit
class TestTemplateRunnerConsistency:
    """Tests that every registered template has a corresponding runner."""

    def test_every_template_has_a_runner(self, monkeypatch):
        assert _templates_without_runner(monkeypatch) == set()

    def test_detects_template_without_runner(self, monkeypatch):
        test_name = "_test_no_runner"
        try:
            register_template(_temp_template(test_name))
            assert test_name in _templates_without_runner(monkeypatch)
        finally:
            _TEMPLATE_REGISTRY.pop(test_name, None)

    def test_ignores_unwired_runner_module_already_imported(self, monkeypatch):
        """A runner module not imported by runners/__init__.py does not count."""
        test_name = "_test_unwired_runner"
        module_name = "agent_playground.services.engine.runners.fake_unwired"
        spec = importlib.util.spec_from_loader(
            module_name, _RegisterRunnerLoader(test_name)
        )
        assert spec is not None
        monkeypatch.setitem(
            sys.modules, module_name, importlib.util.module_from_spec(spec)
        )
        try:
            register_template(_temp_template(test_name))
            assert test_name in _templates_without_runner(monkeypatch)
        finally:
            _TEMPLATE_REGISTRY.pop(test_name, None)
