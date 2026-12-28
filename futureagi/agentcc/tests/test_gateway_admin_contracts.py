import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from agentcc.contracts.gateway_admin import (
    CreateKeyRequest,
    UpdateKeyRequest,
)
from agentcc.contracts.gateway_admin import (
    OrgConfig as GatewayOrgConfig,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.provider_credential import (
    changes_destination,
    holds_saved_credentials,
)
from agentcc.services.config_push import (
    _assemble_providers,
    _build_payload,
    push_all_org_configs,
)
from agentcc.views.gateway import _prepare_vertex_provider_config
from integrations.services.credentials import CredentialManager

ORG_CONFIG_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures/gateway_org_config.full.json"
)


def test_vertex_provider_paste_builds_trusted_endpoint_and_contract():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    raw = json.dumps(
        {
            "type": "service_account",
            "project_id": "demo-project",
            "client_email": "agent@demo-project.iam.gserviceaccount.com",
            "private_key": private_key,
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )
    prepared = _prepare_vertex_provider_config(
        {
            "gcp_project": "demo-project",
            "gcp_location": "us-central1",
            "service_account_json": raw,
            "base_url": "https://attacker.example",
            "api_key": "should-not-be-used",
            "models": ["gemini-3.7-flash"],
        }
    )
    assert prepared["base_url"] == (
        "https://us-central1-aiplatform.googleapis.com/v1beta1/"
        "projects/demo-project/locations/us-central1"
    )
    assert prepared["api_format"] == "gemini"
    assert "api_key" not in prepared
    assert (
        GatewayOrgConfig.model_validate({"providers": {"vertex": prepared}})
        .providers["vertex"]
        .service_account_json
    )

    with pytest.raises(ValueError, match="service-account"):
        _prepare_vertex_provider_config(
            {
                "gcp_project": "demo-project",
                "gcp_location": "us-central1",
                "service_account_json": raw.replace(
                    "https://oauth2.googleapis.com/token",
                    "https://attacker.example/token",
                ),
            }
        )


@pytest.mark.parametrize(
    ("location", "expected_base_url"),
    [
        (
            "eu",
            "https://aiplatform.eu.rep.googleapis.com/v1beta1/"
            "projects/demo-project/locations/eu",
        ),
        (
            "us",
            "https://aiplatform.us.rep.googleapis.com/v1beta1/"
            "projects/demo-project/locations/us",
        ),
        (
            "global",
            "https://aiplatform.googleapis.com/v1beta1/"
            "projects/demo-project/locations/global",
        ),
        (
            "europe-west3",
            "https://europe-west3-aiplatform.googleapis.com/v1beta1/"
            "projects/demo-project/locations/europe-west3",
        ),
    ],
)
def test_vertex_provider_base_url_follows_location(location, expected_base_url):
    prepared = _prepare_vertex_provider_config(
        {"gcp_project": "demo-project", "gcp_location": location},
    )

    assert prepared["base_url"] == expected_base_url
    assert prepared["api_format"] == "gemini"
    assert "gcp_location" not in prepared


def test_shared_org_config_fixture_validates_against_generated_python_contract():
    payload = json.loads(ORG_CONFIG_FIXTURE.read_text())

    contract = GatewayOrgConfig.model_validate(payload)
    dumped = contract.model_dump(by_alias=True, exclude_none=True)

    assert dumped["providers"]["openai"]["api_key"] == "sk-test-openai"
    assert dumped["routing"]["strategy"] == "weighted"
    assert dumped["budgets"]["teams"]["engineering"]["action"] == "warn"


def test_gateway_org_config_accepts_camel_case_input_and_dumps_snake_case():
    contract = GatewayOrgConfig.model_validate(
        {
            "providers": {
                "bedrock": {
                    "apiFormat": "bedrock",
                    "baseURL": "https://bedrock-runtime.us-east-1.amazonaws.com",
                    "timeout": 60,
                    "awsAccessKeyID": "ak",
                    "awsSecretAccessKey": "sk",
                    "awsRegion": "us-east-1",
                }
            },
            "routing": {
                "modelFallbacks": {"gpt-4o": ["claude-haiku-4-5"]},
                "circuitBreaker": {"enabled": False},
                "failover": {"enabled": True, "onStatusCodes": [429, 500]},
                "retry": {"enabled": False, "onStatusCodes": [429]},
            },
            "cache": {"enabled": True, "defaultTTL": 60, "maxEntries": 25},
        }
    )

    dumped = contract.model_dump(by_alias=True, exclude_none=True)

    assert dumped["providers"]["bedrock"]["api_format"] == "bedrock"
    assert dumped["providers"]["bedrock"]["base_url"].startswith("https://bedrock")
    assert dumped["providers"]["bedrock"]["aws_access_key_id"] == "ak"
    assert dumped["routing"]["model_fallbacks"] == {"gpt-4o": ["claude-haiku-4-5"]}
    assert dumped["routing"]["circuit_breaker"] == {"enabled": False}
    assert dumped["routing"]["failover"]["on_status_codes"] == [429, 500]
    assert dumped["routing"]["retry"]["on_status_codes"] == [429]
    assert dumped["cache"]["default_ttl"] == 60
    assert dumped["cache"]["max_entries"] == 25


def test_gateway_provider_contract_preserves_empty_api_path_prefix():
    contract = GatewayOrgConfig.model_validate(
        {"providers": {"perplexity": {"api_path_prefix": ""}}}
    )

    assert (
        contract.model_dump(by_alias=True, exclude_none=True)["providers"][
            "perplexity"
        ]["api_path_prefix"]
        == ""
    )


def test_gateway_org_config_accepts_duplicate_saved_aliases():
    contract = GatewayOrgConfig.model_validate(
        {
            "routing": {
                "model_fallbacks": {"gpt-5.2": ["claude-haiku-4-5"]},
                "modelFallbacks": {"gpt-4o": ["claude-haiku-4-5"]},
                "circuit_breaker": {"enabled": False},
                "circuitBreaker": {"enabled": True},
                "failover": {
                    "enabled": True,
                    "on_status_codes": [429, 500, 502, 503, 504, 401],
                    "onStatusCodes": [401],
                },
                "retry": {
                    "enabled": False,
                    "on_status_codes": [429, 500, 502, 503, 401],
                    "onStatusCodes": [500],
                },
            },
        }
    )

    dumped = contract.model_dump(by_alias=True, exclude_none=True)

    assert dumped["routing"]["model_fallbacks"] == {"gpt-5.2": ["claude-haiku-4-5"]}
    assert dumped["routing"]["circuit_breaker"] == {"enabled": False}
    assert dumped["routing"]["failover"]["on_status_codes"] == [
        429,
        500,
        502,
        503,
        504,
        401,
    ]
    assert dumped["routing"]["retry"]["on_status_codes"] == [429, 500, 502, 503, 401]
    assert "modelFallbacks" not in dumped["routing"]
    assert "circuitBreaker" not in dumped["routing"]
    assert "onStatusCodes" not in dumped["routing"]["failover"]
    assert "onStatusCodes" not in dumped["routing"]["retry"]


@patch("agentcc.services.config_push._assemble_providers")
def test_build_payload_emits_gateway_org_config_contract(mock_assemble_providers):
    mock_assemble_providers.return_value = {
        "openai": {
            "api_key": "sk-test-openai",
            "api_format": "openai",
            "models": ["gpt-4o-mini"],
            "timeout": 17,
            "enabled": True,
        }
    }
    config = AgentccOrgConfig(
        routing={
            "strategy": "weighted",
            "fallbackEnabled": True,
            "failover": {"enabled": True, "onStatusCodes": [429, 500]},
            "retry": {"enabled": False, "onStatusCodes": [429]},
            "circuitBreaker": {"enabled": False},
            "modelFallbacks": {"gpt-4o": ["gpt-4o-mini"]},
        },
        budgets={
            "enabled": True,
            "org_limit": {"limit": 100, "period": "monthly", "onExceed": "block"},
            "teams": {"engineering": {"limit": 50, "actionMode": "warn"}},
        },
        cache={"enabled": True, "backend": "memory", "defaultTTL": "60s"},
        model_map={"fast": "gpt-4o-mini"},
    )

    payload = _build_payload("org-123", config)
    contract = GatewayOrgConfig.model_validate(payload)

    assert payload["providers"]["openai"]["timeout"] == 17
    assert contract.routing.strategy == "weighted"
    assert contract.routing.failover.on_status_codes == [429, 500]
    assert contract.routing.retry.on_status_codes == [429]
    assert contract.routing.circuit_breaker.enabled is False
    assert contract.routing.model_fallbacks == {"gpt-4o": ["gpt-4o-mini"]}
    assert contract.cache.default_ttl == 60
    assert contract.budgets.org_limit == 100
    assert contract.budgets.hard_limit is True
    assert contract.budgets.teams["engineering"].hard is False


@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_maps_legacy_aws_credentials_to_gateway_contract(
    mock_manager,
    mock_decrypt,
):
    mock_decrypt.return_value = {
        "access_key": "ak",
        "secret_key": "sk",
        "region": "us-east-1",
    }
    mock_manager.filter.return_value = [
        SimpleNamespace(
            provider_name="bedrock",
            encrypted_credentials=b"encrypted",
            extra_config={
                "weight": 2,
                "api_path_prefix": "",
                "ignored": "not-supported",
            },
            base_url="https://bedrock-runtime.us-east-1.amazonaws.com",
            api_format="bedrock",
            models_list=["anthropic.claude-3-5-sonnet-20241022-v2:0"],
            default_timeout_seconds=60,
            max_concurrent=10,
            conn_pool_size=20,
        )
    ]

    providers = _assemble_providers("org-123")

    assert providers["bedrock"]["timeout"] == 60
    assert providers["bedrock"]["aws_access_key_id"] == "ak"
    assert providers["bedrock"]["aws_secret_access_key"] == "sk"
    assert providers["bedrock"]["aws_region"] == "us-east-1"
    assert providers["bedrock"]["weight"] == 2
    assert providers["bedrock"]["api_path_prefix"] == ""
    assert "access_key" not in providers["bedrock"]
    assert "ignored" not in providers["bedrock"]


@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_falls_back_to_an_extra_config_secret(
    mock_manager,
    mock_decrypt,
):
    # A row saved before secrets were refused in extra_config keeps working:
    # a field the encrypted credentials lack is taken from there, under the
    # first spelling the contract reads.
    mock_decrypt.return_value = {}
    mock_manager.filter.return_value = [
        SimpleNamespace(
            provider_name="custom",
            encrypted_credentials=b"encrypted",
            extra_config={
                "apiKey": "synthetic-camel-key",
                "api_key": "synthetic-snake-key",
                "awsAccessKeyID": "synthetic-access-key",
                "api_path_prefix": "/openai/v1",
                "weight": 2,
            },
            base_url="https://api.provider.example",
            api_format="openai",
            models_list=["custom-model"],
            default_timeout_seconds=30,
            max_concurrent=10,
            conn_pool_size=20,
        )
    ]

    pushed = _assemble_providers("org-123")["custom"]

    assert pushed["api_key"] == "synthetic-snake-key"
    assert pushed["aws_access_key_id"] == "synthetic-access-key"
    assert pushed["api_path_prefix"] == "/openai/v1"
    assert pushed["weight"] == 2
    assert "apiKey" not in pushed and "awsAccessKeyID" not in pushed


@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_prefers_the_encrypted_credentials(
    mock_manager,
    mock_decrypt,
):
    mock_decrypt.return_value = {
        "api_key": "synthetic-encrypted-key",
        "aws_secret_access_key": "synthetic-encrypted-secret",
    }
    mock_manager.filter.return_value = [
        SimpleNamespace(
            provider_name="custom",
            encrypted_credentials=b"encrypted",
            extra_config={
                "apiKey": "synthetic-legacy-key",
                "api_key": "synthetic-legacy-snake-key",
                "awsSecretAccessKey": "synthetic-legacy-secret",
                "awsAccessKeyId": "synthetic-legacy-access-key",
            },
            base_url="https://api.provider.example",
            api_format="openai",
            models_list=["custom-model"],
            default_timeout_seconds=30,
            max_concurrent=10,
            conn_pool_size=20,
        )
    ]

    pushed = _assemble_providers("org-123")["custom"]

    assert pushed["api_key"] == "synthetic-encrypted-key"
    assert pushed["aws_secret_access_key"] == "synthetic-encrypted-secret"
    # Only the field the encrypted credentials lack falls back.
    assert pushed["aws_access_key_id"] == "synthetic-legacy-access-key"
    assert "synthetic-legacy-key" not in json.dumps(pushed)
    assert "synthetic-legacy-secret" not in json.dumps(pushed)


def test_a_row_with_an_extra_config_secret_still_needs_a_key_to_move():
    # The fallback is safe only because such a row counts as holding a key,
    # so a move without a new one is refused (route tests:
    # test_provider_credential_api.py TestSecretsOutsideTheEncryptedCredentials).
    row = SimpleNamespace(
        base_url="https://api.provider.example",
        api_format="openai",
        extra_config={"apiKey": "synthetic-legacy-key"},
        encrypted_credentials=CredentialManager.encrypt({}),
    )

    assert holds_saved_credentials(row)
    assert changes_destination(row, {"base_url": "https://elsewhere.example"})


@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_passes_encrypted_vertex_key_to_gateway_contract(
    mock_manager, mock_decrypt
):
    mock_decrypt.return_value = {"service_account_json": '{"type":"service_account"}'}
    mock_manager.filter.return_value = [
        SimpleNamespace(
            provider_name="vertex",
            encrypted_credentials=b"encrypted",
            extra_config={},
            base_url=(
                "https://us-central1-aiplatform.googleapis.com/v1beta1/"
                "projects/demo-project/locations/us-central1"
            ),
            api_format="gemini",
            models_list=["gemini-3.7-flash"],
            default_timeout_seconds=60,
            max_concurrent=10,
            conn_pool_size=20,
        )
    ]

    providers = _assemble_providers("org-123")
    assert providers["vertex"]["service_account_json"] == '{"type":"service_account"}'
    assert providers["vertex"]["models"] == ["gemini-3.7-flash"]


@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_skips_unsupported_credential_provider(
    mock_manager,
    mock_decrypt,
):
    mock_decrypt.side_effect = [
        {"api_secret": "secret"},
        {"api_key": "sk-test"},
    ]
    mock_manager.filter.return_value = [
        SimpleNamespace(
            provider_name="custom",
            encrypted_credentials=b"encrypted",
            extra_config={},
            base_url="https://example.com",
            api_format="openai",
            models_list=["custom-model"],
            default_timeout_seconds=30,
            max_concurrent=10,
            conn_pool_size=20,
        ),
        SimpleNamespace(
            provider_name="openai",
            encrypted_credentials=b"encrypted-openai",
            extra_config={},
            base_url="https://api.openai.com",
            api_format="openai",
            models_list=["gpt-4o"],
            default_timeout_seconds=30,
            max_concurrent=10,
            conn_pool_size=20,
        ),
    ]

    providers = _assemble_providers("org-123")

    assert "custom" not in providers
    assert providers["openai"]["api_key"] == "sk-test"


@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_still_sends_a_row_holding_google_project_and_location(
    mock_manager,
    mock_decrypt,
):
    # Older Vertex rows hold the project and location beside the key: those are
    # settings, not secrets, so the row is still sent without them.
    mock_decrypt.side_effect = [
        {
            "service_account_json": '{"type":"service_account"}',
            "gcp_project": "synthetic-project",
            "gcp_location": "us-central1",
            "project_id": "synthetic-project",
            "location": "us-central1",
        },
    ]
    mock_manager.filter.return_value = [
        SimpleNamespace(
            provider_name="vertex",
            encrypted_credentials=b"encrypted",
            extra_config={},
            base_url=(
                "https://us-central1-aiplatform.googleapis.com/v1beta1/"
                "projects/demo-project/locations/us-central1"
            ),
            api_format="gemini",
            models_list=["gemini-3.7-flash"],
            default_timeout_seconds=60,
            max_concurrent=10,
            conn_pool_size=20,
        ),
    ]

    providers = _assemble_providers("org-123")

    assert providers["vertex"]["service_account_json"] == '{"type":"service_account"}'
    for name in ("gcp_project", "gcp_location", "project_id", "location"):
        assert name not in providers["vertex"]


def _provider_row(name, extra_config=None):
    return SimpleNamespace(
        provider_name=name,
        encrypted_credentials=b"encrypted",
        extra_config=extra_config or {},
        base_url="https://api.provider.example",
        api_format="openai",
        models_list=["custom-model"],
        default_timeout_seconds=30,
        max_concurrent=10,
        conn_pool_size=20,
    )


@pytest.mark.parametrize(
    "setting",
    [{"api_path_prefix": "/elsewhere"}, {"weight": "heavy"}, {"base_url": "x"}],
)
@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_ignores_a_credentials_setting_and_still_pushes_the_row(
    mock_manager, mock_decrypt, setting
):
    # A setting in the encrypted credentials would override the row's own,
    # out of sight of every read and of the move check; a wrong-typed one
    # would fail the whole push. It is ignored, with a log line naming the
    # field only, and the row is still pushed with its own settings.
    mock_decrypt.side_effect = [
        {"api_key": "synthetic-key-0018", **setting},
        {"api_key": "synthetic-key-0019"},
    ]
    mock_manager.filter.return_value = [
        _provider_row("custom", {"api_path_prefix": "/v1"}),
        _provider_row("openai"),
    ]

    with patch("agentcc.services.config_push.logger") as logger:
        providers = _assemble_providers("org-123")

    assert set(providers) == {"custom", "openai"}
    assert providers["custom"]["api_key"] == "synthetic-key-0018"
    assert providers["custom"]["base_url"] == "https://api.provider.example"
    assert providers["custom"]["api_path_prefix"] == "/v1"
    assert "weight" not in providers["custom"]
    events = {call.args[0]: call.kwargs for call in logger.warning.call_args_list}
    assert events["provider_credential_fields_ignored"] == {
        "provider": "custom",
        "fields": list(setting),
    }
    assert "synthetic-key-0018" not in str(logger.mock_calls)


@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_leaves_out_a_provider_the_contract_refuses(
    mock_manager, mock_decrypt
):
    # Saved before credential types were checked; the contract's error
    # repeats the value. Only the provider and field names are logged.
    mock_decrypt.side_effect = [
        {"api_key": {"value": "synthetic-key-0020"}},
        {"api_key": "synthetic-key-0021"},
    ]
    mock_manager.filter.return_value = [
        _provider_row("legacy"),
        _provider_row("openai"),
    ]

    with patch("agentcc.services.config_push.logger") as logger:
        providers = _assemble_providers("org-123")

    assert set(providers) == {"openai"}
    assert "synthetic-key-0020" not in str(logger.mock_calls)
    events = {call.args[0]: call.kwargs for call in logger.warning.call_args_list}
    assert events["provider_config_refused"]["provider"] == "legacy"
    assert events["provider_config_refused"]["fields"] == ["api_key"]


@pytest.mark.parametrize("weight", ["NaN", "inf", "-inf", "1e999", float("nan")])
@patch("integrations.services.credentials.CredentialManager.decrypt")
@patch(
    "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects"
)
def test_assemble_providers_leaves_out_a_number_that_is_not_finite(
    mock_manager, mock_decrypt, weight
):
    # A row saved before such values were refused. JSON has no inf or nan,
    # so the weight is left out and the gateway's default applies.
    mock_decrypt.return_value = {"api_key": "synthetic-key-0022"}
    mock_manager.filter.return_value = [
        _provider_row("custom", {"weight": weight, "api_path_prefix": "/v1"})
    ]

    providers = _assemble_providers("org-123")

    assert "weight" not in providers["custom"]
    assert providers["custom"]["api_path_prefix"] == "/v1"
    json.dumps(providers, allow_nan=False)


@patch("agentcc.services.config_push._build_payload")
@patch("agentcc.services.config_push.get_gateway_client")
@patch("agentcc.services.config_push.AgentccOrgConfig")
def test_push_all_org_configs_continues_after_payload_error(
    mock_org_config,
    mock_get_gateway_client,
    mock_build_payload,
):
    bad_cfg = SimpleNamespace(organization_id="bad-org")
    good_cfg = SimpleNamespace(organization_id="good-org")
    mock_org_config.no_workspace_objects.filter.return_value.select_related.return_value = [
        bad_cfg,
        good_cfg,
    ]
    mock_build_payload.side_effect = [ValueError("bad provider"), {"cache": {}}]
    client = Mock()
    mock_get_gateway_client.return_value = client

    push_all_org_configs()

    client.set_org_config.assert_called_once_with("good-org", {"cache": {}})


@patch("agentcc.services.config_push.logger")
@patch("agentcc.services.config_push._build_payload", return_value={"cache": {}})
@patch("agentcc.services.config_push.get_gateway_client")
@patch("agentcc.services.config_push.AgentccOrgConfig")
def test_push_all_org_configs_does_not_count_a_dropped_push_as_success(
    mock_org_config, mock_get_gateway_client, mock_build_payload, mock_logger
):
    mock_org_config.no_workspace_objects.filter.return_value.select_related.return_value = [
        SimpleNamespace(organization_id="kept-org", version=1),
        SimpleNamespace(organization_id="applied-org", version=2),
    ]
    mock_get_gateway_client.return_value.set_org_config.side_effect = [
        {"status": "ok", "applied": False},
        {"status": "ok", "applied": True},
    ]

    push_all_org_configs()

    mock_logger.info.assert_called_with("config_push_all_complete", success=1, failed=1)


def test_key_admin_requests_are_typed_at_backend_boundary():
    create = CreateKeyRequest(
        name="Production key",
        owner="platform",
        models=["gpt-4o"],
        providers=["openai"],
        metadata={"purpose": "gateway-startup"},
    )
    update = UpdateKeyRequest(metadata={"enabled": "true"})

    assert (
        create.model_dump(exclude_none=True)["metadata"]["purpose"] == "gateway-startup"
    )
    assert update.model_dump(exclude_none=True) == {"metadata": {"enabled": "true"}}


def test_rate_limit_multi_scope_contract_accepts_new_fields_and_rejects_negatives():
    contract = GatewayOrgConfig.model_validate(
        {
            "rate_limiting": {
                "enabled": True,
                "globalRPM": 1000,
                "globalTPM": 250000,
                "globalRPS": 50,
                "globalMaxConcurrent": 40,
                "defaultOutputTokens": 4096,
                "defaults": {
                    "team": {"rpm": 400, "tpm": 100000, "rps": 20, "maxConcurrent": 15},
                    "key": {"rps": 10, "max_concurrent": 5},
                    "user": {"rpm": 30},
                    "model": {"tpm": 80000},
                    "provider": {"rpm": 500, "rps": 25, "max_concurrent": 20},
                },
                "teams": {"eng": {"rpm": 600, "max_concurrent": 25}},
                "keys": {"gk_vip": {"rpm": 300, "tpm": 60000}},
                "users": {"u_1": {"rpm": 10}},
                "models": {"gpt-5": {"tpm": 40000}},
                "providers": {"openai": {"rpm": 300, "rps": 10, "max_concurrent": 12}},
            }
        }
    )

    dumped = contract.model_dump(by_alias=True, exclude_none=True)["rate_limiting"]
    assert dumped["global_rps"] == 50
    assert dumped["global_max_concurrent"] == 40
    assert dumped["default_output_tokens"] == 4096
    assert dumped["defaults"]["team"]["max_concurrent"] == 15
    assert dumped["teams"]["eng"]["rpm"] == 600
    assert dumped["providers"]["openai"]["rps"] == 10

    with pytest.raises(ValueError):
        GatewayOrgConfig.model_validate({"rate_limiting": {"global_rps": -1}})
    with pytest.raises(ValueError):
        GatewayOrgConfig.model_validate(
            {"rate_limiting": {"teams": {"eng": {"max_concurrent": -1}}}}
        )
    with pytest.raises(ValueError):
        GatewayOrgConfig.model_validate(
            {"rate_limiting": {"providers": {"openai": {"tpm": -5}}}}
        )
