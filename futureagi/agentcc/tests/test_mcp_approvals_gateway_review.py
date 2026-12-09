"""An approve names, to the gateway, the args_hash of the arguments shown.

The gateway's decision route approves only an approval whose arguments the
console lists whole, and only when the approve names that approval's own
args_hash. The console sends the fingerprint the person was shown (the one
the console's own check compared), and says why when the gateway refuses.

Synthetic values only.
"""

from unittest.mock import patch

import pytest
from django.test import override_settings

from agentcc.models import AgentccMCPApproval
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.services.mcp_approval_client import MCPApprovalClient
from agentcc.services.mcp_approval_summary import NOT_SHOWN, STALE, TOO_LARGE
from agentcc.tests.test_mcp_approvals_bridge import SHOWN_HASH, invoke, record, seen

pytestmark = pytest.mark.django_db


class _Transport:
    def __init__(self):
        self.calls = []

    def _request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {}


def test_decide_sends_the_args_hash_of_an_approve(organization, user):
    transport = _Transport()
    MCPApprovalClient(client=transport).decide(
        organization, "sealed-id", "approve", user, "", args_hash="c" * 64
    )
    ((args, kwargs),) = transport.calls
    assert args == ("POST", "/-/mcp/approvals/sealed-id/decision")
    assert kwargs["json_body"] == {
        "org_id": str(organization.pk),
        "decision": "approve",
        "actor": str(user.pk),
        "note": "",
        "args_hash": "c" * 64,
    }


def test_decide_sends_no_args_hash_with_a_deny(organization, user):
    transport = _Transport()
    MCPApprovalClient(client=transport).decide(
        organization, "sealed-id", "deny", user, "no"
    )
    ((_, kwargs),) = transport.calls
    assert "args_hash" not in kwargs["json_body"]


@override_settings(AGENTCC_MCP_APPROVALS_ENABLED=True)
def test_the_console_approve_sends_the_fingerprint_it_checked(user, organization):
    row = record(organization, args_hash=SHOWN_HASH, status="approved")
    seen(organization, row)
    decided = {**row, "decided_by": str(user.pk), "decided_at": row["requested_at"]}
    with patch.object(GatewayClient, "_request", return_value=decided) as transport:
        response = invoke(
            user,
            organization,
            "post",
            row["approval_id"] + "/decision/",
            {"decision": "approve", "args_hash": SHOWN_HASH},
        )
    assert response.status_code == 200, response.data
    transport.assert_called_once_with(
        "POST",
        f"/-/mcp/approvals/{row['approval_id']}/decision",
        json_body={
            "org_id": str(organization.id),
            "decision": "approve",
            "actor": str(user.pk),
            "note": "",
            "args_hash": SHOWN_HASH,
        },
    )


@pytest.mark.parametrize(
    "code,message",
    [
        ("approval_args_stale", STALE),
        ("approval_args_too_large", TOO_LARGE),
        ("approval_args_not_shown", NOT_SHOWN),
    ],
)
@override_settings(AGENTCC_MCP_APPROVALS_ENABLED=True)
def test_a_gateway_refusal_of_an_approve_says_why(user, organization, code, message):
    row = record(organization, args_hash=SHOWN_HASH)
    seen(organization, row)
    refusal = GatewayClientError(
        "Gateway returned 409.", status_code=409, payload={"error": code}
    )
    with patch.object(GatewayClient, "_request", side_effect=refusal) as transport:
        response = invoke(
            user,
            organization,
            "post",
            row["approval_id"] + "/decision/",
            {"decision": "approve", "args_hash": SHOWN_HASH},
        )
    transport.assert_called_once()
    assert response.status_code == 409
    assert response.data == {"message": message}
    assert AgentccMCPApproval.objects.get().status == "pending"
