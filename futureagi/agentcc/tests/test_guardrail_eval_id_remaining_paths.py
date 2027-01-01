"""Activation, guardrail policies and the policy admin form need a template too.

A Future AGI check that a write creates or turns on, as push will run it, must
select a Protect Template. Checks that already run are left as they are.
"""

import json
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from django import forms
from django.contrib import admin, messages
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection
from django.db.models.query import QuerySet
from django.forms.models import model_to_dict
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.response import Response
from rest_framework.test import APIClient

from accounts.models import Organization
from accounts.models.user import OrgApiKey, User
from agentcc.models import (
    AgentccAPIKey,
    AgentccGuardrailPolicy,
    AgentccOrgConfig,
    AgentccProject,
)
from agentcc.services.config_push import _transform_guardrails
from agentcc.services.guardrail_sync import sync_guardrail_policies

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ORG = "/agentcc/org-configs/"
POLICIES = "/agentcc/guardrail-policies/"
ORG_PUSH = "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
POLICY_PUSH = "agentcc.views.guardrail_policy.push_org_config"
NAME = "futureagi-eval"
MESSAGE = (
    "Select at least one Protect Template for this Future AGI guardrail "
    "(config.eval_ids or config.eval_id)."
)
OFF = {"name": NAME, "enabled": False}
ON = {"name": NAME, "enabled": True}
SELECTED = {**ON, "config": {"eval_ids": ["7"]}}


def _assert_missing(response: Response, error_at: str) -> None:
    assert response.status_code == 400, response.json()
    error = response.json()
    assert error["code"] == "missing_eval_id"
    assert error["attr"] == error_at
    assert error["details"] == {error_at: [MESSAGE]}


@pytest.fixture(autouse=True)
def _inherited_fi_system_key(organization: Organization) -> None:
    OrgApiKey.no_workspace_objects.create(
        organization=organization,
        api_key="fi-system-key",
        secret_key="fi-system-secret",
        type="system",
        enabled=True,
    )


def _active(organization: Organization) -> AgentccOrgConfig:
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )


# Activating an older version ------------------------------------------------


def _versions(organization: Organization, old: dict, current: dict) -> AgentccOrgConfig:
    """Version 2 is active with ``current``; version 1 holds ``old``."""
    configs = AgentccOrgConfig.no_workspace_objects
    configs.create(
        organization=organization, version=2, is_active=True, guardrails=current
    )
    return configs.create(
        organization=organization, version=1, is_active=False, guardrails=old
    )


def _activate(
    client: APIClient,
    version: AgentccOrgConfig,
    *,
    error_at: str | None = None,
) -> None:
    configs = AgentccOrgConfig.no_workspace_objects.filter(
        organization=version.organization
    )
    fields = ("version", "is_active", "guardrails")
    stored = list(configs.order_by("version").values(*fields))
    with patch(ORG_PUSH, return_value=True) as push:
        response = client.post(f"{ORG}{version.id}/activate/", format="json")
    if error_at is None:
        assert response.status_code == 200, response.json()
        assert configs.get(is_active=True).pk == version.pk
        push.assert_called_once()
    else:
        _assert_missing(response, error_at)
        assert list(configs.order_by("version").values(*fields)) == stored
        push.assert_not_called()


@pytest.mark.parametrize(
    "current,old_enabled,refused",
    [
        (None, True, True),  # Creation.
        (None, False, True),  # Creation, even while off.
        (False, True, True),  # Off to on.
        (False, False, False),  # Unchanged and off.
        (True, True, False),  # Already running.
        (True, False, False),  # Disable.
    ],
)
def test_activation_compares_with_the_active_version(
    auth_client: APIClient,
    organization: Organization,
    current: bool | None,
    old_enabled: bool,
    refused: bool,
) -> None:
    now = {} if current is None else {NAME: {"enabled": current}}
    version = _versions(
        organization,
        {"checks": {NAME: {"enabled": old_enabled}}},
        {"checks": {"sibling": {"enabled": False}, **now}},
    )
    error_at = f"guardrails.checks.{NAME}.config.eval_ids" if refused else None
    _activate(auth_client, version, error_at=error_at)


def test_activation_may_remove_a_template_less_check(
    auth_client: APIClient, organization: Organization
) -> None:
    version = _versions(
        organization, {"rules": []}, {"rules": [{"name": NAME, "enabled": True}]}
    )
    _activate(auth_client, version)


def test_activation_runs_the_selected_template(
    auth_client: APIClient, organization: Organization
) -> None:
    version = _versions(organization, {"rules": [SELECTED]}, {"rules": [OFF]})
    _activate(auth_client, version)
    wire = _transform_guardrails(_active(organization).guardrails)["checks"][NAME]
    assert wire["enabled"] is True
    assert wire["config"]["eval_ids"] == ["7"]


def test_activation_refuses_a_selection_push_drops(
    auth_client: APIClient, organization: Organization
) -> None:
    # The version is pushed as stored, and push sends a present plural alone.
    row = {**ON, "config": {"eval_ids": [], "eval_id": "7"}}
    version = _versions(organization, {"rules": [row]}, {"rules": [OFF]})
    wire = _transform_guardrails(version.guardrails)["checks"][NAME]["config"]
    assert "eval_id" not in wire
    _activate(auth_client, version, error_at="guardrails.rules[0].config.eval_ids")


