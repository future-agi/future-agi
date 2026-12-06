"""A Protect Template is required on creation or enable, not on every save."""

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.config_push import _transform_guardrails

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ORG = "/agentcc/org-configs/"
UPDATE = "/agentcc/gateways/default/update-guardrail/"
TOGGLE = "/agentcc/gateways/default/toggle-guardrail/"
NAME = "futureagi-eval"
MESSAGE = (
    "Select at least one Protect Template for this Future AGI guardrail "
    "(config.eval_ids or config.eval_id)."
)


def _seed(organization: Organization, guardrails: dict) -> None:
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails=guardrails
    )


def _post(
    client: APIClient,
    organization: Organization,
    url: str,
    payload: dict,
    *,
    error_at: str | None = None,
) -> None:
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    boundary = (
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
        if url == ORG
        else "agentcc.views.gateway.push_org_config"
    )
    with patch(boundary, return_value=True) as push:
        response = client.post(url, payload, format="json")
    if error_at is None:
        assert response.status_code == 200, response.json()
        assert versions.get(is_active=True).version == 2
        push.assert_called_once()
    else:
        assert response.status_code == 400, response.json()
        error = response.json()
        assert error["code"] == "missing_eval_id"
        assert error["attr"] == error_at
        assert error["details"] == {error_at: [MESSAGE]}
        assert list(versions.values_list("version", "is_active")) == [(1, True)]
        push.assert_not_called()


def _request(url: str, name: str, row: dict, guardrails: dict) -> dict:
    if url == ORG:
        return {"guardrails": guardrails}
    if url == UPDATE:
        return {"name": name, "config": row}
    return {"name": name, "enabled": row["enabled"]}


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
@pytest.mark.parametrize("enabled", [False, True])
def test_creation_requires_selection_even_when_disabled(
    auth_client: APIClient, organization: Organization, url: str, enabled: bool
) -> None:
    _seed(organization, {"checks": {"sibling": {"enabled": False}}})
    check = {"enabled": enabled, "config": {}}
    _post(
        auth_client,
        organization,
        url,
        _request(url, NAME, check, {"checks": {NAME: check}}),
        error_at=f"guardrails.checks.{NAME}.config.eval_ids",
    )
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization
    ).exists()


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
@pytest.mark.parametrize("field", ["rules", "checks"])
def test_enabling_custom_futureagi_rule_checks_the_effective_list(
    auth_client: APIClient, organization: Organization, url: str, field: str
) -> None:
    name = "custom-protect"
    config = {"provider": "futureagi", "eval_ids": [" "], "eval_id": "ignored"}
    old = {"name": name, "enabled": False, "config": config}
    new = {**old, "enabled": True}
    _seed(organization, {field: [old]})
    _post(
        auth_client,
        organization,
        url,
        _request(url, name, new, {field: [new]}),
        error_at=f"guardrails.{field}[0].config.eval_ids",
    )


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
def test_omitted_map_enabled_flag_is_off(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    _seed(organization, {"checks": {NAME: {}}})
    check = {"enabled": True}
    _post(
        auth_client,
        organization,
        url,
        _request(url, NAME, check, {"checks": {NAME: check}}),
        error_at=f"guardrails.checks.{NAME}.config.eval_ids",
    )


@pytest.mark.parametrize(
    "config",
    [{"eval_id": " \t"}, {"eval_id": True}, {"eval_ids": [None, ""]}],
)
def test_empty_or_non_identifier_values_are_not_selections(
    auth_client: APIClient, organization: Organization, config: dict
) -> None:
    _seed(organization, {})
    _post(
        auth_client,
        organization,
        ORG,
        {"guardrails": {"rules": [{"name": NAME, "config": config}]}},
        error_at="guardrails.rules[0].config.eval_ids",
    )


@pytest.mark.parametrize("url", [ORG, UPDATE])
def test_switching_provider_is_creation_even_under_an_existing_name(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    old = {"enabled": True, "config": {"provider": "expression"}}
    _seed(organization, {"checks": {NAME: old}})
    check = {"enabled": True, "config": {"provider": "futureagi"}}
    _post(
        auth_client,
        organization,
        url,
        _request(url, NAME, check, {"checks": {NAME: check}}),
        error_at=f"guardrails.checks.{NAME}.config.eval_ids",
    )


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
@pytest.mark.parametrize(
    "config,expected",
    [
        ({"eval_ids": [7, "8"], "eval_id": "ignored"}, ["7", "8"]),
        ({"eval_id": "legacy"}, ["legacy"]),
        ({"eval_ids": [], "eval_id": 9}, ["9"]),
    ],
)
def test_selection_reaches_the_gateway(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    config: dict,
    expected: list[str],
) -> None:
    # Toggle has no config argument; its selection must come from the active version.
    old = {NAME: {"enabled": False, "config": config}} if url == TOGGLE else {}
    _seed(organization, {"checks": old})
    check = {"enabled": True, "config": config}
    payload = _request(url, NAME, check, {"checks": {NAME: check}})
    _post(auth_client, organization, url, payload)
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    wire = _transform_guardrails(saved.guardrails)["checks"][NAME]
    assert wire["enabled"] is True
    assert wire["config"]["eval_ids"] == expected


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
def test_unrelated_edit_preserves_running_check_without_template(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    # List entries default on. The editor can send a checks map for a saved rule.
    _seed(organization, {"rules": [{"name": NAME}], "fail_open": False})
    sibling = {"enabled": True, "config": {"provider": "expression"}}
    guardrails = {
        "fail_open": True,
        "checks": {NAME: {"enabled": True}, "other": sibling},
    }
    _post(auth_client, organization, url, _request(url, "other", sibling, guardrails))
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    wire = _transform_guardrails(saved.guardrails)
    assert wire["checks"][NAME]["enabled"] is True
    assert "eval_id" not in wire["checks"][NAME]["config"]
    assert wire["checks"]["other"]["enabled"] is True
    if url == ORG:
        assert wire["fail_open"] is True


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
def test_already_enabled_template_less_check_is_not_an_enable(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    _seed(organization, {"rules": [{"name": NAME}]})
    check = {"enabled": True, "action": "warn"}
    payload = _request(url, NAME, check, {"rules": [{"name": NAME, **check}]})
    _post(auth_client, organization, url, payload)


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
def test_disabling_template_less_check_is_allowed(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    _seed(organization, {"checks": {NAME: {"enabled": True}}})
    check = {"enabled": False}
    payload = _request(url, NAME, check, {"checks": {NAME: check}})
    _post(auth_client, organization, url, payload)
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert saved.guardrails["checks"][NAME]["enabled"] is False


def test_removing_template_less_check_is_allowed(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(organization, {"rules": [{"name": NAME}]})
    _post(auth_client, organization, ORG, {"guardrails": {"rules": []}})
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert saved.guardrails["rules"] == []


@pytest.mark.parametrize("url", [ORG, UPDATE, TOGGLE])
@pytest.mark.parametrize(
    "name,provider", [(NAME, "expression"), ("pii-detector", "futureagi")]
)
def test_other_gateway_adapters_do_not_need_a_template(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    name: str,
    provider: str,
) -> None:
    config = {"provider": provider}
    _seed(organization, {"checks": {name: {"enabled": False, "config": config}}})
    check = {"enabled": True, "config": config}
    payload = _request(url, name, check, {"checks": {name: check}})
    _post(auth_client, organization, url, payload)
