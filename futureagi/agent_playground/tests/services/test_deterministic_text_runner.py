"""Tests for the deterministic_text runner and its registration.

Temporal workers and web workers import ``agent_playground.services.engine`` and
nothing else from this module's neighbourhood, so the runner has to be
registered by that import alone.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft7Validator

from agent_playground.services.engine.runners import deterministic_text
from agent_playground.services.engine.runners.deterministic_text import (
    CONFIG_SCHEMA,
    MAX_INPUT_LENGTH,
    TEMPLATE_DEFAULTS,
    TEMPLATE_NAME,
    DeterministicTextRunner,
    validate_config,
)

FUTUREAGI_DIR = Path(__file__).resolve().parents[3]

_FRESH_IMPORT = """
import django
django.setup()
import sys
from agent_playground.services.engine import get_runner
assert "model_hub.services.experiment_native_graph" not in sys.modules
print(type(get_runner("deterministic_text")).__name__)
"""


def run(config, inputs):
    return DeterministicTextRunner().run(config, inputs, {})


@pytest.mark.unit
class TestRegistration:
    def test_engine_import_alone_registers_the_runner(self):
        """A fresh interpreter that imports only the engine finds the runner."""
        env = dict(os.environ)
        env.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
        result = subprocess.run(
            [sys.executable, "-c", _FRESH_IMPORT],
            cwd=FUTUREAGI_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert result.returncode == 0, result.stderr[-2000:]
        assert result.stdout.strip().splitlines()[-1] == "DeterministicTextRunner"

    def test_template_name_is_the_registered_name(self):
        assert TEMPLATE_NAME == "deterministic_text"
        assert deterministic_text.TEMPLATE_NAME == TEMPLATE_NAME


@pytest.mark.unit
class TestRun:
    def test_identity_returns_the_input(self):
        assert run({"input_key": "text"}, {"text": "Hello"}) == {"response": "Hello"}

    @pytest.mark.parametrize(
        ("transform", "expected"),
        [("identity", "Hello"), ("upper", "HELLO"), ("lower", "hello")],
    )
    def test_transforms(self, transform, expected):
        config = {"input_key": "text", "transform": transform}
        assert run(config, {"text": "Hello"}) == {"response": expected}

    def test_prefix_and_suffix_wrap_the_transformed_value(self):
        config = {
            "input_key": "text",
            "transform": "upper",
            "prefix": "<",
            "suffix": ">",
        }
        assert run(config, {"text": "ab"}) == {"response": "<AB>"}

    def test_only_the_named_input_is_read(self):
        config = {"input_key": "b"}
        assert run(config, {"a": "one", "b": "two"}) == {"response": "two"}

    @pytest.mark.parametrize(
        "inputs", [{}, {"text": None}, {"text": 5}, {"text": ["a"]}]
    )
    def test_a_missing_or_non_string_input_is_refused(self, inputs):
        with pytest.raises(ValueError, match="requires a string input"):
            run({"input_key": "text"}, inputs)

    def test_input_at_the_limit_is_accepted(self):
        value = "x" * MAX_INPUT_LENGTH
        assert run({"input_key": "text"}, {"text": value}) == {"response": value}

    def test_input_over_the_limit_is_refused(self):
        value = "x" * (MAX_INPUT_LENGTH + 1)
        with pytest.raises(ValueError, match="exceeds 65536 characters"):
            run({"input_key": "text"}, {"text": value})

    @pytest.mark.parametrize(
        "config",
        [{}, {"input_key": ""}, {"input_key": "t", "transform": "title"}],
    )
    def test_an_invalid_config_is_refused_before_the_input_is_read(self, config):
        with pytest.raises(ValueError, match="Invalid deterministic_text config"):
            run(config, {"text": "x"})

    def test_the_message_does_not_repeat_config_values(self):
        with pytest.raises(ValueError) as caught:
            validate_config({"input_key": "t", "prefix": "secret-value", "extra": 1})
        assert "secret-value" not in str(caught.value)


@pytest.mark.unit
class TestTemplateDefaults:
    def test_the_config_schema_is_a_valid_schema(self):
        Draft7Validator.check_schema(CONFIG_SCHEMA)

    def test_defaults_carry_the_config_schema(self):
        assert TEMPLATE_DEFAULTS["config_schema"] is CONFIG_SCHEMA

    def test_defaults_use_dynamic_ports_and_no_port_definitions(self):
        assert TEMPLATE_DEFAULTS["input_mode"] == "dynamic"
        assert TEMPLATE_DEFAULTS["output_mode"] == "dynamic"
        assert TEMPLATE_DEFAULTS["input_definition"] == []
        assert TEMPLATE_DEFAULTS["output_definition"] == []

    def test_defaults_name_the_template(self):
        assert TEMPLATE_DEFAULTS["display_name"] == "Deterministic text"
        assert TEMPLATE_DEFAULTS["categories"] == ["text"]
