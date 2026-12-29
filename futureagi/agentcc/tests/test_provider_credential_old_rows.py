"""Provider rows saved by the earlier code, through the UI's own reads and saves.

Each row is seeded the way the save paths before the destination-key check
stored it: encrypted credentials, base_url, api_format and extra_config. It
then goes through what the UI does with it: the credential reads, the gateway
config read the edit dialog opens from, a read sent back unchanged through
PATCH and PUT, the dialog's Save through update-provider (the body built as
AddProviderDialog's handleSave builds it for an edit that changes nothing and
types no key), and the dialog's model listing with the saved key.

Where a step does not leave the row and its config push as they were, the
test pins what it does instead, so any change to that is seen.
"""

import re
from unittest.mock import MagicMock, patch

import pytest
import requests as http_requests

from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.serializers.provider_credential import (
    DEFAULT_API_PATH_PREFIX,
    MASKED_PLACEHOLDER,
    holds_saved_credentials,
    normalized_api_path_prefix,
)
from agentcc.services.config_push import (
    _assemble_providers,
    clear_last_bulk_sync,
    remember_last_bulk_sync,
)
from agentcc.services.provider_key_hint import public_key_hint, strip_key_hint
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.integration, pytest.mark.api]

CREDENTIALS_URL = "/agentcc/provider-credentials/"
FETCH_MODELS_URL = "/agentcc/provider-credentials/fetch_models/"
CONFIG_URL = "/agentcc/gateways/default/config/"
UPDATE_PROVIDER_URL = "/agentcc/gateways/default/update-provider/"

SAVED_KEY = "sk-synthetic-saved-0001"
LEGACY_KEY = "sk-synthetic-legacy-0003"
AWS_ACCESS_KEY_ID = "synthetic-access-key-0001"
AWS_SECRET = "synthetic-aws-secret-0001"
SERVICE_ACCOUNT_EMAIL = "synthetic@demo-project.iam.gserviceaccount.com"
SERVICE_ACCOUNT_PRIVATE_KEY = "synthetic-not-a-key"
SERVICE_ACCOUNT = (
    '{"type":"service_account","project_id":"demo-project",'
    f'"client_email":"{SERVICE_ACCOUNT_EMAIL}",'
    f'"private_key":"{SERVICE_ACCOUNT_PRIVATE_KEY}",'
    '"token_uri":"https://oauth2.googleapis.com/token"}'
)
VERTEX_URL = (
    "https://europe-west4-aiplatform.googleapis.com/v1beta1"
    "/projects/demo-project/locations/europe-west4"
)
DECIDER_URL = "https://decider.example.com"
MODELS = ["model-a", "model-b"]

# Each row as the earlier save paths stored it, with what a credential read
# shows of it ("shown_*"), the prefix the gateway config read reports for it,
# and the secret values no read may carry.
ROWS = {
    # A plain OpenAI row: create stored base_url "" when none was sent.
    "openai": {
        "provider_name": "openai",
        "credentials": {"api_key": SAVED_KEY},
        "base_url": "",
        "api_format": "openai",
        "extra_config": {},
        "shown_credentials": {"api_key": MASKED_PLACEHOLDER},
        "shown_extra_config": {},
        "shown_prefix": "/v1",
        "secrets": [SAVED_KEY],
    },
    # Saved for a region other than the dialog's initial one.
    "bedrock": {
        "provider_name": "bedrock",
        "credentials": {
            "aws_access_key_id": AWS_ACCESS_KEY_ID,
            "aws_secret_access_key": AWS_SECRET,
            "aws_region": "eu-west-1",
        },
        "base_url": "https://bedrock-runtime.eu-west-1.amazonaws.com",
        "api_format": "bedrock",
        "extra_config": {},
        "shown_credentials": {
            "aws_access_key_id": MASKED_PLACEHOLDER,
            "aws_secret_access_key": MASKED_PLACEHOLDER,
            "aws_region": "eu-west-1",
        },
        "shown_extra_config": {},
        "shown_prefix": "/v1",
        "secrets": [AWS_ACCESS_KEY_ID, AWS_SECRET],
    },
    # Project and location live in the base URL update-provider builds.
    "vertex": {
        "provider_name": "vertex",
        "credentials": {"service_account_json": SERVICE_ACCOUNT},
        "base_url": VERTEX_URL,
        "api_format": "gemini",
        "extra_config": {},
        "shown_credentials": {"service_account_json": MASKED_PLACEHOLDER},
        "shown_extra_config": {},
        "shown_prefix": "/v1",
        "secrets": [SERVICE_ACCOUNT_EMAIL, SERVICE_ACCOUNT_PRIVATE_KEY],
    },
    # A keyless Generic System One endpoint saved with an empty key.
    "keyless_system_one": {
        "provider_name": "custom-systemone",
        "credentials": {"api_key": ""},
        "base_url": DECIDER_URL,
        "api_format": "systemone",
        "extra_config": {},
        "shown_credentials": {"api_key": ""},
        "shown_extra_config": {},
        "shown_prefix": "/v1",
        "secrets": [],
    },
    # update-provider took "apiKey" as plain config before spellings were
    # folded: the keyless endpoint rules let it save with no encrypted key,
    # and the push reads the key from extra_config.
    "legacy_extra_config_secret": {
        "provider_name": "custom-systemone",
        "credentials": {},
        "base_url": DECIDER_URL,
        "api_format": "systemone",
        "extra_config": {"apiKey": LEGACY_KEY},
        "shown_credentials": {},
        "shown_extra_config": {"apiKey": MASKED_PLACEHOLDER},
        "shown_prefix": "/v1",
        "secrets": [LEGACY_KEY],
    },
    "no_stored_prefix": {
        "provider_name": "custom",
        "credentials": {"api_key": SAVED_KEY},
        "base_url": "https://api.provider.example/v1",
        "api_format": "openai",
        "extra_config": {},
        "shown_credentials": {"api_key": MASKED_PLACEHOLDER},
        "shown_extra_config": {},
        "shown_prefix": "/v1",
        "secrets": [SAVED_KEY],
    },
    "stored_prefix": {
        "provider_name": "custom",
        "credentials": {"api_key": SAVED_KEY},
        "base_url": "https://api.provider.example",
        "api_format": "openai",
        "extra_config": {"api_path_prefix": "/openai/v1"},
        "shown_credentials": {"api_key": MASKED_PLACEHOLDER},
        "shown_extra_config": {"api_path_prefix": "/openai/v1"},
        "shown_prefix": "/openai/v1",
        "secrets": [SAVED_KEY],
    },
    # The prefix stored under the other spelling the gateway contract reads.
    "camel_prefix": {
        "provider_name": "custom",
        "credentials": {"api_key": SAVED_KEY},
        "base_url": "https://api.provider.example",
        "api_format": "openai",
        "extra_config": {"apiPathPrefix": "/openai/v1"},
        "shown_credentials": {"api_key": MASKED_PLACEHOLDER},
        "shown_extra_config": {"apiPathPrefix": "/openai/v1"},
        "shown_prefix": "/openai/v1",
        "secrets": [SAVED_KEY],
    },
    # A System One vendor row with a stated prefix, which the gateway applies
    # to the format. The dialog shows no prefix field for it.
    "system_one_prefix": {
        "provider_name": "typesafe",
        "credentials": {"api_key": SAVED_KEY},
        "base_url": "https://api.typesafe.ai",
        "api_format": "systemone",
        "extra_config": {"api_path_prefix": "/api"},
        "shown_credentials": {"api_key": MASKED_PLACEHOLDER},
        "shown_extra_config": {"api_path_prefix": "/api"},
        "shown_prefix": "/api",
        "secrets": [SAVED_KEY],
    },
    # An anthropic row with a stated prefix, which the gateway ignores for the
    # format: it always calls /v1 (anthropic.go).
    "anthropic_prefix": {
        "provider_name": "anthropic",
        "credentials": {"api_key": SAVED_KEY},
        "base_url": "https://api.anthropic.com",
        "api_format": "anthropic",
        "extra_config": {"api_path_prefix": "/api"},
        "shown_credentials": {"api_key": MASKED_PLACEHOLDER},
        "shown_extra_config": {"api_path_prefix": "/api"},
        "shown_prefix": "/api",
        "secrets": [SAVED_KEY],
    },
}

