"""The org-config editor refuses a key policy the key-policy API refuses."""

import json
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccOrgConfig

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ORG = "/agentcc/org-configs/"
CONFIG = "/agentcc/gateways/default/update-config/"
PUSH = {
    ORG: "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
    CONFIG: "agentcc.views.gateway.push_org_config",
}
GOOD = {
    "secret-detection": {
        "enabled": True,
        "action": "block",
        "confidence_threshold": 0.5,
    }
}

surfaces = pytest.mark.parametrize("url", [ORG, CONFIG])
spellings = pytest.mark.parametrize(
    "field,keys_field", [("key_policies", "key_ids"), ("keyPolicies", "keyIds")]
)


def _seed(organization: Organization) -> None:
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails={}
    )


def _key(organization: Organization, gateway_id: str = "gw-editor") -> AgentccAPIKey:
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization, gateway_key_id=gateway_id, name="Synthetic"
    )


def _policy(keys_field: str, key_ids: list, checks: dict | None = None) -> dict:
    return {
        "id": "editor-policy",
        keys_field: key_ids,
        "checks": GOOD if checks is None else checks,
    }


def _save(client: APIClient, url: str, field: str, policies: list):
    with patch(PUSH[url], return_value=True) as push:
        response = client.post(url, {"guardrails": {field: policies}}, format="json")
    return response, push


@spellings
@pytest.mark.parametrize(
    "key_ids", [["gw-missing"], "dashboard"], ids=["unknown", "dashboard-id"]
)
def test_activating_a_version_with_a_refused_key_policy_is_refused(
    auth_client: APIClient,
    organization: Organization,
    field: str,
    keys_field: str,
    key_ids: object,
) -> None:
    """An older version saved before inline key policies were checked does not
    go live again with one the key-policy API, or the gateway, would refuse."""
    _seed(organization)
    key = _key(organization)
    refs = [str(key.id)] if key_ids == "dashboard" else key_ids
    older = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=2,
        is_active=False,
        guardrails={field: [_policy(keys_field, refs)]},
    )

    with patch(PUSH[ORG], return_value=True) as push:
        response = auth_client.post(f"{ORG}{older.id}/activate/", format="json")

    assert response.status_code == 400, response.json()
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    assert sorted(versions.values_list("version", "is_active")) == [
        (1, True),
        (2, False),
    ]
    push.assert_not_called()


@spellings
def test_activating_a_version_with_a_valid_key_policy_still_works(
    auth_client: APIClient,
    organization: Organization,
    field: str,
    keys_field: str,
) -> None:
    _seed(organization)
    _key(organization)
    older = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=2,
        is_active=False,
        guardrails={field: [_policy(keys_field, ["gw-editor"])]},
    )

    with patch(PUSH[ORG], return_value=True) as push:
        response = auth_client.post(f"{ORG}{older.id}/activate/", format="json")

    assert response.status_code == 200, response.json()
    older.refresh_from_db()
    assert older.is_active is True
    push.assert_called_once()


def _assert_refused(
    client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    policies: list,
    message: str,
) -> None:
    response, push = _save(client, url, field, policies)
    assert response.status_code == 400, response.json()
    assert message in json.dumps(response.json())
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    assert list(versions.values_list("version", "is_active")) == [(1, True)]
    push.assert_not_called()


@surfaces
@spellings
def test_unknown_key_reference_is_refused(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
) -> None:
    _seed(organization)
    _key(organization)
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, ["gw-missing"])],
        "Unknown or unauthorized key IDs: ['gw-missing']",
    )


@surfaces
@spellings
@pytest.mark.parametrize("by", ["gateway_key_id", "id"])
def test_key_of_another_organization_is_refused(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
    by: str,
) -> None:
    _seed(organization)
    foreign = Organization.objects.create(name="Key Policy Foreign Org")
    other = _key(foreign, "gw-foreign")
    ref = other.gateway_key_id if by == "gateway_key_id" else str(other.id)
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, [ref])],
        f"Unknown or unauthorized key IDs: ['{ref}']",
    )


@surfaces
@spellings
def test_policy_without_keys_is_refused(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
) -> None:
    _seed(organization)
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, [])],
        "Key policies require at least one applied key",
    )


@surfaces
@spellings
@pytest.mark.parametrize(
    "check,message",
    [
        (
            {"enabled": True, "action": "explode"},
            "Check at index 0 has invalid action",
        ),
        (
            {"enabled": True, "confidence_threshold": 50},
            "Check at index 0 has invalid confidence_threshold",
        ),
    ],
)
def test_malformed_check_is_refused(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
    check: dict,
    message: str,
) -> None:
    _seed(organization)
    key = _key(organization)
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, [key.gateway_key_id], {"custom": check})],
        message,
    )


@surfaces
@spellings
def test_malformed_builtin_config_is_refused(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
) -> None:
    _seed(organization)
    key = _key(organization)
    checks = {"secret-detection": {"enabled": True, "config": {"types": ["bogus"]}}}
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, [key.gateway_key_id], checks)],
        "Check at index 0 (secret-detection): "
        "types must be an array of supported detector names",
    )


@surfaces
@spellings
def test_one_check_named_twice_is_refused(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
) -> None:
    _seed(organization)
    key = _key(organization)
    checks = {"pii-detector": {"enabled": True}, "pii-detection": {"enabled": True}}
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, [key.gateway_key_id], checks)],
        "Duplicate canonical check identities cannot run on the gateway. "
        "Remove duplicates or deactivate the policy.",
    )


@surfaces
@spellings
def test_refusal_names_the_policy_that_failed(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
) -> None:
    _seed(organization)
    key = _key(organization)
    good = _policy(keys_field, [key.gateway_key_id])
    bad = _policy(keys_field, ["gw-missing"])
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [good, bad],
        f"guardrails.{field}[1].applied_keys",
    )


@surfaces
@spellings
@pytest.mark.parametrize("with_gateway_id", [False, True])
def test_dashboard_key_id_is_refused(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
    with_gateway_id: bool,
) -> None:
    # The gateway matches an inline policy's refs to gateway key IDs only, so
    # a policy that names a key by its dashboard ID would never run.
    _seed(organization)
    key = _key(organization)
    dashboard_id = str(key.id)
    refs = [key.gateway_key_id, dashboard_id] if with_gateway_id else [dashboard_id]
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, refs)],
        "Inline key policies name keys by gateway_key_id; the gateway does not "
        f"match these dashboard key IDs: ['{dashboard_id}']",
    )


@surfaces
@spellings
def test_outbound_address_is_refused_before_key_references(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
) -> None:
    # Both routes check the whole section's outbound addresses first, so they
    # refuse the same policy with the same reason.
    _seed(organization)
    hook = {"enabled": True, "config": {"endpoint": "http://example.com/"}}
    endpoint = f"guardrails.{field}[0].checks.custom-hook.config.endpoint"
    _assert_refused(
        auth_client,
        organization,
        url,
        field,
        [_policy(keys_field, ["gw-missing"], {"custom-hook": hook})],
        f"{endpoint} must be an https URL",
    )


@surfaces
@spellings
def test_valid_key_policy_still_saves(
    auth_client: APIClient,
    organization: Organization,
    url: str,
    field: str,
    keys_field: str,
) -> None:
    _seed(organization)
    key = _key(organization)
    policies = [_policy(keys_field, [key.gateway_key_id])]
    response, push = _save(auth_client, url, field, policies)
    assert response.status_code == 200, response.json()
    push.assert_called_once()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.version == 2
    assert active.guardrails[field] == policies
