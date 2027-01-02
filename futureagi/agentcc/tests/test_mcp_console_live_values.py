"""The MCP pages' live values: the gateway's health and counts of the saved
servers (mcp-status), the approval a call waited for, and the client's name."""

import hashlib
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.contracts.gateway_admin import MCPAdminStatus
from agentcc.models import AgentccAPIKey, AgentccMCPApproval, AgentccOrgConfig
from agentcc.models.mcp_oauth import AgentccMCPOAuthClient
from agentcc.services.gateway_admin.mcp import _live_row
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_approval_summary import NAME_LIMIT, summarize
from agentcc.services.mcp_tool_call_ingestion import _approval_reference
from agentcc.tests.test_mcp_tool_calls import _create_call, _make_org_and_user
from agentcc.views.mcp_tool_calls import MCPToolCallDetailView, MCPToolCallListView
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

STATUS_URL = "/agentcc/gateways/default/mcp-status/"
GATEWAY_REQUEST = "agentcc.services.gateway_client.GatewayClient._request"
CONFIG = {
    "deployment_profile": "self-hosted",
    "mcp": {"enabled": True},
    "tools": {"enabled": True},
    "triggers": {"enabled": False},
}
REFRESHED = "2026-12-24T10:00:00Z"


def _server(server_id, healthy, tool_count, **extra):
    """One row as the gateway writes it (MCPAdminServerStatus): an empty
    last_error or last_refreshed_at is left out."""
    return {
        "server_id": server_id,
        "era": "auto",
        "transport": "http",
        "healthy": healthy,
        "tool_count": tool_count,
        **extra,
    }


def _status(*servers, **totals):
    body = {
        "enabled": True,
        "org_enabled": True,
        "access_default": "deny",
        "servers": list(servers),
        "sessions": 0,
        "tools": sum(s["tool_count"] for s in servers),
        "resources": 0,
        "prompts": 0,
        **totals,
    }
    MCPAdminStatus.model_validate(body)
    return body


def _save_servers(user, servers, *, enabled=True):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={"enabled": enabled, "servers": servers},
    )


def _read(auth_client, status, config=CONFIG):
    """mcp-status with the gateway answering ``config`` and ``status``."""
    asked = []

    def answer(method, path, params=None, **kwargs):
        asked.append((path, params))
        found = config if path == "/-/config" else status
        if isinstance(found, Exception):
            raise found
        return found

    with patch(GATEWAY_REQUEST, side_effect=answer):
        response = auth_client.get(STATUS_URL)
    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    result["servers"] = {row["id"]: row for row in result["servers"]}
    return result, [params for path, params in asked if path == "/-/mcp/status"]


def test_mcp_status_reports_the_gateways_health_and_counts(auth_client, user):
    per_user = {"url": "https://mail.example/mcp", "credential": {"mode": "per_user"}}
    _save_servers(
        user,
        {
            "docs": {"url": "https://docs.example/mcp"},
            "crm": {"url": "https://crm.example/mcp"},
            "dropped": {"url": "https://dropped.example/mcp"},
            "new": {"url": "https://new.example/mcp"},
            "mail": per_user,
            "chat": per_user,
            "off": {"url": "https://off.example/mcp", "enabled": False},
        },
    )
    result, asked = _read(
        auth_client,
        _status(
            _server("docs", True, 3, last_refreshed_at=REFRESHED),
            _server("crm", False, 0, last_error="initialize: http 404"),
            _server("dropped", False, 2, last_refreshed_at=REFRESHED),
            _server("new", False, 0),
            # One person is signed in. The gateway counts none of that person's
            # tools and gives no refresh time (tenancy/personal_catalog.go).
            _server("mail", True, 0),
            _server("chat", False, 0),
            # A managed server of the gateway: the organization did not save it.
            _server("fagi.search", True, 7, last_refreshed_at=REFRESHED),
            resources=2,
            prompts=1,
        ),
    )

    assert asked == [{"org_id": str(user.organization_id)}]
    servers = result["servers"]
    assert set(servers) == {"docs", "crm", "dropped", "new", "mail", "chat", "off"}
    assert servers["docs"]["healthy"] is True
    assert servers["docs"]["tool_count"] == 3
    assert servers["docs"]["last_refreshed_at"] == REFRESHED
    assert servers["crm"]["healthy"] is False
    assert servers["crm"]["last_error"] == "initialize https://crm.example: http 404"
    # It was connected once and is not now.
    assert servers["dropped"]["healthy"] is False
    # Never reached yet, and idle until a person calls it: not a failure.
    assert "healthy" not in servers["new"]
    assert "healthy" not in servers["chat"]
    assert servers["mail"]["healthy"] is True
    # How many tools a person's own sign-in gives is not known, which is not 0.
    assert "tool_count" not in servers["mail"]
    assert "tool_count" not in servers["chat"]
    assert "tool_count" not in servers["new"]
    # The gateway does not list a server that is off.
    assert servers["off"] == {"id": "off", "status": "configured"}
    assert (result["tools"], result["resources"], result["prompts"]) == (12, 2, 1)
    assert "reason" not in result