LEGACY = "legacy_extra_config_secret"


@pytest.fixture(autouse=True)
def dns(provider_dns):
    # No real lookups. Every save here resends the saved base URL, which is
    # not looked up again.
    return provider_dns({})


@pytest.fixture(autouse=True)
def gateway(organization):
    """The gateway client config_push sends to, recording every push."""
    client = MagicMock()
    remember_last_bulk_sync([organization.id])
    try:
        with patch(
            "agentcc.services.config_push.get_gateway_client", return_value=client
        ):
            yield client
    finally:
        clear_last_bulk_sync()


@pytest.fixture(autouse=True)
def health():
    """The gateway config read asks the gateway for its health."""
    client = MagicMock()
    client.health_check.return_value = {"status": "ok"}
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        yield client


def _seed(organization, row, **changes):
    """Store ``row``, with ``changes`` to its credentials or extra_config."""
    seed = {**ROWS[row], **changes}
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name=seed["provider_name"],
        # update-provider stores the provider name when no display name is sent.
        display_name=seed["provider_name"],
        encrypted_credentials=CredentialManager.encrypt(dict(seed["credentials"])),
        base_url=seed["base_url"],
        api_format=seed["api_format"],
        models_list=list(MODELS),
        default_timeout_seconds=60,
        max_concurrent=100,
        conn_pool_size=100,
        extra_config=dict(seed["extra_config"]),
    )


def _saved(cred):
    """The stored row, its credentials decrypted."""
    cred.refresh_from_db()
    return {
        "credentials": CredentialManager.decrypt(bytes(cred.encrypted_credentials)),
        "display_name": cred.display_name,
        "base_url": cred.base_url,
        "api_format": cred.api_format,
        "extra_config": cred.extra_config,
        "models_list": cred.models_list,
        "default_timeout_seconds": cred.default_timeout_seconds,
        "max_concurrent": cred.max_concurrent,
        "conn_pool_size": cred.conn_pool_size,
        "is_active": cred.is_active,
    }


def _push_entry_now(organization, name):
    """The provider entry a config push would send for the row as stored."""
    return _assemble_providers(str(organization.id))[name]


def _pushed(gateway, organization, name):
    """The provider entry of the one config push a save made."""
    assert gateway.set_org_config.call_count == 1
    org_id, payload = gateway.set_org_config.call_args.args
    assert org_id == str(organization.id)
    return payload["providers"][name]


def _listed(client, cred):
    response = client.get(CREDENTIALS_URL)
    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    if isinstance(result, dict) and "results" in result:
        result = result["results"]
    return response, next(item for item in result if item["id"] == str(cred.id))


def _config_entry(client, name):
    """The provider's entry in the gateway config read the dialog opens from."""
    response = client.get(CONFIG_URL)
    assert response.status_code == 200, response.json()
    return response, response.json()["result"]["providers"][name]


# AddProviderDialog's vertexSettingsFromUrl.
_VERTEX_SETTINGS = re.compile(
    r"^https://(?:[a-z0-9-]+-)?aiplatform\.googleapis\.com/v1beta1"
    r"/projects/([^/]+)/locations/([^/]+)/?$"
)


def _dialog_save(name, shown):
    """The body AddProviderDialog's Save posts for an edit that changes nothing.

    ``shown`` is the provider's entry in the gateway config read, which the
    dialog is opened with. No key is typed, so handleSave sends none.
    """
    api_format = shown["api_format"]
    if api_format == "typesafe":  # normalizeApiFormat
        api_format = "systemone"
    config = {
        "base_url": (shown["base_url"] or "").strip(),
        "api_format": api_format,
    }
    if api_format == "openai":  # withApiPathPrefix
        config["api_path_prefix"] = shown["api_path_prefix"]
    elif (
        # keptPathPrefix: any other format's saved prefix goes back as it
        # was, unless it is the default the config read shows for none.
        normalized_api_path_prefix(shown["api_path_prefix"]) != DEFAULT_API_PATH_PREFIX
    ):
        config["api_path_prefix"] = shown["api_path_prefix"]
    if name == "vertex":
        match = _VERTEX_SETTINGS.match(shown["base_url"] or "")
        config["gcp_project"] = match.group(1) if match else ""
        config["gcp_location"] = match.group(2) if match else "us-central1"
    # Bedrock: the region select is filled from the saved base URL, and Save
    # sends a region only when it changed, so an edit that changes nothing
    # sends none.
    if shown["models"]:
        config["models"] = shown["models"]
    timeout = shown["default_timeout"]
    if isinstance(timeout, int) and timeout > 0:  # parseTimeoutSeconds
        config["default_timeout"] = timeout
    if shown["max_concurrent"] is not None:
        config["max_concurrent"] = max(shown["max_concurrent"], 0)
    # No weight: an edit asks for the one the row stores when it is saved.
    config["keep_weight"] = True
    # Nor pool size, which has no input: likewise the one the row stores.
    config["keep_conn_pool_size"] = True
    return {"name": name, "config": config}


def _save_through_the_dialog(client, organization, row, **changes):
    """Seed ``row``, open it the way the dialog does, and press Save."""
    name = ROWS[row]["provider_name"]
    cred = _seed(organization, row, **changes)
    saved_bytes = bytes(cred.encrypted_credentials)
    before = _saved(cred)
    push_before = _push_entry_now(organization, name)
    _, shown = _config_entry(client, name)
    body = _dialog_save(name, shown)
    response = client.post(UPDATE_PROVIDER_URL, body, format="json")
    return cred, saved_bytes, before, push_before, response


# ----------------------------------------------------------------------------
# Reads
# ----------------------------------------------------------------------------


@pytest.mark.parametrize("row", list(ROWS))
def test_credential_reads_mask_the_secrets_and_show_the_settings_as_stored(
    auth_client, organization, row
):
    seed = ROWS[row]
    cred = _seed(organization, row)

    listed_response, listed = _listed(auth_client, cred)
    shown_response = auth_client.get(f"{CREDENTIALS_URL}{cred.id}/")

    assert shown_response.status_code == 200, shown_response.json()
    shown = shown_response.json()["result"]
    for item in (listed, shown):
        assert item["credentials"] == seed["shown_credentials"]
        assert item["extra_config"] == seed["shown_extra_config"]
        assert item["base_url"] == seed["base_url"]
        assert item["api_format"] == seed["api_format"]
        assert item["models_list"] == MODELS
        assert "encrypted_credentials" not in item
    for response in (listed_response, shown_response):
        body = response.content.decode()
        for secret in seed["secrets"]:
            assert secret not in body


