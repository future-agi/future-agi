"""Tenant failure policy survives serialization, persistence, and gateway push."""

import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection, connections, transaction
from django.db.models import QuerySet
from django.db.models.signals import post_save
from psycopg.errors import LockNotAvailable

from agentcc.contracts.gateway_admin import GuardrailConfig
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.org_config import AgentccOrgConfigWriteSerializer
from agentcc.services.config_push import (
    _build_payload,
    _transform_guardrails,
    push_org_config,
)
from agentcc.services.guardrail_sync import (
    ActiveVersionConflictError,
    sync_guardrail_policies,
)


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["rules", "checks-list", "checks-map"])
@pytest.mark.parametrize("key", ["fail_open", "failOpen"])
@pytest.mark.parametrize(
    "value,expected",
    [(False, False), (True, True), ("false", False), ("true", True), (None, False)],
)
def test_transform_preserves_explicit_boolean(shape, key, value, expected):
    check = {"name": "test-hook", "enabled": True, "action": "block", "config": {}}
    data = {key: value, "pipelineMode": "sequential"}
    if shape == "checks-map":
        data["checks"] = {
            "test-hook": {"enabled": True, "action": "block", "config": {}}
        }
    else:
        data["rules" if shape == "rules" else "checks"] = [check]
    before = deepcopy(data)
    wire = _transform_guardrails(data)
    assert wire["fail_open"] is expected
    assert wire["pipeline_mode"] == "sequential"
    assert GuardrailConfig.model_validate(wire).fail_open is expected
    assert "failOpen" not in wire and "pipelineMode" not in wire
    assert data == before


@pytest.mark.unit
@pytest.mark.parametrize(
    "guardrails",
    [
        {"fail_open": "not-a-boolean"},
        {"fail_open": []},
        {"fail_open": {}},
        {"fail_open": True, "failOpen": "false"},
        {"pipeline_mode": "unknown"},
        {"pipeline_mode": "parallel", "pipelineMode": "sequential"},
    ],
)
def test_invalid_pipeline_settings_are_refused(guardrails):
    serializer = AgentccOrgConfigWriteSerializer(data={"guardrails": guardrails})
    assert not serializer.is_valid()
    assert "guardrails" in serializer.errors


@pytest.mark.unit
def test_omitted_failure_policy_requires_opt_in():
    serializer = AgentccOrgConfigWriteSerializer(data={"guardrails": {"checks": {}}})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["guardrails"]["fail_open"] is False
    assert serializer.validated_data["guardrails"]["pipeline_mode"] == "parallel"


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "value,expected", [("false", False), ("true", True), (False, False), (True, True)]
)
def test_settings_save_and_gateway_payload(auth_client, user, value, expected):
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ) as push:
        response = auth_client.post(
            "/agentcc/org-configs/",
            {
                "guardrails": {
                    "fail_open": value,
                    "pipeline_mode": "parallel",
                    "checks": {},
                },
                "change_description": "synthetic boolean contract",
            },
            format="json",
        )
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["guardrails"]["fail_open"] is expected
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.guardrails["fail_open"] is expected
    payload = _build_payload(str(user.organization_id), config)
    assert payload["guardrails"]["fail_open"] is expected
    push.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
def test_invalid_setting_has_no_version_or_push(auth_client, user):
    before = AgentccOrgConfig.no_workspace_objects.filter(
        organization=user.organization
    ).count()
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ) as push:
        response = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": {"fail_open": "unrecognized"}},
            format="json",
        )
    assert response.status_code == 400, response.json()
    assert (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=user.organization
        ).count()
        == before
    )
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "old_mode,new_mode", [("parallel", "sequential"), ("sequential", "parallel")]
)
def test_legacy_settings_hydrate_edit_save_and_push(
    auth_client, user, old_mode, new_mode
):
    legacy = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={"failOpen": True, "pipelineMode": old_mode, "checks": {}},
    )
    before = deepcopy(legacy.guardrails)
    hydrated = auth_client.get("/agentcc/org-configs/active/")
    assert hydrated.status_code == 200
    settings = hydrated.json()["result"]["guardrails"]
    assert "failOpen" not in settings and "pipelineMode" not in settings
    assert settings["fail_open"] is True
    assert settings["pipeline_mode"] == old_mode
    settings.update(fail_open=False, pipeline_mode=new_mode)
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ) as push:
        saved = auth_client.post(
            "/agentcc/org-configs/", {"guardrails": settings}, format="json"
        )
    assert saved.status_code == 200, saved.json()
    push.assert_called_once()
    reloaded = auth_client.get("/agentcc/org-configs/active/").json()["result"][
        "guardrails"
    ]
    assert reloaded["fail_open"] is False and reloaded["pipeline_mode"] == new_mode
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    wire = _build_payload(str(user.organization_id), config)["guardrails"]
    assert wire["fail_open"] is False and wire["pipeline_mode"] == new_mode
    legacy.refresh_from_db()
    assert legacy.guardrails == before


