"""A gateway org config whose secrets are stored encrypted works as before.

``org_config_writer`` stores the cache, a2a, audit and alerting secrets of the
version it saves as ``enc::`` ciphertext, and
``encrypt_stored_org_config_secrets`` does the same to versions saved before.
The gateway cannot read ciphertext, so the push and the bulk sync must send the
clear values, reads must show what they showed, and saves must keep and check
the values as they did. The stored rows themselves stay encrypted.
"""

import copy
import json
import socket
import uuid
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from rest_framework.test import APIClient

from agentcc.models import AgentccAPIKey
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import AgentccOrgConfigSerializer
from agentcc.services import outbound_settings
from agentcc.services.config_push import (
    _build_payload,
    push_all_org_configs,
    push_org_config,
    validate_org_config,
)
from agentcc.services.org_config_secrets import (
    INLINE_SECTIONS,
    _encrypt,
    encrypt_stored_org_config_secrets,
    is_ciphertext,
)
from agentcc.services.org_config_writer import write_config_version_with
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

HOOK_URL = "https://hooks.example.com/services/T0AAA/B0BBB/abcdefghijklmnop0123456789"
# A credential URL for storage, but a read masks nothing in it: too short.
SHORT_HOOK_URL = "https://hooks.example.com/in/Ab12"
SECTIONS = {
    "cache": {
        "enabled": True,
        "redis": {"address": "cache.example.com:6379", "password": "redis-clear-1"},
        "s3": {"bucket": "b", "secret_access_key": "s3-clear-1"},
        "azure_blob": {
            "container": "c",
            "connection_string": "azure-clear-1",
            "sas_token": "sas-clear-1",
        },
    },
    "a2a": {
        "agents": {
            "helper": {
                "url": "https://agents.example.com/helper",
                "auth": {"type": "bearer", "token": "a2a-clear-1"},
            }
        }
    },
    "audit": {
        "sinks": [
            {
                "type": "webhook",
                "url": "https://audit.example.com/events",
                "headers": {"Authorization": "audit-clear-1"},
            }
        ]
    },
    "alerting": {
        "enabled": True,
        "channels": [
            {
                "name": "hook",
                "type": "webhook",
                "url": HOOK_URL,
                "headers": {"X-Api-Key": "alert-clear-1"},
            },
            {"name": "short", "type": "webhook", "url": SHORT_HOOK_URL},
        ],
        "rules": [
            {
                "name": "errors",
                "metric": "error_rate",
                "condition": ">",
                "threshold": 1,
                "channels": ["hook"],
            }
        ],
    },
}
ENCRYPTED_LEAVES = (
    ("cache", "redis", "password"),
    ("cache", "s3", "secret_access_key"),
    ("cache", "azure_blob", "connection_string"),
    ("cache", "azure_blob", "sas_token"),
    ("a2a", "agents", "helper", "auth", "token"),
    ("audit", "sinks", 0, "headers", "Authorization"),
    ("alerting", "channels", 0, "url"),
    ("alerting", "channels", 0, "headers", "X-Api-Key"),
    ("alerting", "channels", 1, "url"),
)

ORG_CONFIGS = "/agentcc/org-configs/"
UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
UPDATE_CHANNEL = "/agentcc/gateways/default/update-alert-channel/"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def encryption_key(settings, monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    settings.INTEGRATION_ENCRYPTION_KEYS = key
    settings.INTEGRATION_ENCRYPTION_KEY = key
    settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        address = ("104.18.6.192", port or 443)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address)]

    monkeypatch.setattr(outbound_settings, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def client():
    """The gateway client a push uses; ``set_org_config`` records payloads."""
    fake = MagicMock()
    with patch("agentcc.services.config_push.get_gateway_client", return_value=fake):
        yield fake


def _leaf(sections, path):
    for part in path:
        sections = sections[part]
    return sections


def _sections_of(config):
    return {name: copy.deepcopy(getattr(config, name)) for name in INLINE_SECTIONS}


def _assert_encrypted(config):
    for path in ENCRYPTED_LEAVES:
        assert is_ciphertext(_leaf(_sections_of(config), path)), path


def _assert_clear(payload):
    for path in ENCRYPTED_LEAVES:
        assert _leaf(payload, path) == _leaf(SECTIONS, path), path
    assert "enc::" not in json.dumps(payload)


def _create(organization, version=1, *, is_active=True):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=is_active,
        **copy.deepcopy(SECTIONS),
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


@pytest.fixture
def clear_config(organization):
    return _create(organization)


@pytest.fixture
def encrypted_config(clear_config):
    encrypt_stored_org_config_secrets()
    clear_config.refresh_from_db()
    _assert_encrypted(clear_config)
    return clear_config


def _key_policy(auth_client, organization):
    api_key = AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gateway-{uuid.uuid4()}",
        name="Synthetic key",
    )
    response = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "one-key",
            "scope": "key",
            "mode": "monitor",
            "applied_keys": [str(api_key.id)],
            "checks": [
                {"name": "secret-detection", "enabled": True, "action": "block"}
            ],
        },
        format="json",
    )
    assert response.status_code == 200, response.json()