@pytest.mark.parametrize(
    "selection,refused", [({}, True), ({"eval_ids": ["5"]}, False)]
)
def test_activation_checks_inline_key_policies(
    auth_client: APIClient, organization: Organization, selection: dict, refused: bool
) -> None:
    key = _key(organization)
    check = {"enabled": True, "config": {"provider": "futureagi", **selection}}
    policy = {
        "id": "inline",
        "key_ids": [key.gateway_key_id],
        "checks": {"custom": check},
    }
    version = _versions(
        organization,
        {"checks": {"sibling": {"enabled": False}}, "key_policies": [policy]},
        {"checks": {"sibling": {"enabled": False}}},
    )
    error_at = "guardrails.key_policies[0].checks.custom.config.eval_ids"
    _activate(auth_client, version, error_at=error_at if refused else None)


# Guardrail policies ----------------------------------------------------------


def _policy(
    organization: Organization, name: str, checks: list[dict], **fields: Any
) -> AgentccGuardrailPolicy:
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name=name,
        checks=checks,
        runs_on_gateway=fields.pop("runs_on_gateway", True),
        **fields,
    )


def _synced(organization: Organization) -> None:
    """Make the active config run the global policies, as a policy save would."""
    if not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True
    ).exists():
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True
        )
    sync_guardrail_policies(organization, push=False)


def _key(organization: Organization) -> AgentccAPIKey:
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gateway-{uuid.uuid4()}",
        name="Synthetic key",
    )


def _stored(organization: Organization) -> tuple[list[dict], list[dict]]:
    policies = AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization
    ).order_by("name")
    configs = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization
    ).order_by("version")
    return (
        list(
            policies.values(
                "id",
                "name",
                "scope",
                "priority",
                "is_active",
                "runs_on_gateway",
                "applied_keys",
                "checks",
            )
        ),
        list(configs.values("version", "is_active", "guardrails")),
    )


def _write(
    client: APIClient,
    organization: Organization,
    method: str,
    url: str,
    payload: dict | None = None,
    *,
    error_at: str | None = None,
) -> None:
    stored = _stored(organization)
    with patch(POLICY_PUSH, return_value=True) as push:
        response = getattr(client, method)(url, payload, format="json")
    if error_at is None:
        assert response.status_code == 200, response.json()
        push.assert_called_once()
    else:
        _assert_missing(response, error_at)
        assert _stored(organization) == stored
        push.assert_not_called()


def _running(organization: Organization) -> dict:
    return _transform_guardrails(_active(organization).guardrails)["checks"]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("scope", ["global", "key"])
def test_policy_creation_requires_selection(
    auth_client: APIClient, organization: Organization, enabled: bool, scope: str
) -> None:
    _synced(organization)
    payload: dict[str, Any] = {
        "name": "protect",
        "scope": scope,
        "checks": [{"name": NAME, "enabled": enabled}],
    }
    if scope == "key":
        payload["applied_keys"] = [str(_key(organization).id)]
    _write(
        auth_client,
        organization,
        "post",
        POLICIES,
        payload,
        error_at="checks[0].config.eval_ids",
    )
    payload["checks"] = [{**payload["checks"][0], "config": {"eval_ids": ["7"]}}]
    _write(auth_client, organization, "post", POLICIES, payload)


def test_policy_selection_reaches_the_gateway(
    auth_client: APIClient, organization: Organization
) -> None:
    _synced(organization)
    # Push sends a present plural alone, so the empty list is not stored.
    row = {**ON, "config": {"eval_ids": [], "eval_id": 9}}
    payload = {"name": "protect", "scope": "global", "checks": [row]}
    _write(auth_client, organization, "post", POLICIES, payload)
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(name="protect")
    assert policy.checks[0]["config"] == {"eval_id": 9}
    wire = _running(organization)[NAME]
    assert wire["enabled"] is True
    assert wire["config"]["eval_ids"] == ["9"]


@pytest.mark.parametrize(
    "change",
    [
        {"checks": [ON]},  # Off to on.
        {"is_active": True},  # The policy turns back on.
    ],
)
def test_policy_turn_on_requires_selection(
    auth_client: APIClient, organization: Organization, change: dict
) -> None:
    active = "is_active" not in change
    checks = [ON] if not active else [OFF]
    policy = _policy(organization, "protect", checks, is_active=active)
    _synced(organization)
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{policy.id}/",
        change,
        error_at="checks[0].config.eval_ids",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"description": "unrelated"},
        {"checks": [{**ON, "action": "warn"}]},  # Edits the running check.
        {"checks": [OFF]},  # Disable.
        {"checks": []},  # Removal.
        {"is_active": False},
    ],
)
def test_policy_keeps_or_stops_a_running_check(
    auth_client: APIClient, organization: Organization, change: dict
) -> None:
    policy = _policy(organization, "protect", [ON])
    _synced(organization)
    _write(auth_client, organization, "patch", f"{POLICIES}{policy.id}/", change)