@pytest.mark.unit
@pytest.mark.parametrize("empty", [{"rules": []}, {"checks": []}, {"checks": {}}])
def test_empty_checks_still_preserve_pipeline_policy(empty):
    data = {**empty, "failOpen": "false", "pipelineMode": "sequential"}
    before = deepcopy(data)
    wire = _transform_guardrails(data)
    assert wire == {"checks": {}, "fail_open": False, "pipeline_mode": "sequential"}
    assert GuardrailConfig.model_validate(wire).fail_open is False
    assert data == before


# Saved versions can hold both spellings of a setting: earlier dashboard edits
# added the canonical key next to the camelCase one. Each case is
# (saved settings, fail_open read back, pipeline_mode read back).
SAVED_WITH_BOTH_SPELLINGS = [
    ({"fail_open": True, "failOpen": False}, False, "parallel"),
    ({"fail_open": False, "failOpen": True}, False, "parallel"),
    ({"fail_open": True, "failOpen": "not-a-boolean"}, False, "parallel"),
    ({"fail_open": "true", "failOpen": True}, True, "parallel"),
    ({"pipeline_mode": "sequential", "pipelineMode": "parallel"}, False, "sequential"),
    ({"pipeline_mode": "parallel", "pipelineMode": "sequential"}, False, "parallel"),
    ({"pipeline_mode": "unknown"}, False, "parallel"),
    ({"pipeline_mode": None, "pipelineMode": "Sequential"}, False, "sequential"),
]


def _saved_version(organization, guardrails, version=1, is_active=True):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=is_active,
        guardrails={**guardrails, "checks": {}},
    )


def _assert_canonical(settings, fail_open, pipeline_mode):
    assert "failOpen" not in settings and "pipelineMode" not in settings
    assert settings["fail_open"] is fail_open
    assert settings["pipeline_mode"] == pipeline_mode


@pytest.mark.unit
@pytest.mark.parametrize("fail_open", [None, True, False, "false", "not-a-boolean"])
@pytest.mark.parametrize("fail_open_alias", [None, True, "false"])
@pytest.mark.parametrize("mode", [None, "sequential", " Sequential "])
@pytest.mark.parametrize("mode_alias", [None, "parallel", "unknown"])
def test_saved_reader_matches_write_reader_where_writes_are_accepted(
    fail_open, fail_open_alias, mode, mode_alias
):
    from agentcc.guardrail_settings import pipeline_settings, saved_pipeline_settings

    data = {
        "fail_open": fail_open,
        "failOpen": fail_open_alias,
        "pipeline_mode": mode,
        "pipelineMode": mode_alias,
    }
    saved = saved_pipeline_settings(data)
    assert saved["fail_open"] in (True, False)
    assert saved["pipeline_mode"] in ("parallel", "sequential")
    try:
        expected = pipeline_settings(data)
    except ValueError:
        return  # writes refuse this document; reads above still succeed
    assert saved == expected


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["rules", "checks-list", "checks-map"])
@pytest.mark.parametrize("saved,fail_open,pipeline_mode", SAVED_WITH_BOTH_SPELLINGS)
def test_gateway_payload_reads_saved_settings_with_both_spellings(
    shape, saved, fail_open, pipeline_mode
):
    check = {"name": "test-hook", "enabled": True, "action": "block", "config": {}}
    data = dict(saved)
    if shape == "checks-map":
        data["checks"] = {
            "test-hook": {"enabled": True, "action": "block", "config": {}}
        }
    else:
        data["rules" if shape == "rules" else "checks"] = [check]
    before = deepcopy(data)
    wire = _transform_guardrails(data)
    _assert_canonical(wire, fail_open, pipeline_mode)
    assert GuardrailConfig.model_validate(wire).fail_open is fail_open
    assert data == before


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("saved,fail_open,pipeline_mode", SAVED_WITH_BOTH_SPELLINGS)
def test_active_version_with_both_spellings_loads(
    auth_client, user, saved, fail_open, pipeline_mode
):
    config = _saved_version(user.organization, saved)
    before = deepcopy(config.guardrails)

    active = auth_client.get("/agentcc/org-configs/active/")
    assert active.status_code == 200, active.json()
    _assert_canonical(active.json()["result"]["guardrails"], fail_open, pipeline_mode)

    with patch("agentcc.views.gateway.get_gateway_client"):
        gateway = auth_client.get("/agentcc/gateways/default/config/")
    assert gateway.status_code == 200, gateway.json()
    _assert_canonical(gateway.json()["result"]["guardrails"], fail_open, pipeline_mode)

    wire = _build_payload(str(user.organization_id), config)["guardrails"]
    _assert_canonical(wire, fail_open, pipeline_mode)
    config.refresh_from_db()
    assert config.guardrails == before


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("saved,fail_open,pipeline_mode", SAVED_WITH_BOTH_SPELLINGS)
def test_history_with_both_spellings_lists(
    auth_client, user, saved, fail_open, pipeline_mode
):
    _saved_version(user.organization, saved, version=1, is_active=False)
    _saved_version(user.organization, {"fail_open": True}, version=2)

    history = auth_client.get("/agentcc/org-configs/")
    assert history.status_code == 200, history.json()
    by_version = {row["version"]: row for row in history.json()["result"]}
    assert set(by_version) == {1, 2}
    _assert_canonical(by_version[1]["guardrails"], fail_open, pipeline_mode)
    _assert_canonical(by_version[2]["guardrails"], True, "parallel")


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("saved,fail_open,pipeline_mode", SAVED_WITH_BOTH_SPELLINGS)
def test_older_version_with_both_spellings_opens(
    auth_client, user, saved, fail_open, pipeline_mode
):
    old = _saved_version(user.organization, saved, version=1, is_active=False)
    _saved_version(user.organization, {"fail_open": True}, version=2)

    detail = auth_client.get(f"/agentcc/org-configs/{old.id}/")
    assert detail.status_code == 200, detail.json()
    _assert_canonical(detail.json()["result"]["guardrails"], fail_open, pipeline_mode)


