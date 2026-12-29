"""Stored guardrail credentials go only to the destination they were saved for."""

import json

import pytest
from cryptography.fernet import Fernet

from agentcc.guardrail_settings import (
    DESTINATION_FINGERPRINT_KEY,
    destination_fingerprint,
    without_client_policy_refs,
)
from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.config_push import _build_payload
from integrations.services.credentials import CredentialManager

CHECK = "lakera-guard"
SECRET = "sk-stored-lakera"
STORED_ENDPOINT = "https://api.lakera.example/v2"
OTHER_ENDPOINT = "https://elsewhere.example/v2"


@pytest.fixture
def policy(db, settings, organization):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="lakera-destination",
        checks=[
            {
                "name": CHECK,
                "config": {"endpoint": STORED_ENDPOINT, "api_key": "__encrypted__"},
            }
        ],
        encrypted_check_configs=CredentialManager.encrypt({CHECK: {"api_key": SECRET}}),
    )


def _guardrails(shape, policy, endpoint):
    check = {
        "enabled": True,
        "action": "block",
        "_policy": str(policy.id),
        "config": {"endpoint": endpoint, "api_key": "__encrypted__"},
    }
    if shape == "rules":
        return {"rules": [{"name": CHECK, **check}]}
    if shape == "checks-map":
        return {"checks": {CHECK: check}}
    return {"checks": [{"name": CHECK, **check}]}


def _pushed_config(organization, guardrails):
    config = AgentccOrgConfig(organization=organization, guardrails=guardrails)
    payload = _build_payload(str(organization.id), config)
    return payload, payload["guardrails"]["checks"][CHECK]["config"]


@pytest.mark.parametrize("shape", ["rules", "checks-map", "checks-list"])
def test_credential_is_filled_for_the_stored_destination(organization, policy, shape):
    _, cfg = _pushed_config(organization, _guardrails(shape, policy, STORED_ENDPOINT))

    assert cfg["api_key"] == SECRET


@pytest.mark.parametrize("shape", ["rules", "checks-map", "checks-list"])
def test_credential_is_not_filled_for_another_destination(organization, policy, shape):
    payload, cfg = _pushed_config(
        organization, _guardrails(shape, policy, OTHER_ENDPOINT)
    )

    assert "api_key" not in cfg
    assert SECRET not in json.dumps(payload)


def test_an_added_destination_field_also_blocks_the_fill(organization, policy):
    guardrails = _guardrails("checks-map", policy, STORED_ENDPOINT)
    guardrails["checks"][CHECK]["config"]["base_url"] = OTHER_ENDPOINT

    payload, cfg = _pushed_config(organization, guardrails)

    assert "api_key" not in cfg
    assert SECRET not in json.dumps(payload)


def test_a_saved_version_with_another_destination_is_not_filled_on_activate(
    organization, policy
):
    # Activating re-pushes a stored version through the same payload builder.
    saved = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=99,
        is_active=False,
        guardrails=_guardrails("checks-map", policy, OTHER_ENDPOINT),
    )

    payload = _build_payload(str(organization.id), saved)

    assert SECRET not in json.dumps(payload)


@pytest.mark.parametrize("shape", ["rules", "checks-map", "checks-list"])
def test_submitted_policy_links_are_removed(policy, shape):
    cleaned = without_client_policy_refs(_guardrails(shape, policy, OTHER_ENDPOINT))

    assert "_policy" not in json.dumps(cleaned)
    assert OTHER_ENDPOINT in json.dumps(cleaned)


def test_guardrails_without_policy_links_are_unchanged():
    value = {"checks": {CHECK: {"config": {"endpoint": STORED_ENDPOINT}}}}

    assert without_client_policy_refs(value) == value


@pytest.mark.parametrize(
    "key, value",
    [
        ("project_id", "another-project"),
        ("baseUrl", OTHER_ENDPOINT),
        ("webhook_url", OTHER_ENDPOINT),
        ("api-host", "elsewhere.example"),
        ("Region", "far-away-1"),
    ],
)
def test_any_destination_key_spelling_blocks_the_fill(organization, policy, key, value):
    guardrails = _guardrails("checks-map", policy, STORED_ENDPOINT)
    guardrails["checks"][CHECK]["config"][key] = value

    payload, cfg = _pushed_config(organization, guardrails)

    assert "api_key" not in cfg
    assert SECRET not in json.dumps(payload)


def test_a_non_destination_setting_keeps_the_credential(organization, policy):
    guardrails = _guardrails("checks-map", policy, STORED_ENDPOINT)
    guardrails["checks"][CHECK]["config"]["threshold_mode"] = "strict"

    _, cfg = _pushed_config(organization, guardrails)

    assert cfg["api_key"] == SECRET


def test_policy_links_inside_key_policies_are_removed(policy):
    value = {
        "checks": {},
        "key_policies": [{"checks": [{"name": CHECK, "_policy": str(policy.id)}]}],
    }

    assert "_policy" not in json.dumps(without_client_policy_refs(value))