def test_deleting_a_policy_that_runs_a_template_less_check(
    auth_client: APIClient, organization: Organization
) -> None:
    policy = _policy(organization, "protect", [ON])
    _synced(organization)
    _write(auth_client, organization, "delete", f"{POLICIES}{policy.id}/")
    assert NAME not in _running(organization)


def _shadowed(organization: Organization, shadow: dict) -> AgentccGuardrailPolicy:
    """``alpha`` holds ``shadow``; ``beta`` runs a selected check over it."""
    _policy(organization, "alpha", [shadow], priority=100)
    winner = _policy(organization, "beta", [SELECTED], priority=200)
    _synced(organization)
    assert _running(organization)[NAME]["config"]["eval_ids"] == ["7"]
    return winner


@pytest.mark.parametrize(
    "method,change",
    [
        ("patch", {"priority": 50}),
        ("patch", {"name": "aardvark", "priority": 100}),
        ("patch", {"mode": "monitor"}),
        ("patch", {"is_active": False}),
        ("patch", {"checks": []}),
        ("delete", None),
    ],
)
def test_template_less_definition_cannot_take_over_a_running_check(
    auth_client: APIClient, organization: Organization, method: str, change: dict
) -> None:
    winner = _shadowed(organization, ON)
    _write(
        auth_client,
        organization,
        method,
        f"{POLICIES}{winner.id}/",
        change,
        error_at="guardrail_policies.alpha.checks[0].config.eval_ids",
    )


@pytest.mark.parametrize(
    "shadow",
    [
        OFF,  # Exposed but off: turning it on is validated where it happens.
        {**ON, "config": {"eval_ids": ["8"]}},
    ],
)
def test_other_definition_may_take_over_when_it_cannot_run_without_template(
    auth_client: APIClient, organization: Organization, shadow: dict
) -> None:
    winner = _shadowed(organization, shadow)
    url = f"{POLICIES}{winner.id}/"
    _write(auth_client, organization, "patch", url, {"priority": 50})
    wire = _running(organization)[NAME]
    assert wire["enabled"] is shadow["enabled"]


def test_other_definition_is_pushed_as_stored(
    auth_client: APIClient, organization: Organization
) -> None:
    # Only the written policy's rows are rewritten; push drops this eval_id.
    dropped = {**ON, "config": {"eval_ids": [], "eval_id": "8"}}
    winner = _shadowed(organization, dropped)
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{winner.id}/",
        {"priority": 50},
        error_at="guardrail_policies.alpha.checks[0].config.eval_ids",
    )


def test_monitor_policy_does_not_stand_in_for_an_enforced_check(
    auth_client: APIClient, organization: Organization
) -> None:
    # The enforce policy's row is the one that runs, whatever the priorities.
    enforced = _policy(organization, "alpha", [OFF], priority=100)
    _policy(organization, "beta", [SELECTED], priority=200, mode="monitor")
    _synced(organization)
    assert _running(organization)[NAME]["enabled"] is False
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{enforced.id}/",
        {"checks": [ON]},
        error_at="checks[0].config.eval_ids",
    )


def test_editor_copy_of_a_running_definition_is_the_same_check(
    auth_client: APIClient, organization: Organization
) -> None:
    # The settings editor stores every synced row under its own policy. A lower
    # priority makes the editor's copy run whatever the database's name
    # collation, so the test does not depend on how names with "_" sort.
    _policy(organization, "protect", [ON], priority=50)
    _synced(organization)
    with patch(ORG_PUSH, return_value=True):
        copied = {**_active(organization).guardrails}
        copied["checks"] = {NAME: {"enabled": True}}
        response = auth_client.post(ORG, {"guardrails": copied}, format="json")
    assert response.status_code == 200, response.json()
    unrelated = _policy(organization, "unrelated", [])
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{unrelated.id}/",
        {"description": "unrelated"},
    )


@pytest.mark.parametrize(
    "copy,refused",
    [
        ({"enabled": True}, False),  # The editor's copy of the policy's row.
        ({"enabled": False}, True),  # The editor switched it off: off to on.
    ],
)
def test_policy_edits_its_running_check_after_an_editor_save(
    auth_client: APIClient, organization: Organization, copy: dict, refused: bool
) -> None:
    # ``protect`` outranks the editor's policy, so its row runs after a sync.
    policy = _policy(organization, "protect", [ON], priority=200)
    _synced(organization)
    with patch(ORG_PUSH, return_value=True):
        copied = {**_active(organization).guardrails, "checks": {NAME: copy}}
        response = auth_client.post(ORG, {"guardrails": copied}, format="json")
    assert response.status_code == 200, response.json()
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{policy.id}/",
        {"checks": [{**ON, "action": "block"}]},
        error_at="checks[0].config.eval_ids" if refused else None,
    )


def _disabled_takeover(organization: Organization) -> AgentccGuardrailPolicy:
    """``alpha`` runs a selected check over ``beta``'s template-less off row."""
    _policy(organization, "alpha", [SELECTED], priority=100)
    shadow = _policy(organization, "beta", [OFF], priority=50)
    _synced(organization)
    assert _running(organization)[NAME]["enabled"] is True
    return shadow


