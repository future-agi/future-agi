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
from model_hub.views.eval_runner import EvalConfigError, EvalRunner

SYSTEM_EVALS_DIR = Path(__file__).resolve().parent.parent / "system_evals"
YAML_PATH = SYSTEM_EVALS_DIR / "agent" / "detect_hallucination.yaml"
NON_LLM_CP_YAML_PATH = (
    SYSTEM_EVALS_DIR / "function" / "non_llm_context_precision.yaml"
)


def _load_non_llm_context_precision():
    data = yaml.safe_load(NON_LLM_CP_YAML_PATH.read_text(encoding="utf-8"))
    ns: dict[str, object] = {}
    exec(compile(data["config"]["code"], str(NON_LLM_CP_YAML_PATH), "exec"), ns)
    return data, ns["evaluate"]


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
    def test_non_llm_context_precision_rejects_empty_inputs_when_noise_score_on(
        self, field_name, empty_value
    ):
        _, evaluate = _load_non_llm_context_precision()
        kwargs = {
            "noise_score": True,
            "response": "Paris",
            "reference_answer": "Paris",
        }
        kwargs[field_name] = empty_value

        with pytest.raises(
            ValueError, match=f"noise_score=True needs the '{field_name}' input"
        ):
            evaluate(
                "",
                ["Paris is the capital of France."],
                ["Paris is the capital of France."],
                "",
                **kwargs,
            )

    def test_non_llm_context_precision_noise_score_runs_when_inputs_populated(self):
        _, evaluate = _load_non_llm_context_precision()
        result = evaluate(
            "",
            ["Paris is the capital of France."],
            ["Paris is the capital of France."],
            "",
            noise_score=True,
            response="Paris",
            reference_answer="Paris",
        )
        assert result["score"] == 1.0

    def test_eval_runner_keeps_invalid_mapping_error_for_optional_key(self):
        data = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        runner = EvalRunner.__new__(EvalRunner)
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
        runner = EvalRunner.__new__(EvalRunner)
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
        runner.map_fields = MagicMock(
            side_effect=RuntimeError("stop-after-validation")
        )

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
def test_seeder_refreshes_detect_hallucination_and_context_precision_from_v52():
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

        ncp = EvalTemplate.no_workspace_objects.get(
            name="non_llm_context_precision", owner="system"
        )
        ncp.config = {**ncp.config, "code": "stale code"}
        ncp.save(update_fields=["config"])

        cache.set("system_evals_version", 52, timeout=None)
        seed_evals()

        halluc.refresh_from_db()
        ncp.refresh_from_db()
        halluc_yaml = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        ncp_yaml = yaml.safe_load(NON_LLM_CP_YAML_PATH.read_text(encoding="utf-8"))
        assert halluc.criteria == halluc_yaml["criteria"]
        assert "input" in halluc.config["optional_keys"]
        assert ncp.config["code"] == ncp_yaml["config"]["code"]
        assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)
