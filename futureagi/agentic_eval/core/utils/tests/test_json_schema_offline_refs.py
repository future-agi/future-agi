"""JSON Schema validation resolves ``$ref`` offline.

Local fragments, ``$defs`` and the bundled JSON Schema meta-schemas resolve
as before. Any other reference is reported as a failed validation with a
reason, and no URL is opened.
"""

import urllib.request

import pytest

from agentic_eval.core_evals.fi_evals.function import functions
from agentic_eval.core_evals.fi_utils.json import validate_json


@pytest.fixture
def opened_urls(monkeypatch):
    """Record any attempt to open a URL and fail it."""
    calls = []

    def fake_urlopen(request, *args, **kwargs):
        calls.append(getattr(request, "full_url", request))
        raise OSError("URL access is disabled in this test")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls


NON_LOCAL_REFS = [
    pytest.param({"$ref": "http://127.0.0.1:9/s.json"}, {"a": 1}, id="http"),
    pytest.param({"$ref": "file:///etc/hostname"}, {"a": 1}, id="file"),
    pytest.param({"$ref": "other.json"}, {"a": 1}, id="relative"),
    pytest.param(
        {"properties": {"a": {"$ref": "https://example.invalid/x"}}},
        {"a": 1},
        id="nested-https",
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize("schema,instance", NON_LOCAL_REFS)
def test_non_local_ref_fails_without_opening_url(opened_urls, schema, instance):
    passed, reason = validate_json(instance, schema)

    assert passed is False
    assert reason.startswith("Unresolvable schema reference: ")
    assert opened_urls == []


@pytest.mark.unit
def test_non_local_ref_reason_names_the_ref(opened_urls):
    passed, reason = validate_json({"a": 1}, {"$ref": "http://127.0.0.1:9/s.json"})

    assert passed is False
    assert "http://127.0.0.1:9/s.json" in reason
    assert opened_urls == []


@pytest.mark.unit
@pytest.mark.parametrize("schema,instance", NON_LOCAL_REFS)
def test_json_schema_function_reports_failure(opened_urls, schema, instance):
    out = functions.json_schema(actual_json=instance, schema=schema)

    assert out["result"] is False
    assert out["reason"].startswith("Unresolvable schema reference: ")
    assert opened_urls == []


@pytest.mark.unit
def test_json_schema_function_accepts_schema_string(opened_urls):
    out = functions.json_schema(
        actual_json='{"a": 1}', schema='{"$ref": "file:///etc/hostname"}'
    )

    assert out["result"] is False
    assert opened_urls == []


@pytest.mark.unit
def test_local_defs_ref_still_resolves(opened_urls):
    schema = {
        "$defs": {"name": {"type": "string"}},
        "type": "object",
        "properties": {"name": {"$ref": "#/$defs/name"}},
    }

    assert validate_json({"name": "x"}, schema) == (True, None)
    passed, reason = validate_json({"name": 5}, schema)
    assert passed is False
    assert "is not of type 'string'" in reason
    assert opened_urls == []


@pytest.mark.unit
def test_top_level_local_ref_still_resolves(opened_urls):
    schema = {"$defs": {"x": {"type": "integer"}}, "$ref": "#/$defs/x"}

    assert validate_json(3, schema) == (True, None)
    assert validate_json("3", schema)[0] is False
    assert opened_urls == []


@pytest.mark.unit
def test_bundled_meta_schema_ref_resolves_offline(opened_urls):
    schema = {"$ref": "https://json-schema.org/draft/2020-12/schema"}

    assert validate_json({"type": "string"}, schema) == (True, None)
    passed, reason = validate_json({"type": 5}, schema)
    assert passed is False
    assert reason
    assert opened_urls == []


@pytest.mark.unit
def test_missing_local_pointer_fails_with_reason(opened_urls):
    passed, reason = validate_json({"a": 1}, {"$ref": "#/$defs/missing"})

    assert passed is False
    assert reason == "Unresolvable schema reference: #/$defs/missing"
    assert opened_urls == []


@pytest.mark.unit
def test_type_mismatch_still_reports_validation_error(opened_urls):
    passed, reason = validate_json(
        {"a": "x"}, {"properties": {"a": {"type": "integer"}}}
    )

    assert passed is False
    assert "is not of type 'integer'" in reason
    assert opened_urls == []
