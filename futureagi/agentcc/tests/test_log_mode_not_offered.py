"""On the cloud no call turns on the log storage mode ``observe_100``. Whoever runs
with it keeps it, and an older version that has it is restored with ``raw_050``."""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import resolve_org_log_storage_mode
from agentcc.services.log_mode_offer import NOT_OFFERED_MESSAGE
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation

preserve_capability_service = capability_testing.preserve_capability_service
pytestmark = [
    pytest.mark.integration,
    pytest.mark.api,
    pytest.mark.usefixtures("preserve_capability_service"),
]

CONSOLE_SAVE = "/agentcc/gateways/default/update-config/"
FULL_SAVE = "/agentcc/org-configs/"
both_routes = pytest.mark.parametrize(
    "url", [FULL_SAVE, CONSOLE_SAVE], ids=["full save", "console save"]
)
NAMES = ("gateway_log_storage_mode", "gatewayLogStorageMode")
THE_MODE = {"gateway_log_storage_mode": "observe_100"}
RAW = {"gateway_log_storage_mode": "raw_050"}


@pytest.fixture(autouse=True)
def pushed():
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True) as push,
        patch(
            "agentcc.views.org_config.push_active_org_config", return_value=(True, 0)
        ) as full_save,
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        yield [push, full_save]


@pytest.fixture
def cloud(preserve_capability_service):
    service.configure(flavor=DeploymentFlavor.CLOUD, location=DeploymentLocation.CLOUD)


@pytest.fixture
def self_hosted(preserve_capability_service):
    service.configure(
        flavor=DeploymentFlavor.OSS, location=DeploymentLocation.SELF_HOSTED
    )


def _version(organization, version, privacy, *, active=False, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=active,
        privacy=privacy,
        **sections,
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True, deleted=False
    ).first()


def _saved_mode(organization, mode):
    policies = pytest.importorskip("ee.usage.models.retention_policy")
    policies.OrganizationRetentionPolicy.objects.create(
        organization=organization,
        data_type="gateway_logs",
        retention_days=30,
        gateway_log_storage_mode=mode,
    )


@both_routes
@pytest.mark.parametrize(
    ("stored", "name"),
    [({}, NAMES[0]), ({}, NAMES[1]), (RAW, NAMES[0]), ({NAMES[1]: "off"}, NAMES[0])],
)
def test_no_call_turns_the_mode_on(
    auth_client, organization, cloud, pushed, url, stored, name
):
    _version(organization, 1, stored, active=True)

    response = auth_client.post(url, {"privacy": {name: "observe_100"}}, format="json")

    assert response.status_code == 400, response.content
    assert response.json()["message"] == NOT_OFFERED_MESSAGE
    assert (_active(organization).version, _active(organization).privacy) == (1, stored)
    assert AgentccOrgConfig.no_workspace_objects.count() == 1
    for push in pushed:
        push.assert_not_called()


def test_under_its_older_name_it_waits_behind_the_mode_in_use(
    auth_client, organization, cloud
):
    # A part of the section is merged, and the newer name is read first.
    _version(organization, 1, RAW, active=True)
    older_name = {NAMES[1]: "observe_100"}

    beside = auth_client.post(CONSOLE_SAVE, {"privacy": older_name}, format="json")
    assert beside.status_code == 200, beside.content
    assert resolve_org_log_storage_mode(organization.id) == "raw_050"

    alone = auth_client.post(CONSOLE_SAVE, {"privacy": {NAMES[0]: None}}, format="json")
    assert alone.status_code == 400, alone.content
    assert resolve_org_log_storage_mode(organization.id) == "raw_050"


@both_routes
def test_a_first_version_cannot_have_the_mode(auth_client, organization, cloud, url):
    response = auth_client.post(url, {"privacy": THE_MODE}, format="json")

    assert response.status_code == 400, response.content
    active = _active(organization)
    assert active is None or active.privacy == {}


