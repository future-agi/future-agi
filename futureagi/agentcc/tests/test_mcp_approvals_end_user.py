"""Bound end_user passthrough on MCP approval list and detail views."""

from unittest.mock import patch

import pytest

from agentcc.serializers.mcp_approvals import MCPApprovalSerializer
from agentcc.services.gateway_client import GatewayClient
from agentcc.tests.test_mcp_approvals_bridge import invoke, record

pytestmark = pytest.mark.django_db


def test_list_view_returns_bound_end_user(user, organization):
    row = record(organization, end_user="cust_x")
    with patch.object(
        GatewayClient, "_request", return_value={"next_cursor": "", "approvals": [row]}
    ):
        response = invoke(user, organization)

    assert response.status_code == 200
    assert response.data["result"][0]["end_user"] == "cust_x"


def test_detail_view_returns_bound_end_user(user, organization):
    row = record(organization, end_user="cust_x")
    with patch.object(GatewayClient, "_request", return_value=row):
        response = invoke(user, organization, suffix=row["approval_id"] + "/")

    assert response.status_code == 200
    assert response.data["result"]["end_user"] == "cust_x"


def test_list_and_detail_views_accept_missing_or_null_end_user(user, organization):
    unbound = record(organization, approval_id="sealed_" + "u" * 300)
    with patch.object(
        GatewayClient,
        "_request",
        return_value={"next_cursor": "", "approvals": [unbound]},
    ):
        list_response = invoke(user, organization)
    assert list_response.status_code == 200
    assert "end_user" not in list_response.data["result"][0]

    with patch.object(GatewayClient, "_request", return_value=unbound):
        detail_response = invoke(
            user, organization, suffix=unbound["approval_id"] + "/"
        )
    assert detail_response.status_code == 200
    assert "end_user" not in detail_response.data["result"]

    null_row = record(organization, approval_id="sealed_" + "n" * 300, end_user=None)
    with patch.object(
        GatewayClient,
        "_request",
        return_value={"next_cursor": "", "approvals": [null_row]},
    ):
        null_list = invoke(user, organization)
    assert null_list.status_code == 200
    assert "end_user" not in null_list.data["result"][0]

    with patch.object(GatewayClient, "_request", return_value=null_row):
        null_detail = invoke(user, organization, suffix=null_row["approval_id"] + "/")
    assert null_detail.status_code == 200
    assert "end_user" not in null_detail.data["result"]


def test_serializer_passes_through_end_user_and_handles_null_or_blank(organization):
    assert MCPApprovalSerializer().fields["end_user"].read_only is True

    present = MCPApprovalSerializer(record(organization, end_user="cust_x")).data
    assert present["end_user"] == "cust_x"

    omitted = MCPApprovalSerializer(record(organization)).data
    assert "end_user" not in omitted

    null_value = MCPApprovalSerializer(record(organization, end_user=None)).data
    assert null_value.get("end_user") is None

    blank_value = MCPApprovalSerializer(record(organization, end_user="")).data
    assert blank_value["end_user"] == ""