def test_mcp_status_names_only_the_scheme_and_host_of_an_address(auth_client, user):
    key = "SYNTHkey0123456789abcdef"
    host = "mcp.example.test:8443"
    errors = {
        "path": (
            f'initialize: http request: Post "https://{host}/s/{key}/mcp": dial tcp'
            " 192.0.2.7:8443: connect: connection refused",
            f"initialize https://{host}: connection refused",
        ),
        "query": (
            f"no route for https://{host}?key={key}.",
            f"connect https://{host}: failed",
        ),
        "user": (
            f"(HTTP://person:{key}@{host}/mcp) and sse://{host}/{key}",
            f"connect https://{host}: failed",
        ),
        "escaped": (
            f'{{"url":"https:\\/\\/{host}\\/s\\/{key}"}}',
            f"connect https://{host}: failed",
        ),
        # Where the user part ends is not certain.
        "uncertain": (
            f"https://person:a/{key}@{host}/mcp: http 401",
            f"connect https://{host}: failed",
        ),
        "plain": ("initialize: http 404", f"initialize https://{host}: http 404"),
    }
    _save_servers(user, {name: {"url": f"https://{host}/mcp"} for name in errors})
    result, _ = _read(
        auth_client,
        _status(*(_server(n, False, 0, last_error=e[0]) for n, e in errors.items())),
    )

    shown = {name: row["last_error"] for name, row in result["servers"].items()}
    assert shown == {name: error[1] for name, error in errors.items()}
    assert all(key not in value for value in shown.values())
    assert all(row["healthy"] is False for row in result["servers"].values())


def test_a_long_error_without_an_address_is_shown_as_it_is_at_once():
    error = "a" * 100_000
    began = time.thread_time()
    row = _live_row("docs", {}, {"healthy": False, "last_error": error})
    assert row["last_error"] == error
    assert time.thread_time() - began < 1


@pytest.mark.parametrize(
    "status",
    [
        GatewayClientError("no config for this org", status_code=404),
        # The operator's own registry (no org_enabled) is nobody's status.
        {"enabled": True, "sessions": 0, "tools": 9, "servers": [{"id": "docs"}]},
        {},
        ["not an object"],
    ],
    ids=["refused", "operator-registry", "empty", "not-an-object"],
)
def test_mcp_status_keeps_the_saved_servers_without_a_status_of_the_org(
    auth_client, user, status
):
    _save_servers(user, {"docs": {"url": "https://docs.example/mcp"}})
    result, asked = _read(auth_client, status)
    assert len(asked) == 1
    assert result["enabled"] is True
    assert "reason" not in result
    assert result["servers"] == {"docs": {"id": "docs", "status": "configured"}}
    assert result["tools"] == 0


@pytest.mark.parametrize(
    ("enabled", "config"),
    [
        (False, CONFIG),
        (True, {**CONFIG, "mcp": {"enabled": False}}),
        (True, GatewayClientError("down")),
    ],
    ids=["org-off", "gateway-off", "gateway-down"],
)
def test_mcp_status_asks_no_status_of_a_gateway_that_does_not_run_it(
    auth_client, user, enabled, config
):
    _save_servers(user, {"docs": {"url": "https://docs.example/mcp"}}, enabled=enabled)
    result, asked = _read(auth_client, GatewayClientError("not asked"), config)
    assert asked == []
    assert result["servers"] == {"docs": {"id": "docs", "status": "configured"}}


# A UUID is stored as it is; the gateway's sealed id is longer than the column
# and stored as its sha256.
SHORT_ID = "b0146c19-54ff-4a36-ad4b-12ddae4fb089"
SEALED_ID = "k1_" + "Zm9vYmFy" * 24


def _approval(org, approval_id, **extra):
    now = datetime.now(UTC)
    return AgentccMCPApproval.objects.create(
        approval_id=approval_id,
        organization=org,
        virtual_server_id="vs-1",
        tool="gmail/send_email",
        args_hash="a" * 64,
        requested_at=now,
        expires_at=now + timedelta(minutes=15),
        **extra,
    )


