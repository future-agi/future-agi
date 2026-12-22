"""A Protect Template is required on creation or enable, not on every save."""

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction
from django.db.models import QuerySet
from rest_framework.test import APIClient

from accounts.models import Organization
from accounts.models.user import OrgApiKey
from agentcc.models import AgentccAPIKey, AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.config_push import _build_payload, _transform_guardrails

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ORG = "/agentcc/org-configs/"
UPDATE = "/agentcc/gateways/default/update-guardrail/"
TOGGLE = "/agentcc/gateways/default/toggle-guardrail/"
CONFIG = "/agentcc/gateways/default/update-config/"
ORG_PUSH = "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
NAME = "futureagi-eval"
MESSAGE = (
    "Select at least one Protect Template for this Future AGI guardrail "
    "(config.eval_ids or config.eval_id)."
)


@pytest.fixture(autouse=True)
def _inherited_fi_system_key(organization: Organization) -> None:
    OrgApiKey.no_workspace_objects.create(
        organization=organization,
        api_key="fi-system-key",
        secret_key="fi-system-secret",
        type="system",
        enabled=True,
    )


def _seed(organization: Organization, guardrails: dict) -> None:
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails=guardrails
    )


def _own_inline_keys(organization: Organization, payload: dict) -> None:
    guardrails = payload.get("guardrails", {})
    for field in ("key_policies", "keyPolicies"):
        for policy in guardrails.get(field, []):
            for ref in policy.get("key_ids", policy.get("keyIds", [])):
                AgentccAPIKey.no_workspace_objects.get_or_create(
                    organization=organization,
                    gateway_key_id=ref,
                    defaults={"name": ref},
                )


def _post(
    client: APIClient,
    organization: Organization,
    url: str,
    payload: dict,
    *,
    error_at: str | None = None,
) -> None:
    _own_inline_keys(organization, payload)
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    boundary = ORG_PUSH if url == ORG else "agentcc.views.gateway.push_org_config"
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
    [
        {"eval_id": " \t"},
        {"eval_id": True},
        {"eval_ids": [None, ""]},
        {"eval_ids": " ", "eval_id": "shadowed"},
    ],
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
        ({"eval_ids": "11", "eval_id": "ignored"}, ["11"]),
        ({"eval_ids": 12}, ["12"]),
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


def _inline(policy_id: str, check: dict) -> dict:
    return {
        "id": policy_id,
        "key_ids": [f"key-{policy_id}"],
        "checks": {"custom": check},
    }


@pytest.mark.parametrize("transition", ["create", "enable"])
@pytest.mark.parametrize("field", ["key_policies", "keyPolicies"])
def test_inline_policy_requires_selection_within_its_own_identity(
    auth_client: APIClient, organization: Organization, transition: str, field: str
) -> None:
    on = {"enabled": True, "config": {"provider": "futureagi"}}
    sibling = _inline("sibling", on)
    previous = [sibling]
    if transition == "enable":
        previous.insert(0, _inline("target", {"config": on["config"]}))
    _seed(organization, {"key_policies": previous})
    _post(
        auth_client,
        organization,
        ORG,
        {"guardrails": {field: [sibling, _inline("target", on)]}},
        error_at=f"guardrails.{field}[1].checks.custom.config.eval_ids",
    )


@pytest.mark.parametrize(
    "selection", [{"eval_ids": [5]}, {"eval_ids": [], "eval_id": 5}]
)
def test_inline_policy_carries_old_check_and_runs_selected_template(
    auth_client: APIClient, organization: Organization, selection: dict
) -> None:
    check = {"enabled": True, "config": {"provider": "futureagi"}}
    old = _inline("original", check)
    _seed(organization, {"key_policies": [old]})
    new = _inline("new", {**check, "config": {**check["config"], **selection}})
    _post(
        auth_client,
        organization,
        ORG,
        {"guardrails": {"fail_open": True, "key_policies": [new, old]}},
    )
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    wire = _build_payload(str(organization.id), active)["guardrails"]["key_policies"]
    selected = wire[0]["checks"]["custom"]["config"]
    assert (selected.get("eval_ids") or [selected["eval_id"]]) == ["5"]
    assert wire[1]["checks"]["custom"] == check


def test_inline_policy_disable_and_removal_do_not_require_templates(
    auth_client: APIClient, organization: Organization
) -> None:
    on = {"enabled": True, "config": {"provider": "futureagi"}}
    off = {**on, "enabled": False}
    _seed(
        organization, {"key_policies": [_inline("disable", on), _inline("remove", on)]}
    )
    result = {"key_policies": [_inline("disable", off)]}
    _post(auth_client, organization, ORG, {"guardrails": result})


@pytest.mark.parametrize("shadow", ["checks", "rules"])
def test_inline_policy_is_not_validated_when_push_drops_it(
    auth_client: APIClient, organization: Organization, shadow: str
) -> None:
    _seed(organization, {})
    on = {"enabled": True, "config": {"provider": "futureagi"}}
    guardrails = {
        "key_policies": [_inline("inline", on)],
        shadow: [{"name": "secret-detection", "enabled": False}],
    }
    _post(auth_client, organization, ORG, {"guardrails": guardrails})
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    wire = _build_payload(str(organization.id), active)["guardrails"]
    assert all(policy["id"] != "inline" for policy in wire.get("key_policies", []))


