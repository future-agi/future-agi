"""Unit tests for LiteLLM response_format normalization."""

import copy

import pytest

from agentic_eval.core_evals.run_prompt.litellm_response import (
    _normalize_response_format,
)


def test_nested_json_schema_is_preserved_and_non_mutating():
    raw = {
        "type": "json_schema",
        "json_schema": {
            "name": "verdict_output",
            "strict": False,
            "description": "Structured verdict",
            "schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "additional_properties": False,
            },
        },
    }
    snapshot = copy.deepcopy(raw)

    normalized = _normalize_response_format(raw)

    assert raw == snapshot
    assert normalized == {
        "type": "json_schema",
        "json_schema": {
            "name": "verdict_output",
            "strict": False,
            "description": "Structured verdict",
            "schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            },
        },
    }


def test_flat_schema_sets_default_name_and_does_not_mutate_input():
    raw = {
        "schema": {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "additional_properties": False,
        }
    }
    snapshot = copy.deepcopy(raw)

    normalized = _normalize_response_format(raw)

    assert raw == snapshot
    assert normalized["type"] == "json_schema"
    assert normalized["json_schema"]["name"] == "response"
    assert normalized["json_schema"]["strict"] is True
    assert normalized["json_schema"]["schema"] == {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "additionalProperties": False,
    }


def test_nested_json_schema_replaces_none_or_blank_name_with_default():
    for bad_name in (None, "", "   "):
        normalized = _normalize_response_format(
            {
                "type": "json_schema",
                "json_schema": {
                    "name": bad_name,
                    "schema": {"type": "object"},
                },
            }
        )
        assert normalized["json_schema"]["name"] == "response"
        assert normalized["json_schema"]["strict"] is True


def test_explicit_text_json_object_and_invalid_type():
    assert _normalize_response_format({"type": "text"}) == {"type": "text"}
    assert _normalize_response_format({"type": "json_object"}) == {
        "type": "json_object"
    }
    with pytest.raises(ValueError, match="Invalid response_format type"):
        _normalize_response_format({"type": "xml"})
