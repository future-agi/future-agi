"""Gateway guardrail edits reach the check that push runs, for every provider."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.services.config_push import _transform_guardrails

pytestmark = [pytest.mark.django_db, pytest.mark.api]

UPDATE = "/agentcc/gateways/default/update-guardrail/"
TOGGLE = "/agentcc/gateways/default/toggle-guardrail/"
# A check with no registry alias and no provider default: not Future AGI.
NAME = "custom-filter"
POLICY = str(uuid.uuid4())


def _row(**changes: object) -> dict:
    # A checks[] row as a policy sync stores it.
    return {
        "name": NAME,
        "enabled": True,
        "action": "block",
        "threshold": 0.8,
        "config": {"source": "seed"},
        "_policy": POLICY,
        **changes,
    }


def _edit(
    client: APIClient,
    organization: Organization,
    guardrails: dict,
    url: str,
    body: dict,
) -> dict:
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails=guardrails
    )
    with patch("agentcc.views.gateway.push_org_config", return_value=True) as push:
        response = client.post(url, body, format="json")
    assert response.status_code == 200, response.json()
    push.assert_called_once()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.version == 2
    return active.guardrails


@pytest.mark.parametrize("enabled", [False, True])
def test_toggle_changes_the_listed_check_that_runs(
    auth_client: APIClient, organization: Organization, enabled: bool
) -> None:
    other = _row(name="other-filter", enabled=not enabled, config={"source": "other"})
    stale = {"name": NAME, "enabled": not enabled}
    seeded = {"checks": [other, _row(enabled=not enabled)], "rules": [stale]}
    saved = _edit(
        auth_client,
        organization,
        seeded,
        TOGGLE,
        {"name": NAME, "enabled": enabled},
    )
    assert saved["checks"] == [other, _row(enabled=enabled)]
    assert saved["rules"] == [stale]
    wire = _transform_guardrails(saved)["checks"][NAME]
    assert wire["enabled"] is enabled
    assert wire["config"] == {"source": "seed"}


def test_update_changes_the_listed_check_that_runs(
    auth_client: APIClient, organization: Organization
) -> None:
    other = _row(name="other-filter", config={"source": "other"})
    stale = {"name": NAME, "enabled": True}
    seeded = {"checks": [other, _row()], "rules": [stale]}
    payload = {
        "enabled": False,
        "action": "warn",
        "threshold": 0.4,
        "_policy": str(uuid.uuid4()),
    }
    saved = _edit(
        auth_client,
        organization,
        seeded,
        UPDATE,
        {"name": NAME, "config": payload},
    )
    # Omitted fields and the policy that owns the row stay.
    edited = _row(enabled=False, action="warn", threshold=0.4)
    assert saved["checks"] == [other, edited]
    assert saved["rules"] == [stale]
    wire = _transform_guardrails(saved)["checks"][NAME]
    assert wire == {
        "enabled": False,
        "action": "warn",
        "confidence_threshold": 0.4,
        "config": {"source": "seed"},
    }


@pytest.mark.parametrize("url", [UPDATE, TOGGLE])
def test_duplicate_listed_check_is_refused(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    shadow = _row(config={"source": "shadow"})
    seeded = {"checks": [shadow, _row()]}
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails=seeded
    )
    body = (
        {"name": NAME, "config": {"enabled": False, "action": "warn"}}
        if url == UPDATE
        else {"name": NAME, "enabled": False}
    )
    with patch("agentcc.views.gateway.push_org_config", return_value=True) as push:
        response = auth_client.post(url, body, format="json")
    assert response.status_code == 400, response.json()
    assert "name one check twice" in str(response.json())
    assert NAME in str(response.json())
    push.assert_not_called()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.version == 1
    assert active.guardrails == seeded


@pytest.mark.parametrize("url", [UPDATE, TOGGLE])
def test_absent_check_is_added_to_the_list(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    other = _row(name="other-filter")
    body = (
        {"name": NAME, "config": {"action": "warn", "config": {"source": "new"}}}
        if url == UPDATE
        else {"name": NAME, "enabled": False}
    )
    saved = _edit(auth_client, organization, {"checks": [other]}, url, body)
    assert saved["checks"][0] == other
    assert [row["name"] for row in saved["checks"]] == ["other-filter", NAME]
    assert "rules" not in saved
    wire = _transform_guardrails(saved)["checks"]
    assert set(wire) == {"other-filter", NAME}
    if url == UPDATE:
        assert wire[NAME]["enabled"] is True
        assert wire[NAME]["action"] == "warn"
        assert wire[NAME]["config"] == {"source": "new"}
    else:
        assert wire[NAME]["enabled"] is False


def test_rule_name_edits_the_listed_registry_named_check(
    auth_client: APIClient, organization: Organization
) -> None:
    # pii-detector and pii-detection are one check once pushed.
    row = {"name": "pii-detection", "enabled": True, "config": {"entities": ["email"]}}
    saved = _edit(
        auth_client,
        organization,
        {"checks": [row]},
        TOGGLE,
        {"name": "pii-detector", "enabled": False},
    )
    assert saved["checks"] == [{**row, "enabled": False}]
    wire = _transform_guardrails(saved)["checks"]["pii-detection"]
    assert wire["enabled"] is False
    assert wire["config"]["entities"] == ["email"]


@pytest.mark.parametrize("empty_list", [False, True])
@pytest.mark.parametrize("url", [UPDATE, TOGGLE])
def test_rules_shape_is_still_edited_in_rules(
    auth_client: APIClient, organization: Organization, url: str, empty_list: bool
) -> None:
    rule = _row()
    seeded: dict = {"rules": [rule]}
    if empty_list:
        # The policy sync's old empty placeholder: push still runs rules[].
        seeded["checks"] = []
    body = (
        {"name": NAME, "config": {"action": "warn", "threshold": 0.4}}
        if url == UPDATE
        else {"name": NAME, "enabled": False}
    )
    saved = _edit(auth_client, organization, seeded, url, body)
    if url == UPDATE:
        # A rules update replaces the row.
        assert saved["rules"] == [{"action": "warn", "threshold": 0.4, "name": NAME}]
    else:
        assert saved["rules"] == [{**rule, "enabled": False}]
    # Only a toggle adds the empty checks{} placeholder.
    placeholder: dict | None = {} if url == TOGGLE else None
    assert saved.get("checks") == ([] if empty_list else placeholder)
    wire = _transform_guardrails(saved)["checks"][NAME]
    if url == UPDATE:
        assert (wire["enabled"], wire["action"]) == (True, "warn")
        assert wire["confidence_threshold"] == 0.4
    else:
        assert wire["enabled"] is False


@pytest.mark.parametrize("url", [UPDATE, TOGGLE])
def test_checks_map_is_still_edited_in_the_map(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    check = {
        "enabled": True,
        "action": "block",
        "confidence_threshold": 0.8,
        "config": {"source": "seed"},
        "_policy": POLICY,
    }
    body = (
        {"name": NAME, "config": {"action": "warn", "threshold": 0.4}}
        if url == UPDATE
        else {"name": NAME, "enabled": False}
    )
    saved = _edit(auth_client, organization, {"checks": {NAME: check}}, url, body)
    changes = (
        {"action": "warn", "confidence_threshold": 0.4}
        if url == UPDATE
        else {"enabled": False}
    )
    assert saved == {"checks": {NAME: {**check, **changes}}}
    wire = _transform_guardrails(saved)["checks"][NAME]
    assert wire["config"] == {"source": "seed"}
    assert wire["enabled"] is (url == UPDATE)