@pytest.mark.integration
@pytest.mark.api
def test_older_version_with_both_spellings_can_be_activated(auth_client, user):
    old = _saved_version(
        user.organization,
        {"fail_open": True, "failOpen": False, "pipelineMode": "sequential"},
        version=1,
        is_active=False,
    )
    _saved_version(user.organization, {"fail_open": True}, version=2)
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ) as push:
        response = auth_client.post(f"/agentcc/org-configs/{old.id}/activate/")
    assert response.status_code == 200, response.json()
    _assert_canonical(response.json()["result"]["guardrails"], False, "sequential")
    push.assert_called_once()
    old.refresh_from_db()
    assert old.is_active
    wire = _build_payload(str(user.organization_id), old)["guardrails"]
    _assert_canonical(wire, False, "sequential")


@pytest.mark.integration
@pytest.mark.api
def test_loaded_settings_with_both_spellings_save_back_canonical(auth_client, user):
    legacy = _saved_version(
        user.organization,
        {"fail_open": True, "failOpen": False, "pipelineMode": "sequential"},
    )
    before = deepcopy(legacy.guardrails)
    settings = auth_client.get("/agentcc/org-configs/active/").json()["result"][
        "guardrails"
    ]
    settings["fail_open"] = True
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ) as push:
        saved = auth_client.post(
            "/agentcc/org-configs/", {"guardrails": settings}, format="json"
        )
    assert saved.status_code == 200, saved.json()
    push.assert_called_once()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.version == 2
    _assert_canonical(config.guardrails, True, "sequential")
    wire = _build_payload(str(user.organization_id), config)["guardrails"]
    _assert_canonical(wire, True, "sequential")
    legacy.refresh_from_db()
    assert legacy.guardrails == before


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_other_settings_save_while_active_version_has_both_spellings(
    push, auth_client, user
):
    _saved_version(user.organization, {"fail_open": False, "failOpen": True})
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"routing": {"strategy": "round_robin"}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    push.assert_called_once()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.version == 2
    assert config.routing == {"strategy": "round_robin"}
    wire = _build_payload(str(user.organization_id), config)["guardrails"]
    _assert_canonical(wire, False, "parallel")


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_guardrail_patch_on_saved_spellings_is_stored_canonical(
    push, auth_client, user
):
    _saved_version(user.organization, {"failOpen": False, "pipelineMode": "sequential"})
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"guardrails": {"fail_open": True}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    push.assert_called_once()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.guardrails == {
        "checks": {},
        "fail_open": True,
        "pipeline_mode": "sequential",
    }


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "saved,patch_value,fail_open,pipeline_mode",
    [
        ({}, {"failOpen": True}, True, "parallel"),
        ({}, {"pipelineMode": "sequential"}, False, "sequential"),
        ({"fail_open": False}, {"failOpen": True}, True, "parallel"),
        (
            {"pipeline_mode": "sequential"},
            {"pipelineMode": "parallel"},
            False,
            "parallel",
        ),
        ({"failOpen": True}, {"pipelineMode": "sequential"}, True, "sequential"),
    ],
)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_guardrail_patch_with_one_spelling_replaces_the_saved_value(
    push, auth_client, user, saved, patch_value, fail_open, pipeline_mode
):
    _saved_version(user.organization, saved)
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"guardrails": patch_value},
        format="json",
    )
    assert response.status_code == 200, response.json()
    push.assert_called_once()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    _assert_canonical(config.guardrails, fail_open, pipeline_mode)
    wire = _build_payload(str(user.organization_id), config)["guardrails"]
    _assert_canonical(wire, fail_open, pipeline_mode)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "guardrails",
    [
        {"fail_open": False, "failOpen": True},
        {"pipeline_mode": "parallel", "pipelineMode": "sequential"},
        {"fail_open": "not-a-boolean"},
        {"pipeline_mode": "unknown"},
    ],
)
def test_new_ambiguous_settings_are_still_refused(auth_client, user, guardrails):
    _saved_version(user.organization, {"fail_open": False})
    with (
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
        ) as push,
        patch("agentcc.views.gateway.push_org_config") as patch_push,
    ):
        created = auth_client.post(
            "/agentcc/org-configs/", {"guardrails": guardrails}, format="json"
        )
        patched = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"guardrails": guardrails},
            format="json",
        )
    assert created.status_code == 400, created.json()
    assert patched.status_code == 400, patched.json()
    push.assert_not_called()
    patch_push.assert_not_called()
    assert list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=user.organization
        ).values_list("version", "is_active")
    ) == [(1, True)]


