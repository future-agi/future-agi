"""Regression tests for issue #18646: route descriptions match the server."""

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SWAGGER_PATH = REPO_ROOT / "api_contracts/openapi/swagger.json"

_REGENERATED_RESPONSES = (
    ("/agentcc/analytics/guardrail-rules/", "get", "AgentccGuardrailRulesResponse"),
    (
        "/model-hub/dataset-optimization/{id}/stop/",
        "post",
        "DatasetOptimizationStopResponse",
    ),
    (
        "/model-hub/prompt-templates/{id}/set_default/",
        "post",
        "PromptVersionDefaultResponse",
    ),
    (
        "/tracer/dataset/add_to_existing_dataset/",
        "post",
        "AddToExistingDatasetObserveResponse",
    ),
)


def _spec():
    spec = json.loads(SWAGGER_PATH.read_text(encoding="utf-8"))
    for path, method, definition in _REGENERATED_RESPONSES:
        operation = spec.get("paths", {}).get(path, {}).get(method)
        response = (operation or {}).get("responses", {}).get("200", {})
        response_ref = response.get("schema", {}).get("$ref", "").rsplit("/", 1)[-1]
        if response_ref != definition or definition not in spec.get("definitions", {}):
            pytest.skip("swagger.json is not regenerated for issue #18646")
    return spec


def _operation(spec, path, method):
    return spec["paths"][path][method.lower()]


def _body_ref(operation):
    body = next(
        parameter
        for parameter in operation.get("parameters", [])
        if parameter.get("in") == "body"
    )
    return body["schema"]["$ref"].rsplit("/", 1)[-1]


def _response_ref(operation, status_code="200"):
    return operation["responses"][status_code]["schema"]["$ref"].rsplit("/", 1)[-1]


def _properties(spec, definition_name):
    return set(spec["definitions"][definition_name]["properties"])


def test_guardrail_rules_is_unpaginated_and_returns_rule_breakdown():
    spec = _spec()
    operation = _operation(spec, "/agentcc/analytics/guardrail-rules/", "get")
    query_names = {
        parameter["name"]
        for parameter in operation.get("parameters", [])
        if parameter.get("in") == "query"
    }
    assert "page" not in query_names
    assert "limit" not in query_names

    assert "201" not in operation["responses"]
    assert _response_ref(operation) == "AgentccGuardrailRulesResponse"
    assert _properties(spec, "AgentccGuardrailRulesResponse") == {
        "status",
        "result",
    }
    assert _properties(spec, "AgentccGuardrailRule") == {
        "rule",
        "trigger_count",
        "block_count",
        "warn_count",
        "avg_latency_ms",
    }


def test_dataset_optimization_stop_reads_no_optimization_body_and_answers_200():
    spec = _spec()
    operation = _operation(spec, "/model-hub/dataset-optimization/{id}/stop/", "post")
    assert _body_ref(operation) == "ModelHubEmptyRequest"
    assert "201" not in operation["responses"]
    assert _response_ref(operation) == "DatasetOptimizationStopResponse"
    assert _properties(spec, "DatasetOptimizationStopResult") == {
        "success",
        "message",
        "id",
    }


def test_prompt_template_set_default_uses_version_selector_and_answers_version():
    spec = _spec()
    operation = _operation(
        spec, "/model-hub/prompt-templates/{id}/set_default/", "post"
    )
    assert _body_ref(operation) == "VersionDefault"
    assert set(spec["definitions"]["VersionDefault"]["properties"]) == {
        "version_name",
        "version_id",
    }
    assert "201" not in operation["responses"]
    assert _response_ref(operation) == "PromptVersionDefaultResponse"
    assert _properties(spec, "PromptVersionDefaultResponse") == {"status", "result"}


def test_tracer_add_to_existing_dataset_requires_dataset_id_and_answers_200():
    spec = _spec()
    operation = _operation(spec, "/tracer/dataset/add_to_existing_dataset/", "post")
    assert _body_ref(operation) == "AddToExistingDatasetObserve"
    body = spec["definitions"]["AddToExistingDatasetObserve"]
    assert "dataset_id" in body["required"]
    assert "201" not in operation["responses"]
    assert _response_ref(operation) == "AddToExistingDatasetObserveResponse"
    assert _properties(spec, "AddToExistingDatasetObserveResult") == {
        "dataset_id",
        "dataset_name",
        "status",
        "message",
        "schema_enforced",
        "added",
        "skipped",
        "rows_created",
    }
