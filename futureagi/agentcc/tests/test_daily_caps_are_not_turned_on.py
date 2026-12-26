"""Daily caps are not released. No call turns them on, whoever has them on
keeps them and can turn them off, and an older version is restored without."""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.cap_ledger_status import (
    LEDGER_REQUIRED_MESSAGE,
    AdmissionCapLedgerUnavailable,
)
from agentcc.services.org_config_writer import write_config_version

CONSOLE_SAVE = "/agentcc/gateways/default/update-config/"
FULL_SAVE = "/agentcc/org-configs/"
CAPS = {
    "enabled": True,
    "admission_caps_enabled": True,
    "fail_mode": "closed",
    "no_max_tokens": "clamp",
    "key_ids": {"key_a1": {"limit": 2, "period": "daily"}},
}
NO_CAPS = {"enabled": True, "org_limit": 100}

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture(autouse=True)
def pushed():
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True) as push,
        patch("agentcc.views.org_config.push_active_org_config") as full_save,
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ) as activate,
    ):
        full_save.return_value = (True, 0)
        yield [push, full_save, activate]


def _version(organization, version, budgets, *, active=False):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=version, is_active=active, budgets=budgets
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


@pytest.mark.parametrize("url", [CONSOLE_SAVE, FULL_SAVE])
@pytest.mark.parametrize("name", ["admission_caps_enabled", "admissionCapsEnabled"])
def test_no_call_turns_daily_caps_on(auth_client, organization, pushed, url, name):
    _version(organization, 1, NO_CAPS, active=True)
    budgets = {**CAPS, name: True}
    if name != "admission_caps_enabled":
        del budgets["admission_caps_enabled"]

    response = auth_client.post(url, {"budgets": budgets}, format="json")

    assert response.status_code == 400, response.content
    assert LEDGER_REQUIRED_MESSAGE in response.json()["message"]
    assert _active(organization).version == 1
    assert _active(organization).budgets == NO_CAPS
    for push in pushed:
        push.assert_not_called()


def test_a_first_version_cannot_have_daily_caps_on(auth_client, organization):
    response = auth_client.post(FULL_SAVE, {"budgets": CAPS}, format="json")

    assert response.status_code == 400, response.content
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True
    ).exists()


def test_a_ready_ledger_does_not_turn_them_on(organization):
    _version(organization, 1, NO_CAPS, active=True)

    with pytest.raises(AdmissionCapLedgerUnavailable):
        write_config_version(organization, {"budgets": CAPS}, ledger_status="ready")

    assert _active(organization).version == 1


@pytest.mark.parametrize("url", [CONSOLE_SAVE, FULL_SAVE])
def test_who_has_them_on_can_save_beside_them_and_turn_them_off(
    auth_client, organization, url
):
    _version(organization, 1, CAPS, active=True)

    beside = auth_client.post(
        url, {"budgets": {**CAPS, "org_limit": 50}}, format="json"
    )
    assert beside.status_code == 200, beside.content
    assert _active(organization).budgets["admission_caps_enabled"] is True
    assert _active(organization).budgets["org_limit"] == 50

    off = auth_client.post(
        url, {"budgets": {**CAPS, "admission_caps_enabled": False}}, format="json"
    )
    assert off.status_code == 200, off.content
    assert _active(organization).budgets["admission_caps_enabled"] is False


def test_an_older_version_is_restored_with_daily_caps_off(auth_client, organization):
    older = _version(organization, 1, CAPS)
    _version(organization, 2, NO_CAPS, active=True)

    response = auth_client.post(f"{FULL_SAVE}{older.pk}/activate/")

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert (active.version, active.pk == older.pk) == (3, False)
    assert active.budgets == {**CAPS, "admission_caps_enabled": False}
    assert response.json()["result"]["version"] == 3
    older.refresh_from_db()
    assert older.budgets == CAPS
    assert older.is_active is False


def test_over_daily_caps_that_are_on_a_version_is_restored_as_it_is(
    auth_client, organization
):
    older = _version(organization, 1, CAPS)
    _version(organization, 2, {**CAPS, "org_limit": 7}, active=True)

    response = auth_client.post(f"{FULL_SAVE}{older.pk}/activate/")

    assert response.status_code == 200, response.content
    assert _active(organization).pk == older.pk