@pytest.mark.parametrize("row", list(ROWS))
def test_gateway_config_read_shows_the_saved_destination_and_no_secret(
    auth_client, organization, row
):
    seed = ROWS[row]
    cred = _seed(organization, row)

    response, entry = _config_entry(auth_client, seed["provider_name"])

    has_api_key = holds_saved_credentials(cred)
    expected = {
        "id": str(cred.id),
        "name": seed["provider_name"],
        "display_name": seed["provider_name"],
        "base_url": seed["base_url"],
        "api_format": seed["api_format"],
        "api_path_prefix": seed["shown_prefix"],
        "models": MODELS,
        "is_active": True,
        "default_timeout": 60,
        "max_concurrent": 100,
        "conn_pool_size": 100,
        "has_api_key": has_api_key,
    }
    if has_api_key:
        expected["key_hint"] = public_key_hint(cred)
    assert entry == expected
    body = response.content.decode()
    for secret in seed["secrets"]:
        assert secret not in body


@pytest.mark.parametrize(
    "extra_config",
    [
        {},
        {"weight": None},
        {"weight": 2},
        {"weight": "2.5"},
        {"weight": 2**53 + 1},
        # Weights an older save left that a save now refuses.
        {"weight": "NaN"},
        {"weight": "heavy"},
        {"weight": 10**400},
    ],
)
def test_gateway_config_read_gives_no_weight(auth_client, organization, extra_config):
    # The dialog's Save keeps the stored weight on the server (keep_weight),
    # so the read has no weight to hand it.
    _seed(organization, "no_stored_prefix", extra_config=extra_config)

    _, entry = _config_entry(auth_client, ROWS["no_stored_prefix"]["provider_name"])

    assert "weight" not in entry


def test_generated_gateway_config_provider_contract_omits_weight():
    import re
    from pathlib import Path

    schemas_path = (
        Path(__file__).resolve().parents[3]
        / "frontend"
        / "src"
        / "generated"
        / "api-contracts"
        / "api.schemas.ts"
    )
    schemas_text = schemas_path.read_text(encoding="utf-8")
    match = re.search(
        r"export interface GatewayConfigProviderApi \{([^}]*)\}",
        schemas_text,
    )
    assert match is not None, "GatewayConfigProviderApi interface not found"
    assert re.search(r"^\s*weight\??\s*:", match.group(1), re.MULTILINE) is None


# ----------------------------------------------------------------------------
# A read sent back through PATCH and PUT
# ----------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["patch", "put"])
@pytest.mark.parametrize("row", [row for row in ROWS if row != LEGACY])
def test_a_read_sent_back_unchanged_keeps_the_row_and_its_config_push(
    auth_client, organization, gateway, row, method
):
    seed = ROWS[row]
    cred = _seed(organization, row)
    saved_bytes = bytes(cred.encrypted_credentials)
    before = _saved(cred)
    assert before["credentials"] == seed["credentials"]
    push_before = _push_entry_now(organization, seed["provider_name"])
    url = f"{CREDENTIALS_URL}{cred.id}/"
    shown = auth_client.get(url).json()["result"]

    response = getattr(auth_client, method)(url, shown, format="json")

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    assert _saved(cred) == before
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert cred.last_rotated_at is None
    assert _pushed(gateway, organization, seed["provider_name"]) == push_before


@pytest.mark.parametrize("method", ["patch", "put"])
def test_an_old_row_read_sent_back_with_its_masked_extra_config_key_keeps_it(
    auth_client, organization, gateway, method
):
    # The read shows the key an older save left in extra_config as the
    # placeholder, which means "keep". The save moves it into the encrypted
    # credentials, as update-provider's dialog save does, and the push sends
    # the same key. It is not a rotation.
    name = ROWS[LEGACY]["provider_name"]
    cred = _seed(organization, LEGACY)
    before = _saved(cred)
    push_before = _push_entry_now(organization, name)
    assert push_before["api_key"] == LEGACY_KEY
    url = f"{CREDENTIALS_URL}{cred.id}/"
    shown = auth_client.get(url).json()["result"]
    assert shown["extra_config"] == {"apiKey": MASKED_PLACEHOLDER}

    response = getattr(auth_client, method)(url, shown, format="json")

    assert response.status_code == 200, response.json()
    assert LEGACY_KEY not in response.content.decode()
    assert _saved(cred) == {
        **before,
        "credentials": {"api_key": LEGACY_KEY},
        "extra_config": {},
    }
    assert cred.last_rotated_at is None
    pushed = _pushed(gateway, organization, name)
    assert pushed == push_before
    assert pushed["api_key"] == LEGACY_KEY