# ---------------------------------------------------------------------------
# What the gateway receives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key_policy", [False, True])
def test_a_push_sends_what_it_sent_before_the_backfill(
    auth_client, organization, clear_config, client, key_policy
):
    if key_policy:
        _key_policy(auth_client, organization)
    client.reset_mock()
    org_id = str(organization.id)
    assert push_org_config(org_id, _active(organization)) is True
    assert encrypt_stored_org_config_secrets()["values_encrypted"] == len(
        ENCRYPTED_LEAVES
    )

    active = _active(organization)
    _assert_encrypted(active)
    assert push_org_config(org_id, active) is True

    before, after = (call.args[1] for call in client.set_org_config.call_args_list)
    _assert_clear(after)
    assert after == before
    assert ("key_policies" in after["guardrails"]) is key_policy
    # Neither the row nor the instance, which a caller may save, is decrypted.
    _assert_encrypted(active)
    _assert_encrypted(_active(organization))


def test_the_recovery_push_sends_clear_values(encrypted_config, client):
    push_all_org_configs()

    _assert_clear(client.set_org_config.call_args.args[1])


def test_the_bulk_sync_serves_clear_values(organization, encrypted_config):
    token = "0123456789abcdef0123456789abcdef"
    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", token):
        response = api.get("/agentcc/org-configs/bulk/")

    assert response.status_code == 200
    _assert_clear(response.json()["result"][str(organization.id)])


def test_a_version_saved_by_the_writer_is_pushed_in_clear(
    organization, clear_config, client
):
    # A connector or MCP credential change saves through the writer, which
    # encrypts the secrets of every section of the new version.
    config, warnings = write_config_version_with(
        organization, lambda cfg: None, ledger_status="unknown"
    )

    assert config.version == 2
    assert warnings == []
    _assert_encrypted(_active(organization))
    _assert_clear(client.set_org_config.call_args.args[1])


@pytest.mark.parametrize("stored", ["clear", "encrypted"])
def test_while_an_older_release_may_run_the_writer_stores_what_it_can_push(
    organization, clear_config, client, settings, stored
):
    if stored == "encrypted":
        encrypt_stored_org_config_secrets()
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = False

    write_config_version_with(organization, lambda cfg: None, ledger_status="unknown")

    # v1.68.0 pushes the stored sections as they are.
    assert _active(organization).version == 2
    _assert_clear(_sections_of(_active(organization)))
    _assert_clear(client.set_org_config.call_args.args[1])

    # The next save after the setting is removed encrypts them.
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    write_config_version_with(organization, lambda cfg: None, ledger_status="unknown")

    _assert_encrypted(_active(organization))
    _assert_clear(client.set_org_config.call_args.args[1])


def test_the_writer_leaves_a_secret_it_cannot_decrypt_as_it_is(
    organization, clear_config, client, settings
):
    foreign = Fernet(Fernet.generate_key()).encrypt(json.dumps({"v": "x"}).encode())
    unreadable = "enc::" + foreign.decode()
    clear_config.cache["redis"]["password"] = unreadable
    clear_config.save()
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = False

    write_config_version_with(organization, lambda cfg: None, ledger_status="unknown")

    cache = _active(organization).cache
    assert cache["redis"]["password"] == unreadable
    assert cache["s3"]["secret_access_key"] == "s3-clear-1"


def test_validating_a_version_leaves_it_encrypted(encrypted_config):
    validate_org_config(encrypted_config)
    encrypted_config.save()

    encrypted_config.refresh_from_db()
    _assert_encrypted(encrypted_config)


def test_an_unreadable_secret_is_left_out_of_the_payload(organization, clear_config):
    foreign = Fernet(Fernet.generate_key()).encrypt(json.dumps({"v": "x"}).encode())
    clear_config.cache["redis"]["password"] = "enc::" + foreign.decode()

    payload = _build_payload(str(organization.id), clear_config)

    assert payload["cache"]["redis"] == {"address": "cache.example.com:6379"}
    assert payload["cache"]["s3"]["secret_access_key"] == "s3-clear-1"


# ---------------------------------------------------------------------------
# What a read shows and a save keeps
# ---------------------------------------------------------------------------


def test_a_read_shows_what_it_showed_before(clear_config):
    before = AgentccOrgConfigSerializer(clear_config).data
    encrypt_stored_org_config_secrets()
    clear_config.refresh_from_db()

    after = AgentccOrgConfigSerializer(clear_config).data

    for section in INLINE_SECTIONS:
        assert after[section] == before[section]
    assert "enc::" not in json.dumps(after, default=str)


