"""The gateway read says when the gateway skipped the org's active config.

The bulk sync leaves out an org whose config it cannot build and only logs
it. The gateway list and retrieve answer ``config_delivery`` so the Overview
can show that to the org. ``skipped`` comes from the last sync's record
only; ``validate_org_config``, stricter than the sync, only words the reason
for an org the sync left out.
"""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import (
    CONFIG_LEFT_OUT_OF_SYNC,
    OrgConfigRejected,
    clear_last_bulk_sync,
    org_config_delivery,
    remember_last_bulk_sync,
    validate_org_config,
)

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"
BULK_URL = "/agentcc/org-configs/bulk/"
GATEWAY = "/agentcc/gateways/default/"
PATHS = pytest.mark.parametrize(
    "path", ["/agentcc/gateways/", GATEWAY], ids=["list", "retrieve"]
)
# A number the gateway cannot decode: saved before such numbers were refused.
TOO_LARGE_ROUTE = {"field": "x", "operator": "$eq", "value": 10**400}
# Stored data naming one check twice: a save refuses it, the bulk sync merges
# the entries and serves it (test_org_config_bulk.py
# test_stored_check_named_twice_is_served_not_unbuilt).
CHECK_NAMED_TWICE = {
    "checks": {
        "secrets-detector": {"enabled": True, "action": "log"},
        "secret-detection": {"enabled": False, "action": "block"},
        "pii-detector": {"enabled": True, "action": "warn"},
        "pii-detection": {"enabled": True, "action": "block"},
    }
}


@pytest.fixture(autouse=True)
def _no_bulk_record():
    clear_last_bulk_sync()
    yield
    clear_last_bulk_sync()


@pytest.fixture(autouse=True)
def _healthy_gateway():
    client = MagicMock()
    client.health_check.return_value = {"status": "ok"}
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        yield


def _active_config(organization, **fields):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, **fields
    )


def _delivery(auth_client, path):
    response = auth_client.get(path)
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    gateway = result[0] if isinstance(result, list) else result
    return gateway["config_delivery"]


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_a_config_the_gateway_took_is_not_reported_skipped(
    auth_client, organization, path
):
    _active_config(organization)
    remember_last_bulk_sync([organization.id])

    assert _delivery(auth_client, path) == {"skipped": False, "error": None}


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_an_org_with_no_config_and_no_sync_record_is_not_reported_skipped(
    auth_client, path
):
    assert _delivery(auth_client, path) == {"skipped": False, "error": None}


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_an_org_the_last_sync_left_out_is_reported_skipped(
    auth_client, organization, path
):
    _active_config(organization)
    remember_last_bulk_sync([], [organization.id])

    assert _delivery(auth_client, path) == {
        "skipped": True,
        "error": CONFIG_LEFT_OUT_OF_SYNC,
    }


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_a_left_out_config_is_reported_with_the_validation_reason(
    auth_client, organization, path
):
    _active_config(organization, routing={"conditional_routes": [TOO_LARGE_ROUTE]})
    remember_last_bulk_sync([], [organization.id])

    delivery = _delivery(auth_client, path)

    assert delivery["skipped"] is True
    assert delivery["error"].startswith("The gateway cannot accept this config")
    assert "routing" in delivery["error"]
    # Worded from field paths only, never the stored value.
    assert str(10**400) not in delivery["error"]


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_a_config_validation_refuses_but_the_sync_served_is_not_reported_skipped(
    auth_client, organization, path
):
    # Validation never decides "skipped": only the sync record does.
    _active_config(organization, routing={"conditional_routes": [TOO_LARGE_ROUTE]})
    remember_last_bulk_sync([organization.id])

    assert _delivery(auth_client, path) == {"skipped": False, "error": None}


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_a_read_of_an_org_the_sync_did_not_leave_out_builds_no_payload(
    auth_client, organization, path
):
    _active_config(organization)
    remember_last_bulk_sync([organization.id])

    with (
        patch("agentcc.services.config_push.validate_org_config") as validate,
        patch("agentcc.services.config_push._build_payload") as build,
    ):
        assert _delivery(auth_client, path) == {"skipped": False, "error": None}

    validate.assert_not_called()
    build.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_a_stored_check_named_twice_is_not_reported_skipped(
    auth_client, organization, path
):
    # validate_org_config refuses this config (a save would), but the bulk
    # sync serves it, so the gateway is applying the org's settings.
    config = _active_config(organization, guardrails=CHECK_NAMED_TWICE)
    with pytest.raises(OrgConfigRejected, match="name one check twice"):
        validate_org_config(config)
    # Before any sync record, and after the real bulk sync records it served.
    assert _delivery(auth_client, path) == {"skipped": False, "error": None}

    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        bulk = APIClient().get(BULK_URL, HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    assert bulk.status_code == status.HTTP_200_OK
    assert bulk.json()["unbuilt_org_ids"] == []

    assert _delivery(auth_client, path) == {"skipped": False, "error": None}


@pytest.mark.integration
def test_a_left_out_config_validation_passes_gets_the_fixed_sentence(organization):
    _active_config(organization)
    remember_last_bulk_sync([], [organization.id])

    assert org_config_delivery(organization.id) == {
        "skipped": True,
        "error": CONFIG_LEFT_OUT_OF_SYNC,
    }


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_a_reason_that_cannot_be_worded_leaves_the_gateway_read_working(
    auth_client, organization, path
):
    _active_config(organization)
    remember_last_bulk_sync([], [organization.id])
    with (
        patch(
            "agentcc.services.config_push.validate_org_config",
            side_effect=RuntimeError("stored value"),
        ),
        patch("agentcc.services.config_push.logger") as push_logger,
    ):
        delivery = _delivery(auth_client, path)

    # Still skipped, from the sync record; the reason falls back to the
    # fixed sentence and never carries the error's text.
    assert delivery == {"skipped": True, "error": CONFIG_LEFT_OUT_OF_SYNC}
    push_logger.warning.assert_called_once_with(
        "org_config_delivery_check_failed",
        org_id=str(organization.id),
        error_type="RuntimeError",
    )