def test_a_partial_extra_config_patch_keeps_the_key_the_push_reads(
    auth_client, organization, gateway
):
    # extra_config replaces the saved one whole. An entry it leaves out under
    # a secret name is kept: the key the push read from there moves into the
    # encrypted credentials, so the push still signs in with it.
    name = ROWS[LEGACY]["provider_name"]
    cred = _seed(organization, LEGACY)
    before = _saved(cred)
    push_before = _push_entry_now(organization, name)

    response = auth_client.patch(
        f"{CREDENTIALS_URL}{cred.id}/",
        {"extra_config": {"weight": 2}},
        format="json",
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == {
        **before,
        "credentials": {"api_key": LEGACY_KEY},
        "extra_config": {"weight": 2},
    }
    assert cred.last_rotated_at is None
    pushed = _pushed(gateway, organization, name)
    assert pushed == {**push_before, "weight": 2}
    assert pushed["api_key"] == LEGACY_KEY


def test_a_placeholder_inside_an_extra_config_entry_keeps_the_saved_value(
    auth_client, organization, gateway
):
    # A read masks a secret-named value at any depth. Sent back inside an
    # entry the request edits, it keeps the saved value there; a secret-named
    # entry the request leaves out, which the push never sends, stays too.
    header = "Bearer synthetic-header-0006"
    other = "synthetic-client-secret-0005"
    cred = _seed(
        organization,
        LEGACY,
        extra_config={
            "apiKey": LEGACY_KEY,
            "headers": {"Authorization": header, "X-Team": "a"},
            "clientSecret": other,
        },
    )
    url = f"{CREDENTIALS_URL}{cred.id}/"
    shown = auth_client.get(url).json()["result"]["extra_config"]
    assert shown["headers"] == {"Authorization": MASKED_PLACEHOLDER, "X-Team": "a"}

    response = auth_client.patch(
        url,
        {"extra_config": {"headers": {**shown["headers"], "X-Team": "b"}}},
        format="json",
    )

    assert response.status_code == 200, response.json()
    body = response.content.decode()
    for secret in (LEGACY_KEY, header, other):
        assert secret not in body
    saved = _saved(cred)
    assert saved["extra_config"] == {
        "clientSecret": other,
        "headers": {"Authorization": header, "X-Team": "b"},
    }
    assert saved["credentials"] == {"api_key": LEGACY_KEY}


@pytest.mark.parametrize(
    "extra_config",
    [
        # A secret sent in plain text is still refused.
        {"apiKey": "sk-synthetic-plain-0007"},
        {"headers": {"Authorization": "Bearer synthetic-plain-0007"}},
    ],
)
def test_a_new_secret_in_extra_config_is_still_refused(
    auth_client, organization, gateway, extra_config
):
    cred = _seed(organization, LEGACY)
    before = _saved(cred)

    response = auth_client.patch(
        f"{CREDENTIALS_URL}{cred.id}/", {"extra_config": extra_config}, format="json"
    )

    assert response.status_code == 400, response.json()
    assert "extra_config cannot hold" in str(response.json())
    assert "synthetic-plain-0007" not in response.content.decode()
    gateway.set_org_config.assert_not_called()
    assert _saved(cred) == before


def test_a_placeholder_does_not_carry_a_saved_key_to_a_new_destination(
    auth_client, organization, gateway
):
    # The placeholder keeps the saved key only where it was saved for: a
    # move with it still needs the key typed again.
    cred = _seed(organization, LEGACY)
    before = _saved(cred)

    response = auth_client.patch(
        f"{CREDENTIALS_URL}{cred.id}/",
        {
            "base_url": "https://decider.next.example",
            "extra_config": {"apiKey": MASKED_PLACEHOLDER},
        },
        format="json",
    )

    assert response.status_code == 400, response.json()
    assert "Re-enter the API key" in response.json()["message"]
    gateway.set_org_config.assert_not_called()
    assert _saved(cred) == before


# Secrets an older save left in extra_config that the push reads, beside the
# encrypted credentials. The push fills a field the credentials lack from them.
OLD_AWS_PAIR = {
    "awsAccessKeyId": "synthetic-access-key-0008",
    "awsSecretAccessKey": "synthetic-aws-secret-0008",
}
NEW_KEY = "sk-synthetic-next-0009"


def _rotate(client, cred, credentials):
    return client.post(
        f"{CREDENTIALS_URL}{cred.id}/rotate/",
        {"credentials": credentials},
        format="json",
    )


def _patch_key(client, cred, credentials):
    return client.patch(
        f"{CREDENTIALS_URL}{cred.id}/", {"credentials": credentials}, format="json"
    )


def _patch_key_with_read(client, cred, credentials):
    url = f"{CREDENTIALS_URL}{cred.id}/"
    shown = client.get(url).json()["result"]
    return client.patch(
        url,
        {"credentials": credentials, "extra_config": shown["extra_config"]},
        format="json",
    )


@pytest.mark.parametrize("save", [_rotate, _patch_key, _patch_key_with_read])
def test_new_credentials_drop_the_old_secrets_the_push_reads(
    auth_client, organization, gateway, save
):
    # New credentials replace every saved secret. Left in extra_config, the
    # old AWS pair would still be pushed beside the new api_key, and a later
    # save without a key would move it into the encrypted credentials.
    name = ROWS["no_stored_prefix"]["provider_name"]
    cred = _seed(
        organization,
        "no_stored_prefix",
        extra_config={**OLD_AWS_PAIR, "weight": 2},
    )
    pushed_before = _push_entry_now(organization, name)
    assert pushed_before["aws_access_key_id"] == OLD_AWS_PAIR["awsAccessKeyId"]

    response = save(auth_client, cred, {"api_key": NEW_KEY})

    assert response.status_code == 200, response.json()
    saved = _saved(cred)
    assert saved["credentials"] == {"api_key": NEW_KEY}
    assert strip_key_hint(saved["extra_config"]) == {"weight": 2}
    pushed = _pushed(gateway, organization, name)
    assert pushed["api_key"] == NEW_KEY
    assert "aws_access_key_id" not in pushed
    assert "aws_secret_access_key" not in pushed


def test_a_save_without_new_credentials_keeps_the_old_secrets_the_push_reads(
    auth_client, organization, gateway
):
    # The other side of the rule above: with no new credentials, the same
    # secrets are kept, moved into the encrypted credentials.
    name = ROWS["no_stored_prefix"]["provider_name"]
    cred = _seed(
        organization,
        "no_stored_prefix",
        extra_config={**OLD_AWS_PAIR, "weight": 2},
    )
    push_before = _push_entry_now(organization, name)

    response = auth_client.patch(
        f"{CREDENTIALS_URL}{cred.id}/",
        {"extra_config": {"weight": 3}},
        format="json",
    )

    assert response.status_code == 200, response.json()
    saved = _saved(cred)
    assert saved["credentials"] == {
        "api_key": SAVED_KEY,
        "aws_access_key_id": OLD_AWS_PAIR["awsAccessKeyId"],
        "aws_secret_access_key": OLD_AWS_PAIR["awsSecretAccessKey"],
    }
    assert saved["extra_config"] == {"weight": 3}
    assert _pushed(gateway, organization, name) == {**push_before, "weight": 3}


def test_an_old_row_read_sent_back_without_extra_config_keeps_its_key_and_push(
    auth_client, organization, gateway
):
    # The same read without extra_config saves: the stored extra_config, and
    # the key the push falls back to there, are left as they were.
    name = ROWS[LEGACY]["provider_name"]
    cred = _seed(organization, LEGACY)
    saved_bytes = bytes(cred.encrypted_credentials)
    before = _saved(cred)
    push_before = _push_entry_now(organization, name)
    url = f"{CREDENTIALS_URL}{cred.id}/"
    shown = auth_client.get(url).json()["result"]
    body = {k: v for k, v in shown.items() if k != "extra_config"}

    response = auth_client.patch(url, body, format="json")

    assert response.status_code == 200, response.json()
    assert _saved(cred) == before
    assert bytes(cred.encrypted_credentials) == saved_bytes
    pushed = _pushed(gateway, organization, name)
    assert pushed == push_before
    assert pushed["api_key"] == LEGACY_KEY


# ----------------------------------------------------------------------------
# The edit dialog's Save through update-provider
# ----------------------------------------------------------------------------


@pytest.mark.parametrize("row", ["vertex", "keyless_system_one", "stored_prefix"])
def test_a_dialog_save_without_a_key_keeps_the_row_and_its_config_push(
    auth_client, organization, gateway, row
):
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client, organization, row
    )

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    assert _saved(cred) == before
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert _pushed(gateway, organization, ROWS[row]["provider_name"]) == push_before


@pytest.mark.parametrize("row", ["openai", "no_stored_prefix"])
def test_a_dialog_save_stores_the_default_prefix_the_config_read_showed(
    auth_client, organization, gateway, row
):
    # The config read shows "/v1" for a row that states no prefix, and Save
    # sends it back, so it is stored and pushed from then on. The gateway
    # applies "/v1" to a provider that states none, so the address is the
    # same; the key and the rest of the row are kept.
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client, organization, row
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == {**before, "extra_config": {"api_path_prefix": "/v1"}}
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert "api_path_prefix" not in push_before
    pushed = _pushed(gateway, organization, ROWS[row]["provider_name"])
    assert pushed == {**push_before, "api_path_prefix": "/v1"}


