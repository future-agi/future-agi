import json
from pathlib import Path


def _repo_root():
    return Path(__file__).resolve().parents[3]


def _swagger():
    with (_repo_root() / "api_contracts" / "openapi" / "swagger.json").open() as f:
        return json.load(f)


def _debt_report():
    with (
        _repo_root()
        / "api_contracts"
        / "openapi"
        / "management-api-contract-debt.generated.json"
    ).open() as f:
        return json.load(f)


def _operation(path, method):
    return _swagger()["paths"][path][method.lower()]


def _body_ref(operation):
    body = next(
        parameter
        for parameter in operation.get("parameters", [])
        if parameter.get("in") == "body"
    )
    return body["schema"]["$ref"].rsplit("/", 1)[-1]


def _response_ref(operation, status_code="200"):
    return operation["responses"][status_code]["schema"]["$ref"].rsplit("/", 1)[-1]


def _success_response_ref(operation):
    for status_code in ("200", "201"):
        response = operation.get("responses", {}).get(status_code)
        ref = response.get("schema", {}).get("$ref") if response else None
        if ref:
            return ref.rsplit("/", 1)[-1]
    raise AssertionError(f"No success response schema found: {operation}")


def test_agentcc_contract_debt_is_fully_burned_down():
    report = _debt_report()

    assert (
        report["by_group"]["agentcc"]["operations_without_error_response_schema"] == 0
    )
    assert report["by_group"]["agentcc"]["broad_error_response_schemas"] == 0
    assert [
        item
        for item in report["mutation_endpoints_without_body_schema"]
        if item["tags"] == ["agentcc"]
    ] == []
    assert [
        item
        for item in report["operations_without_response_schema"]
        if item["tags"] == ["agentcc"]
    ] == []


def test_agentcc_gateway_actions_have_request_contracts():
    expected = {
        ("POST", "/agentcc/gateways/{id}/health_check/"): "AgentccEmptyRequest",
        ("POST", "/agentcc/gateways/{id}/reload/"): "AgentccEmptyRequest",
        ("POST", "/agentcc/gateways/{id}/update-config/"): (
            "GatewayConfigPatchRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/update-provider/"): (
            "GatewayProviderUpdateRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/remove-provider/"): "GatewayNameRequest",
        ("POST", "/agentcc/gateways/{id}/toggle-guardrail/"): (
            "GatewayToggleGuardrailRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/update-guardrail/"): (
            "GatewayNamedConfigRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/test-playground/"): (
            "GatewayPlaygroundTestRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/set-budget/"): "GatewayBudgetSetRequest",
        ("POST", "/agentcc/gateways/{id}/remove-budget/"): (
            "GatewayBudgetRemoveRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/update-alert-channel/"): (
            "GatewayAlertChannelUpdateRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/test-alert-channel/"): (
            "GatewayAlertChannelTestRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/submit-batch/"): ("GatewayBatchSubmitRequest"),
        ("POST", "/agentcc/gateways/{id}/cancel-batch/"): "GatewayBatchRequest",
        ("POST", "/agentcc/gateways/{id}/update-mcp-server/"): (
            "GatewayMCPServerUpdateRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/remove-mcp-server/"): (
            "GatewayMCPServerRemoveRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/update-mcp-guardrails/"): (
            "GatewayMCPGuardrailsUpdateRequest"
        ),
        ("POST", "/agentcc/gateways/{id}/test-mcp-tool/"): (
            "GatewayMCPToolTestRequest"
        ),
    }

    for (method, path), definition_name in expected.items():
        assert _body_ref(_operation(path, method)) == definition_name


def test_api_key_list_response_is_an_unpaginated_success_envelope():
    spec = _swagger()
    operation = spec["paths"]["/agentcc/api-keys/"]["get"]
    schema = spec["definitions"][_response_ref(operation)]
    assert set(schema["required"]) == {"status", "result"}
    assert set(schema["properties"]) == {"status", "result"}
    assert schema["properties"]["status"]["type"] == "boolean"
    assert schema["properties"]["result"] == {
        "type": "array",
        "items": {"$ref": "#/definitions/AgentccAPIKeyListItem"},
    }
    item = spec["definitions"]["AgentccAPIKeyListItem"]
    properties = item["properties"]
    assert set(item["required"]) == set(properties)
    assert {k for k, v in properties.items() if v.get("x-nullable")} == {
        "project",
        "user",
        "workspace",
        "last_used_at",
        "expires_at",
        "previous_key_expires_at",
        "secret_rotated_at",
    }
    assert properties["key_prefix"].get("minLength", 0) == 0
    assert properties["previous_key_prefix"].get("minLength", 0) == 0
    assert properties["previous_secret_active"]["type"] == "boolean"
    for name in ("allowed_models", "allowed_providers"):
        assert properties[name]["type"] == "array"
        assert properties[name]["items"]["type"] == "string"