@pytest.mark.parametrize(
    "change", [{"priority": 200}, {"name": "zulu", "priority": 100}]
)
def test_own_disabled_row_may_take_over_a_running_check(
    auth_client: APIClient, organization: Organization, change: dict
) -> None:
    # The running check is only switched off, which is always allowed.
    shadow = _disabled_takeover(organization)
    _write(auth_client, organization, "patch", f"{POLICIES}{shadow.id}/", change)
    assert _running(organization)[NAME]["enabled"] is False


def _unlisted(organization: Organization, row: dict) -> AgentccGuardrailPolicy:
    """``protect`` ran ``row``; an editor save then stopped listing the check."""
    policy = _policy(organization, "protect", [row])
    _synced(organization)
    config = _active(organization)
    config.guardrails = {"checks": {"sibling": {"enabled": False}}}
    config.save(update_fields=["guardrails"])
    return policy


@pytest.mark.parametrize(
    "row,change",
    [
        (OFF, {"description": "unrelated"}),  # An unchanged disabled row.
        (ON, {"checks": [OFF]}),  # Disabling is always allowed.
    ],
)
def test_own_row_the_config_no_longer_lists_may_stay_off_or_turn_off(
    auth_client: APIClient, organization: Organization, row: dict, change: dict
) -> None:
    policy = _unlisted(organization, row)
    _write(auth_client, organization, "patch", f"{POLICIES}{policy.id}/", change)
    assert _running(organization)[NAME]["enabled"] is False


def _project(organization: Organization) -> AgentccProject:
    return AgentccProject.no_workspace_objects.create(
        organization=organization, name="Synthetic project"
    )


@pytest.mark.parametrize("target", ["key_ids", "project_ids"])
@pytest.mark.parametrize(
    "shadow,refused",
    [(ON, True), ({**ON, "config": {"eval_ids": ["8"]}}, False)],
)
def test_moving_the_winner_off_global_cannot_expose_a_template_less_check(
    auth_client: APIClient,
    organization: Organization,
    target: str,
    shadow: dict,
    refused: bool,
) -> None:
    winner = _shadowed(organization, shadow)
    if target == "key_ids":
        moved_to = str(_key(organization).id)
    else:
        moved_to = str(_project(organization).id)
    _write(
        auth_client,
        organization,
        "post",
        f"{POLICIES}{winner.id}/apply/",
        {target: [moved_to]},
        error_at=(
            "guardrail_policies.alpha.checks[0].config.eval_ids" if refused else None
        ),
    )


@pytest.mark.parametrize("selected,refused", [(False, True), (True, False)])
def test_applying_to_keys_creates_the_key_check(
    auth_client: APIClient, organization: Organization, selected: bool, refused: bool
) -> None:
    policy = _policy(organization, "protect", [SELECTED if selected else ON])
    _synced(organization)
    _write(
        auth_client,
        organization,
        "post",
        f"{POLICIES}{policy.id}/apply/",
        {"key_ids": [str(_key(organization).id)]},
        error_at="checks[0].config.eval_ids" if refused else None,
    )


@pytest.mark.parametrize(
    "runs_on_gateway,change,refused",
    [
        (False, {"description": "first save"}, True),  # Dormant row starts running.
        (True, {"description": "unrelated"}, False),
        (True, {"priority": 1, "name": "renamed"}, False),  # Key policies all run.
        (True, {"checks": [OFF]}, False),
        (False, {"checks": [OFF]}, False),  # Disabling on the first save.
    ],
)
def test_key_policy_compares_with_what_it_ran(
    auth_client: APIClient,
    organization: Organization,
    runs_on_gateway: bool,
    change: dict,
    refused: bool,
) -> None:
    _synced(organization)
    policy = _policy(
        organization,
        "protect",
        [ON],
        scope="key",
        applied_keys=[str(_key(organization).id)],
        runs_on_gateway=runs_on_gateway,
    )
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{policy.id}/",
        change,
        error_at="checks[0].config.eval_ids" if refused else None,
    )


def _key_policy(
    organization: Organization, keys: list[AgentccAPIKey]
) -> AgentccGuardrailPolicy:
    return _policy(
        organization,
        "protect",
        [ON],
        scope="key",
        applied_keys=[str(key.id) for key in keys],
    )


def _apply(
    client: APIClient,
    organization: Organization,
    policy: AgentccGuardrailPolicy,
    keys: list[AgentccAPIKey],
    *,
    refused: bool,
) -> None:
    _write(
        client,
        organization,
        "post",
        f"{POLICIES}{policy.id}/apply/",
        {"key_ids": [str(key.id) for key in keys]},
        error_at="checks[0].config.eval_ids" if refused else None,
    )


