"""Unit tests for custom code evaluation signature parsing and schema derivation."""

from __future__ import annotations

import pytest

from model_hub.utils.code_eval_signature import (
    build_function_params_schema,
    derive_code_eval_signature,
    parse_evaluate_params,
)
from model_hub.utils.function_eval_params import normalize_function_params


def test_python_signature_splits_standard_mapping_vars_and_configurable_params():
    code = (
        "def evaluate(output: str, max_words_length: int = 100, "
        "min_ratio: float = 0.5, strict: bool = True, label: str = 'ok'):\n"
        "    return len(output.split()) <= max_words_length\n"
    )
    required_keys, schema = derive_code_eval_signature(code, "python")

    assert required_keys == ["output"]
    assert schema == {
        "max_words_length": {"type": "integer", "default": 100},
        "min_ratio": {"type": "number", "default": 0.5},
        "strict": {"type": "boolean", "default": True},
        "label": {"type": "string", "default": "ok"},
    }
    normalized = normalize_function_params(
        {"function_params_schema": schema},
        {"max_words_length": "42"},
    )
    assert normalized == {
        "max_words_length": 42,
        "min_ratio": 0.5,
        "strict": True,
        "label": "ok",
    }


def test_python_signature_marks_params_without_defaults_required():
    code = (
        "def evaluate(input, output, max_words_length, note=None, context=None, **kwargs):\n"
        "    return True\n"
    )
    required_keys, schema = derive_code_eval_signature(code, "python")

    assert required_keys == ["input", "output"]
    assert schema == {
        "max_words_length": {"default": None, "required": True},
        "note": {"default": None, "nullable": True},
    }
    with pytest.raises(ValueError, match="max_words_length is required"):
        normalize_function_params({"function_params_schema": schema}, {})
    assert normalize_function_params(
        {"function_params_schema": schema}, {"max_words_length": 75}
    ) == {"max_words_length": 75, "note": None}


def test_python_signature_ignores_reserved_and_handles_invalid_syntax():
    code = (
        "async def evaluate(self, cls, context, expected, *args, threshold=2):\n"
        "    return True\n"
    )
    mapping_vars, config_params = parse_evaluate_params(code, "python")
    assert mapping_vars == ["expected"]
    assert config_params == [("threshold", 2, True)]
    assert build_function_params_schema(config_params) == {
        "threshold": {"type": "integer", "default": 2}
    }

    assert derive_code_eval_signature("def evaluate(broken:", "python") == ([], {})
    assert derive_code_eval_signature("", "python") == ([], {})


def test_javascript_signature_splits_mapping_vars_and_configurable_params():
    code = (
        "function evaluate({ output, max_words_length = 100, threshold = 0.25, "
        "strict = false, required_tag, context, ...kwargs }) {\n"
        "  return { score: 1 };\n"
        "}\n"
    )
    required_keys, schema = derive_code_eval_signature(code, "javascript")

    assert required_keys == ["output"]
    assert schema == {
        "max_words_length": {"type": "integer", "default": 100},
        "threshold": {"type": "number", "default": 0.25},
        "strict": {"type": "boolean", "default": False},
        "required_tag": {"default": None, "required": True},
    }
