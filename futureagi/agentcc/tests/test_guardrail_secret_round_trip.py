"""Guardrail credentials survive a read, a save of what was read, and the upgrade.

The Guardrails page posts the guardrails section it read back on every save,
so whatever a read masks must be restored by the save, and nothing else may
be masked.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from agentcc.guardrail_settings import DESTINATION_FINGERPRINT_KEY
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import (
    AgentccGuardrailPolicySerializer,
    _decrypt_secrets,
)
from agentcc.services.config_push import _build_payload, _registry_name
from agentcc.services.org_config_secrets import (
    encrypt_stored_guardrail_secrets,
    mask_guardrail_secrets,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from integrations.services.credentials import CredentialManager

PANGEA_TOKEN = "pts_synthetic_round_trip_token"


def _active_config(org):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )


def _read_guardrails(client, config):
    resp = client.get(f"/agentcc/org-configs/{config.id}/")
    assert resp.status_code == 200, resp.json()
    return resp.json()["result"]["guardrails"]


def _save_guardrails(client, guardrails):
    resp = client.post(
        "/agentcc/org-configs/", {"guardrails": guardrails}, format="json"
    )
    assert resp.status_code in (200, 201), resp.json()


def _pushed_check(org, name):
    payload = _build_payload(str(org.id), _active_config(org))
    return payload["guardrails"]["checks"][_registry_name(name)]


def _without_fingerprint(secrets):
    """A decrypted blob without the destination fingerprint a save records."""
    return {
        name: {k: v for k, v in bucket.items() if k != DESTINATION_FINGERPRINT_KEY}
        for name, bucket in secrets.items()
    }


def test_mask_leaves_check_names_and_non_credential_fields_alone():
    guardrails = {
        "checks": {
            "secret-detection": {
                "enabled": True,
                "action": "block",
                "config": {"types": ["aws_access_key"], "max_secrets": 5},
                "_policy": "policy-id",
            },
            "pangea-guard": {
                "enabled": True,
                "config": {"provider": "pangea", "token": PANGEA_TOKEN},
            },
        },
        "rules": [{"name": "secrets-detector", "config": {"password": "p"}}],
    }

    masked: Any = mask_guardrail_secrets(guardrails)

    assert (
        masked["checks"]["secret-detection"] == guardrails["checks"]["secret-detection"]
    )
    assert masked["checks"]["pangea-guard"]["config"] == {
        "provider": "pangea",
        "token": ENCRYPTED_SENTINEL,
    }
    assert masked["rules"][0] == {
        "name": "secrets-detector",
        "config": {"password": ENCRYPTED_SENTINEL},
    }
    # Non-string values are never credentials.
    assert mask_guardrail_secrets({"checks": {"x": {"config": {"token": 5}}}}) == {
        "checks": {"x": {"config": {"token": 5}}}
    }


@pytest.mark.django_db
def test_secret_detection_check_survives_a_read_and_save_back(auth_client, user):
    org = user.organization
    _save_guardrails(
        auth_client,
        {
            "checks": {
                "secret-detection": {
                    "enabled": True,
                    "action": "block",
                    "config": {"types": ["aws_access_key"], "max_secrets": 5},
                }
            }
        },
    )

    read = _read_guardrails(auth_client, _active_config(org))
    check = read["checks"]["secret-detection"]
    assert check["enabled"] is True
    assert check["action"] == "block"
    assert check["config"]["max_secrets"] == 5

    _save_guardrails(auth_client, read)

    pushed = _pushed_check(org, "secret-detection")
    assert pushed["enabled"] is True
    assert pushed["action"] == "block"
    assert pushed["config"]["max_secrets"] == 5
    assert pushed["config"]["types"] == ["aws_access_key"]


def _legacy_pangea_rows(org):
    """Rows as saved before ``token`` was a sensitive key: plain text in both."""
    check = {
        "name": "pangea-guard",
        "enabled": True,
        "action": "block",
        "config": {"provider": "pangea", "token": PANGEA_TOKEN},
    }
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=org,
        name="__ui_guardrails__",
        checks=[dict(check, config=dict(check["config"]))],
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        is_active=True,
    )
    entry = {k: v for k, v in check.items() if k != "name"}
    entry["config"] = dict(check["config"])
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        guardrails={"checks": {"pangea-guard": {**entry, "_policy": str(policy.id)}}},
    )
    return policy, config


@pytest.mark.django_db
def test_legacy_plain_text_token_survives_a_read_and_save_without_migration(
    auth_client, user
):
    org = user.organization
    _, config = _legacy_pangea_rows(org)

    read = _read_guardrails(auth_client, config)
    assert read["checks"]["pangea-guard"]["config"]["token"] == ENCRYPTED_SENTINEL
    assert PANGEA_TOKEN not in str(read)

    _save_guardrails(auth_client, read)

    assert _pushed_check(org, "pangea-guard")["config"]["token"] == PANGEA_TOKEN
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=org, name="__ui_guardrails__", deleted=False
    )
    assert _without_fingerprint(_decrypt_secrets(policy.encrypted_check_configs)) == {
        "pangea-guard": {"token": PANGEA_TOKEN}
    }
    assert PANGEA_TOKEN not in str(policy.checks)


@pytest.mark.django_db
def test_upgrade_migration_encrypts_legacy_tokens_and_a_save_keeps_them(
    auth_client, user
):
    org = user.organization
    policy, config = _legacy_pangea_rows(org)
    unlinked = AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=0,
        is_active=False,
        guardrails={
            "checks": {
                "pangea-guard": {"config": {"provider": "pangea", "token": "other"}}
            }
        },
    )

    stats = encrypt_stored_guardrail_secrets(
        AgentccGuardrailPolicy, AgentccOrgConfig, batch_size=1
    )
    assert stats == {"policy_values": 1, "config_values": 1}

    policy.refresh_from_db()
    config.refresh_from_db()
    unlinked.refresh_from_db()
    assert policy.checks[0]["config"]["token"] == ENCRYPTED_SENTINEL
    assert _decrypt_secrets(policy.encrypted_check_configs) == {
        "pangea-guard": {"token": PANGEA_TOKEN}
    }
    assert (
        config.guardrails["checks"]["pangea-guard"]["config"]["token"]
        == ENCRYPTED_SENTINEL
    )
    # No linked policy can restore it, so it is left as the push sends it.
    assert unlinked.guardrails["checks"]["pangea-guard"]["config"]["token"] == "other"
    # A push still sends the token, before and after a read and save back.
    assert _pushed_check(org, "pangea-guard")["config"]["token"] == PANGEA_TOKEN
    _save_guardrails(auth_client, _read_guardrails(auth_client, config))
    assert _pushed_check(org, "pangea-guard")["config"]["token"] == PANGEA_TOKEN

    # A second run changes nothing.
    assert encrypt_stored_guardrail_secrets(
        AgentccGuardrailPolicy, AgentccOrgConfig
    ) == {"policy_values": 0, "config_values": 0}


@pytest.mark.django_db
def test_migration_keeps_existing_blob_and_leaves_undecryptable_rows(user):
    org = user.organization
    kept = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=org,
        name="partner",
        checks=[
            {"name": "a", "config": {"api_key": ENCRYPTED_SENTINEL}},
            {"name": "b", "config": {"client_secret": "plain-b"}},
        ],
        encrypted_check_configs=CredentialManager.encrypt({"a": {"api_key": "ka"}}),
    )
    broken = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=org,
        name="broken",
        checks=[{"name": "c", "config": {"token": "plain-c"}}],
        encrypted_check_configs=b"not-a-blob",
    )

    encrypt_stored_guardrail_secrets(AgentccGuardrailPolicy, AgentccOrgConfig)

    kept.refresh_from_db()
    broken.refresh_from_db()
    assert _decrypt_secrets(kept.encrypted_check_configs) == {
        "a": {"api_key": "ka"},
        "b": {"client_secret": "plain-b"},
    }
    assert kept.checks[1]["config"]["client_secret"] == ENCRYPTED_SENTINEL
    assert broken.checks[0]["config"]["token"] == "plain-c"


@pytest.mark.django_db
def test_top_level_secret_is_kept_on_a_second_save(user):
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization, name="partner", checks=[]
    )
    serializer = AgentccGuardrailPolicySerializer()
    serializer.update(
        policy,
        {
            "checks": [
                {
                    "name": "crowdstrike-aidr",
                    "client_id": "cid-1",
                    "config": {"provider": "crowdstrike", "client_secret": "cs-1"},
                }
            ]
        },
    )
    policy.refresh_from_db()
    assert policy.checks[0]["client_id"] == ENCRYPTED_SENTINEL

    # The second save sends back what a read shows.
    shown: Any = mask_guardrail_secrets({"rules": policy.checks})
    serializer.update(policy, {"checks": shown["rules"]})
    policy.refresh_from_db()
    assert _without_fingerprint(_decrypt_secrets(policy.encrypted_check_configs)) == {
        "crowdstrike-aidr": {"client_id": "cid-1", "client_secret": "cs-1"}
    }


@pytest.mark.django_db
def test_data_migration_runs_with_historical_models(user):
    org = user.organization
    policy, config = _legacy_pangea_rows(org)
    migration = importlib.import_module(
        "agentcc.migrations.0032_encrypt_plaintext_guardrail_credentials"
    )
    state = MigrationLoader(connection).project_state(
        ("prism", "0032_encrypt_plaintext_guardrail_credentials")
    )

    migration.encrypt_plaintext_guardrail_credentials(state.apps, None)

    policy.refresh_from_db()
    config.refresh_from_db()
    assert _decrypt_secrets(policy.encrypted_check_configs) == {
        "pangea-guard": {"token": PANGEA_TOKEN}
    }
    assert policy.checks[0]["config"]["token"] == ENCRYPTED_SENTINEL
    assert (
        config.guardrails["checks"]["pangea-guard"]["config"]["token"]
        == ENCRYPTED_SENTINEL
    )
    assert _pushed_check(org, "pangea-guard")["config"]["token"] == PANGEA_TOKEN


@pytest.mark.django_db
def test_migration_leaves_plain_text_when_it_cannot_encrypt(user, settings):
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="partner",
        checks=[{"name": "c", "config": {"token": "plain-c"}}],
    )
    settings.INTEGRATION_ENCRYPTION_KEY = ""

    stats = encrypt_stored_guardrail_secrets(AgentccGuardrailPolicy, AgentccOrgConfig)

    assert stats == {"policy_values": 0, "config_values": 0}
    policy.refresh_from_db()
    assert policy.checks[0]["config"]["token"] == "plain-c"
    assert not policy.encrypted_check_configs


@pytest.mark.django_db
def test_migration_keeps_a_key_whose_places_in_one_check_disagree(user):
    """The blob holds one value per check and key: two values stay plain."""
    org = user.organization
    two_plain = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=org,
        name="two-plain",
        checks=[
            {
                "name": "pangea-guard",
                "token": "top-value",
                "config": {"provider": "pangea", "token": "config-value"},
            }
        ],
    )
    plain_and_placeholder = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=org,
        name="plain-and-placeholder",
        checks=[
            {
                "name": "crowdstrike-aidr",
                "client_secret": ENCRYPTED_SENTINEL,
                "config": {"client_id": "cid", "client_secret": "config-secret"},
            }
        ],
        encrypted_check_configs=CredentialManager.encrypt(
            {"crowdstrike-aidr": {"client_secret": "held-secret"}}
        ),
    )
    same_value = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=org,
        name="same-value",
        checks=[
            {
                "name": "pangea-guard",
                "token": "one-value",
                "config": {"provider": "pangea", "token": "one-value"},
            }
        ],
    )

    stats = encrypt_stored_guardrail_secrets(AgentccGuardrailPolicy, AgentccOrgConfig)

    two_plain.refresh_from_db()
    plain_and_placeholder.refresh_from_db()
    same_value.refresh_from_db()
    assert two_plain.checks[0]["token"] == "top-value"
    assert two_plain.checks[0]["config"]["token"] == "config-value"
    assert two_plain.encrypted_check_configs is None
    # Only the key that agrees moves; the disagreeing one keeps both values.
    assert plain_and_placeholder.checks[0]["config"]["client_id"] == ENCRYPTED_SENTINEL
    assert plain_and_placeholder.checks[0]["config"]["client_secret"] == "config-secret"
    assert _decrypt_secrets(plain_and_placeholder.encrypted_check_configs) == {
        "crowdstrike-aidr": {"client_secret": "held-secret", "client_id": "cid"}
    }
    assert same_value.checks[0]["token"] == ENCRYPTED_SENTINEL
    assert same_value.checks[0]["config"]["token"] == ENCRYPTED_SENTINEL
    assert _decrypt_secrets(same_value.encrypted_check_configs) == {
        "pangea-guard": {"token": "one-value"}
    }
    assert stats == {"policy_values": 2, "config_values": 0}
    assert encrypt_stored_guardrail_secrets(
        AgentccGuardrailPolicy, AgentccOrgConfig
    ) == {"policy_values": 0, "config_values": 0}
