"""The redact action: reported, ranked and accepted only where it can run.

The gateway redacts with the checks that can rewrite a request (PII, secret
and keyword-blocklist detection). Any other check runs a redact action as log
and forwards the raw text, so a save refuses it there.
"""

from unittest.mock import patch

import pytest

from agentcc.guardrail_config_validation import (
    gateway_check_action,
    redact_action_error,
    runtime_check_actions,
)
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.org_config import AgentccOrgConfigWriteSerializer
from agentcc.services.config_push import _transform_guardrails, push_org_config
from agentcc.tests.test_guardrail_key_policies_round5 import URL, _key

GATEWAY_URL = "/agentcc/gateways/default"


@pytest.mark.unit
def test_runtime_actions_report_redact_on_checks_that_can_redact():
    guardrails = {
        "checks": {
            "secret-detection": {"action": "redact"},
            "pii-detector": {"action": "redact"},
            "keyword-blocklist": {"action": "redact"},
            "prompt-injection": {"action": "redact"},
            "content-moderation": {"action": "Redact"},
        }
    }
    assert runtime_check_actions(guardrails) == {
        "secret-detection": "redact",
        "pii-detector": "redact",
        "keyword-blocklist": "redact",
        # The gateway runs these as log.
        "prompt-injection": "log",
        "content-moderation": "log",
    }
    rules = {
        "rules": [
            {"name": "secrets-detector", "action": "redact"},
            {"name": "injection-detector", "action": "redact"},
        ]
    }
    assert runtime_check_actions(rules) == {
        "secrets-detector": "redact",
        "injection-detector": "log",
    }
    assert gateway_check_action("redact") == "redact"
    assert gateway_check_action("redact", "topic-restriction") == "log"


@pytest.mark.unit
def test_stored_collision_ranks_redact_between_block_and_warn():
    guardrails = {
        "checks": {
            "pii-detector": {"enabled": True, "action": "warn"},
            "pii-detection": {"enabled": True, "action": "redact"},
            "secrets-detector": {"enabled": True, "action": "redact"},
            "secret-detection": {"enabled": True, "action": "block"},
            # Redact on a check that cannot redact runs as log, so warn wins.
            "injection-detector": {"enabled": True, "action": "redact"},
            "prompt-injection": {"enabled": True, "action": "warn"},
        }
    }
    wire = _transform_guardrails(guardrails)["checks"]
    assert wire["pii-detection"]["action"] == "redact"
    assert wire["secret-detection"]["action"] == "block"
    assert wire["prompt-injection"]["action"] == "warn"


@pytest.mark.unit
@pytest.mark.parametrize(
    "guardrails",
    [
        {"checks": {"prompt-injection": {"enabled": True, "action": "redact"}}},
        {"checks": [{"name": "injection-detector", "action": "redact"}]},
        {"rules": [{"name": "content-moderation", "action": "redact"}]},
    ],
)
def test_org_save_refuses_redact_on_a_check_that_cannot_redact(guardrails):
    serializer = AgentccOrgConfigWriteSerializer(data={"guardrails": guardrails})
    assert not serializer.is_valid()
    assert "cannot redact" in str(serializer.errors["guardrails"])


@pytest.mark.unit
@pytest.mark.parametrize(
    "guardrails",
    [
        {"checks": {"secret-detection": {"enabled": True, "action": "redact"}}},
        {"checks": [{"name": "pii-detector", "action": "redact"}]},
        {"rules": [{"name": "keyword-blocklist", "action": "redact"}]},
        # A check turned off does not run.
        {"checks": {"prompt-injection": {"enabled": False, "action": "redact"}}},
    ],
)
def test_org_save_accepts_redact_where_it_runs(guardrails):
    assert redact_action_error(guardrails) is None


def _policy(checks, key):
    return {
        "name": "redact-synthetic",
        "scope": "key",
        "mode": "enforce",
        "is_active": True,
        "applied_keys": [str(key.id)],
        "checks": checks,
    }


def _blocklist(config, action="block"):
    return {
        "name": "keyword-blocklist",
        "enabled": True,
        "action": action,
        "threshold": 0.5,
        "config": config,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "check",
    [
        {"name": "secret-detection", "action": "redact", "threshold": 0.5},
        {"name": "pii-detection", "action": "redact", "threshold": 0.5},
        _blocklist({"words": ["restricted"]}, action="redact"),
    ],
)
def test_key_policy_accepts_redact_on_checks_that_can_redact(
    auth_client, organization, check
):
    key = _key(organization)
    with patch("agentcc.services.config_push.get_gateway_client"):
        response = auth_client.post(URL, _policy([check], key), format="json")
    assert response.status_code == 200, response.json()
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(organization=organization)
    assert policy.checks[0]["action"] == "redact"