def test_agentcc_gateway_and_webhook_endpoints_have_response_contracts():
    expected = {
        ("GET", "/agentcc/gateways/"): "GatewayListResponse",
        ("GET", "/agentcc/gateways/{id}/"): "GatewayDetailResponse",
        ("POST", "/agentcc/gateways/{id}/health_check/"): "GatewayHealthResponse",
        ("GET", "/agentcc/gateways/{id}/config/"): "GatewayConfigResponse",
        ("POST", "/agentcc/gateways/{id}/reload/"): "GatewayMutationResponse",
        ("POST", "/agentcc/gateways/{id}/update-config/"): ("GatewayMutationResponse"),
        ("GET", "/agentcc/gateways/{id}/mcp-tools/"): ("AgentccListResultResponse"),
        ("GET", "/agentcc/gateways/{id}/mcp-status/"): ("GatewayMCPStatusResponse"),
        ("POST", "/agentcc/gateways/{id}/update-mcp-server/"): (
            "GatewayMCPServerUpdateResponse"
        ),
        ("POST", "/agentcc/gateways/{id}/update-alert-channel/"): (
            "GatewayMutationResponse"
        ),
        ("POST", "/agentcc/gateways/{id}/test-alert-channel/"): (
            "GatewayAlertChannelTestResponse"
        ),
        ("GET", "/agentcc/guardrail-configs/pii-entities/"): ("PIIEntitiesResponse"),
        ("GET", "/agentcc/guardrail-configs/topics/"): "TopicCategoriesResponse",
        ("POST", "/agentcc/guardrail-configs/validate-cel/"): ("ValidateCELResponse"),
        ("GET", "/agentcc/api-keys/bulk/"): "APIKeyBulkResponse",
        ("GET", "/agentcc/org-configs/bulk/"): "OrgConfigBulkResponse",
        ("GET", "/agentcc/spend-summary/"): "SpendSummaryResponse",
        ("POST", "/agentcc/webhook/logs/"): "WebhookIngestResponse",
        ("POST", "/agentcc/webhook/shadow-results/"): "WebhookIngestResponse",
    }

    for (method, path), definition_name in expected.items():
        assert _response_ref(_operation(path, method)) == definition_name


def test_gateway_webhook_endpoints_declare_their_error_statuses():
    for path in ("/agentcc/webhook/logs/", "/agentcc/webhook/shadow-results/"):
        operation = _operation(path, "POST")
        for status_code in ("400", "401", "500", "503"):
            assert _response_ref(operation, status_code) == "AgentccErrorResponse"


def test_agentcc_guardrail_policy_generated_routes_have_contracts():
    expected_bodies = {
        ("POST", "/agentcc/guardrail-policies/"): "AgentccGuardrailPolicy",
        ("POST", "/agentcc/guardrail-policies/sync/"): "AgentccGuardrailPolicy",
        ("PUT", "/agentcc/guardrail-policies/{id}/"): "AgentccGuardrailPolicy",
        ("PATCH", "/agentcc/guardrail-policies/{id}/"): "AgentccGuardrailPolicy",
        ("POST", "/agentcc/guardrail-policies/{id}/apply/"): ("AgentccGuardrailPolicy"),
    }
    expected_responses = {
        ("POST", "/agentcc/guardrail-policies/"): "AgentccGuardrailPolicy",
        ("POST", "/agentcc/guardrail-policies/sync/"): "AgentccGuardrailPolicy",
        ("GET", "/agentcc/guardrail-policies/{id}/"): "AgentccGuardrailPolicy",
        ("PUT", "/agentcc/guardrail-policies/{id}/"): "AgentccGuardrailPolicy",
        ("PATCH", "/agentcc/guardrail-policies/{id}/"): "AgentccGuardrailPolicy",
        ("POST", "/agentcc/guardrail-policies/{id}/apply/"): ("AgentccGuardrailPolicy"),
    }

    for (method, path), definition_name in expected_bodies.items():
        assert _body_ref(_operation(path, method)) == definition_name
    for (method, path), definition_name in expected_responses.items():
        assert _success_response_ref(_operation(path, method)) == definition_name