def test_inline_policy_is_validated_while_a_stored_policy_replaces_it(
    auth_client: APIClient, organization: Organization
) -> None:
    # The stored inline list is pushed again once the DB assignment ends.
    _seed(organization, {})
    key = AgentccAPIKey.no_workspace_objects.create(
        organization=organization, name="assigned", gateway_key_id="assigned"
    )
    AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="assigned",
        scope="key",
        runs_on_gateway=True,
        applied_keys=[str(key.pk)],
        checks=[{"name": "secret-detection", "enabled": False}],
    )
    on = {"enabled": True, "config": {"provider": "futureagi"}}
    _post(
        auth_client,
        organization,
        ORG,
        {"guardrails": {"key_policies": [_inline("inline", on)]}},
        error_at="guardrails.key_policies[0].checks.custom.config.eval_ids",
    )


@pytest.mark.parametrize("keys_field", ["key_ids", "keyIds"])
def test_reordering_inline_policies_with_one_id_keeps_each_identity(
    auth_client: APIClient, organization: Organization, keys_field: str
) -> None:
    on = {"enabled": True, "config": {"provider": "futureagi"}}
    off = {**on, "enabled": False}

    def policy(check: dict, key: str) -> dict:
        row = {k: v for k, v in _inline("dup", check).items() if k != "key_ids"}
        return {**row, keys_field: [key]}

    first = policy(on, "key-a")
    second = policy(off, "key-b")
    _seed(organization, {"key_policies": [first, second]})
    # Moving key-b to the front and enabling it must not inherit key-a's
    # already-enabled state from the same position.
    reordered = [
        {**second, "checks": first["checks"]},
        {**first, "checks": second["checks"]},
    ]
    _post(
        auth_client,
        organization,
        ORG,
        {"guardrails": {"key_policies": reordered}},
        error_at="guardrails.key_policies[0].checks.custom.config.eval_ids",
    )


@pytest.mark.parametrize("url", [UPDATE, TOGGLE])
@pytest.mark.parametrize("turn_on", [False, True])
def test_gateway_edit_of_a_name_stored_twice_is_refused(
    auth_client: APIClient, organization: Organization, url: str, turn_on: bool
) -> None:
    shadow = {"name": NAME, "enabled": turn_on, "config": {"eval_id": "shadow"}}
    winner = {"name": NAME, "enabled": not turn_on}
    _seed(organization, {"rules": [shadow, winner]})
    payload = _request(url, NAME, {"enabled": turn_on}, {})
    if turn_on:
        # The edit lands on the last rule, which has no Protect Template.
        _post(
            auth_client,
            organization,
            url,
            payload,
            error_at="guardrails.rules[1].config.eval_ids",
        )
    else:
        versions = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        )
        with patch("agentcc.views.gateway.push_org_config", return_value=True) as push:
            response = auth_client.post(url, payload, format="json")
        assert response.status_code == 400, response.json()
        assert "name one check twice" in str(response.json())
        assert NAME in str(response.json())
        assert list(versions.values_list("version", "is_active")) == [(1, True)]
        push.assert_not_called()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.guardrails["rules"] == [shadow, winner]
    # Until the stored copy is removed, the check runs while either rule is on.
    assert _transform_guardrails(active.guardrails)["checks"][NAME]["enabled"] is True


