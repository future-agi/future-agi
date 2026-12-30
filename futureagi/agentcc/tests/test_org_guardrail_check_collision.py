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
def test_catalog_name_and_alias_collide_with_both_keys_named():
    # The catalog name plus an accepted alias of it.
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
def test_stored_both_spellings_become_one_strongest_entry(
    first, later, weaker_last, shape
):
    if shape == "checks-map":
        guardrails = {"checks": _map(first, later, weaker_last=weaker_last)}
    elif shape == "checks-list":
        guardrails = {"checks": _rules(first, later)}
    else:
        guardrails = {"rules": _rules(first, later)}
    wire = _transform_guardrails(guardrails)
    canonical = BUILTIN_CONFIG_ALIASES.get(first, first)
    # One entry, under the catalog name: the weaker spelling never appears.
    assert list(wire["checks"]) == [canonical]
    entry = wire["checks"][canonical]
    assert entry["enabled"] is True
    assert entry["action"] == "block"
    # The org-level gateway path does not read configuration_error, so the
    # entry is a normal check that runs; it carries no marker.
    assert "configuration_error" not in entry


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["checks-map", "checks-list", "rules"])
def test_stored_collision_keeps_the_strongest_entrys_own_config(shape):
    weak = {"enabled": True, "action": "log", "config": {"keywords": ["weak"]}}
    strong = {"enabled": True, "action": "block", "config": {"keywords": ["bad"]}}
    if shape == "checks-map":
        guardrails = {"checks": {"pii-detector": weak, "pii-detection": strong}}
    else:
        rows = [
            {"name": "pii-detector", **weak},
            {"name": "pii-detection", **strong},
        ]
        guardrails = {"checks": rows} if shape == "checks-list" else {"rules": rows}
    entry = _transform_guardrails(guardrails)["checks"]["pii-detection"]
    assert entry["enabled"] is True
    assert entry["action"] == "block"
    assert entry["config"]["keywords"] == ["bad"]


@pytest.mark.unit
def test_stored_collision_ties_take_the_lower_cutoff_then_the_last_entry():
    email, ssn = {"entities": ["email"]}, {"entities": ["ssn"]}
    guardrails = {
        "rules": [
            {"name": "pii-detection", "enabled": False, "action": "block"},
            {
                "name": "pii-detector",
                "enabled": True,
                "action": "warn",
                "config": email,
            },
            {"name": "pii-detection", "enabled": True, "action": "warn", "config": ssn},
        ]
    }
    entry = _transform_guardrails(guardrails)["checks"]["pii-detection"]
    assert entry["enabled"] is True
    assert entry["action"] == "warn"
    # Enabled entries merge their entity lists while ignoring the disabled entry.
    assert entry["config"]["entities"] == ["email", "ssn"]


_ALL_ENTITIES = ["email", "ssn", "credit_card"]


def _threshold_pair(shape, first, later):
    rows = [
        {"name": "pii-detector", "enabled": True, "action": "block", **first},
        {"name": "pii-detection", "enabled": True, "action": "block", **later},
    ]
    return {"checks": rows} if shape == "checks-list" else {"rules": rows}


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["checks-list", "rules"])
@pytest.mark.parametrize("lower_last", [True, False])
def test_stored_collision_serves_the_lower_cutoff_in_either_order(shape, lower_last):
    strict = {"threshold": 0.95, "config": {"entities": ["email"]}}
    broad = {"threshold": 0.5, "config": {"entities": _ALL_ENTITIES}}
    first, later = (strict, broad) if lower_last else (broad, strict)
    entry = _transform_guardrails(_threshold_pair(shape, first, later))["checks"][
        "pii-detection"
    ]
    assert entry["confidence_threshold"] == 0.5
    assert entry["config"]["entities"] == _ALL_ENTITIES
    assert entry["action"] == "block"


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["checks-list", "rules"])
def test_stored_collision_with_equal_cutoffs_merges_detect_lists(shape):
    first = {"threshold": 0.5, "config": {"entities": ["email"]}}
    later = {"threshold": 0.5, "config": {"entities": ["ssn"]}}
    entry = _transform_guardrails(_threshold_pair(shape, first, later))["checks"][
        "pii-detection"
    ]
    assert entry["confidence_threshold"] == 0.5
    assert entry["config"]["entities"] == ["email", "ssn"]