def test_an_unreadable_alert_url_reads_as_the_placeholder(clear_config):
    foreign = Fernet(Fernet.generate_key()).encrypt(json.dumps({"v": "x"}).encode())
    clear_config.alerting["channels"][0]["url"] = "enc::" + foreign.decode()

    shown = AgentccOrgConfigSerializer(clear_config).data["alerting"]

    assert shown["channels"][0]["url"] == ENCRYPTED_SENTINEL


@pytest.mark.parametrize("index", [0, 1])
def test_editing_a_channel_as_read_keeps_its_encrypted_url(
    auth_client, organization, encrypted_config, client, index
):
    shown = AgentccOrgConfigSerializer(encrypted_config).data["alerting"]["channels"]
    channel = {**shown[index], "name": "renamed"}
    stored = encrypted_config.alerting["channels"][index]
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        response = auth_client.post(
            UPDATE_CHANNEL,
            {"name": shown[index]["name"], "channel": channel},
            format="json",
        )

    assert response.status_code == 200, response.content
    saved = _active(organization)
    assert saved.version == 2
    assert saved.alerting["channels"][index] == {**stored, "name": "renamed"}
    pushed = client.set_org_config.call_args.args[1]["alerting"]["channels"][index]
    assert pushed["url"] == SECTIONS["alerting"]["channels"][index]["url"]


def test_a_patch_of_the_encrypted_sections_keeps_their_secrets(
    auth_client, organization, encrypted_config, client
):
    patch_body = {
        "alerting": {"enabled": False},
        "cache": {"default_ttl": 30},
        "audit": {"min_severity": "warning"},
        "a2a": {"card": {"name": "card"}},
    }
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        response = auth_client.post(UPDATE_CONFIG, patch_body, format="json")

    assert response.status_code == 200, response.content
    saved = _active(organization)
    assert saved.version == 2
    _assert_encrypted(saved)
    _assert_clear(client.set_org_config.call_args.args[1])


def test_an_encrypted_url_is_checked_as_the_url_it_holds(encrypted_config):
    assert outbound_settings.alerting_settings_error(encrypted_config.alerting) is None
    encrypted_config.alerting["channels"][0]["url"] = _encrypt("http://10.0.0.1/x")

    reason = outbound_settings.alerting_settings_error(encrypted_config.alerting)

    assert reason == "alerting.channels[0].url must be an https URL"


def test_an_encrypted_version_can_be_activated(
    auth_client, organization, encrypted_config, client
):
    AgentccOrgConfig.no_workspace_objects.filter(pk=encrypted_config.pk).update(
        is_active=False
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=2, is_active=True
    )

    response = auth_client.post(f"{ORG_CONFIGS}{encrypted_config.pk}/activate/")

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert active.pk == encrypted_config.pk
    _assert_encrypted(active)
    _assert_clear(client.set_org_config.call_args.args[1])


def test_encrypting_a_credential_is_not_shown_as_a_change(
    auth_client, organization, encrypted_config
):
    newer = _create(organization, version=2, is_active=False)

    response = auth_client.get(
        f"{ORG_CONFIGS}{newer.pk}/diff/?compare_to={encrypted_config.pk}"
    )

    assert response.status_code == 200, response.content
    body = response.content.decode()
    assert "credentials_changed" not in body
    assert "enc::" not in body


# ---------------------------------------------------------------------------
# Ciphertext a request sends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "make_body"),
    [
        (
            UPDATE_CONFIG,
            lambda blob: {
                "audit": {
                    "sinks": [
                        {
                            "type": "webhook",
                            "url": "https://elsewhere.example.com",
                            "headers": {"X-Any": blob},
                        }
                    ]
                }
            },
        ),
        (
            ORG_CONFIGS,
            lambda blob: {
                "a2a": {
                    "agents": {
                        "helper": {
                            "url": "https://elsewhere.example.com",
                            "auth": {"type": "bearer", "token": blob},
                        }
                    }
                }
            },
        ),
        (
            UPDATE_CHANNEL,
            lambda blob: {
                "name": "hook",
                "channel": {
                    "name": "hook",
                    "type": "webhook",
                    "url": "https://elsewhere.example.com/hook",
                    "headers": {"X-Any": blob},
                },
            },
        ),
    ],
    ids=["update-config", "org-configs", "alert-channel"],
)
def test_ciphertext_a_request_sends_is_refused(
    auth_client, organization, encrypted_config, client, url, make_body
):
    # Saved, it would be decrypted and sent to the address the request names.
    blob = encrypted_config.cache["redis"]["password"]
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        response = auth_client.post(url, make_body(blob), format="json")

    assert response.status_code == 400, response.content
    assert "stored credentials are kept in" in response.content.decode()
    assert _active(organization).version == 1
    client.set_org_config.assert_not_called()
