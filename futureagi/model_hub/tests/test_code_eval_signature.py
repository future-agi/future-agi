"""Unit tests for custom code evaluation signature parsing and schema derivation."""

from __future__ import annotations

import json

import pytest

from model_hub.utils.code_eval_signature import (
    derive_function_params_schema,
    inputs_left_unmapped,
    parse_evaluate_signature,
)
from model_hub.utils.function_eval_params import normalize_function_params


def test_python_literal_defaults_become_static_params():
    code = (
        "def evaluate(output: str, max_words_length: int = 100, "
        "min_ratio: float = -0.5, strict: bool = True, label: str = 'ok'):\n"
        "    return len(output.split()) <= max_words_length\n"
    )
    signature = parse_evaluate_signature(code, "python")
    assert signature is not None
    assert signature.mapping_vars == ["output"]

    schema = derive_function_params_schema(code, "python")
    assert schema == {
        "max_words_length": {"type": "integer", "default": 100},
        "min_ratio": {"type": "number", "default": -0.5},
        "strict": {"type": "boolean", "default": True},
        "label": {"type": "string", "default": "ok"},
    }
    assert normalize_function_params(
        {"function_params_schema": schema}, {"max_words_length": "42"}
    ) == {"max_words_length": 42, "min_ratio": -0.5, "strict": True, "label": "ok"}


def test_python_custom_named_row_inputs_stay_mappable():
    # Names without a default are row inputs, whatever they are called.
    code = "def evaluate(question, answer, **kwargs):\n    return True\n"
    signature = parse_evaluate_signature(code, "python")
    assert signature is not None
    assert signature.mapping_vars == ["question", "answer"]
    assert signature.config_params == {}
    assert signature.accepts_extra is True
    assert derive_function_params_schema(code, "python") == {}


def test_python_none_and_non_scalar_defaults_stay_mappable():
    code = (
        "def evaluate(input, output, expected=None, reference=None, "
        "tags=['a'], opts={'k': 1}, s={1, 2}, b=b'x', c=1j, e=..., "
        "threshold=2, context=None):\n"
        "    return True\n"
    )
    signature = parse_evaluate_signature(code, "python")
    assert signature is not None
    assert signature.mapping_vars == [
        "input",
        "output",
        "expected",
        "reference",
        "tags",
        "opts",
        "s",
        "b",
        "c",
        "e",
    ]
    schema = derive_function_params_schema(code, "python")
    assert schema == {"threshold": {"type": "integer", "default": 2}}
    # Every stored schema must be JSON-serialisable.
    json.dumps(schema)


def test_standard_vars_with_literal_defaults_stay_mappable():
    code = "def evaluate(input='', output='', expected='x', k=3):\n    return 1\n"
    signature = parse_evaluate_signature(code, "python")
    assert signature is not None
    assert signature.mapping_vars == ["input", "output", "expected"]
    assert signature.config_params == {"k": 3}


def test_unparseable_code_returns_none_and_keeps_stored_schema():
    assert parse_evaluate_signature("def evaluate(broken:", "python") is None
    assert parse_evaluate_signature("def main(x):\n    pass\n", "python") is None
    assert parse_evaluate_signature("", "python") is None
    assert derive_function_params_schema("def evaluate(broken:", "python") is None
    assert derive_function_params_schema("x = 1", "ruby") is None


def test_reserved_names_are_ignored():
    code = (
        "async def evaluate(self, cls, context, expected, *args, threshold=2):\n"
        "    return True\n"
    )
    signature = parse_evaluate_signature(code, "python")
    assert signature is not None
    assert signature.mapping_vars == ["expected"]
    assert signature.config_params == {"threshold": 2}
    assert signature.accepts_extra is False


def test_stored_schema_merge_rules():
    stored = {
        "threshold": {"type": "integer", "default": 1, "description": "Cutoff"},
        "question": {"default": None, "required": True},
        "removed": {"type": "integer", "default": 5},
    }
    code = "def evaluate(question, threshold=3):\n    return True\n"
    # Derived default wins and stored metadata is kept; a stored entry for a
    # still-declared name is kept; an undeclared one is dropped without **kwargs.
    assert derive_function_params_schema(code, "python", stored) == {
        "question": {"default": None, "required": True},
        "threshold": {"type": "integer", "default": 3, "description": "Cutoff"},
    }
    code_kwargs = "def evaluate(question, threshold=3, **kwargs):\n    return True\n"
    assert derive_function_params_schema(code_kwargs, "python", stored) == {
        "question": {"default": None, "required": True},
        "removed": {"type": "integer", "default": 5},
        "threshold": {"type": "integer", "default": 3, "description": "Cutoff"},
    }