def _policy_update(policy, endpoint, **extra):
    from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer

    config = {"endpoint": endpoint, "api_key": "__encrypted__", **extra}
    AgentccGuardrailPolicySerializer().update(
        policy, {"checks": [{"name": CHECK, "config": config}]}
    )
    policy.refresh_from_db()
    if not policy.encrypted_check_configs:
        return {}
    return CredentialManager.decrypt(bytes(policy.encrypted_check_configs))


def test_policy_edit_keeps_the_secret_for_the_same_destination(policy):
    secrets = _policy_update(policy, STORED_ENDPOINT)

    assert secrets == {
        CHECK: {
            "api_key": SECRET,
            DESTINATION_FINGERPRINT_KEY: destination_fingerprint(
                {"endpoint": STORED_ENDPOINT}
            ),
        }
    }


def test_policy_edit_to_another_destination_drops_the_kept_secret(policy):
    secrets = _policy_update(policy, OTHER_ENDPOINT)

    assert SECRET not in json.dumps(secrets)


def test_policy_edit_adding_a_destination_key_drops_the_kept_secret(policy):
    secrets = _policy_update(policy, STORED_ENDPOINT, region="far-away-1")

    assert SECRET not in json.dumps(secrets)


def _synced(policy, endpoint):
    """The list shape guardrail sync saves and the UI sends back unchanged."""
    return {
        "checks": [
            {
                "name": CHECK,
                "enabled": True,
                "_policy": str(policy.id),
                "config": {"endpoint": endpoint, "api_key": "__encrypted__"},
            }
        ]
    }


def test_a_routing_only_save_keeps_saved_links_and_credentials(organization, policy):
    stored = _synced(policy, STORED_ENDPOINT)

    kept = without_client_policy_refs(_synced(policy, STORED_ENDPOINT), stored)
    _, cfg = _pushed_config(organization, kept)

    assert kept == stored
    assert cfg["api_key"] == SECRET


def test_a_changed_link_is_removed(policy):
    stored = _synced(policy, STORED_ENDPOINT)
    submitted = _synced(policy, STORED_ENDPOINT)
    submitted["checks"][0]["_policy"] = "00000000-0000-0000-0000-000000000001"

    assert "_policy" not in json.dumps(without_client_policy_refs(submitted, stored))


def test_a_link_for_a_name_saved_twice_is_removed(policy):
    stored = _synced(policy, STORED_ENDPOINT)
    stored["checks"].append({**stored["checks"][0], "_policy": "another-policy"})

    cleaned = without_client_policy_refs(_synced(policy, STORED_ENDPOINT), stored)

    assert "_policy" not in json.dumps(cleaned)


def test_key_policies_alias_links_are_removed(policy):
    value = {"keyPolicies": [{"checks": [{"name": CHECK, "_policy": str(policy.id)}]}]}

    assert "_policy" not in json.dumps(without_client_policy_refs(value, value))


def test_an_unlinked_placeholder_is_not_forwarded(organization):
    config = {"endpoint": STORED_ENDPOINT, "api_key": "__encrypted__"}
    guardrails = {"checks": {CHECK: {"enabled": True, "config": config}}}

    payload, cfg = _pushed_config(organization, guardrails)

    assert "api_key" not in cfg
    assert "__encrypted__" not in json.dumps(payload)


@pytest.mark.parametrize("endpoint", [STORED_ENDPOINT, OTHER_ENDPOINT])
def test_a_name_saved_twice_on_the_policy_is_never_filled(
    organization, policy, endpoint
):
    saved = {"endpoint": STORED_ENDPOINT, "api_key": "__encrypted__"}
    moved = {"endpoint": OTHER_ENDPOINT, "api_key": "__encrypted__"}
    policy.checks = [{"name": CHECK, "config": saved}, {"name": CHECK, "config": moved}]
    policy.save(update_fields=["checks"])

    payload, cfg = _pushed_config(
        organization, _guardrails("checks-list", policy, endpoint)
    )

    assert "api_key" not in cfg
    assert SECRET not in json.dumps(payload)


def test_policy_edit_with_a_repeated_name_keeps_no_secret(policy):
    from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer

    same = {"endpoint": STORED_ENDPOINT, "api_key": "__encrypted__"}
    other = {"endpoint": OTHER_ENDPOINT, "api_key": "__encrypted__"}
    AgentccGuardrailPolicySerializer().update(
        policy,
        {"checks": [{"name": CHECK, "config": same}, {"name": CHECK, "config": other}]},
    )
    policy.refresh_from_db()

    assert SECRET not in json.dumps(
        CredentialManager.decrypt(bytes(policy.encrypted_check_configs))
        if policy.encrypted_check_configs
        else {}
    )


def test_a_single_rule_update_keeps_only_the_saved_link(policy):
    saved = {"rules": [{"name": CHECK, "_policy": str(policy.id), "config": {}}]}
    submitted = {"_policy": "00000000-0000-0000-0000-000000000001", "config": {}}

    kept = without_client_policy_refs({"rules": [{**submitted, "name": CHECK}]}, saved)[
        "rules"
    ][0]
    same = without_client_policy_refs(
        {"rules": [{**submitted, "_policy": str(policy.id), "name": CHECK}]}, saved
    )["rules"][0]

    assert "_policy" not in kept
    assert same["_policy"] == str(policy.id)