@pytest.mark.unit
def test_stored_collision_treats_a_missing_or_bad_cutoff_as_the_default():
    # 0.8 is the default of the list and rules shapes: a missing and a
    # non-numeric cutoff tie with an explicit 0.8, so the last entry wins; a
    # lower explicit cutoff still beats them.
    rows = [
        {"name": "pii-detector", "action": "block", "threshold": "high"},
        {"name": "pii-detection", "action": "block", "threshold": 0.8},
    ]
    entry = _transform_guardrails({"rules": rows})["checks"]["pii-detection"]
    assert entry["confidence_threshold"] == 0.8
    rows.append({"name": "pii-detector", "action": "block", "threshold": 0.7})
    entry = _transform_guardrails({"rules": rows})["checks"]["pii-detection"]
    assert entry["confidence_threshold"] == 0.7


@pytest.mark.unit
def test_stored_collision_takes_the_stronger_action_among_enabled_entries():
    guardrails = {
        "checks": {
            "pii-detector": {"enabled": True, "action": "log"},
            "pii-detection": {"enabled": True, "action": "warn"},
            "secret-detection": {"enabled": False, "action": "block"},
            "secrets-detector": {"enabled": False, "action": "log"},
        }
    }
    wire = _transform_guardrails(guardrails)["checks"]
    # Enabled entries decide the action: warn over log.
    assert wire["pii-detection"]["enabled"] is True
    assert wire["pii-detection"]["action"] == "warn"
    # Every entry disabled: stays disabled.
    assert wire["secret-detection"]["enabled"] is False


@pytest.mark.unit
@pytest.mark.parametrize("first,later", PAIRS)
def test_a_save_refuses_both_spellings(first, later):
    guardrails = {"checks": _map(first, later)}
    with pytest.raises(GuardrailCheckCollision) as refused:
        _transform_guardrails(guardrails, refuse_collisions=True)
    assert (first, later) in refused.value.pairs


@pytest.mark.integration
def test_stored_data_with_both_spellings_pushes_the_strongest_entry_once(user):
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={"checks": _map("secret-detection", "secrets-detector")},
    )
    with patch("agentcc.services.config_push.get_gateway_client") as client:
        push_org_config(str(user.organization_id), config)
    client.return_value.set_org_config.assert_called_once()
    sent = client.return_value.set_org_config.call_args.args[1]
    checks = sent["guardrails"]["checks"]
    assert list(checks) == ["secret-detection"]
    assert checks["secret-detection"]["enabled"] is True
    assert checks["secret-detection"]["action"] == "block"
    # The weaker (disabled, log) spelling never appears in what is sent.
    assert "secrets-detector" not in str(sent["guardrails"])
    # A new save of the same data is still refused, naming both spellings.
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
def test_later_global_policy_replaces_a_check_under_its_alias(auth_client, user):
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
    with patch(
        "agentcc.views.guardrail_policy.push_org_config", return_value=True
    ) as push:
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
    assert response.status_code == 200, response.json()
    push.assert_called_once()
    second = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization, name="second-global"
    )
    checks = _active(organization).guardrails["checks"]
    assert [(c["name"], c["action"], c["_policy"]) for c in checks] == [
        (catalog, "warn", str(second.id))
    ]
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    assert [c.version for c in versions] == [config.version]


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _versions(organization):
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization
    ).count()


@pytest.mark.integration
@pytest.mark.api
def test_global_policy_naming_one_check_twice_is_refused_on_create(auth_client, user):
    with patch("agentcc.views.guardrail_policy.push_org_config") as push:
        response = auth_client.post(
            "/agentcc/guardrail-policies/",
            {
                "name": "dup-global",
                "scope": "global",
                "is_active": True,
                "checks": [
                    {"name": "pii-detection", "enabled": True, "action": "block"},
                    {"name": "pii-detection", "enabled": False},
                ],
            },
            format="json",
        )
    assert response.status_code == 400, response.json()
    assert "pii-detection" in str(response.json())
    push.assert_not_called()
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=user.organization, name="dup-global"
    ).exists()


