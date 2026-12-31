"""A guardrail save is not refused for an old value in a section it leaves alone.

The Guardrails Configuration tab, and a guardrail's new credential, post the
whole active config back with the guardrail change. Values stored before a check
existed stay as they are; a section the save edits, turns on or brings back is
still checked.
"""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig

ORG_CONFIGS = "/agentcc/org-configs/"
ACTIVE = f"{ORG_CONFIGS}active/"
# The sections utils/orgConfig.js writableOrgConfig sends.
SECTIONS = (
    "guardrails",
    "routing",
    "cache",
    "rate_limiting",
    "budgets",
    "cost_tracking",
    "ip_acl",
    "alerting",
    "privacy",
    "tool_policy",
    "mcp",
    "a2a",
    "audit",
    "model_database",
    "model_map",
)
BAD_IP = {"enabled": True, "allow": ["office", "203.0.113.0/24"]}
BAD_PATTERN = {
    "enabled": True,
    "redact_patterns": [{"name": "card", "pattern": r"(?<!\d)\d{16}"}],
}
SECRET_URL = "https://hooks.example.com/alerts?token=synthetic-hook-token"
BAD_WINDOW = {
    "enabled": True,
    "rules": [
        {
            "name": "errors",
            "metric": "error_rate",
            "condition": ">",
            "threshold": 0.5,
            "window": "1d",
            "channels": ["hook"],
        }
    ],
    "channels": [
        {
            "name": "hook",
            "type": "webhook",
            "url": SECRET_URL,
            "headers": {"Authorization": "Bearer synthetic-header-token"},
        }
    ],
}
BAD_AUDIT = {"enabled": True, "min_severity": "warning"}
STORED = {
    "ip_acl": BAD_IP,
    "privacy": BAD_PATTERN,
    "alerting": BAD_WINDOW,
    "audit": BAD_AUDIT,
}

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _no_gateway():
    with (
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
        patch("tfc.ee_gating.check_ee_feature"),
        # Its host is a placeholder: only the address check is left out.
        patch("agentcc.services.outbound_settings.url_error", return_value=None),
    ):
        yield


def _store(user, version=1, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=version, is_active=True, **sections
    )


def _active(user):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )


def _as_read(client):
    """The payload the page builds from the config it read."""
    read = client.get(ACTIVE).json()["result"]
    return {name: read[name] for name in SECTIONS if read.get(name) is not None}


def _save_guardrails(client, payload):
    payload["guardrails"] = {**payload.get("guardrails", {}), "fail_open": True}
    return client.post(ORG_CONFIGS, payload, format="json")


@pytest.mark.parametrize("section", sorted(STORED))
def test_an_old_value_in_another_section_does_not_refuse_the_save(
    auth_client, user, section
):
    _store(user, **{section: STORED[section]})
    response = _save_guardrails(auth_client, _as_read(auth_client))
    assert response.status_code == 200, response.json()
    active = _active(user)
    assert active.version == 2
    assert active.guardrails["fail_open"] is True
    assert getattr(active, section) == STORED[section]


def test_the_masked_alert_credentials_are_kept(auth_client, user):
    _store(user, **STORED)
    payload = _as_read(auth_client)
    assert "synthetic-h" not in str(payload["alerting"])
    response = _save_guardrails(auth_client, payload)
    assert response.status_code == 200, response.json()
    assert _active(user).alerting == BAD_WINDOW


@pytest.mark.parametrize(
    "section, edited, named",
    [
        ("ip_acl", {**BAD_IP, "deny": ["vpn"]}, "'vpn'"),
        (
            "privacy",
            {
                **BAD_PATTERN,
                "redact_patterns": [
                    *BAD_PATTERN["redact_patterns"],
                    {"name": "pin", "pattern": r"(a)\1"},
                ],
            },
            "'pin'",
        ),
        ("audit", {**BAD_AUDIT, "min_severity": "loud"}, "min_severity"),
    ],
)
def test_a_section_the_save_edits_is_checked(auth_client, user, section, edited, named):
    _store(user, **{section: STORED[section]})
    payload = {**_as_read(auth_client), section: edited}
    response = _save_guardrails(auth_client, payload)
    assert response.status_code == 400, response.json()
    assert named in str(response.json())
    assert _active(user).version == 1


@pytest.mark.parametrize("section", ["ip_acl", "privacy", "alerting"])
def test_turning_a_bad_section_on_is_refused(auth_client, user, section):
    _store(user, **{section: {**STORED[section], "enabled": False}})
    payload = _as_read(auth_client)
    payload[section] = {**payload[section], "enabled": True}
    response = _save_guardrails(auth_client, payload)
    assert response.status_code == 400, response.json()
    assert _active(user).version == 1


def test_a_page_read_before_the_repair_does_not_bring_the_bad_value_back(
    auth_client, user
):
    _store(user, ip_acl=BAD_IP)
    stale = _as_read(auth_client)
    AgentccOrgConfig.no_workspace_objects.filter(organization=user.organization).update(
        ip_acl={"enabled": True, "allow": ["203.0.113.0/24"]}
    )
    response = _save_guardrails(auth_client, stale)
    assert response.status_code == 400, response.json()
    assert "'office'" in str(response.json())
    assert _active(user).ip_acl["allow"] == ["203.0.113.0/24"]