@both_routes
@pytest.mark.parametrize("stored", NAMES)
def test_who_runs_with_the_mode_keeps_it(auth_client, organization, cloud, url, stored):
    _version(organization, 1, {stored: "observe_100"}, active=True)
    privacy = {stored: "observe_100", "trace_content": False}

    saved = auth_client.post(url, {"privacy": privacy}, format="json")
    assert saved.status_code == 200, saved.content
    assert _active(organization).privacy == privacy

    beside = auth_client.post(
        CONSOLE_SAVE, {"tool_policy": {"enabled": False}}, format="json"
    )
    assert beside.status_code == 200, beside.content
    assert (_active(organization).version, _active(organization).privacy) == (
        3,
        privacy,
    )


@both_routes
@pytest.mark.parametrize("mode", ["off", "raw_050"])
def test_the_other_modes_can_be_chosen(auth_client, organization, cloud, url, mode):
    _version(organization, 1, THE_MODE, active=True)

    saved = auth_client.post(
        url, {"privacy": {"gateway_log_storage_mode": mode}}, format="json"
    )
    assert saved.status_code == 200, saved.content
    assert _active(organization).privacy == {"gateway_log_storage_mode": mode}

    back = auth_client.post(url, {"privacy": THE_MODE}, format="json")
    assert back.status_code == 400, back.content


@both_routes
@pytest.mark.parametrize("mode", ["off", "raw_050", "observe_100"])
def test_a_mode_saved_outside_the_config_wins_and_nothing_is_refused(
    auth_client, organization, cloud, url, mode
):
    _saved_mode(organization, mode)
    _version(organization, 1, RAW, active=True)

    response = auth_client.post(url, {"privacy": THE_MODE}, format="json")

    assert response.status_code == 200, response.content


@pytest.mark.parametrize("name", NAMES)
def test_an_older_version_is_restored_with_raw_logs(
    auth_client, organization, cloud, name
):
    held = {name: "observe_100", "trace_content": False}
    older = _version(organization, 1, held, guardrails={"fail_open": True})
    _version(organization, 2, {}, active=True)

    response = auth_client.post(f"{FULL_SAVE}{older.pk}/activate/")

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert (active.version, active.pk == older.pk) == (3, False)
    assert active.privacy == {**RAW, "trace_content": False}
    assert active.guardrails == {"fail_open": True}
    assert active.change_description == "Restored from version 1 with raw gateway logs"
    assert response.json()["result"]["version"] == 3
    older.refresh_from_db()
    assert (older.privacy, older.is_active) == (held, False)


def test_a_version_with_daily_caps_too_is_restored_without_both(
    auth_client, organization, cloud
):
    caps = {"enabled": True, "admission_caps_enabled": True, "org_limit": 5}
    older = _version(organization, 1, THE_MODE, budgets=caps)
    _version(organization, 2, {}, active=True)

    response = auth_client.post(f"{FULL_SAVE}{older.pk}/activate/")

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert (active.version, active.privacy) == (3, RAW)
    assert active.budgets == {**caps, "admission_caps_enabled": False}
    assert active.change_description == (
        "Restored from version 1 with daily caps off and raw gateway logs"
    )
    assert AgentccOrgConfig.no_workspace_objects.count() == 3


def test_over_a_version_with_the_mode_one_is_restored_as_it_is(
    auth_client, organization, cloud
):
    older = _version(organization, 1, THE_MODE)
    _version(organization, 2, {**THE_MODE, "trace_content": False}, active=True)

    response = auth_client.post(f"{FULL_SAVE}{older.pk}/activate/")

    assert response.status_code == 200, response.content
    assert _active(organization).pk == older.pk
    assert _active(organization).privacy == THE_MODE


def test_a_self_hosted_install_can_still_choose_it(
    auth_client, organization, self_hosted
):
    older = _version(organization, 1, THE_MODE)
    _version(organization, 2, {}, active=True)

    for url in (CONSOLE_SAVE, FULL_SAVE):
        saved = auth_client.post(url, {"privacy": THE_MODE}, format="json")
        assert saved.status_code == 200, saved.content
        assert _active(organization).privacy == THE_MODE

    auth_client.post(CONSOLE_SAVE, {"privacy": RAW}, format="json")
    restored = auth_client.post(f"{FULL_SAVE}{older.pk}/activate/")
    assert restored.status_code == 200, restored.content
    assert _active(organization).pk == older.pk