# What the Settings tab saves next to the org-wide checks. The policy sync
# rewrites the checks and must leave these as they were saved.
PIPELINE_SETTINGS = {
    "fail_open": True,
    "pipeline_mode": "sequential",
    "timeout_ms": 1500,
}
SETTINGS_CHECKS = {"keyword-blocklist": {"enabled": True, "action": "block"}}
GLOBAL_CHECK = {"name": "pii-detector", "action": "block"}


def _global_policy(organization):
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="org-wide",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        checks=[GLOBAL_CHECK],
        mode="enforce",
        is_active=True,
        runs_on_gateway=True,
    )


def _active_config(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _pushed_guardrails(client, organization):
    push = client.return_value.set_org_config
    push.assert_called_once()
    org_id, payload = push.call_args.args
    assert org_id == str(organization.id)
    return payload["guardrails"]


def _assert_settings_kept_and_checks_replaced(
    organization, client, *, expected_rules=None
):
    config = _active_config(organization)
    guardrails = config.guardrails
    assert {key: guardrails[key] for key in PIPELINE_SETTINGS} == PIPELINE_SETTINGS
    assert isinstance(guardrails["checks"], list)
    assert [check["name"] for check in guardrails["checks"]] == ["pii-detector"]
    if expected_rules is None:
        assert "rules" not in guardrails
        expected_wire_checks = {"pii-detection"}
    else:
        assert guardrails["rules"] == expected_rules
        expected_wire_checks = {"pii-detection"} | {r["name"] for r in expected_rules}
    wire = _pushed_guardrails(client, organization)
    _assert_canonical(wire, True, "sequential")
    assert wire["timeout_ms"] == 1500
    assert set(wire["checks"]) == expected_wire_checks


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_global_policy_save_keeps_pipeline_settings(client, auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={**PIPELINE_SETTINGS, "checks": SETTINGS_CHECKS},
    )
    response = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "org-wide",
            "scope": "global",
            "mode": "enforce",
            "checks": [GLOBAL_CHECK],
        },
        format="json",
    )
    assert response.status_code == 200, response.json()
    _assert_settings_kept_and_checks_replaced(user.organization, client)


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_manual_policy_sync_keeps_pipeline_settings(client, auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={
            **PIPELINE_SETTINGS,
            "checks": {},
            "rules": [{"name": "keyword-blocklist", "action": "block"}],
        },
    )
    _global_policy(user.organization)
    response = auth_client.post("/agentcc/guardrail-policies/sync/")
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    _assert_settings_kept_and_checks_replaced(
        user.organization,
        client,
        expected_rules=[{"name": "keyword-blocklist", "action": "block"}],
    )


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_manual_sync_keeps_legacy_settings_with_empty_rules(client, auth_client, user):
    settings = {"failOpen": True, "pipelineMode": "sequential"}
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={**settings, "rules": [], "timeout_ms": ""},
    )
    response = auth_client.post("/agentcc/guardrail-policies/sync/")
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    config.refresh_from_db()
    assert config.guardrails == {**settings, "checks": {}}
    wire = _pushed_guardrails(client, user.organization)
    _assert_canonical(wire, True, "sequential")
    assert wire["checks"] == {}
    assert "timeout_ms" not in wire