def _outcomes(org, user, call):
    def read(view, **kwargs):
        request = APIRequestFactory().get("/agentcc/mcp/tool-calls/")
        request.organization = org
        force_authenticate(request, user=user)
        response = view.as_view()(request, **kwargs)
        assert response.status_code == 200
        return response.data

    rows = read(MCPToolCallListView)["results"]
    listed = next(row for row in rows if row["id"] == call.pk)
    opened = read(MCPToolCallDetailView, pk=call.pk)["result"]
    assert listed["outcomes"]["approval"] == opened["outcomes"]["approval"]
    return opened["outcomes"]["approval"]


@pytest.mark.parametrize("approval_id", [SHORT_ID, SEALED_ID], ids=["short", "sealed"])
def test_a_held_call_names_its_approval_and_when_it_was_decided(approval_id):
    org, admin = _make_org_and_user("live-held")
    call = _create_call(
        org,
        "evt-held",
        outcome="denied",
        dispatched=False,
        error_code="approval_required",
        approval_id=_approval_reference(approval_id),
    )
    row = _approval(org, approval_id)
    waiting = _outcomes(org, admin, call)
    assert waiting["approval_id"] == approval_id
    assert waiting["status"] == "pending"
    assert waiting["decided_at"] is None

    row.status = AgentccMCPApproval.Status.APPROVED
    row.decided_at = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    row.save()
    decided = _outcomes(org, admin, call)
    assert decided["status"] == "approved"
    assert decided["decided_at"] == "2026-12-24T10:00:00+00:00"


def test_a_call_never_shows_another_organizations_approval():
    org, admin = _make_org_and_user("live-own")
    peer, _ = _make_org_and_user("live-peer")
    _approval(peer, SEALED_ID)
    reference = hashlib.sha256(SEALED_ID.encode()).hexdigest()
    call = _create_call(org, "evt-peer", outcome="denied", approval_id=reference)
    assert _outcomes(org, admin, call) == {"approval_id": reference, "status": None}


def test_an_approval_request_names_the_owner_of_its_key_only_within_the_organization():
    org, admin = _make_org_and_user("live-key")
    _, stranger = _make_org_and_user("live-stranger")
    for key_id, person in (("gw-own", admin), ("gw-stranger", stranger)):
        AgentccAPIKey.objects.create(
            organization=org,
            gateway_key_id=key_id,
            name=key_id,
            owner="build team",
            user=person,
        )

    def record(key_id):
        now = datetime.now(UTC)
        return {
            "approval_id": f"appr-{key_id}",
            "org_id": str(org.pk),
            "virtual_server_id": "vs-1",
            "tool": "gmail/send_email",
            "args_hash": "a" * 64,
            "agent_run_id": "run-1",
            "principal": {"kind": "key", "key_id": key_id},
            "status": "pending",
            "requested_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=15)).isoformat(),
        }

    own, other = summarize(org, [record("gw-own"), record("gw-stranger")])
    assert own["requested_by"] == {
        "key_name": "gw-own",
        "key_owner": admin.name or admin.email,
    }
    assert other["requested_by"] == {
        "key_name": "gw-stranger",
        "key_owner": "build team",
    }


def test_an_approval_request_names_its_mcp_client():
    org, _ = _make_org_and_user("live-client")
    person = User.objects.create_user(
        email="live-client-person@example.com",
        password="test-password-123",
        organization=org,
        name="Sam",
    )
    OrganizationMembership.objects.create(
        organization=org, user=person, level=Level.MEMBER
    )
    names = {
        "cursor": {"client_name": "Cursor"},
        "long": {"client_name": "Cur\u200bsor " + "x" * 200},
        "unnamed": {},
        "old": [],
    }
    for client_id, metadata in names.items():
        AgentccMCPOAuthClient.objects.create(
            client_id=client_id, kind=AgentccMCPOAuthClient.Kind.DCR, metadata=metadata
        )

    def record(client_id):
        now = datetime.now(UTC)
        return {
            "approval_id": f"appr-{client_id}",
            "org_id": str(org.pk),
            "virtual_server_id": "vs-1",
            "tool": "gmail/send_email",
            "args_hash": "a" * 64,
            "agent_run_id": "run-1",
            "principal": {
                "kind": "oauth",
                "user_id": str(person.pk),
                "client_id": client_id,
            },
            "status": "pending",
            "requested_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=15)).isoformat(),
        }

    asked = [*names, "not-registered"]
    rows = summarize(org, [record(client_id) for client_id in asked])
    requesters = dict(zip(asked, (row["requested_by"] for row in rows), strict=True))
    assert requesters["cursor"] == {"user_name": "Sam", "client_name": "Cursor"}
    assert len(requesters["long"]["client_name"]) == NAME_LIMIT
    assert "\u200b" not in requesters["long"]["client_name"]
    for client_id in ("unnamed", "old", "not-registered"):
        assert requesters[client_id] == {"user_name": "Sam"}