def test_key_policy_check_cannot_reach_another_key_without_template(
    auth_client: APIClient, organization: Organization
) -> None:
    _synced(organization)
    first, second = _key(organization), _key(organization)
    policy = _key_policy(organization, [first])
    # The check ran for ``first`` only: ``second`` would start running it.
    _apply(auth_client, organization, policy, [first, second], refused=True)
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{policy.id}/",
        {"applied_keys": [str(second.id)]},
        error_at="checks[0].config.eval_ids",
    )
    # The same keys, or fewer, keep or stop the running check.
    _apply(auth_client, organization, policy, [first], refused=False)
    policy.applied_keys = [str(first.id), str(second.id)]
    policy.save(update_fields=["applied_keys"])
    _apply(auth_client, organization, policy, [second], refused=False)


def test_key_policy_that_reached_no_gateway_key_starts_running(
    auth_client: APIClient, organization: Organization
) -> None:
    _synced(organization)
    revoked = _key(organization)
    revoked.status = AgentccAPIKey.REVOKED
    revoked.save(update_fields=["status"])
    # Push sends no revoked key, so the check ran for no key before.
    policy = _key_policy(organization, [revoked])
    _apply(auth_client, organization, policy, [_key(organization)], refused=True)


# The policy admin form -------------------------------------------------------

_FORM_FIELDS = (
    "organization",
    "name",
    "description",
    "scope",
    "checks",
    "mode",
    "is_active",
    "priority",
    "applied_keys",
    "applied_projects",
    "runs_on_gateway",
)


def _form(policy: AgentccGuardrailPolicy, **changes: Any) -> forms.ModelForm:
    # Imported here so the other tests collect where the admin form is missing.
    from agentcc.admin import AgentccGuardrailPolicyForm

    values = {**model_to_dict(policy, fields=_FORM_FIELDS), **changes}
    data: dict[str, Any] = {}
    for field, value in values.items():
        if isinstance(value, bool):
            if value:
                data[field] = "on"  # An unchecked box is left out.
        elif isinstance(value, list | dict):
            data[field] = json.dumps(value)
        else:
            data[field] = value
    instance = None if policy._state.adding else policy
    return AgentccGuardrailPolicyForm(data=data, instance=instance)


def _form_error(form: forms.ModelForm) -> str | None:
    assert not form.errors.keys() - {"__all__"}, form.errors
    errors = form.non_field_errors().as_data()
    if not errors:
        return None
    assert [error.code for error in errors] == ["missing_eval_id"]
    return errors[0].message


@pytest.mark.parametrize("scope", ["global", "key"])
def test_admin_form_requires_selection_on_creation(
    organization: Organization, scope: str
) -> None:
    _synced(organization)
    keys = [str(_key(organization).id)] if scope == "key" else []
    new = AgentccGuardrailPolicy(
        organization=organization,
        name="protect",
        scope=scope,
        checks=[OFF],
        applied_keys=keys,
        runs_on_gateway=True,
    )
    assert _form_error(_form(new)) == f"checks[0].config.eval_ids: {MESSAGE}"
    form = _form(new, checks=[{**OFF, "config": {"eval_ids": ["7"]}}])
    assert _form_error(form) is None
    form.save()
    assert AgentccGuardrailPolicy.no_workspace_objects.filter(name="protect").exists()


@pytest.mark.parametrize(
    "running,change,refused",
    [
        (False, {"checks": [ON]}, True),  # Off to on.
        (True, {"runs_on_gateway": True}, True),  # A dormant key policy runs.
        (True, {"runs_on_gateway": True, "checks": [OFF]}, False),  # Disabling.
        (True, {"description": "unrelated"}, False),
        (True, {"checks": [OFF]}, False),
        (True, {"checks": []}, False),
        (True, {"checks": [SELECTED]}, False),
    ],
)
def test_admin_form_compares_with_the_saved_key_policy(
    organization: Organization, running: bool, change: dict, refused: bool
) -> None:
    dormant = "runs_on_gateway" in change
    policy = _policy(
        organization,
        "protect",
        [ON] if running else [OFF],
        scope="key",
        applied_keys=[str(_key(organization).id)],
        runs_on_gateway=not dormant,
    )
    stored = model_to_dict(policy)
    error = _form_error(_form(policy, **change))
    if refused:
        assert error == f"checks[0].config.eval_ids: {MESSAGE}"
        policy.refresh_from_db()
        assert model_to_dict(policy) == stored
    else:
        assert error is None


@pytest.mark.parametrize(
    "change",
    [
        {"priority": 50},
        {"name": "aardvark", "priority": 100},
        {"mode": "monitor"},
    ],
)
def test_admin_form_checks_which_definition_wins(
    organization: Organization, change: dict
) -> None:
    winner = _shadowed(organization, ON)
    error = _form_error(_form(winner, **change))
    assert error == f"guardrail_policies.alpha.checks[0].config.eval_ids: {MESSAGE}"
    # Form validation writes the refused values into the instance in memory.
    winner.refresh_from_db()
    assert _form_error(_form(winner, description="unrelated")) is None


def test_admin_form_refuses_reaching_another_key(organization: Organization) -> None:
    first, second = _key(organization), _key(organization)
    policy = _key_policy(organization, [first])
    error = _form_error(_form(policy, applied_keys=[str(first.id), str(second.id)]))
    assert error == f"checks[0].config.eval_ids: {MESSAGE}"
    policy.refresh_from_db()
    assert _form_error(_form(policy, applied_keys=[str(first.id)])) is None