@pytest.mark.integration
@pytest.mark.parametrize(
    "saved,expected,expect_empty_wire_checks",
    [
        # Direct (non-policy) org-wide checks and rules are preserved across sync.
        ({"checks": SETTINGS_CHECKS}, {"checks": SETTINGS_CHECKS}, False),
        (
            {
                "checks": {
                    "keyword-blocklist": {
                        "enabled": True,
                        "action": "block",
                        "_policy": "removed-policy",
                    }
                }
            },
            {"checks": {}},
            True,
        ),
        ({"enabled": False, "checks": []}, {"checks": {}}, True),
        (
            {"rules": [{"name": "keyword-blocklist", "action": "block"}]},
            {
                "rules": [{"name": "keyword-blocklist", "action": "block"}],
                "checks": {},
            },
            False,
        ),
        (
            {**PIPELINE_SETTINGS, "checks": SETTINGS_CHECKS},
            {**PIPELINE_SETTINGS, "checks": SETTINGS_CHECKS},
            False,
        ),
        # Only pipeline settings, direct org-wide checks, and org-wide rules
        # survive: inline key policies and unknown keys are stripped.
        (
            {
                **PIPELINE_SETTINGS,
                "checks": [],
                "key_policies": [{"id": "inline", "checks": {}}],
            },
            {**PIPELINE_SETTINGS, "checks": {}},
            True,
        ),
    ],
)
def test_sync_without_global_policies_stores_the_empty_checks_shape(
    user, saved, expected, expect_empty_wire_checks
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails=deepcopy(saved),
    )
    synced = sync_guardrail_policies(user.organization, push=False)
    assert synced.guardrails == expected
    assert _active_config(user.organization).guardrails == expected
    wire = _build_payload(str(user.organization_id), synced)["guardrails"]
    if expect_empty_wire_checks:
        assert wire["checks"] == {}
    else:
        assert wire["checks"] != {}
    assert wire.get("timeout_ms") == expected.get("timeout_ms")


def _read_during_delivery(org_id):
    try:
        active = AgentccOrgConfig.no_workspace_objects.using(connection.alias).filter(
            organization_id=org_id,
            deleted=False,
            is_active=True,
        )
        committed = active.get()
        with pytest.raises(OperationalError) as blocked, transaction.atomic():
            active.select_for_update(nowait=True).get()
        assert isinstance(blocked.value.__cause__, LockNotAvailable)
        return committed
    finally:
        connections.close_all()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("url", "body", "version", "fail_open"),
    [
        ("/agentcc/guardrail-policies/sync/", {}, 1, True),
        (
            "/agentcc/org-configs/",
            {"guardrails": {"fail_open": False, "checks": {}}},
            2,
            False,
        ),
    ],
)
@patch("agentcc.services.config_push.get_gateway_client")
def test_delivery_locks_the_committed_config(
    client, auth_client, organization, url, body, version, fail_open
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        guardrails={"fail_open": True, "rules": []},
    )
    observations = []

    def record(org_id, payload):
        # Join the reader before returning from the gateway call.
        with ThreadPoolExecutor(max_workers=1) as pool:
            observations.append(pool.submit(_read_during_delivery, org_id))

    client.return_value.set_org_config.side_effect = record
    response = auth_client.post(url, body, format="json")
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    (observation,) = observations
    committed = observation.result()
    assert committed.version == version
    assert committed.guardrails["fail_open"] is fail_open
    assert committed.guardrails["checks"] == {}
    assert "rules" not in committed.guardrails
    assert _pushed_guardrails(client, organization)["fail_open"] is fail_open


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@patch("agentcc.services.config_push.get_gateway_client")
def test_sync_keeps_its_write_when_delivery_exhausts_relocks(client, organization):
    config = _saved_version(organization, {"fail_open": False})
    _global_policy(organization)
    first = QuerySet.first
    lock_attempts = 0

    def miss_delivery_lock(queryset):
        nonlocal lock_attempts
        if queryset.model is AgentccOrgConfig and queryset.query.select_for_update:
            lock_attempts += 1
            # Acquire the write lock; every delivery attempt misses the active row.
            if lock_attempts > 1:
                return None
        return first(queryset)

    with patch.object(QuerySet, "first", miss_delivery_lock):
        assert sync_guardrail_policies(organization) is False

    assert lock_attempts == 5  # One write, one delivery attempt and three retries.
    client.assert_not_called()
    config.refresh_from_db()
    assert [check["name"] for check in config.guardrails["checks"]] == ["pii-detector"]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@patch("agentcc.services.config_push.get_gateway_client")