@pytest.mark.parametrize(
    ("row", "shown_prefix"),
    [
        # Stored as apiPathPrefix: read and sent back as the saved prefix.
        ("camel_prefix", "/openai/v1"),
        # None stored: read and sent back as the gateway's default.
        ("no_stored_prefix", "/v1"),
    ],
)
def test_a_dialog_save_that_changes_only_the_models_keeps_the_key_and_address(
    auth_client, organization, gateway, row, shown_prefix
):
    name = ROWS[row]["provider_name"]
    cred = _seed(organization, row)
    saved_bytes = bytes(cred.encrypted_credentials)
    before = _saved(cred)
    push_before = _push_entry_now(organization, name)
    _, shown = _config_entry(auth_client, name)
    assert shown["api_path_prefix"] == shown_prefix
    body = _dialog_save(name, {**shown, "models": ["model-c"]})

    response = auth_client.post(UPDATE_PROVIDER_URL, body, format="json")

    assert response.status_code == 200, response.json()
    # The prefix is stored under the name the dialog sends, with its value.
    assert _saved(cred) == {
        **before,
        "models_list": ["model-c"],
        "extra_config": {"api_path_prefix": shown_prefix},
    }
    assert bytes(cred.encrypted_credentials) == saved_bytes
    pushed = _pushed(gateway, organization, name)
    assert pushed == {
        **push_before,
        "models": ["model-c"],
        "api_path_prefix": shown_prefix,
    }


def test_a_dialog_save_of_a_bedrock_row_keeps_its_saved_region(
    auth_client, organization, gateway
):
    # The dialog reads the region from the saved base URL and sends none for
    # an edit that types no key, so a row saved for a region other than the
    # dialog's initial one keeps it, with its AWS keys, base URL and format.
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client, organization, "bedrock"
    )

    assert response.status_code == 200, response.json()
    assert push_before["aws_region"] == "eu-west-1"
    assert _saved(cred) == before
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert _pushed(gateway, organization, "bedrock") == push_before


@pytest.mark.parametrize("credentials", [{}, {"api_key": ""}])
def test_a_dialog_save_of_an_old_row_moves_its_extra_config_key_into_the_credentials(
    auth_client, organization, gateway, credentials
):
    # The config read does not return extra_config, so Save cannot send the
    # key an older save left there. A save that keeps the destination and
    # sends no key moves it into the encrypted credentials, under the field
    # the push read it as, and the push sends it as before. An empty saved
    # key is no key, to the push and here.
    name = ROWS[LEGACY]["provider_name"]
    cred, _, before, push_before, response = _save_through_the_dialog(
        auth_client, organization, LEGACY, credentials=credentials
    )

    assert response.status_code == 200, response.json()
    assert LEGACY_KEY not in response.content.decode()
    assert push_before["api_key"] == LEGACY_KEY
    assert _saved(cred) == {
        **before,
        "credentials": {"api_key": LEGACY_KEY},
        "extra_config": {},
    }
    pushed = _pushed(gateway, organization, name)
    assert pushed == push_before
    assert pushed["api_key"] == LEGACY_KEY


def test_a_dialog_save_of_a_bedrock_row_moves_its_camel_case_aws_keys_in(
    auth_client, organization, gateway
):
    # update-provider once kept AWS keys sent in camelCase as plain config,
    # and the push reads them from there. Save moves them into the encrypted
    # credentials under the contract's field names; the push sends the same
    # keys, and the saved region is kept.
    cred, _, before, push_before, response = _save_through_the_dialog(
        auth_client,
        organization,
        "bedrock",
        credentials={"aws_region": "eu-west-1"},
        extra_config={
            "awsAccessKeyId": AWS_ACCESS_KEY_ID,
            "awsSecretAccessKey": AWS_SECRET,
        },
    )

    assert response.status_code == 200, response.json()
    assert AWS_SECRET not in response.content.decode()
    assert push_before["aws_access_key_id"] == AWS_ACCESS_KEY_ID
    assert push_before["aws_secret_access_key"] == AWS_SECRET
    assert _saved(cred) == {
        **before,
        "credentials": {
            "aws_region": "eu-west-1",
            "aws_access_key_id": AWS_ACCESS_KEY_ID,
            "aws_secret_access_key": AWS_SECRET,
        },
        "extra_config": {},
    }
    assert _pushed(gateway, organization, "bedrock") == push_before


def test_a_dialog_save_keeps_a_secret_the_push_does_not_send_in_extra_config(
    auth_client, organization, gateway
):
    # A secret-named entry outside the gateway contract has no credential
    # field to move to, and the push never sends it; it stays as it was.
    name = ROWS[LEGACY]["provider_name"]
    other = {"clientSecret": "synthetic-client-secret-0005"}
    cred, _, before, push_before, response = _save_through_the_dialog(
        auth_client,
        organization,
        LEGACY,
        extra_config={"apiKey": LEGACY_KEY, **other},
    )

    assert response.status_code == 200, response.json()
    assert "synthetic-client-secret-0005" not in response.content.decode()
    assert _saved(cred) == {
        **before,
        "credentials": {"api_key": LEGACY_KEY},
        "extra_config": other,
    }
    assert _pushed(gateway, organization, name) == push_before


@pytest.mark.parametrize("weight", [2, 0.5, 0, "2.5", 2**53 + 1])
def test_a_dialog_save_keeps_a_stored_weight(
    auth_client, organization, gateway, weight
):
    # update-provider replaces extra_config whole with what the body sends.
    # Save sends no weight and asks for the stored one to be kept, so the row
    # keeps it exactly as stored (text stays text, and an integer past
    # JavaScript's exact range is not rounded), and its push is as before.
    name = ROWS["stored_prefix"]["provider_name"]
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client,
        organization,
        "stored_prefix",
        extra_config={"api_path_prefix": "/openai/v1", "weight": weight},
    )

    assert response.status_code == 200, response.json()
    assert push_before["weight"] == float(weight)
    assert before["extra_config"]["weight"] == weight
    after = _saved(cred)
    assert after == before
    assert type(after["extra_config"]["weight"]) is type(weight)
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert _pushed(gateway, organization, name) == push_before


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        # An API client sets another weight while the dialog is open...
        ({"weight": 5}, {"api_path_prefix": "/openai/v1", "weight": 5}),
        # ...or sends none, which removes it.
        ({}, {"api_path_prefix": "/openai/v1"}),
    ],
)
def test_a_dialog_save_keeps_the_weight_an_api_save_left_after_the_read(
    auth_client, organization, gateway, sent, stored
):
    # The dialog opens on a row stored with weight 2. Before its Save, an API
    # client replaces or removes the weight. Save asks for the weight the row
    # stores when it lands, so the API client's write stands.
    name = ROWS["stored_prefix"]["provider_name"]
    cred = _seed(
        organization,
        "stored_prefix",
        extra_config={"api_path_prefix": "/openai/v1", "weight": 2},
    )
    _, shown = _config_entry(auth_client, name)
    api_body = _dialog_save(name, shown)
    del api_body["config"]["keep_weight"]
    api_body["config"].update(sent)
    api_response = auth_client.post(UPDATE_PROVIDER_URL, api_body, format="json")
    assert api_response.status_code == 200, api_response.json()
    before = _saved(cred)
    assert before["extra_config"] == stored
    push_before = _push_entry_now(organization, name)
    gateway.reset_mock()

    response = auth_client.post(
        UPDATE_PROVIDER_URL,
        _dialog_save(name, {**shown, "models": ["model-c"]}),
        format="json",
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == {**before, "models_list": ["model-c"]}
    pushed = _pushed(gateway, organization, name)
    assert pushed == {**push_before, "models": ["model-c"]}
    assert pushed.get("weight") == (float(sent["weight"]) if sent else None)


def test_a_dialog_save_keeps_a_stored_weight_the_push_does_not_send(
    auth_client, organization, gateway
):
    # A weight an older save left as "NaN" is left out of every push, and
    # the provider is pushed without it. Save keeps it as stored, and the
    # push is as before.
    name = ROWS["stored_prefix"]["provider_name"]
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client,
        organization,
        "stored_prefix",
        extra_config={"api_path_prefix": "/openai/v1", "weight": "NaN"},
    )

    assert response.status_code == 200, response.json()
    assert "weight" not in push_before
    assert _saved(cred) == before
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert _pushed(gateway, organization, name) == push_before