def test_admin_form_lets_an_own_disabled_row_take_over(
    organization: Organization,
) -> None:
    shadow = _disabled_takeover(organization)
    assert _form_error(_form(shadow, priority=200)) is None


def test_admin_form_refuses_moving_the_winner_to_keys(
    organization: Organization,
) -> None:
    winner = _shadowed(organization, ON)
    keys = [str(_key(organization).id)]
    error = _form_error(_form(winner, scope="key", applied_keys=keys))
    assert error == f"guardrail_policies.alpha.checks[0].config.eval_ids: {MESSAGE}"


def test_registered_admin_uses_the_policy_form() -> None:
    from agentcc.admin import AgentccGuardrailPolicyAdmin, AgentccGuardrailPolicyForm

    model_admin = admin.site._registry[AgentccGuardrailPolicy]
    assert type(model_admin) is AgentccGuardrailPolicyAdmin
    assert model_admin.form is AgentccGuardrailPolicyForm


# Admin deletes -----------------------------------------------------------------

EXPOSED = f"guardrail_policies.alpha.checks[0].config.eval_ids: {MESSAGE}"


def _admin_delete(
    policies: list[AgentccGuardrailPolicy], *, bulk: bool
) -> list[tuple[int, str]]:
    """Delete through the registered admin as its stock views do."""
    from agentcc.admin import AgentccGuardrailPolicyAdmin

    model_admin = admin.site._registry[AgentccGuardrailPolicy]
    assert isinstance(model_admin, AgentccGuardrailPolicyAdmin)
    request = RequestFactory().post("/")
    request.session = {}
    request._messages = FallbackStorage(request)
    if bulk:
        rows = AgentccGuardrailPolicy.no_workspace_objects
        model_admin.delete_queryset(
            request, rows.filter(pk__in=[policy.pk for policy in policies])
        )
    else:
        model_admin.delete_model(request, policies[0])
    # The stock views report success once the hook returns.
    model_admin.message_user(request, "Deleted.", messages.SUCCESS)
    return [(message.level, message.message) for message in get_messages(request)]


def _assert_refused(reported: list[tuple[int, str]], names: str) -> None:
    [(level, message)] = reported
    assert level == messages.ERROR
    assert message.startswith(f"Nothing was deleted: deleting {names} would run")
    assert message.endswith(EXPOSED)


def test_admin_delete_refuses_exposing_a_template_less_check(
    organization: Organization,
) -> None:
    winner = _shadowed(organization, ON)
    stored = _stored(organization)
    _assert_refused(_admin_delete([winner], bulk=False), "beta")
    assert _stored(organization) == stored


@pytest.mark.parametrize(
    "shadow",
    [
        OFF,  # Exposed but off.
        {**ON, "config": {"eval_ids": ["8"]}},
    ],
)
def test_admin_delete_may_expose_a_check_that_cannot_run_without_template(
    organization: Organization, shadow: dict
) -> None:
    winner = _shadowed(organization, shadow)
    reported = _admin_delete([winner], bulk=False)
    assert reported == [(messages.SUCCESS, "Deleted.")]
    assert AgentccGuardrailPolicy.all_objects.get(pk=winner.pk).deleted is True


def _double_shadow(
    organization: Organization,
) -> tuple[AgentccGuardrailPolicy, AgentccGuardrailPolicy]:
    """``beta`` and ``gamma`` each hide ``alpha``'s template-less check."""
    beta = _shadowed(organization, ON)
    gamma = _policy(organization, "gamma", [SELECTED], priority=300)
    _synced(organization)
    return beta, gamma


def test_admin_bulk_delete_refuses_the_whole_batch(
    organization: Organization,
) -> None:
    beta, gamma = _double_shadow(organization)
    stored = _stored(organization)
    _assert_refused(_admin_delete([beta, gamma], bulk=True), "beta, gamma")
    assert _stored(organization) == stored
    # Either one alone leaves the other hiding the check.
    assert _admin_delete([gamma], bulk=True) == [(messages.SUCCESS, "Deleted.")]


def test_admin_bulk_delete_refuses_across_organizations(
    organization: Organization,
) -> None:
    other = Organization.objects.create(name="Other organization")
    beta = _shadowed(organization, ON)
    unrelated = _policy(other, "unrelated", [SELECTED])
    _synced(other)
    stored = _stored(organization), _stored(other)
    reported = _admin_delete([unrelated, beta], bulk=True)
    _assert_refused(reported, "beta")
    assert (_stored(organization), _stored(other)) == stored


def test_admin_bulk_delete_may_remove_the_exposed_check_too(
    organization: Organization,
) -> None:
    beta = _shadowed(organization, ON)
    alpha = AgentccGuardrailPolicy.no_workspace_objects.get(name="alpha")
    reported = _admin_delete([alpha, beta], bulk=True)
    assert reported == [(messages.SUCCESS, "Deleted.")]
    rows = AgentccGuardrailPolicy.all_objects.filter(pk__in=[alpha.pk, beta.pk])
    assert not rows.filter(deleted=False).exists()