@pytest.mark.django_db
def test_key_policy_refuses_redact_on_a_check_that_cannot_redact(
    auth_client, organization
):
    key = _key(organization)
    check = {"name": "prompt-injection", "action": "redact", "threshold": 0.5}
    with patch("agentcc.services.config_push.get_gateway_client") as client:
        response = auth_client.post(URL, _policy([check], key), format="json")
    assert response.status_code == 400, response.json()
    assert "cannot redact" in str(response.json())
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization
    ).exists()
    client.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config",
    [
        {"patterns": [r"\bproject-[a-z]+\b"]},
        {"words": ["restricted"], "patterns": [r"(?i)codename\s+\w+"]},
        {"words": [], "patterns": ["secret-[0-9]{4}"]},
        {"words": ["restricted"], "patterns": []},
    ],
)
def test_key_policy_blocklist_accepts_patterns(auth_client, organization, config):
    key = _key(organization)
    with patch("agentcc.services.config_push.get_gateway_client"):
        response = auth_client.post(
            URL, _policy([_blocklist(config)], key), format="json"
        )
    assert response.status_code == 200, response.json()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config",
    [
        {"patterns": "restricted"},
        {"patterns": []},
        {"patterns": [""]},
        {"patterns": [42]},
        {"patterns": ["(?=lookahead)x"]},
        {"patterns": ["(unclosed"]},
        {"words": "restricted", "patterns": ["x"]},
        {"words": [], "patterns": []},
    ],
)
def test_key_policy_blocklist_refuses_unusable_patterns(
    auth_client, organization, config
):
    key = _key(organization)
    with patch("agentcc.services.config_push.get_gateway_client") as client:
        response = auth_client.post(
            URL, _policy([_blocklist(config)], key), format="json"
        )
    assert response.status_code == 400, response.json()
    assert "keyword-blocklist" in str(response.json())
    client.assert_not_called()


@pytest.mark.django_db
def test_patterns_only_blocklist_reaches_the_gateway_unchanged(
    auth_client, organization
):
    key = _key(organization)
    config = {"patterns": [r"\bproject-[a-z]+\b"]}
    org_config = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        guardrails={"checks": {}, "fail_open": False},
    )
    with patch("agentcc.services.config_push.get_gateway_client"):
        response = auth_client.post(
            URL, _policy([_blocklist(config, action="redact")], key), format="json"
        )
    assert response.status_code == 200, response.json()
    with patch("agentcc.services.config_push.get_gateway_client") as client:
        assert push_org_config(str(organization.id), org_config, replica_only=True)
    client.return_value.set_org_config.assert_called_once()
    payload = client.return_value.set_org_config.call_args.args[1]
    live = payload["guardrails"]["key_policies"][0]["checks"]["keyword-blocklist"]
    assert live["config"] == config
    assert live["action"] == "redact"
    assert "configuration_error" not in live


@pytest.mark.integration
@pytest.mark.api
class TestOrgGuardrailEditsRefuseRedact:
    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_guardrail_refuses_redact_on_a_check_that_cannot_redact(
        self, push, auth_client, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            guardrails={"rules": []},
        )
        response = auth_client.post(
            f"{GATEWAY_URL}/update-guardrail/",
            {
                "name": "prompt-injection",
                "config": {"enabled": True, "action": "redact"},
            },
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert "cannot redact" in str(response.json())
        push.assert_not_called()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_guardrail_accepts_redact_on_secret_detection(
        self, push, auth_client, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            guardrails={"rules": []},
        )
        response = auth_client.post(
            f"{GATEWAY_URL}/update-guardrail/",
            {
                "name": "secret-detection",
                "config": {"enabled": True, "action": "redact"},
            },
            format="json",
        )
        assert response.status_code == 200, response.json()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_refuses_redact_on_a_check_that_cannot_redact(
        self, push, auth_client, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            guardrails={"checks": {}},
        )
        response = auth_client.post(
            f"{GATEWAY_URL}/update-config/",
            {
                "guardrails": {
                    "checks": {
                        "topic-restriction": {"enabled": True, "action": "redact"}
                    }
                }
            },
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert "cannot redact" in str(response.json())
        push.assert_not_called()