@pytest.mark.parametrize("weight", ["heavy", 10**400])
def test_a_dialog_save_does_not_route_a_provider_its_weight_keeps_out(
    auth_client, organization, gateway, weight
):
    # An unreadable weight, left by an older save, keeps the whole
    # provider out of the push. Save keeps that weight, so the row check
    # refuses an unrelated edit rather than drop the weight and put the
    # provider back into routing; the weight must be corrected first.
    name = ROWS["stored_prefix"]["provider_name"]
    cred = _seed(
        organization,
        "stored_prefix",
        extra_config={"api_path_prefix": "/openai/v1", "weight": weight},
    )
    before = _saved(cred)
    assert name not in _assemble_providers(str(organization.id))
    _, shown = _config_entry(auth_client, name)

    edit = _dialog_save(name, {**shown, "models": ["model-c"]})
    response = auth_client.post(UPDATE_PROVIDER_URL, edit, format="json")

    assert response.status_code == 400, response.json()
    body = response.json()
    assert body["attr"] == "weight"
    (message,) = body["details"]["weight"]
    assert "-1.7976931348623157e+308 to 1.7976931348623157e+308" in message
    assert message in body["message"]
    gateway.set_org_config.assert_not_called()
    assert _saved(cred) == before
    assert name not in _assemble_providers(str(organization.id))

    # Retry the same model edit with the exact digits from the repair field.
    replacement = "9007199254740993"
    del edit["config"]["keep_weight"]
    edit["config"]["weight"] = replacement
    retry = auth_client.post(UPDATE_PROVIDER_URL, edit, format="json")

    assert retry.status_code == 200, retry.json()
    saved = _saved(cred)
    assert saved["extra_config"]["weight"] == replacement
    assert saved["models_list"] == ["model-c"]
    pushed = _pushed(gateway, organization, name)
    assert pushed["weight"] == float(replacement)
    assert pushed["models"] == ["model-c"]


@pytest.mark.parametrize(
    ("sent", "message"),
    [
        ({"keep_weight": True, "weight": 3}, "Send a weight or keep_weight"),
        ({"keep_weight": "yes"}, "keep_weight must be true or false"),
    ],
)
def test_update_provider_refuses_an_unclear_keep_weight(
    auth_client, organization, gateway, sent, message
):
    # keep_weight is a yes or no, and a save that sends a weight sets it.
    name = ROWS["stored_prefix"]["provider_name"]
    cred = _seed(
        organization,
        "stored_prefix",
        extra_config={"api_path_prefix": "/openai/v1", "weight": 2},
    )
    before = _saved(cred)
    _, shown = _config_entry(auth_client, name)
    body = _dialog_save(name, shown)
    body["config"].update(sent)

    response = auth_client.post(UPDATE_PROVIDER_URL, body, format="json")

    assert response.status_code == 400, response.json()
    assert message in response.json()["message"]
    gateway.set_org_config.assert_not_called()
    assert _saved(cred) == before