def test_sync_skips_when_the_write_lock_keeps_missing_the_active_row(
    client, organization
):
    config = _saved_version(organization, {"fail_open": False})
    before = dict(config.guardrails)
    _global_policy(organization)
    first = QuerySet.first
    lock_attempts = 0

    def miss_write_lock(queryset):
        nonlocal lock_attempts
        if queryset.model is AgentccOrgConfig and queryset.query.select_for_update:
            lock_attempts += 1
            return None
        return first(queryset)

    with patch.object(QuerySet, "first", miss_write_lock):
        assert sync_guardrail_policies(organization) is False

    assert lock_attempts == 4  # The write lock and three retries.
    client.assert_not_called()
    config.refresh_from_db()
    assert config.guardrails == before


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@patch(
    "agentcc.views.org_config.push_active_org_config",
    side_effect=ActiveVersionConflictError,
)
def test_settings_save_is_kept_when_a_newer_version_wins_delivery(
    push, auth_client, organization
):
    _saved_version(organization, {"fail_open": True})

    response = auth_client.post(
        "/agentcc/org-configs/",
        {"guardrails": {"fail_open": False}},
        format="json",
    )

    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result["gateway_synced"] is False
    assert result["gateway_warning"]
    assert _active_config(organization).guardrails["fail_open"] is False
    push.assert_called_once()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@patch("agentcc.services.config_push.get_gateway_client")
def test_settings_save_reports_not_synced_when_a_newer_save_is_delivered(
    client, auth_client, organization
):
    _saved_version(organization, {"fail_open": True})
    newer_saves = []
    scheduled = []

    def save_newer_settings():
        # Commits between the first save's write and its delivery.
        newer_saves.append(
            auth_client.post(
                "/agentcc/org-configs/",
                {"guardrails": {"fail_open": True}},
                format="json",
            )
        )

    def schedule_newer_save(sender, created, **kwargs):
        # Once only, so the newer save cannot schedule another one.
        if created and not scheduled:
            scheduled.append(True)
            transaction.on_commit(save_newer_settings)

    post_save.connect(schedule_newer_save, sender=AgentccOrgConfig)
    try:
        response = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": {"fail_open": False}},
            format="json",
        )
    finally:
        post_save.disconnect(schedule_newer_save, sender=AgentccOrgConfig)

    assert scheduled == [True]
    (newer,) = newer_saves
    assert newer.status_code == 200, newer.json()
    assert newer.json()["result"]["version"] == 3
    assert newer.json()["result"]["gateway_synced"] is True
    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result["version"] == 2
    assert result["gateway_synced"] is False
    assert result["gateway_warning"]
    active = _active_config(organization)
    assert active.version == 3
    assert active.guardrails["fail_open"] is True
    # Both deliveries carry the newer save's value; the older one is never sent
    # after it.
    sent = client.return_value.set_org_config.call_args_list
    assert [call.args[1]["guardrails"]["fail_open"] for call in sent] == [True, True]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("save_at_sync_commit", [False, True])
@patch("agentcc.services.guardrail_sync.logger")
@patch("agentcc.services.config_push.get_gateway_client")
def test_sync_delivers_the_admins_saved_failure_policy(
    client, logger, auth_client, organization, save_at_sync_commit
):
    _saved_version(organization, {"fail_open": True})
    assert sync_guardrail_policies(organization) is True

    def save_settings():
        saved = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": {"fail_open": False}},
            format="json",
        )
        assert saved.status_code == 200, saved.json()
        assert saved.json()["result"]["gateway_synced"] is True
        assert saved.json()["result"]["guardrails"]["fail_open"] is False

    scheduled = []

    def schedule_settings_save(sender, created, **kwargs):
        # Once only, so the Settings save cannot schedule another one.
        if not created and not scheduled:
            scheduled.append(True)
            transaction.on_commit(save_settings)

    if save_at_sync_commit:
        # Commit Settings between the sync's in-place write and its delivery.
        post_save.connect(schedule_settings_save, sender=AgentccOrgConfig)
        try:
            assert sync_guardrail_policies(organization) is True
        finally:
            post_save.disconnect(schedule_settings_save, sender=AgentccOrgConfig)
        assert scheduled == [True]
    else:
        save_settings()
        assert sync_guardrail_policies(organization) is True

    active = _active_config(organization)
    assert active.version == 2
    logger.info.assert_called_with(
        "guardrail_sync_success",
        org_id=str(organization.id),
        version=active.version,
        policy_count=0,
    )
    assert active.guardrails["fail_open"] is False
    sent = client.return_value.set_org_config.call_args_list
    assert [call.args[1]["guardrails"]["fail_open"] for call in sent] == [
        True,
        False,
        active.guardrails["fail_open"],
    ]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@patch("agentcc.services.config_push.get_gateway_client")