def _admin_site_delete(
    organization: Organization, policies: list[AgentccGuardrailPolicy], *, bulk: bool
) -> list[tuple[int, str]]:
    """Delete through the real admin delete view or action as a superuser."""
    superuser = User.objects.create(
        email=f"root-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Root",
        organization=organization,
        is_active=True,
        is_staff=True,
        is_superuser=True,
    )
    client = Client()
    client.force_login(superuser)
    # The app's label is still "prism".
    changelist = reverse("admin:prism_agentccguardrailpolicy_changelist")
    if bulk:
        selected = [str(policy.pk) for policy in policies]
        data = {"action": "delete_selected", "_selected_action": selected}
        response = client.post(changelist, {**data, "post": "yes"})
    else:
        url = reverse(
            "admin:prism_agentccguardrailpolicy_delete", args=[policies[0].pk]
        )
        response = client.post(url, {"post": "yes"})
    # Both views return to the change list; a login redirect would not.
    assert response.status_code == 302
    assert response["Location"] == changelist
    reported = get_messages(response.wsgi_request)
    return [(message.level, message.message) for message in reported]


def _deletions_logged(policies: list[AgentccGuardrailPolicy]) -> int:
    return LogEntry.objects.filter(
        action_flag=DELETION, object_id__in=[str(policy.pk) for policy in policies]
    ).count()


@pytest.mark.parametrize("bulk", [False, True])
def test_refused_admin_delete_is_not_logged(
    organization: Organization, bulk: bool
) -> None:
    winner = _shadowed(organization, ON)
    stored = _stored(organization)
    _assert_refused(_admin_site_delete(organization, [winner], bulk=bulk), "beta")
    assert _deletions_logged([winner]) == 0
    assert _stored(organization) == stored


@pytest.mark.parametrize("bulk", [False, True])
def test_admin_delete_decides_under_the_config_lock(
    organization: Organization, bulk: bool
) -> None:
    winner = _shadowed(organization, ON)
    with CaptureQueriesContext(connection) as queries:
        _assert_refused(_admin_site_delete(organization, [winner], bulk=bulk), "beta")
    locked = [
        query["sql"]
        for query in queries.captured_queries
        if "FOR UPDATE" in query["sql"]
    ]
    assert any('"agentcc_guardrail_policy"' in sql for sql in locked)
    assert any('"agentcc_org_config"' in sql for sql in locked)


@pytest.mark.parametrize("bulk", [False, True])
def test_allowed_admin_delete_is_logged(organization: Organization, bulk: bool) -> None:
    winner = _shadowed(organization, {**ON, "config": {"eval_ids": ["8"]}})
    reported = _admin_site_delete(organization, [winner], bulk=bulk)
    assert [level for level, _ in reported] == [messages.SUCCESS]
    assert _deletions_logged([winner]) == 1
    rows = AgentccGuardrailPolicy.no_workspace_objects
    assert not rows.filter(pk=winner.pk).exists()


# The manual policy sync ------------------------------------------------------

SYNC = f"{POLICIES}sync/"


def _activate_without_checks(client: APIClient, organization: Organization) -> None:
    """Activate a version that runs no org-wide checks, as a rollback may."""
    configs = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    version = configs.order_by("-version").first()
    assert version is not None
    empty = configs.create(
        organization=organization,
        version=version.version + 1,
        is_active=False,
        guardrails={"rules": []},
    )
    _activate(client, empty)


def test_sync_refuses_republishing_a_template_less_check(
    auth_client: APIClient, organization: Organization
) -> None:
    _policy(organization, "protect", [ON])
    _synced(organization)
    _activate_without_checks(auth_client, organization)
    _write(
        auth_client,
        organization,
        "post",
        SYNC,
        error_at="guardrail_policies.protect.checks[0].config.eval_ids",
    )


def test_sync_rereads_the_active_version_after_a_lock_wait(
    auth_client: APIClient, organization: Organization
) -> None:
    _policy(organization, "protect", [ON])
    _synced(organization)
    _activate_without_checks(auth_client, organization)
    real_first = QuerySet.first
    skipped: list[bool] = []

    def first(queryset: QuerySet) -> Any:
        locking = queryset.query.select_for_update
        if queryset.model is AgentccOrgConfig and locking and not skipped:
            # As if the lock wait skipped a version replaced meanwhile.
            skipped.append(True)
            return None
        return real_first(queryset)

    with patch.object(QuerySet, "first", first):
        _write(
            auth_client,
            organization,
            "post",
            SYNC,
            error_at="guardrail_policies.protect.checks[0].config.eval_ids",
        )
    assert skipped


@pytest.mark.parametrize(
    "row,removed",
    [
        (ON, False),  # Already running.
        (SELECTED, True),  # Runs with its template.
        (OFF, True),  # Stays off.
    ],
)
def test_sync_allowed_when_nothing_new_turns_on(
    auth_client: APIClient, organization: Organization, row: dict, removed: bool
) -> None:
    _policy(organization, "protect", [row])
    _synced(organization)
    if removed:
        _activate_without_checks(auth_client, organization)
    _write(auth_client, organization, "post", SYNC)
    assert _running(organization)[NAME]["enabled"] is row["enabled"]