@pytest.mark.parametrize("pool", [8, 0])
def test_a_dialog_save_keeps_the_pool_size_an_api_save_left_after_the_read(
    auth_client, organization, gateway, pool
):
    # The dialog opens on a row stored with pool size 40. Before its Save, an
    # API client sets another. The dialog has no pool size input, so Save
    # asks for the pool size the row stores when it lands, and the API
    # client's write stands. A save that sends a pool size still sets it.
    name = ROWS["stored_prefix"]["provider_name"]
    cred = _seed(organization, "stored_prefix")
    AgentccProviderCredential.no_workspace_objects.filter(pk=cred.pk).update(
        conn_pool_size=40
    )
    _, shown = _config_entry(auth_client, name)
    assert shown["conn_pool_size"] == 40
    api_body = _dialog_save(name, shown)
    del api_body["config"]["keep_conn_pool_size"]
    api_body["config"]["conn_pool_size"] = pool
    api_response = auth_client.post(UPDATE_PROVIDER_URL, api_body, format="json")
    assert api_response.status_code == 200, api_response.json()
    before = _saved(cred)
    assert before["conn_pool_size"] == pool
    push_before = _push_entry_now(organization, name)
    gateway.reset_mock()

    response = auth_client.post(
        UPDATE_PROVIDER_URL,
        _dialog_save(name, {**shown, "models": ["model-c"]}),
        format="json",
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == {**before, "models_list": ["model-c"]}
    pushed = _pushed(gateway, organization, name)
    assert pushed == {**push_before, "models": ["model-c"]}
    assert pushed["conn_pool_size"] == pool

    gateway.reset_mock()
    edit = _dialog_save(name, {**shown, "models": ["model-c"]})
    del edit["config"]["keep_conn_pool_size"]
    edit["config"]["conn_pool_size"] = 12
    edited = auth_client.post(UPDATE_PROVIDER_URL, edit, format="json")

    assert edited.status_code == 200, edited.json()
    assert _saved(cred) == {
        **before,
        "models_list": ["model-c"],
        "conn_pool_size": 12,
    }
    assert _pushed(gateway, organization, name)["conn_pool_size"] == 12


@pytest.mark.parametrize(
    ("sent", "message"),
    [
        (
            {"keep_conn_pool_size": True, "conn_pool_size": 3},
            "Send a conn_pool_size or keep_conn_pool_size",
        ),
        ({"keep_conn_pool_size": "yes"}, "keep_conn_pool_size must be true or false"),
    ],
)
def test_update_provider_refuses_an_unclear_keep_conn_pool_size(
    auth_client, organization, gateway, sent, message
):
    # keep_conn_pool_size is a yes or no, and a save that sends a pool size
    # sets it.
    name = ROWS["stored_prefix"]["provider_name"]
    cred = _seed(organization, "stored_prefix")
    before = _saved(cred)
    _, shown = _config_entry(auth_client, name)
    body = _dialog_save(name, shown)
    body["config"].update(sent)

    response = auth_client.post(UPDATE_PROVIDER_URL, body, format="json")

    assert response.status_code == 400, response.json()
    assert message in response.json()["message"]
    gateway.set_org_config.assert_not_called()
    assert _saved(cred) == before


def test_a_dialog_save_resets_a_setting_the_config_read_does_not_give(
    auth_client, organization, gateway
):
    # The config read gives no extra_config, so the dialog cannot send back
    # an entry the gateway contract has no field for. Its Save drops one, as
    # update-provider always did; the push never sent it.
    name = ROWS["stored_prefix"]["provider_name"]
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client,
        organization,
        "stored_prefix",
        extra_config={"api_path_prefix": "/openai/v1", "team": "a"},
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == {
        **before,
        "extra_config": {"api_path_prefix": "/openai/v1"},
    }
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert _pushed(gateway, organization, name) == push_before


@pytest.mark.parametrize("row", ["system_one_prefix", "anthropic_prefix"])
def test_a_dialog_save_keeps_a_prefix_the_dialog_does_not_edit(
    auth_client, organization, gateway, row
):
    # The dialog shows no prefix field for these formats and sends the saved
    # prefix back, so a save that changes nothing keeps the row, its key and
    # its push.
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client, organization, row
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == before
    assert bytes(cred.encrypted_credentials) == saved_bytes
    assert _pushed(gateway, organization, ROWS[row]["provider_name"]) == push_before


def test_a_dialog_save_of_a_keyless_endpoint_with_a_saved_key_and_prefix_keeps_it(
    auth_client, organization, gateway
):
    # A Generic System One endpoint may be keyless, so a move would clear its
    # key with an empty one. A save that keeps the prefix is no move.
    cred, saved_bytes, before, push_before, response = _save_through_the_dialog(
        auth_client,
        organization,
        "keyless_system_one",
        credentials={"api_key": SAVED_KEY},
        extra_config={"api_path_prefix": "/api"},
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == before
    assert before["credentials"] == {"api_key": SAVED_KEY}
    assert bytes(cred.encrypted_credentials) == saved_bytes
    name = ROWS["keyless_system_one"]["provider_name"]
    assert _pushed(gateway, organization, name) == push_before


def test_a_save_without_the_prefix_keeps_the_key_where_the_format_ignores_it(
    auth_client, organization, gateway
):
    # A body without the prefix (the dialog before it sent the saved one
    # back, or any API client) drops it from extra_config. The gateway never
    # applies a prefix to the anthropic format, so the key is kept.
    name = ROWS["anthropic_prefix"]["provider_name"]
    cred = _seed(organization, "anthropic_prefix")
    saved_bytes = bytes(cred.encrypted_credentials)
    before = _saved(cred)
    push_before = _push_entry_now(organization, name)
    _, shown = _config_entry(auth_client, name)
    body = _dialog_save(name, shown)
    del body["config"]["api_path_prefix"]

    response = auth_client.post(UPDATE_PROVIDER_URL, body, format="json")

    assert response.status_code == 200, response.json()
    assert _saved(cred) == {**before, "extra_config": {}}
    assert bytes(cred.encrypted_credentials) == saved_bytes
    pushed = _pushed(gateway, organization, name)
    assert pushed == {k: v for k, v in push_before.items() if k != "api_path_prefix"}
    assert pushed["api_key"] == SAVED_KEY


def test_a_patch_without_the_prefix_keeps_the_key_where_the_format_ignores_it(
    auth_client, organization, gateway
):
    cred = _seed(organization, "anthropic_prefix")
    saved_bytes = bytes(cred.encrypted_credentials)
    before = _saved(cred)

    response = auth_client.patch(
        f"{CREDENTIALS_URL}{cred.id}/", {"extra_config": {}}, format="json"
    )

    assert response.status_code == 200, response.json()
    assert _saved(cred) == {**before, "extra_config": {}}
    assert bytes(cred.encrypted_credentials) == saved_bytes


@pytest.mark.parametrize("route", ["update-provider", "patch"])
@pytest.mark.parametrize("prefix", [None, "/other"])
def test_a_prefix_change_where_the_format_applies_it_still_needs_the_key(
    auth_client, organization, gateway, route, prefix
):
    # System One builds its URL with the prefix, so leaving it out (back to
    # the default) or changing it is a new address for the saved key.
    name = ROWS["system_one_prefix"]["provider_name"]
    cred = _seed(organization, "system_one_prefix")
    before = _saved(cred)
    extra_config = {} if prefix is None else {"api_path_prefix": prefix}

    if route == "patch":
        response = auth_client.patch(
            f"{CREDENTIALS_URL}{cred.id}/",
            {"extra_config": extra_config},
            format="json",
        )
    else:
        _, shown = _config_entry(auth_client, name)
        body = _dialog_save(name, shown)
        body["config"].pop("api_path_prefix")
        body["config"].update(extra_config)
        response = auth_client.post(UPDATE_PROVIDER_URL, body, format="json")

    assert response.status_code == 400, response.json()
    assert "Re-enter the API key" in response.json()["message"]
    gateway.set_org_config.assert_not_called()
    assert _saved(cred) == before


# ----------------------------------------------------------------------------
# The dialog's model listing with the saved key
# ----------------------------------------------------------------------------


def _outbound(payload=None):
    """Stand-ins for both HTTP clients a listing can use, answering ``payload``."""
    response_body = {"data": [{"id": "model-a"}]} if payload is None else payload
    session = MagicMock()
    session.get.return_value.json.return_value = response_body
    plain = MagicMock()
    plain.get.return_value.json.return_value = response_body
    return session, plain


@pytest.mark.parametrize(
    ("row", "address"),
    [
        # No base URL: the default endpoint, through the plain client.
        ("openai", "https://api.openai.com/v1/models"),
        ("no_stored_prefix", "https://api.provider.example/v1/models"),
        ("stored_prefix", "https://api.provider.example/openai/v1/models"),
        ("camel_prefix", "https://api.provider.example/openai/v1/models"),
    ],
)
def test_the_dialogs_listing_with_the_saved_key_calls_the_saved_address(
    auth_client, organization, row, address
):
    name = ROWS[row]["provider_name"]
    _seed(organization, row)
    _, shown = _config_entry(auth_client, name)
    # useFetchProviderModels: the name, and the prefix for the openai format.
    body = {"provider_name": name}
    if shown["api_format"] == "openai":
        body["api_path_prefix"] = shown["api_path_prefix"]
    session, plain = _outbound()

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        patch("agentcc.views.provider_credential.http_requests", plain),
    ):
        response = auth_client.post(FETCH_MODELS_URL, body, format="json")

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["models"] == ["model-a"]
    calls = session.get.call_args_list + plain.get.call_args_list
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == address
    assert kwargs["headers"] == {"Authorization": f"Bearer {SAVED_KEY}"}


def test_an_old_row_is_listed_with_the_key_its_push_sends(auth_client, organization):
    # The key an older save left in extra_config is the one the push sends
    # for the row, and it is used only at the saved address.
    name = ROWS["no_stored_prefix"]["provider_name"]
    _seed(
        organization,
        "no_stored_prefix",
        credentials={},
        extra_config={"apiKey": LEGACY_KEY},
    )
    _, shown = _config_entry(auth_client, name)
    body = {"provider_name": name, "api_path_prefix": shown["api_path_prefix"]}
    session, plain = _outbound()

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        patch("agentcc.views.provider_credential.http_requests", plain),
    ):
        response = auth_client.post(FETCH_MODELS_URL, body, format="json")
        moved = auth_client.post(
            FETCH_MODELS_URL,
            {**body, "base_url": "https://elsewhere.example"},
            format="json",
        )

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["models"] == ["model-a"]
    plain.get.assert_not_called()
    session.get.assert_called_once()
    args, kwargs = session.get.call_args
    assert args[0] == "https://api.provider.example/v1/models"
    assert kwargs["headers"] == {"Authorization": f"Bearer {LEGACY_KEY}"}
    assert moved.status_code == 400, moved.json()
    assert "Re-enter the API key" in moved.json()["message"]
    for result in (response, moved):
        assert LEGACY_KEY not in result.content.decode()


