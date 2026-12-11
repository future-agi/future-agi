"""Required mapping keys leave out inputs a template marks optional."""

from pathlib import Path
from types import SimpleNamespace

import yaml

from model_hub.utils.eval_validators import (
    get_required_mapping_keys_for_template,
    validate_required_key_mapping,
)

CATALOG = Path(__file__).resolve().parent.parent / "system_evals" / "function"


def _template(name):
    config = yaml.safe_load((CATALOG / f"{name}.yaml").read_text())["config"]
    return SimpleNamespace(template_type="single", config=config)


def test_context_precision_needs_only_output_and_expected_mapped():
    keys = get_required_mapping_keys_for_template(
        _template("non_llm_context_precision")
    )
    assert keys == ["output", "expected"]
    mapping = {
        "output": "retrieved",
        "expected": "reference",
        "response": None,
        "reference_answer": None,
    }
    assert validate_required_key_mapping(mapping, keys) == []


def test_a_required_key_left_unmapped_is_still_flagged():
    keys = get_required_mapping_keys_for_template(
        _template("non_llm_context_precision")
    )
    mapping = {"output": "retrieved", "response": "answer"}
    assert validate_required_key_mapping(mapping, keys) == ["expected"]
