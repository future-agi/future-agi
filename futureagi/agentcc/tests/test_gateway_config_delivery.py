"""The gateway read says when the gateway skipped the org's active config.

The bulk sync leaves out an org whose config it cannot build and only logs
it. The gateway list and retrieve answer ``config_delivery`` so the Overview
can show that to the org: ``skipped`` with the reason, from the last sync's
record or from ``validate_org_config`` on the active version.
"""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import (
    CONFIG_LEFT_OUT_OF_SYNC,
    clear_last_bulk_sync,
    org_config_delivery,
    remember_last_bulk_sync,
)

GATEWAY = "/agentcc/gateways/default/"
PATHS = pytest.mark.parametrize(
    "path", ["/agentcc/gateways/", GATEWAY], ids=["list", "retrieve"]
)
# A number the gateway cannot decode: saved before such numbers were refused.
TOO_LARGE_ROUTE = {"field": "x", "operator": "$eq", "value": 10**400}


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
def test_an_active_config_the_gateway_cannot_accept_is_reported_with_its_reason(
    auth_client, organization, path
):
    # Validation runs on the active version, so the reason is shown before
    # the next sync, and is the same sentence a save would answer.
    _active_config(organization, routing={"conditional_routes": [TOO_LARGE_ROUTE]})
    remember_last_bulk_sync([organization.id])

    delivery = _delivery(auth_client, path)

    assert delivery["skipped"] is True
    assert delivery["error"].startswith("The gateway cannot accept this config")
    assert "routing" in delivery["error"]
    # Worded from field paths only, never the stored value.
    assert str(10**400) not in delivery["error"]


@pytest.mark.integration
def test_the_validation_reason_wins_over_the_sync_record(organization):
    _active_config(organization, routing={"conditional_routes": [TOO_LARGE_ROUTE]})
    remember_last_bulk_sync([], [organization.id])

    delivery = org_config_delivery(organization.id)

    assert delivery["skipped"] is True
    assert delivery["error"] != CONFIG_LEFT_OUT_OF_SYNC


@pytest.mark.integration
@pytest.mark.api
@PATHS
def test_a_check_that_cannot_run_leaves_the_gateway_read_working(
    auth_client, organization, path
):
    _active_config(organization)
    with (
        patch(
            "agentcc.services.config_push.validate_org_config",
            side_effect=RuntimeError("stored value"),
        ),
        patch("agentcc.services.config_push.logger") as push_logger,
    ):
        delivery = _delivery(auth_client, path)

    assert delivery == {"skipped": False, "error": None}
    push_logger.warning.assert_called_once_with(
        "org_config_delivery_check_failed",
        org_id=str(organization.id),
        error_type="RuntimeError",
    )