def test_an_old_system_one_row_lists_its_saved_models_without_a_call(
    auth_client, organization
):
    # Its key is the extra_config one the push sends. A decision provider is
    # never probed, so the saved list is the answer.
    _seed(organization, LEGACY)
    session, plain = _outbound()

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        patch("agentcc.views.provider_credential.http_requests", plain),
    ):
        response = auth_client.post(
            FETCH_MODELS_URL,
            {"provider_name": ROWS[LEGACY]["provider_name"]},
            format="json",
        )

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["models"] == MODELS
    session.get.assert_not_called()
    plain.get.assert_not_called()
    assert LEGACY_KEY not in response.content.decode()


@pytest.mark.parametrize("row", ["bedrock", "vertex", "keyless_system_one"])
def test_rows_without_a_saved_api_key_are_not_listed(auth_client, organization, row):
    # As before this branch: a listing with the saved key takes its api_key
    # (or, as the push does, one left in extra_config), and these rows have
    # none. There is no Bedrock or Vertex listing, and the no-key answer
    # comes before the System One one. The dialog asks for a Bedrock listing
    # when it opens; it asks none for Vertex or for a System One provider.
    seed = ROWS[row]
    _seed(organization, row)
    session, plain = _outbound()

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        patch("agentcc.views.provider_credential.http_requests", plain),
    ):
        response = auth_client.post(
            FETCH_MODELS_URL, {"provider_name": seed["provider_name"]}, format="json"
        )

    assert response.status_code == 400, response.json()
    assert "No saved credential found" in response.json()["message"]
    session.get.assert_not_called()
    plain.get.assert_not_called()
    for secret in seed["secrets"]:
        assert secret not in response.content.decode()


# ----------------------------------------------------------------------------
# A path prefix changed without a key, then the listing with the saved key
# ----------------------------------------------------------------------------

PREFIX_HOST = "https://api.provider.example"
NEW_PREFIX = "/any/path"


def _save_new_prefix(client, cred, route):
    """Save ``NEW_PREFIX`` for ``cred`` through ``route``, sending no key."""
    if route == "patch":
        return client.patch(
            f"{CREDENTIALS_URL}{cred.id}/",
            {"extra_config": {"api_path_prefix": NEW_PREFIX}},
            format="json",
        )
    body = {
        "name": cred.provider_name,
        "config": {
            "base_url": cred.base_url,
            "api_format": cred.api_format,
            "api_path_prefix": NEW_PREFIX,
            "models": list(MODELS),
        },
    }
    return client.post(UPDATE_PROVIDER_URL, body, format="json")


def _list_with_the_saved_key(client, cred, *, outbound_payload=None, **body):
    """The fetch_models call with no key, and every outbound GET it made."""
    session, plain = _outbound(outbound_payload)
    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        patch("agentcc.views.provider_credential.http_requests", plain),
    ):
        response = client.post(
            FETCH_MODELS_URL,
            {"provider_name": cred.provider_name, **body},
            format="json",
        )
    return response, session.get.call_args_list + plain.get.call_args_list


@pytest.mark.parametrize("route", ["patch", "update-provider"])
@pytest.mark.parametrize("api_format", ["cohere"])
def test_a_prefix_saved_without_a_key_does_not_move_the_listing(
    auth_client, organization, gateway, api_format, route
):
    # The gateway calls these formats without the stated prefix, so a save
    # that changes it needs no new key. The listing with the saved key then
    # keeps to the fixed "/v1" path on the saved host, not the new prefix.
    cred = _seed(
        organization, "no_stored_prefix", base_url=PREFIX_HOST, api_format=api_format
    )

    saved = _save_new_prefix(auth_client, cred, route)

    assert saved.status_code == 200, saved.json()
    stored = _saved(cred)
    assert stored["extra_config"] == {"api_path_prefix": NEW_PREFIX}
    assert stored["credentials"] == {"api_key": SAVED_KEY}

    response, calls = _list_with_the_saved_key(auth_client, cred)

    assert response.status_code == 200, response.json()
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == f"{PREFIX_HOST}/v1/models"
    assert NEW_PREFIX not in args[0]
    assert kwargs["headers"] == {"Authorization": f"Bearer {SAVED_KEY}"}
    assert SAVED_KEY not in response.content.decode()


@pytest.mark.parametrize("route", ["patch", "update-provider"])
def test_a_deepgram_prefix_saved_without_a_key_does_not_move_the_listing(
    auth_client, organization, route
):
    cred = _seed(
        organization, "no_stored_prefix", base_url=PREFIX_HOST, api_format="deepgram"
    )

    saved = _save_new_prefix(auth_client, cred, route)

    assert saved.status_code == 200, saved.json()
    stored = _saved(cred)
    assert stored["extra_config"] == {"api_path_prefix": NEW_PREFIX}
    assert stored["credentials"] == {"api_key": SAVED_KEY}

    deepgram_catalogue = {
        "stt": [{"canonical_name": "nova-3-general", "batch": True}],
        "tts": [{"architecture": "aura-2"}],
    }
    response, calls = _list_with_the_saved_key(
        auth_client, cred, outbound_payload=deepgram_catalogue
    )

    assert response.status_code == 200, response.json()
    assert response.json()["result"] == {"models": ["aura-2", "nova-3-general"]}
    assert [args[0] for args, _ in calls] == [
        f"{PREFIX_HOST}/v1/projects",
        f"{PREFIX_HOST}/v1/models",
    ]
    for args, kwargs in calls:
        assert NEW_PREFIX not in args[0]
        assert kwargs["headers"] == {"Authorization": f"Token {SAVED_KEY}"}
    assert SAVED_KEY not in response.content.decode()


def test_deepgram_create_mode_listing_returns_error_on_invalid_key(auth_client):
    session = MagicMock()
    projects_response = MagicMock(status_code=401)
    projects_response.raise_for_status.side_effect = http_requests.HTTPError(
        "401 Unauthorized", response=projects_response
    )
    session.get.return_value = projects_response

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        response = auth_client.post(
            FETCH_MODELS_URL,
            {
                "api_key": NEW_KEY,
                "base_url": PREFIX_HOST,
                "api_format": "deepgram",
            },
            format="json",
        )

    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result["models"] == []
    assert result["error"] == "Failed to fetch models from provider"
    assert NEW_KEY not in response.content.decode()
    assert session.get.call_count == 1
    assert session.get.call_args.args[0] == f"{PREFIX_HOST}/v1/projects"
    assert session.get.call_args.kwargs["headers"] == {
        "Authorization": f"Token {NEW_KEY}"
    }


@pytest.mark.parametrize("route", ["patch", "update-provider", "fetch_models"])
def test_a_prefix_change_for_the_openai_format_still_needs_the_key(
    auth_client, organization, gateway, route
):
    # The control: the gateway calls the openai format at its stated prefix,
    # so neither a save nor a listing moves the saved key to a new one.
    cred = _seed(organization, "no_stored_prefix", base_url=PREFIX_HOST)
    before = _saved(cred)

    if route == "fetch_models":
        response, calls = _list_with_the_saved_key(
            auth_client, cred, api_path_prefix=NEW_PREFIX
        )
        assert calls == []
    else:
        response = _save_new_prefix(auth_client, cred, route)
        gateway.set_org_config.assert_not_called()

    assert response.status_code == 400, response.json()
    assert "Re-enter the API key" in response.json()["message"]
    assert _saved(cred) == before
