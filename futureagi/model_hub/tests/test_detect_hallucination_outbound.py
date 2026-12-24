"""Unit tests for outbound-call optional input handling in detect_hallucination."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from django.core.cache import cache

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    seed_evals,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_input_validation import (
    MissingEvalInputError,
    validate_eval_inputs,
)
from model_hub.views.eval_runner import EvalConfigError, EvaluationRunner

SYSTEM_EVALS_DIR = Path(__file__).resolve().parent.parent / "system_evals"
YAML_PATH = SYSTEM_EVALS_DIR / "agent" / "detect_hallucination.yaml"
NON_LLM_CP_YAML_PATH = SYSTEM_EVALS_DIR / "function" / "non_llm_context_precision.yaml"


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

    @pytest.mark.parametrize("field_name", ["response", "reference_answer"])
    @pytest.mark.parametrize("empty_value", ["", "   ", [], [""], None])
    def test_validate_eval_inputs_rejects_empty_optional_keys_for_non_llm_cp(
        self, field_name, empty_value
    ):
        data = yaml.safe_load(NON_LLM_CP_YAML_PATH.read_text(encoding="utf-8"))
        template = SimpleNamespace(config=data["config"])
        values = {
            "output": ["Paris is the capital of France."],
            "expected": ["Paris is the capital of France."],
            "response": "Paris",
            "reference_answer": "Paris",
        }
        values[field_name] = empty_value

        with pytest.raises(MissingEvalInputError) as exc_info:
            validate_eval_inputs(template, values)

        assert exc_info.value.fields == (field_name,)

    @pytest.mark.parametrize("field_name", ["response", "reference_answer"])
    def test_eval_runner_rejects_empty_cell_for_non_llm_context_precision(
        self, field_name
    ):
        data = yaml.safe_load(NON_LLM_CP_YAML_PATH.read_text(encoding="utf-8"))
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner.eval_template = SimpleNamespace(config=data["config"])
        runner.user_eval_metric = SimpleNamespace(kb_id=None, model="gpt-4o-mini")
        runner.futureagi_eval = False
        runner._get_effective_eval_config = lambda: data["config"]

        row_values = {
            "output": ["Paris is the capital of France."],
            "expected": ["Paris is the capital of France."],
            "response": "Paris",
            "reference_answer": "Paris",
        }
        row_values[field_name] = ""
        runner._prepare_mapping_data = lambda row, mappings: (
            list(row_values.keys()),
            list(row_values.values()),
        )
        runner._create_eval_instance = lambda **kwargs: MagicMock()
        runner._prepare_eval_config = lambda cfg: None

        row = SimpleNamespace(dataset_id="ds-1", dataset=SimpleNamespace(id="ds-1"))
        mappings = {
            "output": "col-output",
            "expected": "col-expected",
            "response": "col-response",
            "reference_answer": "col-reference",
        }

        with (
            patch(
                "model_hub.views.eval_runner._is_knowledge_base_uuid",
                return_value=False,
            ),
            patch(
                "model_hub.views.eval_runner._resolve_column_reference",
                return_value=SimpleNamespace(id="col-valid"),
            ),
            pytest.raises(
                EvalConfigError,
                match=f"No input received for '{field_name}'",
            ),
        ):
            runner._run_evaluation(row, mappings, {})

    def test_eval_runner_keeps_invalid_mapping_error_for_optional_key(self):
        data = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner.eval_template = SimpleNamespace(config=data["config"])
        runner.user_eval_metric = SimpleNamespace(kb_id=None, model="gpt-4o-mini")
        runner.futureagi_eval = False
        runner._get_effective_eval_config = lambda: data["config"]
        runner._prepare_mapping_data = lambda row, mappings: (
            ["output", "context"],
            ["Appointment confirmed.", "Appointment at 3 PM."],
        )
        runner._create_eval_instance = lambda **kwargs: MagicMock()
        runner._prepare_eval_config = lambda cfg: None

        row = SimpleNamespace(dataset_id="ds-1", dataset=SimpleNamespace(id="ds-1"))
        mappings = {
            "input": "deleted-col-id",
            "output": "col-output",
            "context": "col-context",
        }

        with (
            patch(
                "model_hub.views.eval_runner._is_knowledge_base_uuid",
                return_value=False,
            ),
            patch(
                "model_hub.views.eval_runner._resolve_column_reference",
                return_value=None,
            ),
            pytest.raises(EvalConfigError, match="Invalid mapping for 'input'"),
        ):
            runner._run_evaluation(row, mappings, {})

    def test_eval_runner_allows_empty_cell_on_valid_optional_key_mapping(self):
        data = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner.eval_template = SimpleNamespace(config=data["config"])
        runner.user_eval_metric = SimpleNamespace(kb_id=None, model="gpt-4o-mini")
        runner.futureagi_eval = False
        runner._get_effective_eval_config = lambda: data["config"]
        runner._prepare_mapping_data = lambda row, mappings: (
            ["input", "output", "context"],
            ["", "Appointment confirmed.", "Appointment at 3 PM."],
        )
        fake_instance = MagicMock()
        runner._create_eval_instance = lambda **kwargs: fake_instance
        runner._prepare_eval_config = lambda cfg: None
        runner.map_fields = MagicMock(side_effect=RuntimeError("stop-after-validation"))

        row = SimpleNamespace(dataset_id="ds-1", dataset=SimpleNamespace(id="ds-1"))
        mappings = {
            "input": "col-input",
            "output": "col-output",
            "context": "col-context",
        }

        with (
            patch(
                "model_hub.views.eval_runner._is_knowledge_base_uuid",
                return_value=False,
            ),
            patch(
                "model_hub.views.eval_runner._resolve_column_reference",
                return_value=SimpleNamespace(id="col-input"),
            ),
            pytest.raises(RuntimeError, match="stop-after-validation"),
        ):
            runner._run_evaluation(row, mappings, {})


@pytest.mark.django_db
def test_seeder_refreshes_detect_hallucination_from_v52():
    assert SYSTEM_EVALS_VERSION >= 53
    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        halluc = EvalTemplate.no_workspace_objects.get(
            name="detect_hallucination", owner="system"
        )
        halluc.criteria = "stale rubric"
        halluc.config = {**halluc.config, "rule_prompt": "stale rubric"}
        halluc.save(update_fields=["criteria", "config"])

        cache.set("system_evals_version", 52, timeout=None)
        seed_evals()

        halluc.refresh_from_db()
        halluc_yaml = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        assert halluc.criteria == halluc_yaml["criteria"]
        assert "input" in halluc.config["optional_keys"]
        assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)