def test_sync_waiting_on_a_replaced_version_updates_and_delivers_its_successor(
    client, organization
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks")
    old = _saved_version(organization, {"fail_open": True})
    _global_policy(organization)

    def sync():
        try:
            return sync_guardrail_policies(organization)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            old.is_active = False
            old.save(update_fields=["is_active"])
            replacement = _saved_version(organization, {"fail_open": False}, version=2)
            syncing = pool.submit(sync)
            # Commit the replacement once the sync is waiting for the old row.
            deadline = time.monotonic() + 15
            with connection.cursor() as cursor:
                while True:
                    cursor.execute(
                        "SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if cursor.fetchone():
                        break
                    assert not syncing.done(), "sync must wait for the active row"
                    assert time.monotonic() < deadline, "sync must reach the row lock"
                    time.sleep(0.02)
        assert syncing.result(timeout=15) is True

    old.refresh_from_db()
    assert old.guardrails["checks"] == {}
    active = _active_config(organization)
    assert active.pk == replacement.pk
    assert active.guardrails["fail_open"] is False
    assert [check["name"] for check in active.guardrails["checks"]] == ["pii-detector"]
    delivered = _pushed_guardrails(client, organization)
    assert delivered["fail_open"] is False
    assert set(delivered["checks"]) == {"pii-detection"}


def _save_global_policy(auth_client):
    return auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "org-wide",
            "scope": "global",
            "mode": "enforce",
            "checks": [GLOBAL_CHECK],
        },
        format="json",
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@patch("agentcc.views.guardrail_policy.push_org_config", wraps=push_org_config)
@patch("agentcc.services.config_push.get_gateway_client")
def test_policy_save_racing_a_settings_save_delivers_the_newer_value(
    client, push, auth_client, organization
):
    _saved_version(organization, {"fail_open": True})
    witnessed = []
    settings_saves = []

    def save_settings():
        # Runs after the policy save commits and before it delivers. Recorded
        # here and checked below, since an error here ends the policy request.
        committed = _active_config(organization)
        witnessed.append(
            (
                connection.in_atomic_block,
                committed.version,
                [check["name"] for check in committed.guardrails["checks"]],
            )
        )
        settings_saves.append(
            auth_client.post(
                "/agentcc/org-configs/",
                {"guardrails": {"fail_open": False}},
                format="json",
            )
        )

    scheduled = []

    def schedule_settings_save(sender, created, update_fields, **kwargs):
        # Once only, at the policy sync's write, so the Settings save cannot
        # schedule another one.
        synced_write = not created and "guardrails" in (update_fields or ())
        if synced_write and not scheduled:
            scheduled.append(True)
            transaction.on_commit(save_settings)

    post_save.connect(schedule_settings_save, sender=AgentccOrgConfig)
    try:
        response = _save_global_policy(auth_client)
    finally:
        post_save.disconnect(schedule_settings_save, sender=AgentccOrgConfig)

    assert scheduled == [True]
    # The Settings save ran outside any transaction, with the policy save's
    # write to version 1 already committed.
    assert witnessed == [(False, 1, ["pii-detector"])]
    (saved,) = settings_saves
    assert saved.status_code == 200, saved.json()
    assert saved.json()["result"]["gateway_synced"] is True
    assert response.status_code == 200, response.json()
    # A newer version was delivered in the policy save's place, so the policy
    # save reports the gateway as not synced to its own write.
    assert response.json()["result"]["gateway_synced"] is False
    assert response.json()["result"]["gateway_warning"]
    active = _active_config(organization)
    assert active.version == 2
    assert active.guardrails["fail_open"] is False
    # The policy save delivers the active row read under its lock.
    push.assert_called_once()
    delivered = push.call_args.args[1]
    assert (delivered.pk, delivered.version) == (active.pk, active.version)
    # Settings delivers version 2 first; the policy save then sends the same
    # value, never the older True after the newer False.
    sent = client.return_value.set_org_config.call_args_list
    fail_open_sent = [call.args[1]["guardrails"]["fail_open"] for call in sent]
    assert fail_open_sent == [False, False]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@patch(
    "agentcc.views.guardrail_policy.push_active_org_config",
    side_effect=ActiveVersionConflictError,
)
def test_policy_save_is_kept_when_a_newer_version_wins_delivery(
    push, auth_client, organization
):
    _saved_version(organization, {"fail_open": True})

    response = _save_global_policy(auth_client)

    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result["gateway_synced"] is False
    assert result["gateway_warning"]
    assert AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization, name="org-wide", deleted=False
    ).exists()
    checks = _active_config(organization).guardrails["checks"]
    assert [check["name"] for check in checks] == ["pii-detector"]
    push.assert_called_once()


