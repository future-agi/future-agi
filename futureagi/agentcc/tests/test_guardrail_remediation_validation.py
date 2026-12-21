"""config.remediation must be a mode the gateway supports (mask, redact, hash)."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework.exceptions import ValidationError

from agentcc.guardrail_config_validation import (
    REMEDIATION_MODES,
    guardrails_remediation_error,
    remediation_error,
)
from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer
from agentcc.serializers.org_config import AgentccOrgConfigWriteSerializer
from agentcc.services.guardrail_sync import sync_guardrail_policies

BAD_VALUES = ["masc", "", "block", None, 1, ["mask"]]


def test_supported_modes_match_gateway_parser():
    assert set(REMEDIATION_MODES) == {"mask", "redact", "hash"}


@pytest.mark.parametrize("mode", REMEDIATION_MODES)
def test_helper_accepts_supported_modes(mode):
    assert remediation_error("pii-detection", {"remediation": mode}) is None


def test_helper_allows_missing_and_ignores_custom_checks():
    assert remediation_error("pii-detection", {}) is None
    assert remediation_error("pii-detection", None) is None
    assert remediation_error("my-custom-check", {"remediation": "x"}) is None


@pytest.mark.parametrize("value", BAD_VALUES)
def test_helper_refuses_other_values_and_names_check(value):
    reason = remediation_error("pii-detection", {"remediation": value})
    assert reason is not None
    assert "pii-detection" in reason
    for mode in REMEDIATION_MODES:
        assert mode in reason


def _org(guardrails):
    return AgentccOrgConfigWriteSerializer(data={"guardrails": guardrails})


def _org_checks(remediation):
    return {
        "checks": {
            "pii-detection": {
                "enabled": True,
                "action": "block",
                "config": {"remediation": remediation},
            }
        }
    }


@pytest.mark.django_db
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
def test_org_config_save_accepts_supported_modes(mode):
    serializer = _org(_org_checks(mode))
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
def test_org_config_save_allows_missing_remediation():
    guardrails = _org_checks("mask")
    del guardrails["checks"]["pii-detection"]["config"]["remediation"]
    serializer = _org(guardrails)
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
@pytest.mark.parametrize("value", ["masc", "block", ""])
def test_org_config_save_refuses_mistyped_remediation(value):
    serializer = _org(_org_checks(value))
    assert not serializer.is_valid()
    message = str(serializer.errors["guardrails"])
    assert "pii-detection" in message
    assert "mask, redact, hash" in message


def test_org_rules_list_and_pair_config_are_checked():
    rules = {"rules": [{"name": "pii-detector", "config": [["remediation", "masc"]]}]}
    assert "pii-detector" in guardrails_remediation_error(rules)
    checks = {"checks": [{"name": "pii-detection", "config": {"remediation": "x"}}]}
    assert "pii-detection" in guardrails_remediation_error(checks)


def test_org_disabled_check_is_not_checked():
    guardrails = _org_checks("masc")
    guardrails["checks"]["pii-detection"]["enabled"] = False
    assert guardrails_remediation_error(guardrails) is None


def _policy_data(remediation, scope="global"):
    return {
        "name": "remediation-policy",
        "scope": scope,
        "checks": [
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "block",
                "config": {"remediation": remediation},
            }
        ],
    }


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "project"])
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
def test_policy_create_accepts_supported_modes(scope, mode):
    serializer = AgentccGuardrailPolicySerializer(data=_policy_data(mode, scope))
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "project"])
@pytest.mark.parametrize("value", ["masc", "block", 1])
def test_policy_create_refuses_mistyped_remediation(scope, value):
    serializer = AgentccGuardrailPolicySerializer(data=_policy_data(value, scope))
    assert not serializer.is_valid()
    message = str(serializer.errors["checks"])
    assert "pii-detection" in message
    assert "mask, redact, hash" in message
    assert AgentccGuardrailPolicy.objects.count() == 0


@pytest.mark.parametrize("mode", REMEDIATION_MODES)
def test_policy_update_accepts_supported_modes(mode):
    policy = AgentccGuardrailPolicy(scope="global", checks=[])
    serializer = AgentccGuardrailPolicySerializer(
        policy, data={"checks": _policy_data(mode)["checks"]}, partial=True
    )
    assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize("value", ["masc", "block"])
def test_policy_update_refuses_mistyped_remediation(value):
    policy = AgentccGuardrailPolicy(scope="global", checks=[])
    serializer = AgentccGuardrailPolicySerializer(
        policy, data={"checks": _policy_data(value)["checks"]}, partial=True
    )
    assert not serializer.is_valid()
    assert "pii-detection" in str(serializer.errors["checks"])
    assert policy.checks == []


GATEWAY = "/agentcc/gateways/default"
SUPPORT_MESSAGE = "remediation must be one of: mask, redact, hash."


def _check(remediation, **fields):
    return {
        "enabled": True,
        "action": "block",
        "confidence_threshold": 0.8,
        "config": {"remediation": remediation},
        **fields,
    }


def _rule(remediation, **fields):
    return {
        "name": "pii-detection",
        "enabled": True,
        "action": "block",
        "threshold": 0.8,
        "config": {"remediation": remediation},
        **fields,
    }


def _stored(organization):
    return list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).values_list("version", "is_active", "guardrails")
    )


def _seed(organization, guardrails):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails=guardrails
    )
    return _stored(organization)


def _assert_refused(response, before, organization):
    assert response.status_code == 400, response.json()
    body = response.content.decode()
    assert "pii-detection" in body
    assert SUPPORT_MESSAGE in body
    assert _stored(organization) == before


# update-guardrail: the checks-map branch depends on the
# _require_supported_remediation(checks[key], key) call, the rules branch on
# _require_supported_remediation(updated, guardrail_name).
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("shape", ["map", "rules"])
@pytest.mark.parametrize("value", ["masc", "block", ""])
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_refuses_mistyped_remediation(
    push, auth_client, organization, shape, value
):
    guardrails = {"checks": {"pii-detection": _check("mask")}}
    if shape == "rules":
        guardrails = {"rules": [_rule("mask")]}
    before = _seed(organization, guardrails)
    response = auth_client.post(
        f"{GATEWAY}/update-guardrail/",
        {"name": "pii-detection", "config": {"config": {"remediation": value}}},
        format="json",
    )
    _assert_refused(response, before, organization)
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("shape", ["map", "rules"])
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_accepts_supported_modes(
    push, auth_client, organization, shape, mode
):
    guardrails = {"checks": {"pii-detection": _check("mask")}}
    if shape == "rules":
        guardrails = {"rules": [_rule("mask")]}
    _seed(organization, guardrails)
    response = auth_client.post(
        f"{GATEWAY}/update-guardrail/",
        {"name": "pii-detection", "config": {"config": {"remediation": mode}}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    push.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_allows_mistyped_value_on_disabled_check(
    push, auth_client, organization
):
    _seed(organization, {"checks": {"pii-detection": _check("mask")}})
    response = auth_client.post(
        f"{GATEWAY}/update-guardrail/",
        {
            "name": "pii-detection",
            "config": {"enabled": False, "config": {"remediation": "masc"}},
        },
        format="json",
    )
    assert response.status_code == 200, response.json()


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_ignores_custom_check_remediation(
    push, auth_client, organization
):
    _seed(organization, {"checks": {"pii-detection": _check("mask")}})
    response = auth_client.post(
        f"{GATEWAY}/update-guardrail/",
        {"name": "my-custom-check", "config": {"config": {"remediation": "x"}}},
        format="json",
    )
    assert response.status_code == 200, response.json()


# toggle-guardrail: depends on _require_supported_remediation(check, key) (map)
# and _require_supported_remediation(rule, guardrail_name) (rules).
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("shape", ["map", "rules"])
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_toggle_guardrail_refuses_turning_on_a_mistyped_remediation(
    push, auth_client, organization, shape
):
    guardrails = {"checks": {"pii-detection": _check("masc", enabled=False)}}
    if shape == "rules":
        guardrails = {"rules": [_rule("masc", enabled=False)]}
    before = _seed(organization, guardrails)
    response = auth_client.post(
        f"{GATEWAY}/toggle-guardrail/",
        {"name": "pii-detection", "enabled": True},
        format="json",
    )
    _assert_refused(response, before, organization)
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("shape", ["map", "rules"])
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_toggle_guardrail_accepts_supported_modes(
    push, auth_client, organization, shape, mode
):
    guardrails = {"checks": {"pii-detection": _check(mode, enabled=False)}}
    if shape == "rules":
        guardrails = {"rules": [_rule(mode, enabled=False)]}
    _seed(organization, guardrails)
    response = auth_client.post(
        f"{GATEWAY}/toggle-guardrail/",
        {"name": "pii-detection", "enabled": True},
        format="json",
    )
    assert response.status_code == 200, response.json()
    push.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_toggle_guardrail_still_turns_a_mistyped_check_off(
    push, auth_client, organization
):
    _seed(organization, {"checks": {"pii-detection": _check("masc")}})
    response = auth_client.post(
        f"{GATEWAY}/toggle-guardrail/",
        {"name": "pii-detection", "enabled": False},
        format="json",
    )
    assert response.status_code == 200, response.json()


# update-config: depends on the guardrails_remediation_error(value) call.
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("value", ["masc", "block", ""])
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_config_refuses_mistyped_remediation(
    push, auth_client, organization, value
):
    before = _seed(organization, {"checks": {}})
    response = auth_client.post(
        f"{GATEWAY}/update-config/",
        {"guardrails": {"checks": {"pii-detection": _check(value)}}},
        format="json",
    )
    _assert_refused(response, before, organization)
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_config_accepts_supported_modes(push, auth_client, organization, mode):
    _seed(organization, {"checks": {}})
    response = auth_client.post(
        f"{GATEWAY}/update-config/",
        {"guardrails": {"checks": {"pii-detection": _check(mode)}}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    push.assert_called_once()


# Rolling back to a version saved before this check existed must not put a
# mistyped remediation live; depends on the guardrails_remediation_error call
# in AgentccOrgConfigViewSet.activate.
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("value", ["masc", "block", ""])
def test_activate_refuses_older_version_with_mistyped_remediation(
    auth_client, organization, value
):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        guardrails={"checks": {"pii-detection": _check(value)}},
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=2, is_active=True
    )
    before = _stored(organization)
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ) as push:
        response = auth_client.post(f"/agentcc/org-configs/{old.id}/activate/")
    _assert_refused(response, before, organization)
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
def test_activate_allows_older_version_with_supported_remediation(
    auth_client, organization, mode
):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        guardrails={"checks": {"pii-detection": _check(mode)}},
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=2, is_active=True
    )
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        response = auth_client.post(f"/agentcc/org-configs/{old.id}/activate/")
    assert response.status_code == 200, response.json()
    assert AgentccOrgConfig.no_workspace_objects.get(id=old.id).is_active


# Reading a stored version describes a bad remediation the same way a save
# refuses it; depends on guardrail_remediation_error in
# AgentccOrgConfigSerializer.to_representation.
@pytest.mark.integration
@pytest.mark.api
def test_reading_stored_version_reports_mistyped_remediation(auth_client, organization):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        guardrails={"checks": {"pii-detection": _check("masc")}},
    )
    good = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=2,
        is_active=True,
        guardrails={"checks": {"pii-detection": _check("mask")}},
    )
    response = auth_client.get(f"/agentcc/org-configs/{old.id}/")
    assert response.status_code == 200, response.json()
    reason = response.json()["result"]["guardrail_remediation_error"]
    assert "pii-detection" in reason
    assert SUPPORT_MESSAGE in reason
    response = auth_client.get(f"/agentcc/org-configs/{good.id}/")
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["guardrail_remediation_error"] is None


def test_policy_update_allows_missing_remediation():
    check = _policy_data("mask")["checks"]
    del check[0]["config"]["remediation"]
    policy = AgentccGuardrailPolicy(scope="global", checks=[])
    serializer = AgentccGuardrailPolicySerializer(
        policy, data={"checks": check}, partial=True
    )
    assert serializer.is_valid(), serializer.errors


POLICIES = "/agentcc/guardrail-policies/"
POLICY_PUSH = "agentcc.views.guardrail_policy.push_org_config"
POLICY_SYNC = "agentcc.views.guardrail_policy.sync_guardrail_policies"


def _saved_policy(organization, remediation, **fields):
    # Written directly, as a row saved before remediation was checked.
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="saved-before-remediation-check",
        checks=_policy_data(remediation)["checks"],
        **fields,
    )


def _api_key(organization):
    key = AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gateway-{uuid.uuid4()}",
        name="Synthetic",
    )
    return str(key.id)


# A save that leaves checks alone pushes a global policy's stored checks
# through the global sync. The refusals below depend on the
# _validate_stored_remediation call in _validate_stored_checks_before_running.
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("value", ["masc", "block", ""])
@patch(POLICY_PUSH, return_value=True)
@patch(POLICY_SYNC, wraps=sync_guardrail_policies)
def test_activating_global_policy_refuses_stored_mistyped_remediation(
    sync, push, auth_client, organization, value
):
    policy = _saved_policy(organization, value, scope="global", is_active=False)
    before = _seed(organization, {"checks": {}})
    response = auth_client.patch(
        f"{POLICIES}{policy.id}/", {"is_active": True}, format="json"
    )
    _assert_refused(response, before, organization)
    sync.assert_not_called()
    push.assert_not_called()
    policy.refresh_from_db()
    assert policy.is_active is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("origin", ["project", "key"])
@patch(POLICY_PUSH, return_value=True)
@patch(POLICY_SYNC, wraps=sync_guardrail_policies)
def test_moving_policy_to_global_refuses_stored_mistyped_remediation(
    sync, push, auth_client, organization, origin
):
    if origin == "key":
        fields = {"scope": "key", "applied_keys": [_api_key(organization)]}
        body = {"scope": "global", "applied_keys": []}
    else:
        fields = {"scope": "project"}
        body = {"scope": "global"}
    policy = _saved_policy(organization, "masc", **fields)
    before = _seed(organization, {"checks": {}})
    response = auth_client.patch(f"{POLICIES}{policy.id}/", body, format="json")
    _assert_refused(response, before, organization)
    sync.assert_not_called()
    push.assert_not_called()
    policy.refresh_from_db()
    assert policy.scope == origin


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
@patch(POLICY_PUSH, return_value=True)
@patch(POLICY_SYNC, wraps=sync_guardrail_policies)
def test_activating_global_policy_allows_stored_supported_remediation(
    sync, push, auth_client, organization, mode
):
    policy = _saved_policy(organization, mode, scope="global", is_active=False)
    _seed(organization, {"checks": {}})
    response = auth_client.patch(
        f"{POLICIES}{policy.id}/", {"is_active": True}, format="json"
    )
    assert response.status_code == 200, response.json()
    policy.refresh_from_db()
    assert policy.is_active is True
    sync.assert_called_once()
    push.assert_called_once()


# A save that leaves the policy inactive, or turns it off, is not refused.
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "is_active,body",
    [(False, {"description": "still inactive"}), (True, {"is_active": False})],
)
@patch(POLICY_PUSH, return_value=True)
def test_inactive_global_policy_save_allows_stored_mistyped_remediation(
    push, auth_client, organization, is_active, body
):
    policy = _saved_policy(organization, "masc", scope="global", is_active=is_active)
    _seed(organization, {"checks": {}})
    response = auth_client.patch(f"{POLICIES}{policy.id}/", body, format="json")
    assert response.status_code == 200, response.json()
    policy.refresh_from_db()
    assert policy.is_active is False


def test_stored_remediation_skips_checks_turned_off_and_reads_pairs():
    serializer = AgentccGuardrailPolicySerializer()
    off = _policy_data("masc")["checks"]
    off[0]["enabled"] = False
    serializer._validate_stored_remediation(off)
    # The sync pushes key/value pairs as a map, so they are read as one.
    pairs = [{"name": "pii-detector", "config": [["remediation", "masc"]]}]
    with pytest.raises(ValidationError, match="pii-detector"):
        serializer._validate_stored_remediation(pairs)


def _full_form(organization, scope):
    # An active row saved before remediation was checked, and the full form
    # the policy dialog sends back for it, its stored checks included.
    keys = [_api_key(organization)] if scope == "key" else []
    policy = _saved_policy(organization, "masc", scope=scope, applied_keys=keys)
    body = {
        "name": policy.name,
        "scope": scope,
        "mode": policy.mode,
        "applied_keys": keys,
        "checks": _policy_data("masc")["checks"],
    }
    return policy, body


# A full-form save that turns the policy off depends on the "not inactive"
# gate on the remediation check in validate_checks.
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("scope", ["global", "key"])
@patch(POLICY_PUSH, return_value=True)
def test_full_form_save_turns_off_policy_with_mistyped_remediation(
    push, auth_client, organization, scope
):
    policy, body = _full_form(organization, scope)
    _seed(organization, {"checks": {}})
    response = auth_client.patch(
        f"{POLICIES}{policy.id}/", {**body, "is_active": False}, format="json"
    )
    assert response.status_code == 200, response.json()
    policy.refresh_from_db()
    assert policy.is_active is False
    assert policy.checks == body["checks"]
    # Turning it back on checks the stored value.
    before = _stored(organization)
    response = auth_client.patch(
        f"{POLICIES}{policy.id}/", {"is_active": True}, format="json"
    )
    _assert_refused(response, before, organization)
    policy.refresh_from_db()
    assert policy.is_active is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("scope", ["global", "key"])
@patch(POLICY_PUSH, return_value=True)
def test_full_form_save_keeping_policy_on_refuses_mistyped_remediation(
    push, auth_client, organization, scope
):
    policy, body = _full_form(organization, scope)
    before = _seed(organization, {"checks": {}})
    response = auth_client.patch(
        f"{POLICIES}{policy.id}/", {**body, "is_active": True}, format="json"
    )
    _assert_refused(response, before, organization)
    push.assert_not_called()
    policy.refresh_from_db()
    assert policy.is_active is True


# Inline key policies in an org-config guardrails section are pushed with the
# checks map, so their checks follow the same remediation rule; depends on the
# key_policies/keyPolicies loop in guardrails_remediation_error.
ORG_CONFIGS = "/agentcc/org-configs/"
ORG_PUSH = "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"


def _inline_key_policy(remediation, section="key_policies"):
    return {
        "checks": {"pii-detection": _check("mask")},
        section: [
            {
                "id": "inline-key-policy",
                "name": "Inline key policy",
                "key_ids": ["gateway-key-1"],
                "checks": {"pii-detection": _check(remediation)},
            }
        ],
    }


def test_inline_key_policy_checks_are_checked():
    for section in ("key_policies", "keyPolicies"):
        reason = guardrails_remediation_error(_inline_key_policy("masc", section))
        assert reason.startswith(f"guardrails.{section}[0]: ")
        assert "pii-detection" in reason
        guardrails = _inline_key_policy("masc", section)
        guardrails[section][0]["checks"]["pii-detection"]["enabled"] = False
        assert guardrails_remediation_error(guardrails) is None
        for mode in REMEDIATION_MODES:
            assert (
                guardrails_remediation_error(_inline_key_policy(mode, section)) is None
            )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("section", ["key_policies", "keyPolicies"])
@pytest.mark.parametrize("value", ["masc", "block", ""])
def test_org_config_save_refuses_inline_key_policy_mistyped_remediation(
    auth_client, organization, section, value
):
    before = _seed(organization, {"checks": {}})
    with patch(ORG_PUSH, return_value=True) as push:
        response = auth_client.post(
            ORG_CONFIGS,
            {"guardrails": _inline_key_policy(value, section)},
            format="json",
        )
    _assert_refused(response, before, organization)
    assert f"guardrails.{section}[0]" in response.content.decode()
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
def test_org_config_save_accepts_inline_key_policy_supported_modes(
    auth_client, organization, mode
):
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        name="Inline key",
        gateway_key_id="gateway-key-1",
    )
    _seed(organization, {"checks": {}})
    with patch(ORG_PUSH, return_value=True) as push:
        response = auth_client.post(
            ORG_CONFIGS, {"guardrails": _inline_key_policy(mode)}, format="json"
        )
    assert response.status_code == 200, response.json()
    push.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("value", ["masc", "block", ""])
def test_activate_refuses_older_version_with_inline_key_policy_mistyped_remediation(
    auth_client, organization, value
):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        guardrails=_inline_key_policy(value),
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=2, is_active=True
    )
    before = _stored(organization)
    with patch(ORG_PUSH, return_value=True) as push:
        response = auth_client.post(f"{ORG_CONFIGS}{old.id}/activate/")
    _assert_refused(response, before, organization)
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("mode", REMEDIATION_MODES)
def test_activate_allows_older_version_with_inline_key_policy_supported_modes(
    auth_client, organization, mode
):
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        name="Inline key",
        gateway_key_id="gateway-key-1",
    )
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        guardrails=_inline_key_policy(mode),
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=2, is_active=True
    )
    with patch(ORG_PUSH, return_value=True):
        response = auth_client.post(f"{ORG_CONFIGS}{old.id}/activate/")
    assert response.status_code == 200, response.json()
    assert AgentccOrgConfig.no_workspace_objects.get(id=old.id).is_active


# Reading a stored policy describes a bad remediation the same way a save
# refuses it; depends on guardrail_remediation_error in
# AgentccGuardrailPolicySerializer.to_representation.
@pytest.mark.integration
@pytest.mark.api
def test_reading_stored_policy_reports_mistyped_remediation(auth_client, organization):
    bad = _saved_policy(organization, "masc", scope="global", is_active=False)
    response = auth_client.get(f"{POLICIES}{bad.id}/")
    assert response.status_code == 200, response.json()
    reason = response.json()["result"]["guardrail_remediation_error"]
    assert "pii-detection" in reason
    assert SUPPORT_MESSAGE in reason
    bad.checks = _policy_data("mask")["checks"]
    bad.save(update_fields=["checks"])
    response = auth_client.get(f"{POLICIES}{bad.id}/")
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["guardrail_remediation_error"] is None