@pytest.mark.integration
@pytest.mark.api
def test_global_policy_naming_one_check_twice_is_refused_on_update(auth_client, user):
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="one-global",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        checks=[{"name": "pii-detection", "enabled": True, "action": "block"}],
    )
    with patch("agentcc.views.guardrail_policy.push_org_config") as push:
        response = auth_client.patch(
            f"/agentcc/guardrail-policies/{policy.id}/",
            {
                "checks": [
                    {"name": "pii-detection", "enabled": True, "action": "block"},
                    {"name": "pii-detector", "enabled": False},
                ]
            },
            format="json",
        )
    assert response.status_code == 400, response.json()
    assert "pii-detection" in str(response.json())
    assert "pii-detector" in str(response.json())
    push.assert_not_called()
    policy.refresh_from_db()
    assert policy.checks == [
        {"name": "pii-detection", "enabled": True, "action": "block"}
    ]


@pytest.mark.integration
@pytest.mark.api
class TestGatewayEditsOfCollidingChecks:
    URL = "/agentcc/gateways/default"

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_adding_a_colliding_key_is_refused(
        self, push, auth_client, user
    ):
        organization = user.organization
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={"checks": {"secret-detection": {"enabled": True}}},
        )
        response = auth_client.post(
            f"{self.URL}/update-config/",
            {"guardrails": {"checks": {"secrets-detector": {"enabled": False}}}},
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert "secret-detection" in str(response.json())
        assert "secrets-detector" in str(response.json())
        assert _versions(organization) == 1
        assert _active(organization).version == 1
        push.assert_not_called()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_null_patch_repairs_a_stored_collision(
        self, push, auth_client, user
    ):
        organization = user.organization
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={"checks": _map("secret-detection", "secrets-detector")},
        )
        response = auth_client.post(
            f"{self.URL}/update-config/",
            {"guardrails": {"checks": {"secrets-detector": None}}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        active = _active(organization)
        assert active.version == 2
        assert list(active.guardrails["checks"]) == ["secret-detection"]

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_guardrail_by_alias_updates_the_existing_row(
        self, push, auth_client, user
    ):
        organization = user.organization
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={
                "rules": [
                    {
                        "name": "pii-detector",
                        "enabled": True,
                        "action": "block",
                        "threshold": 0.8,
                        "config": {},
                    }
                ]
            },
        )
        response = auth_client.post(
            f"{self.URL}/update-guardrail/",
            {"name": "pii-detection", "config": {"enabled": True, "action": "warn"}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        rules = _active(organization).guardrails["rules"]
        # One row, not an appended second spelling.
        assert len(rules) == 1
        assert rules[0]["action"] == "warn"

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_toggle_guardrail_by_alias_toggles_the_existing_row(
        self, push, auth_client, user
    ):
        organization = user.organization
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={
                "rules": [
                    {
                        "name": "pii-detector",
                        "enabled": True,
                        "action": "block",
                        "threshold": 0.8,
                        "config": {},
                    }
                ]
            },
        )
        response = auth_client.post(
            f"{self.URL}/toggle-guardrail/",
            {"name": "pii-detection", "enabled": False},
            format="json",
        )
        assert response.status_code == 200, response.json()
        rules = _active(organization).guardrails["rules"]
        assert len(rules) == 1
        assert rules[0]["name"] == "pii-detector"
        assert rules[0]["enabled"] is False


@pytest.mark.integration
@pytest.mark.api
def test_activating_a_version_with_both_spellings_is_refused(auth_client, user):
    organization = user.organization
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails={}
    )
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=2,
        is_active=False,
        guardrails={"checks": _map("secret-detection", "secrets-detector")},
    )
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ):
        response = auth_client.post(
            f"/agentcc/org-configs/{old.id}/activate/", format="json"
        )
    assert response.status_code == 400, response.json()
    assert "secret-detection" in str(response.json())
    assert "secrets-detector" in str(response.json())
    assert _active(organization).version == 1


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
            "h": {"action": "Redact"},
            # Redact runs only on a check that can rewrite the request.
            "i": {"action": "redact"},
            "secret-detection": {"action": "redact"},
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
        "h": "log",
        "i": "log",
        "secret-detection": "redact",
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