@pytest.mark.unit
def test_nested_checks_map_inside_check_config_still_masks_credential_dicts():
    from agentcc.services.org_config_secrets import (
        contains_plaintext_guardrail_secret,
        mask_guardrail_secrets,
    )
    from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

    guardrails = {
        "checks": {
            "secret-detection": {
                "enabled": True,
                "config": {
                    "checks": {
                        "api_key": {"value": "synthetic-nested-api-key"},
                        "headers": {"Authorization": "Bearer synthetic-nested-header"},
                    }
                },
            }
        },
        "key_policies": [
            {
                "id": "policy-1",
                "checks": {
                    "secret-detection": {
                        "enabled": True,
                        "config": {
                            "checks": {
                                "auth": {"value": "synthetic-policy-nested-auth"}
                            }
                        },
                    }
                },
            }
        ],
    }

    assert contains_plaintext_guardrail_secret(guardrails) is True
    masked = mask_guardrail_secrets(guardrails)
    nested_checks = masked["checks"]["secret-detection"]["config"]["checks"]
    assert nested_checks["api_key"] == {"value": ENCRYPTED_SENTINEL}
    assert nested_checks["headers"] == {"Authorization": ENCRYPTED_SENTINEL}
    policy_nested = masked["key_policies"][0]["checks"]["secret-detection"]["config"][
        "checks"
    ]
    assert policy_nested["auth"] == {"value": ENCRYPTED_SENTINEL}
    assert contains_plaintext_guardrail_secret(masked) is False


@pytest.mark.unit
@pytest.mark.parametrize("field_name", ["max_secrets"])
@pytest.mark.parametrize(
    "non_numeric_value",
    [
        ["synthetic-list-value"],
        {"raw": "synthetic-dict-value"},
        True,
        False,
    ],
)
def test_non_numeric_limit_field_values_are_detected_masked_and_extracted(
    field_name, non_numeric_value
):
    from agentcc.serializers.guardrail_policy import _extract_secrets
    from agentcc.services.org_config_secrets import (
        contains_plaintext_guardrail_secret,
        mask_guardrail_secrets,
    )
    from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

    guardrails = {
        "checks": {
            "secret-detection": {
                "enabled": True,
                "config": {field_name: non_numeric_value},
            }
        }
    }
    assert contains_plaintext_guardrail_secret(guardrails) is True
    masked = mask_guardrail_secrets(guardrails)
    masked_val = masked["checks"]["secret-detection"]["config"][field_name]
    if isinstance(non_numeric_value, dict):
        assert masked_val == {"raw": ENCRYPTED_SENTINEL}
    else:
        assert masked_val == ENCRYPTED_SENTINEL
    assert contains_plaintext_guardrail_secret(masked) is False

    sanitized, extracted = _extract_secrets(
        [
            {
                "name": "secret-detection",
                "enabled": True,
                "config": {field_name: non_numeric_value},
            }
        ]
    )
    assert "secret-detection" in extracted
    assert extracted["secret-detection"][field_name] == non_numeric_value
    sanitized_val = sanitized[0]["config"][field_name]
    if isinstance(non_numeric_value, dict):
        assert sanitized_val == {"raw": ENCRYPTED_SENTINEL}
    else:
        assert sanitized_val == ENCRYPTED_SENTINEL


@pytest.mark.unit
def test_numeric_limit_fields_remain_unmasked_and_unextracted():
    from agentcc.serializers.guardrail_policy import _extract_secrets
    from agentcc.services.org_config_secrets import (
        contains_plaintext_guardrail_secret,
        mask_guardrail_secrets,
    )

    guardrails = {
        "checks": {
            "secret-detection": {
                "enabled": True,
                "config": {"max_secrets": 3, "max_tokens": 512.0},
            }
        }
    }
    assert contains_plaintext_guardrail_secret(guardrails) is False
    assert mask_guardrail_secrets(guardrails) == guardrails
    sanitized, extracted = _extract_secrets(
        [
            {
                "name": "secret-detection",
                "enabled": True,
                "config": {"max_secrets": 3, "max_tokens": 512.0},
            }
        ]
    )
    assert extracted == {}
    assert sanitized[0]["config"] == {"max_secrets": 3, "max_tokens": 512.0}