@pytest.mark.django_db(transaction=True)
def test_create_relocks_active_version_after_an_overlapping_save(
    auth_client: APIClient, organization: Organization
) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks")
    guardrails = {"checks": [{"name": NAME, "enabled": True}]}
    _seed(organization, guardrails)
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)

    def save() -> None:
        try:
            response = auth_client.post(
                ORG, {"guardrails": {**guardrails, "fail_open": True}}, format="json"
            )
            assert response.status_code == 200, response.json()
        finally:
            connections.close_all()

    with (
        patch(ORG_PUSH, return_value=True) as push,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        # Keep the replacement uncommitted until the POST waits on version 1.
        with transaction.atomic():
            versions.update(is_active=False)
            versions.create(
                organization=organization,
                version=2,
                is_active=True,
                guardrails=guardrails,
            )
            saving = pool.submit(save)
            deadline = time.monotonic() + 15
            with connection.cursor() as cursor:
                while True:
                    cursor.execute(
                        "SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if cursor.fetchone():
                        break
                    assert not saving.done(), "POST did not wait on the old version"
                    assert time.monotonic() < deadline, "POST did not reach the lock"
                    time.sleep(0.02)
        saving.result(timeout=15)
        push.assert_called_once()
    active = versions.get(is_active=True)
    assert active.version == 3
    assert active.guardrails["fail_open"] is True
    assert active.guardrails["checks"] == guardrails["checks"]


def test_create_returns_conflict_after_relock_cap(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(organization, {})
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    policies = AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization
    )
    assert not policies.exists()
    first = QuerySet.first
    attempts = 0

    def miss_active_lock(queryset):
        nonlocal attempts
        if queryset.model is AgentccOrgConfig and queryset.query.select_for_update:
            attempts += 1
            if attempts > 4:
                pytest.fail("Expected at most four active version lock attempts")
            if attempts == 1:
                assert policies.using(queryset.db).exists()
            # The lock misses the replaced row; the next statement sees an active row.
            return None
        return first(queryset)

    check = {"enabled": True, "config": {"eval_ids": ["7"]}}
    with patch.object(QuerySet, "first", miss_active_lock), patch(ORG_PUSH) as push:
        response = auth_client.post(
            ORG, {"guardrails": {"checks": {NAME: check}}}, format="json"
        )

    assert attempts == 4
    assert response.status_code == 409, response.json()
    assert "retry" in response.json()["message"].lower()
    assert list(versions.values_list("version", "is_active")) == [(1, True)]
    assert not policies.exists()
    push.assert_not_called()


def test_checks_map_key_names_the_check(
    auth_client: APIClient, organization: Organization
) -> None:
    # The gateway runs a map entry under its key, whatever name the entry carries.
    _seed(organization, {})
    check = {"name": "pii-detector", "enabled": True, "config": {}}
    _post(
        auth_client,
        organization,
        ORG,
        {"guardrails": {"checks": {NAME: check}}},
        error_at=f"guardrails.checks.{NAME}.config.eval_ids",
    )
    selected = {**check, "config": {"eval_ids": ["7"]}}
    _post(auth_client, organization, ORG, {"guardrails": {"checks": {NAME: selected}}})
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization, name="__ui_guardrails__"
    )
    assert [c["name"] for c in policy.checks] == [NAME]
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert list(saved.guardrails["checks"]) == [NAME]


@pytest.mark.parametrize("same_keys", [False, True])
def test_repeated_inline_policy_id_is_checked_per_policy(
    auth_client: APIClient, organization: Organization, same_keys: bool
) -> None:
    # A second policy under an existing ID is a new check, not the old one,
    # whether its keys differ or it repeats the same keys.
    on = {"enabled": True, "config": {"provider": "futureagi"}}
    _seed(organization, {"key_policies": [_inline("dup", on)]})
    second = _inline("dup", on)
    if not same_keys:
        second["key_ids"] = ["key-dup-2"]
    _post(
        auth_client,
        organization,
        ORG,
        {"guardrails": {"key_policies": [_inline("dup", on), second]}},
        error_at="guardrails.key_policies[1].checks.custom.config.eval_ids",
    )


@pytest.mark.parametrize("url", [UPDATE, TOGGLE])
def test_gateway_edit_writes_into_a_checks_list(
    auth_client: APIClient, organization: Organization, url: str
) -> None:
    config = {"eval_ids": ["7"]}
    row = {"name": NAME, "enabled": False, "config": config}
    _seed(organization, {"checks": [row], "rules": [{"name": "unused"}]})
    _post(
        auth_client,
        organization,
        url,
        _request(url, NAME, {"enabled": True, "config": config}, {}),
    )
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.guardrails["checks"] == [{**row, "enabled": True}]
    assert active.guardrails["rules"] == [{"name": "unused"}]
    wire = _transform_guardrails(active.guardrails)["checks"][NAME]
    assert wire["enabled"] is True
    assert wire["config"]["eval_ids"] == ["7"]


@pytest.mark.parametrize("seeded", [None, False])
def test_update_config_requires_selection_on_create_or_enable(
    auth_client: APIClient, organization: Organization, seeded: bool | None
) -> None:
    old = {} if seeded is None else {NAME: {"enabled": seeded, "config": {}}}
    _seed(organization, {"checks": {"sibling": {"enabled": False}, **old}})
    _post(
        auth_client,
        organization,
        CONFIG,
        {"guardrails": {"checks": {NAME: {"enabled": True}}}},
        error_at=f"guardrails.checks.{NAME}.config.eval_ids",
    )


def test_update_config_keeps_running_check_and_accepts_a_selection(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(organization, {"checks": {NAME: {"enabled": True}}, "fail_open": False})
    _post(auth_client, organization, CONFIG, {"guardrails": {"fail_open": True}})
    selected = {"enabled": True, "config": {"provider": "futureagi", "eval_ids": ["7"]}}
    patch_body = {"guardrails": {"checks": {"custom": selected}}}
    with patch("agentcc.views.gateway.push_org_config", return_value=True):
        response = auth_client.post(CONFIG, patch_body, format="json")
    assert response.status_code == 200, response.json()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    wire = _transform_guardrails(active.guardrails)["checks"]
    assert wire[NAME]["enabled"] is True
    assert wire["custom"]["config"]["eval_ids"] == ["7"]


def test_update_config_validates_inline_key_policies(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(organization, {"checks": {"sibling": {"enabled": False}}})
    on = {"enabled": True, "config": {"provider": "futureagi"}}
    _post(
        auth_client,
        organization,
        CONFIG,
        {"guardrails": {"key_policies": [_inline("inline", on)]}},
        error_at="guardrails.key_policies[0].checks.custom.config.eval_ids",
    )
