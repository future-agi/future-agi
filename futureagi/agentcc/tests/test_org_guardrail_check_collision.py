"""An org guardrail config names a check once, by catalog name or alias."""

from copy import deepcopy
from unittest.mock import patch

import pytest

from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_ALIASES,
    check_collision_error,
    gateway_check_action,
    runtime_check_actions,
)
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.org_config import AgentccOrgConfigWriteSerializer
from agentcc.services.config_push import (
    GuardrailCheckCollision,
    OrgConfigRejected,
    _transform_guardrails,
    push_org_config,
    validate_org_config,
)

PAIRS = [
    ("secret-detection", "secrets-detector"),
    ("pii-detection", "pii-detector"),
    ("prompt-injection", "injection-detector"),
]


def _map(first, later, *, weaker_last=True):
    strong = {"enabled": True, "action": "block", "config": {}}
    weak = {"enabled": False, "action": "log", "config": {}}
    if weaker_last:
        return {first: strong, later: weak}
    return {first: weak, later: strong}


def _rules(first, later):
    return [
        {"name": first, "enabled": True, "action": "block", "config": {}},
        {"name": later, "enabled": False, "action": "log", "config": {}},
    ]


@pytest.mark.unit
@pytest.mark.parametrize("first,later", PAIRS)
@pytest.mark.parametrize("order", ["catalog-first", "alias-first"])
@pytest.mark.parametrize("shape", ["checks-map", "checks-list", "rules"])
def test_write_naming_one_check_twice_is_refused(first, later, order, shape):
    if order == "alias-first":
        first, later = later, first
    if shape == "checks-map":
        guardrails = {"checks": _map(first, later)}
    elif shape == "checks-list":
        guardrails = {"checks": _rules(first, later)}
    else:
        guardrails = {"rules": _rules(first, later)}
    serializer = AgentccOrgConfigWriteSerializer(data={"guardrails": guardrails})
    assert not serializer.is_valid()
    message = str(serializer.errors["guardrails"])
    assert first in message and later in message


@pytest.mark.unit
def test_write_naming_a_name_twice_in_a_list_is_refused():
    guardrails = {"rules": _rules("pii-detector", "pii-detector")}
    reason = check_collision_error(guardrails)
    assert reason is not None and "pii-detector" in reason


@pytest.mark.unit
def test_two_aliases_of_one_check_collide_with_both_keys_named():
    # Distinct names that resolve to one check, neither being the catalog name.
    reason = check_collision_error(
        {"checks": {"secrets-detector": {}, "secret-detection": {}}}
    )
    assert "secrets-detector" in reason and "secret-detection" in reason


@pytest.mark.unit
def test_one_spelling_of_each_check_is_accepted_and_unchanged():
    guardrails = {
        "checks": {
            "secret-detection": {"enabled": True, "action": "block", "config": {}},
            "pii-detector": {"enabled": True, "action": "warn", "config": {}},
            "prompt-injection": {"enabled": False, "action": "log", "config": {}},
        }
    }
    assert check_collision_error(guardrails) is None
    before = deepcopy(guardrails)
    wire = _transform_guardrails(guardrails)
    assert guardrails == before
    assert wire["checks"] == {
        "secret-detection": before["checks"]["secret-detection"],
        "pii-detection": before["checks"]["pii-detector"],
        "prompt-injection": before["checks"]["prompt-injection"],
    }


@pytest.mark.unit
@pytest.mark.parametrize("first,later", PAIRS)
@pytest.mark.parametrize("weaker_last", [True, False])
@pytest.mark.parametrize("shape", ["checks-map", "checks-list", "rules"])
def test_push_of_stored_both_spellings_fails_closed(first, later, weaker_last, shape):
    if shape == "checks-map":
        guardrails = {"checks": _map(first, later, weaker_last=weaker_last)}
    elif shape == "checks-list":
        guardrails = {"checks": _rules(first, later)}
    else:
        guardrails = {"rules": _rules(first, later)}
    with pytest.raises(GuardrailCheckCollision) as refused:
        _transform_guardrails(guardrails)
    assert (first, later) in refused.value.pairs


