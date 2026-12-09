"""A push replaces the org's whole config at the gateway, so a provider the push
cannot assemble would be dropped there (the org's own key gone, routing free to
fall back to a platform credential). The push therefore refuses to send a
partial provider set: it returns False, sends nothing, and names the skipped
provider by label and a reason code, never a value. Synthetic data only.
"""

from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services import config_push
from integrations.services.credentials import CredentialManager

CREDENTIALS = "/agentcc/provider-credentials/"
GOOD_KEY = "sk-ffc-0123456789abcdef"
CANARY = "sk-ffc-canary-value-never-logged"


@pytest.fixture
def client():
    mock = MagicMock()
    with patch("agentcc.services.config_push.get_gateway_client", return_value=mock):
        yield mock


def _row(organization, credentials, name):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name=name,
        display_name=name.title(),
        encrypted_credentials=(
            credentials
            if isinstance(credentials, bytes)
            else CredentialManager.encrypt(credentials)
        ),
        api_format="openai",
        models_list=["gpt-4o"],
    )


def _config(organization):
    config = AgentccOrgConfig(organization=organization, version=1, is_active=True)
    config.disable_auto_workspace_assignment = True
    config.save(force_insert=True)
    return config


def _nothing_sent(client):
    assert not client.set_org_config.called
    assert not client._request.called


@pytest.mark.integration
def test_push_with_every_provider_assembled_still_sends(organization, client):
    _row(organization, {"api_key": GOOD_KEY}, "openai")
    _row(organization, {"api_key": GOOD_KEY}, "groq")

    assert config_push.push_org_config(str(organization.id), _config(organization))

    providers = client.set_org_config.call_args[0][1]["providers"]
    assert set(providers) == {"openai", "groq"}


@pytest.mark.integration
def test_push_refuses_to_send_when_a_provider_has_a_key_the_contract_rejects(
    organization, client
):
    _row(organization, {"api_key": GOOD_KEY}, "openai")
    _row(organization, {"api_key": CANARY, "organization": "org-ffc"}, "groq")

    pushed = config_push.push_org_config(str(organization.id), _config(organization))

    assert pushed is False
    _nothing_sent(client)


@pytest.mark.integration
def test_push_refuses_to_send_when_a_stored_credential_cannot_be_decrypted(
    organization, client
):
    _row(organization, {"api_key": GOOD_KEY}, "openai")
    _row(organization, b"not-a-fernet-token", "groq")

    pushed = config_push.push_org_config(str(organization.id), _config(organization))

    assert pushed is False
    _nothing_sent(client)


@pytest.mark.integration
def test_the_refusal_names_the_provider_and_a_reason_code_and_no_value(
    organization, client
):
    _row(organization, {"api_key": GOOD_KEY}, "openai")
    _row(organization, {"api_key": CANARY, "organization": "org-ffc"}, "groq")

    with capture_logs() as records:
        config_push.push_org_config(str(organization.id), _config(organization))

    refusals = [r for r in records if r.get("event") == "config_push_refused"]
    assert len(refusals) == 1, records
    assert refusals[0]["providers"] == ["groq"]
    assert refusals[0]["reasons"] == ["unsupported_credential_fields"]
    assert CANARY not in repr(records)
    assert "org-ffc" not in repr(records)


@pytest.mark.integration
def test_the_bulk_resync_sends_nothing_for_an_org_with_a_skipped_provider(
    organization, client
):
    _row(organization, {"api_key": GOOD_KEY}, "openai")
    _row(organization, {"api_key": CANARY, "organization": "org-ffc"}, "groq")
    _config(organization)

    config_push.push_all_org_configs()

    _nothing_sent(client)


@pytest.mark.integration
def test_rotate_reports_a_failed_sync_when_another_provider_cannot_be_pushed(
    organization, auth_client, client
):
    good = _row(organization, {"api_key": GOOD_KEY}, "openai")
    _row(organization, {"api_key": CANARY, "organization": "org-ffc"}, "groq")

    response = auth_client.post(
        f"{CREDENTIALS}{good.id}/rotate/",
        {"credentials": {"api_key": "sk-ffc-rotated-test"}},
        format="json",
    )

    assert response.status_code == 200, response.content
    body = response.json()
    result = body.get("result", body)
    assert result["gateway_synced"] is False, response.content
    assert result["gateway_warning"], response.content
    _nothing_sent(client)