def test_javascript_signature_splits_mapping_vars_and_static_params():
    code = (
        "function evaluate({ output, max_words_length = 100, threshold = 0.25, "
        "strict = false, label = 'ok', required_tag, note = null, "
        "list = [1], context, ...kwargs }) {\n"
        "  return { score: 1 };\n"
        "}\n"
    )
    signature = parse_evaluate_signature(code, "javascript")
    assert signature is not None
    assert signature.mapping_vars == ["output", "required_tag", "note", "list"]
    assert signature.accepts_extra is True
    assert derive_function_params_schema(code, "javascript") == {
        "max_words_length": {"type": "integer", "default": 100},
        "threshold": {"type": "number", "default": 0.25},
        "strict": {"type": "boolean", "default": False},
        "label": {"type": "string", "default": "ok"},
    }


STARTER = "def evaluate(input, output, expected, context, **kwargs):\n    return 1"


@pytest.mark.parametrize(
    ("code", "provided", "expected"),
    [
        # A named input is required beside context and **kwargs, read or not.
        ("def evaluate(output, context): ...", set(), ["output"]),
        ("def evaluate(output, **kwargs): ...", set(), ["output"]),
        (
            "def evaluate(output, context):\n    return context['row']",
            {"reply"},
            ["output"],
        ),
        (
            "def evaluate(output, **kwargs):\n    return kwargs['reply']",
            {"reply"},
            ["output"],
        ),
        ("def evaluate(output, context): ...", {"output"}, []),
        ("def evaluate(output, **kwargs): ...", {"output"}, []),
        # Each one is required, not just one of them.
        ("def evaluate(question, output): ...", {"output"}, ["question"]),
        (STARTER, {"question"}, ["input", "output"]),
        (STARTER, {"output"}, ["input"]),
        # The starter code says expected may be None.
        (STARTER, {"input", "output"}, []),
        ("def evaluate(expected, context): ...", set(), ["expected"]),
        # No named input: the code reads only context or **kwargs.
        ("def evaluate(context): ...", set(), []),
        ("def evaluate(**kwargs): ...", set(), []),
        ("def evaluate(max_words=3): ...", set(), []),
        # A default makes an input optional.
        ('def evaluate(output="", context=None): ...', set(), []),
        ("def evaluate(output, tone=None): ...", {"output"}, []),
        ("def evaluate(output, tone=None): ...", {"tone"}, ["output"]),
        ("def evaluate(output=None, **kwargs):\n    return kwargs['a']", {"a"}, []),
        # Nothing is given, every default is empty and nothing else is read.
        (
            "def evaluate(output=None, **kwargs):\n    return bool(output)",
            {"question", "reply"},
            ["output"],
        ),
        ("def evaluate(output=None, tone=None): ...", {"tone"}, []),
        # No signature to read.
        ("def evaluate(broken:", set(), []),
        (None, set(), []),
    ],
)
def test_python_inputs_left_unmapped(code, provided, expected):
    assert inputs_left_unmapped(code, "python", provided) == expected
    # Python is the default language.
    assert inputs_left_unmapped(code, None, provided) == expected


@pytest.mark.parametrize(
    ("params", "provided", "expected"),
    [
        ("{ output, context }", set(), ["output"]),
        ("{ output, ...rest }", {"reply"}, ["output"]),
        ("{ output, ...rest }", {"output"}, []),
        ("{ input, output }", {"output"}, ["input"]),
        ("{ context }", set(), []),
        ("{ ...rest }", set(), []),
        ("{ output = '' }", set(), []),
        ("{ output = null }", {"reply"}, ["output"]),
    ],
)
def test_javascript_inputs_left_unmapped(params, provided, expected):
    code = f"function evaluate({params}) {{ return true; }}"

    assert inputs_left_unmapped(code, "javascript", provided) == expected
