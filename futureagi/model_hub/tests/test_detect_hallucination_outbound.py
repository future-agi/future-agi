"""Unit tests for outbound-call optional input handling in detect_hallucination."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from model_hub.utils.eval_input_validation import (
    MissingEvalInputError,
    validate_eval_inputs,
)

YAML_PATH = (
    Path(__file__).resolve().parent.parent
    / "system_evals"
    / "agent"
    / "detect_hallucination.yaml"
)


@pytest.mark.unit
class TestDetectHallucinationOutbound:
    def test_yaml_declares_optional_input_and_outbound_grounding_guidance(self):
        data = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        config = data["config"]

        assert data["name"] == "detect_hallucination"
        assert "input" in config["optional_keys"]
        assert "output" not in config["optional_keys"]
        assert "context" not in config["optional_keys"]
        assert data["criteria"] == config["rule_prompt"]
        assert "outbound" in data["criteria"].lower()
        assert "outbound" in config["config_params_desc"]["input"].lower()

    @pytest.mark.parametrize("input_value", ["", None, "   "])
    def test_validate_eval_inputs_accepts_empty_optional_input_for_outbound_calls(
        self, input_value
    ):
        data = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        template = SimpleNamespace(config=data["config"])
        values = {
            "input": input_value,
            "output": "Hi, calling to confirm your 3 PM appointment.",
            "context": "Customer appointment is scheduled for 3 PM.",
        }

        warning, normalized = validate_eval_inputs(template, values)

        assert warning is None
        assert normalized == values

    @pytest.mark.parametrize("missing_field", ["output", "context"])
    def test_validate_eval_inputs_still_rejects_empty_required_fields(
        self, missing_field
    ):
        data = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        template = SimpleNamespace(config=data["config"])
        values = {
            "input": "",
            "output": "Hi, calling to confirm your 3 PM appointment.",
            "context": "Customer appointment is scheduled for 3 PM.",
        }
        values[missing_field] = ""

        with pytest.raises(MissingEvalInputError) as exc_info:
            validate_eval_inputs(template, values)

        assert exc_info.value.fields == (missing_field,)