@pytest.mark.integration
def test_gateway_keeps_last_good_config_when_stored_data_has_both(user):
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={"checks": _map("secret-detection", "secrets-detector")},
    )
    with patch("agentcc.services.config_push.get_gateway_client") as client:
        pushed = push_org_config(str(user.organization_id), config)
    assert pushed is False
    # Nothing was sent, so no spelling (the weaker one included) ran.
    client.return_value.set_org_config.assert_not_called()
    with pytest.raises(OrgConfigRejected) as rejected:
        validate_org_config(config)
    assert "secret-detection" in str(rejected.value)
    assert "secrets-detector" in str(rejected.value)


@pytest.mark.integration
def test_repaired_config_pushes_with_one_spelling(user):
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={
            "checks": {
                "secret-detection": {"enabled": True, "action": "block", "config": {}}
            }
        },
    )
    with patch("agentcc.services.config_push.get_gateway_client") as client:
        push_org_config(str(user.organization_id), config)
    sent = client.return_value.set_org_config.call_args.args[1]
    assert sent["guardrails"]["checks"]["secret-detection"]["action"] == "block"


@pytest.mark.integration
@pytest.mark.api
def test_api_write_with_both_spellings_is_refused(auth_client, user):
    before = AgentccOrgConfig.no_workspace_objects.filter(
        organization=user.organization
    ).count()
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ) as push:
        response = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": {"checks": _map("secret-detection", "secrets-detector")}},
            format="json",
        )
    assert response.status_code == 400, response.json()
    assert "secret-detection" in str(response.json())
    assert "secrets-detector" in str(response.json())
    assert (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=user.organization
        ).count()
        == before
    )
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
def test_global_policies_naming_one_check_twice_refuse_the_second(auth_client, user):
    alias, catalog = "secrets-detector", "secret-detection"
    assert BUILTIN_CONFIG_ALIASES[alias] == catalog
    organization = user.organization
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails={}
    )
    AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="first-global",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        checks=[{"name": alias, "enabled": True, "action": "block", "config": {}}],
    )
    with patch("agentcc.views.guardrail_policy.push_org_config") as push:
        response = auth_client.post(
            "/agentcc/guardrail-policies/",
            {
                "name": "second-global",
                "scope": "global",
                "is_active": True,
                "checks": [
                    {"name": catalog, "enabled": True, "action": "warn", "config": {}}
                ],
            },
            format="json",
        )
    assert response.status_code == 400, response.json()
    assert alias in str(response.json())
    assert catalog in str(response.json())
    push.assert_not_called()
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization, name="second-global"
    ).exists()
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    assert [c.version for c in versions] == [config.version]


@pytest.mark.unit
def test_map_entry_without_action_is_pushed_without_one_and_runs_as_log():
    guardrails = {"checks": {"secret-detection": {"enabled": True, "config": {}}}}
    wire = _transform_guardrails(guardrails)
    assert "action" not in wire["checks"]["secret-detection"]
    assert runtime_check_actions(guardrails) == {"secret-detection": "log"}


@pytest.mark.unit
def test_runtime_actions_follow_the_gateways_action_parsing():
    guardrails = {
        "checks": {
            "a": {"action": "block"},
            "b": {"action": "warn"},
            "c": {"action": "log"},
            "d": {"action": ""},
            "e": {"action": "Block"},
            "f": {"action": ["block"]},
            "g": {},
        }
    }
    assert runtime_check_actions(guardrails) == {
        "a": "block",
        "b": "warn",
        "c": "log",
        "d": "log",
        "e": "log",
        "f": "log",
        "g": "log",
    }
    assert gateway_check_action(None) == "log"


@pytest.mark.unit
def test_rule_without_action_runs_as_pushed_block():
    guardrails = {"rules": [{"name": "pii-detector", "enabled": True}]}
    wire = _transform_guardrails(guardrails)
    assert wire["checks"]["pii-detection"]["action"] == "block"
    assert runtime_check_actions(guardrails) == {"pii-detector": "block"}


@pytest.mark.integration
@pytest.mark.api
def test_active_config_shows_runtime_actions_and_conflicts(auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={
            "checks": {
                "secret-detection": {"enabled": True},
                "secrets-detector": {"enabled": False},
            }
        },
    )
    result = auth_client.get("/agentcc/org-configs/active/").json()["result"]
    assert result["guardrail_runtime_actions"] == {
        "secret-detection": "log",
        "secrets-detector": "log",
    }
    assert result["guardrail_conflicts"] == [
        {"section": "checks", "keys": ["secret-detection", "secrets-detector"]}
    ]