def test_refused_sync_leaves_the_active_config_and_does_not_push(
    auth_client: APIClient, organization: Organization
) -> None:
    _policy(organization, "protect", [ON])
    _synced(organization)
    _activate_without_checks(auth_client, organization)
    # A selected check the sync would also add is not written either.
    custom = {
        "name": "custom",
        "enabled": True,
        "config": {"provider": "futureagi", "eval_ids": ["7"]},
    }
    _policy(organization, "other", [custom], priority=200)
    active = _active(organization)
    with patch(POLICY_PUSH, return_value=True) as push:
        response = auth_client.post(SYNC, format="json")
    _assert_missing(response, "guardrail_policies.protect.checks[0].config.eval_ids")
    push.assert_not_called()
    after = _active(organization)
    assert (after.pk, after.guardrails) == (active.pk, {"rules": []})


# A drifted active config row on a policy's running check ---------------------

FIXED = "guardrail_policies.protect.checks[0].config.eval_ids"


def _gateway_edit(organization: Organization, fields: dict) -> None:
    """Seed a pre-existing drifted running check that still carries ``_policy``.

    Direct ``update-guardrail`` edits on policy-owned checks are refused, but
    pre-existing active configs (or raw config edits) can still hold a check row
    whose fields diverge from the owning policy row until the next sync.
    """
    active = _active(organization)
    guardrails = dict(active.guardrails)
    [row] = guardrails["checks"]
    protect = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization, name="protect"
    )
    assert row["_policy"] == str(protect.id)
    guardrails["checks"] = [{**row, **fields}]
    active.guardrails = guardrails
    active.save(update_fields=["guardrails"])


def _gateway_fixed(organization: Organization) -> AgentccGuardrailPolicy:
    """``protect`` stores a template-less check the active config gave a template."""
    policy = _policy(organization, "protect", [ON])
    _synced(organization)
    _gateway_edit(organization, {"config": {"eval_ids": ["5"]}})
    assert _running(organization)[NAME]["config"]["eval_ids"] == ["5"]
    return policy


@pytest.mark.parametrize("method", ["patch", "delete", "sync"])
def test_unrelated_save_cannot_drop_a_template_the_gateway_selected(
    auth_client: APIClient, organization: Organization, method: str
) -> None:
    _gateway_fixed(organization)
    unrelated = _policy(organization, "unrelated", [])
    url = SYNC if method == "sync" else f"{POLICIES}{unrelated.id}/"
    payload = {"description": "unrelated"} if method == "patch" else None
    _write(
        auth_client,
        organization,
        "post" if method == "sync" else method,
        url,
        payload,
        error_at=FIXED,
    )
    assert _running(organization)[NAME]["config"]["eval_ids"] == ["5"]


@pytest.mark.parametrize(
    "change,refused",
    [
        ({"description": "unrelated"}, True),  # Its stored row has no template.
        ({"checks": [{**ON, "action": "warn"}]}, True),
        ({"checks": [SELECTED]}, False),
        ({"checks": [OFF]}, False),  # Disabling is always allowed.
    ],
)
def test_owning_policy_keeps_the_gateway_template_only_with_its_own(
    auth_client: APIClient, organization: Organization, change: dict, refused: bool
) -> None:
    policy = _gateway_fixed(organization)
    _write(
        auth_client,
        organization,
        "patch",
        f"{POLICIES}{policy.id}/",
        change,
        error_at="checks[0].config.eval_ids" if refused else None,
    )
    wire = _running(organization)[NAME]
    if refused:
        assert wire["config"]["eval_ids"] == ["5"]
    elif change["checks"][0]["enabled"]:
        assert wire["enabled"] is True
        assert wire["config"]["eval_ids"] == ["7"]  # The policy's template runs.
    else:
        assert wire["enabled"] is False


def test_owning_policy_legacy_template_is_stored_as_push_runs_it(
    auth_client: APIClient, organization: Organization
) -> None:
    # Push sends a present plural alone, so the empty list must not be kept.
    policy = _gateway_fixed(organization)
    row = {**ON, "config": {"eval_ids": [], "eval_id": 9}}
    url = f"{POLICIES}{policy.id}/"
    _write(auth_client, organization, "patch", url, {"checks": [row]})
    policy.refresh_from_db()
    assert policy.checks[0]["config"] == {"eval_id": 9}
    assert _running(organization)[NAME]["config"]["eval_ids"] == ["9"]


def test_other_gateway_edits_are_still_replaced_by_the_policy_row(
    auth_client: APIClient, organization: Organization
) -> None:
    _policy(organization, "protect", [ON])
    _synced(organization)
    _gateway_edit(organization, {"action": "warn"})
    [row] = _active(organization).guardrails["checks"]
    assert row["action"] == "warn"
    unrelated = _policy(organization, "unrelated", [])
    url = f"{POLICIES}{unrelated.id}/"
    _write(auth_client, organization, "patch", url, {"description": "unrelated"})
    [row] = _active(organization).guardrails["checks"]
    assert "action" not in row
    assert _running(organization)[NAME]["enabled"] is True
