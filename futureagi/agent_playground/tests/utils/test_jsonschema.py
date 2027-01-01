"""Tests for local-only JSON Schema reference handling."""

from types import SimpleNamespace

import jsonschema
import pytest
from django.core.exceptions import ValidationError
from referencing.exceptions import Unretrievable

from agent_playground.models.execution_data import ExecutionData
from agent_playground.models.port import Port
from agent_playground.services.engine.utils.conditions import _extract_mustache_refs
from agent_playground.utils import jsonschema as local_jsonschema
from tfc.utils.base_model import BaseModel


def _noop_save(self, *args, **kwargs):
    return None


def _record_clean(calls):
    def clean(self):
        calls.append(self)

    return clean


@pytest.mark.unit
@pytest.mark.parametrize(
    "reference",
    [
        "http://example.test/schema.json",
        "https://example.test/schema.json",
        "file:///tmp/schema.json",
        "schemas/common.json",
    ],
)
def test_external_references_are_rejected_without_fetching(reference):
    with pytest.raises(jsonschema.SchemaError, match="External JSON Schema references"):
        local_jsonschema.validate("value", {"$ref": reference})


@pytest.mark.unit
@pytest.mark.parametrize("keyword", ["$dynamicRef", "$recursiveRef"])
def test_external_dynamic_references_are_rejected(keyword):
    with pytest.raises(jsonschema.SchemaError, match="External JSON Schema references"):
        local_jsonschema.validate(
            "value", {keyword: "https://example.test/schema.json"}
        )


@pytest.mark.unit
def test_local_defs_reference_validates_without_fetching():
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {"value": {"type": "string"}},
        "properties": {"value": {"$ref": "#/$defs/value"}},
        "required": ["value"],
    }

    local_jsonschema.validate({"value": "ok"}, schema)


@pytest.mark.unit
def test_nested_local_reference_validates():
    schema = {
        "definitions": {"value": {"type": "integer"}},
        "properties": {"nested": {"$ref": "#/definitions/value"}},
    }

    local_jsonschema.validate({"nested": 7}, schema)


@pytest.mark.unit
def test_deny_all_registry_does_not_retrieve():
    with pytest.raises(Unretrievable):
        local_jsonschema._LOCAL_REGISTRY.get_or_retrieve(
            "https://example.test/schema.json"
        )


@pytest.mark.unit
def test_literal_ref_keys_and_opaque_values_are_not_schema_references():
    schema = {
        "type": "object",
        "properties": {
            "$ref": {"type": "string"},
            "const_value": {"const": {"$ref": "literal"}},
            "default_value": {"type": "object", "default": {"$ref": "literal"}},
            "examples_value": {
                "type": "object",
                "examples": [{"$ref": "literal"}],
            },
        },
    }

    local_jsonschema.check_schema(schema)
    local_jsonschema.validate(
        {
            "$ref": "ok",
            "const_value": {"$ref": "literal"},
        },
        schema,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "schema", [{"$schema": 5}, {"$schema": []}, {"$schema": "http://[bad"}]
)
def test_malformed_schema_is_a_validation_error_on_port_save(schema, monkeypatch):
    monkeypatch.setattr(BaseModel, "save", _noop_save)
    port = Port(data_schema=schema)

    with pytest.raises(ValidationError):
        port.save()


@pytest.mark.unit
def test_port_save_skip_validation_preserves_drafts_and_partial_updates(monkeypatch):
    monkeypatch.setattr(BaseModel, "save", _noop_save)

    draft = Port(data_schema={"type": "strin"})
    draft.save(skip_validation=True)
    draft.save(skip_validation=True, update_fields={"key"})
    Port(data_schema={"type": "array", "items": [{"type": "string"}]}).save(
        skip_validation=True
    )

    renamed = Port(data_schema={"$ref": "https://example.test/schema.json"})
    renamed.save(skip_validation=True, update_fields={"key"})
    renamed.save(skip_validation=True, update_fields={"deleted"})

    with pytest.raises(ValidationError):
        renamed.save(skip_validation=True)


@pytest.mark.unit
def test_port_save_without_skip_validation_runs_full_clean(monkeypatch):
    calls = []
    monkeypatch.setattr(BaseModel, "save", _noop_save)
    monkeypatch.setattr(Port, "clean", _record_clean(calls))

    Port(data_schema={"type": "strin"}).save()

    assert len(calls) == 1


@pytest.mark.unit
def test_execution_data_payload_validation():
    execution_data = SimpleNamespace(
        payload={"value": "ok"},
        port=SimpleNamespace(
            data_schema={
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            }
        ),
    )
    assert ExecutionData.validate_payload(execution_data) == (True, None)

    execution_data.payload = {"value": 3}
    valid, errors = ExecutionData.validate_payload(execution_data)
    assert valid is False
    assert errors["path"] == ["value"]


@pytest.mark.unit
def test_mustache_reference_matching_is_bounded():
    malformed = "{{" + " " * 2000
    assert _extract_mustache_refs(malformed) == []
    assert _extract_mustache_refs("{{ value }}") == ["value"]
