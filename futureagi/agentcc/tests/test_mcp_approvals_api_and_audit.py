"""DB, API, tenancy, audit projection, and task tests for MCP approvals."""

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
from django.db import DatabaseError
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.approval_tasks import reconcile_mcp_approvals
from agentcc.models import AgentccMCPApproval, AgentccOrgConfig, AgentccToolCall
from agentcc.services.approval_store import NO_STORE_CODE
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.services.mcp_approval_audit import (
    expire_audit,
    project_approval,
    reconcile_organization,
)
from agentcc.services.mcp_approval_client import (
    MCPApprovalClient,
    MCPApprovalRefused,
    MCPApprovalsDisabled,
    MCPApprovalsUnavailable,
)
from agentcc.services.mcp_approval_summary import args_fingerprint
from agentcc.views.mcp_approvals import (
    MCPApprovalDecisionView,
    MCPApprovalDetailView,
    MCPApprovalListView,
)
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


def _digest(approval_id: str) -> str:
    return hashlib.sha256(approval_id.encode("utf-8")).hexdigest()


def _record(
    approval_id: str,
    organization: Organization,
    *,
    status: str = "pending",
    args_hash: str = "a" * 64,
    decided_by: str = "",
    decided_at: str | None = None,
    expires_at: str | None = None,
) -> dict[str, object]:
    now = datetime.now(UTC)
    return {
        "approval_id": approval_id,
        "org_id": str(organization.pk),
        "virtual_server_id": "vs-1",
        "tool": "gmail.send_email",
        "args_hash": args_hash,
        "agent_run_id": "run-1",
        "principal": {
            "kind": "key",
            "key_id": "key-1",
            "user_id": "",
            "client_id": "",
        },
        "status": status,
        "requested_at": now.isoformat().replace("+00:00", "Z"),
        "decided_by": decided_by,
        "decided_at": decided_at,
        "expires_at": expires_at
        or (now + timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        "note": "",
    }


def _make_org_and_user(
    slug: str, level: int = Level.ADMIN
) -> tuple[Organization, User]:
    org = Organization.objects.create(name=f"Org {slug}")
    user = User.objects.create_user(
        email=f"{slug}@example.com",
        password="test-password-123",
        organization=org,
    )
    OrganizationMembership.objects.create(organization=org, user=user, level=level)
    return org, user


def test_project_approval_and_expire_audit_lifecycle():
    org, _ = _make_org_and_user("appr-life")
    projected = project_approval(org, _record("appr-expired-1", org, status="pending"))
    assert projected["approval_id"] == "appr-expired-1"
    row = AgentccMCPApproval.objects.get(approval_digest=_digest("appr-expired-1"))
    assert row.organization_id == org.pk
    assert row.status == AgentccMCPApproval.Status.PENDING

    AgentccMCPApproval.objects.filter(pk=row.pk).update(
        expires_at=datetime.now(UTC) - timedelta(minutes=5)
    )
    expired_count = expire_audit()
    assert expired_count >= 1
    row.refresh_from_db()
    assert row.status == AgentccMCPApproval.Status.EXPIRED


def test_reconcile_organization_projects_rows_and_isolates_peers():
    org_a, _ = _make_org_and_user("appr-org-a")
    org_b, _ = _make_org_and_user("appr-org-b")

    rec_a = _record("appr-a-1", org_a)
    rec_b = _record("appr-b-1", org_b)
    project_approval(org_b, rec_b)

    class _StubClient:
        def list(self, organization, cursor=None):
            assert organization.pk == org_a.pk
            return {"approvals": [rec_a], "next_cursor": ""}

    rows = reconcile_organization(org_a, _StubClient())
    ids = {r["approval_id"] for r in rows}
    assert "appr-a-1" in ids
    assert "appr-b-1" not in ids
    assert AgentccMCPApproval.objects.filter(organization=org_a).count() == 1
    assert AgentccMCPApproval.objects.filter(organization=org_b).count() == 1


def test_list_view_validates_status_and_sets_no_store():
    org, user = _make_org_and_user("appr-list")
    other_org, _ = _make_org_and_user("appr-list-other")
    project_approval(other_org, _record("appr-other-1", other_org))

    factory = APIRequestFactory()
    bad_req = factory.get("/agentcc/mcp/approvals/?status=bogus")
    bad_req.organization = org
    force_authenticate(bad_req, user=user)
    bad_resp = MCPApprovalListView.as_view()(bad_req)
    assert bad_resp.status_code == 400
    assert bad_resp["Cache-Control"] == "no-store"

    ok_req = factory.get("/agentcc/mcp/approvals/?status=pending")
    ok_req.organization = org
    force_authenticate(ok_req, user=user)
    with patch.object(
        MCPApprovalClient,
        "list",
        return_value={"approvals": [_record("appr-mine-1", org)], "next_cursor": ""},
    ):
        ok_resp = MCPApprovalListView.as_view()(ok_req)
    assert ok_resp.status_code == 200
    assert ok_resp["Cache-Control"] == "no-store"
    returned_ids = [item["approval_id"] for item in ok_resp.data["result"]]
    assert returned_ids == ["appr-mine-1"]
    assert "appr-other-1" not in returned_ids


def test_list_and_detail_refuse_non_member_and_missing_org():
    org, _ = _make_org_and_user("appr-auth-target")
    _, outsider = _make_org_and_user("appr-auth-outsider")

    factory = APIRequestFactory()
    req = factory.get("/agentcc/mcp/approvals/")
    req.organization = org
    force_authenticate(req, user=outsider)
    resp = MCPApprovalListView.as_view()(req)
    assert resp.status_code == 403

    req_none = factory.get("/agentcc/mcp/approvals/appr-1/")
    req_none.organization = None
    force_authenticate(req_none, user=outsider)
    resp_none = MCPApprovalDetailView.as_view()(req_none, approval_id="appr-1")
    assert resp_none.status_code == 403


@pytest.mark.parametrize("level", [Level.VIEWER, Level.MEMBER])
def test_a_member_reads_arguments_and_results_only_of_their_own_calls(level):
    org, admin = _make_org_and_user("appr-args")
    member = User.objects.create_user(
        email="appr-args-member@example.com",
        password="test-password-123",
        organization=org,
    )
    OrganizationMembership.objects.create(organization=org, user=member, level=level)
    now = datetime.now(UTC)
    records = {}
    for approval_id, caller in (("appr-own", member), ("appr-other", admin)):
        arguments = {"to": f"{approval_id}@example.test"}
        key_id = f"key-{approval_id}"
        records[approval_id] = {
            **_record(
                approval_id,
                org,
                status="used",
                args_hash=args_fingerprint(arguments),
                decided_by=str(admin.pk),
                decided_at=now.isoformat(),
            ),
            "tool": "gmail/send_email",
            "principal": {"kind": "key", "key_id": key_id, "user_id": str(caller.pk)},
        }
        # The held call, then the one the agent made once it was approved.
        for outcome, error_code, result in (
            ("denied", "approval_required", None),
            (
                "success",
                "",
                {"content": [{"type": "text", "text": f"sent for {approval_id}"}]},
            ),
        ):
            AgentccToolCall.objects.create(
                organization=org,
                event_id=f"{approval_id}-{outcome}",
                tool_call_id=f"tc-{approval_id}-{outcome}",
                virtual_server_id="vs-1",
                server_id="gmail",
                upstream_tool="send_email",
                agent_run_id="run-1",
                principal_kind="key",
                api_key_id=key_id,
                user_id=str(caller.pk),
                outcome=outcome,
                error_code=error_code,
                content_mode="full",
                arguments=arguments,
                result=result,
                started_at=now + timedelta(seconds=1),
            )

    def read(view, user, **kwargs):
        request = APIRequestFactory().get("/agentcc/mcp/approvals/")
        request.organization = org
        force_authenticate(request, user=user)
        page = {"approvals": list(records.values()), "next_cursor": ""}
        record = records.get(kwargs.get("approval_id"))
        with (
            patch.object(MCPApprovalClient, "list", return_value=page),
            patch.object(MCPApprovalClient, "get", return_value=record),
        ):
            response = view.as_view()(request, **kwargs)
        assert response.status_code == 200
        return response.data["result"]

    def shown(row):
        call, used = row.get("call"), row.get("used_call")
        return (
            call and [field["value"] for field in call["fields"]],
            used and used["summary"],
            row.get("args_hash"),
        )

    def listed(user):
        rows = read(MCPApprovalListView, user)
        return {row["approval_id"]: shown(row) for row in rows}

    def opened(user):
        return {
            approval_id: shown(
                read(MCPApprovalDetailView, user, approval_id=approval_id)
            )
            for approval_id in records
        }

    hashes = {name: record["args_hash"] for name, record in records.items()}
    own = (['"appr-own@example.test"'], "sent for appr-own", hashes["appr-own"])
    other = (
        ['"appr-other@example.test"'],
        "sent for appr-other",
        hashes["appr-other"],
    )
    hidden = (None, None, None)
    for answers in (listed, opened):
        assert answers(admin) == {"appr-own": own, "appr-other": other}
        assert answers(member) == {"appr-own": own, "appr-other": hidden}

    # Also when the summaries cannot be read: the approvals still come, and
    # another person's still comes without the hash of its arguments.
    with patch("agentcc.views.mcp_approvals.summarize", side_effect=DatabaseError):
        for answers in (listed, opened):
            assert answers(admin) == {
                name: (None, None, value) for name, value in hashes.items()
            }
            assert answers(member) == {
                "appr-own": (None, None, hashes["appr-own"]),
                "appr-other": hidden,
            }


def test_decision_requires_admin_and_projects_denial():
    org, admin = _make_org_and_user("appr-dec-admin", level=Level.ADMIN)
    member = User.objects.create_user(
        email="appr-dec-member@example.com",
        password="test-password-123",
        organization=org,
    )
    OrganizationMembership.objects.create(
        organization=org, user=member, level=Level.MEMBER
    )

    factory = APIRequestFactory()
    member_req = factory.post(
        "/agentcc/mcp/approvals/appr-1/decision/",
        {"decision": "deny", "note": "nope"},
        format="json",
    )
    member_req.organization = org
    force_authenticate(member_req, user=member)
    member_resp = MCPApprovalDecisionView.as_view()(member_req, approval_id="appr-1")
    assert member_resp.status_code == 403

    decided_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    decided_rec = _record(
        "appr-1",
        org,
        status="denied",
        decided_by=str(admin.pk),
        decided_at=decided_at,
    )
    admin_req = factory.post(
        "/agentcc/mcp/approvals/appr-1/decision/",
        {"decision": "deny", "note": "operator denied"},
        format="json",
    )
    admin_req.organization = org
    force_authenticate(admin_req, user=admin)
    with patch.object(MCPApprovalClient, "decide", return_value=decided_rec):
        admin_resp = MCPApprovalDecisionView.as_view()(admin_req, approval_id="appr-1")
    assert admin_resp.status_code == 200
    assert admin_resp.data["result"]["status"] == "denied"
    row = AgentccMCPApproval.objects.get(approval_digest=_digest("appr-1"))
    assert row.status == AgentccMCPApproval.Status.DENIED
    assert row.decided_by_id == admin.pk


def test_decision_maps_gateway_refusal_and_missing_to_409_and_404():
    org, admin = _make_org_and_user("appr-err")
    factory = APIRequestFactory()

    req_404 = factory.post(
        "/agentcc/mcp/approvals/missing/decision/",
        {"decision": "deny"},
        format="json",
    )
    req_404.organization = org
    force_authenticate(req_404, user=admin)
    with patch.object(
        MCPApprovalClient,
        "decide",
        side_effect=GatewayClientError("not found", status_code=404),
    ):
        resp_404 = MCPApprovalDecisionView.as_view()(req_404, approval_id="missing")
    assert resp_404.status_code == 404

    req_409 = factory.post(
        "/agentcc/mcp/approvals/stale/decision/",
        {"decision": "deny"},
        format="json",
    )
    req_409.organization = org
    force_authenticate(req_409, user=admin)
    with patch.object(
        MCPApprovalClient,
        "decide",
        side_effect=MCPApprovalRefused("approval_args_stale"),
    ):
        resp_409 = MCPApprovalDecisionView.as_view()(req_409, approval_id="stale")
    assert resp_409.status_code == 409


def test_reconcile_task_handles_disabled_gateway_cleanly():
    org, _ = _make_org_and_user("appr-task")
    AgentccOrgConfig.objects.create(
        organization=org,
        version=1,
        is_active=True,
    )
    project_approval(org, _record("appr-task-1", org, status="pending"))
    AgentccMCPApproval.objects.filter(approval_digest=_digest("appr-task-1")).update(
        expires_at=datetime.now(UTC) - timedelta(minutes=5)
    )

    with patch.object(
        MCPApprovalClient,
        "list",
        side_effect=MCPApprovalsDisabled(),
    ):
        result = reconcile_mcp_approvals()

    assert result["enabled"] is False
    assert result["reason"] == "gateway_mcp_disabled"
    row = AgentccMCPApproval.objects.get(approval_digest=_digest("appr-task-1"))
    assert row.status == AgentccMCPApproval.Status.EXPIRED


def test_reconcile_task_skips_cleanly_when_gateway_has_no_approval_store():
    org1, _ = _make_org_and_user("appr-no-store-1")
    org2, _ = _make_org_and_user("appr-no-store-2")
    for org in (org1, org2):
        AgentccOrgConfig.objects.create(
            organization=org,
            version=1,
            is_active=True,
        )
    project_approval(org1, _record("appr-no-store-row", org1, status="pending"))
    AgentccMCPApproval.objects.filter(
        approval_digest=_digest("appr-no-store-row")
    ).update(expires_at=datetime.now(UTC) - timedelta(minutes=5))

    with (
        patch.object(
            MCPApprovalClient,
            "list",
            side_effect=MCPApprovalsUnavailable(),
        ) as mock_list,
        patch(
            "agentcc.approval_tasks.approval_store",
            return_value=False,
        ) as mock_store,
    ):
        result = reconcile_mcp_approvals()

    assert result == {
        "enabled": False,
        "reason": NO_STORE_CODE,
        "organizations": 0,
        "skipped": 2,
    }
    assert mock_list.call_count == 1
    assert mock_store.call_count == 1
    row = AgentccMCPApproval.objects.get(approval_digest=_digest("appr-no-store-row"))
    assert row.status == AgentccMCPApproval.Status.EXPIRED


@pytest.mark.parametrize("store_state", [True, None])
def test_reconcile_task_still_fails_when_approval_store_is_configured_or_unknown(
    store_state,
):
    org1, _ = _make_org_and_user(f"appr-outage-1-{store_state}")
    org2, _ = _make_org_and_user(f"appr-outage-2-{store_state}")
    for org in (org1, org2):
        AgentccOrgConfig.objects.create(
            organization=org,
            version=1,
            is_active=True,
        )

    with (
        patch.object(
            MCPApprovalClient,
            "list",
            side_effect=MCPApprovalsUnavailable(),
        ) as mock_list,
        patch(
            "agentcc.approval_tasks.approval_store",
            return_value=store_state,
        ) as mock_store,
    ):
        with pytest.raises(
            RuntimeError,
            match="Approval audit reconciliation failed for 2 organizations",
        ):
            reconcile_mcp_approvals()

    assert mock_list.call_count == 2
    assert mock_store.call_count == 1


def test_gateway_client_request_preserves_plain_error_code_for_409_and_503():
    org, admin = _make_org_and_user("appr-plain-code")
    gw = GatewayClient("http://gateway.test", admin_token="tok")
    client = MCPApprovalClient(client=gw)

    def _resp(status: int, code: str) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": code},
            request=httpx.Request("POST", "http://gateway.test/-/mcp/approvals"),
        )

    with patch.object(
        httpx.Client, "request", return_value=_resp(409, "approval_args_stale")
    ):
        with pytest.raises(MCPApprovalRefused) as exc_stale:
            client.decide(org, "appr-1", "approve", admin, args_hash="a" * 64)
    assert exc_stale.value.reason == "approval_args_stale"

    with patch.object(
        httpx.Client, "request", return_value=_resp(409, "approval_not_pending")
    ):
        with pytest.raises(GatewayClientError) as exc_not_pending:
            client.decide(org, "appr-1", "deny", admin)
    assert exc_not_pending.value.status_code == 409

    with patch.object(
        httpx.Client, "request", return_value=_resp(503, "approval_unavailable")
    ):
        with pytest.raises(MCPApprovalsUnavailable):
            client.list(org)

    # Also verify end-to-end view mapping produces 409/503 (never AttributeError -> 500)
    factory = APIRequestFactory()
    deny_req = factory.post(
        "/agentcc/mcp/approvals/appr-1/decision/",
        {"decision": "deny"},
        format="json",
    )
    deny_req.organization = org
    force_authenticate(deny_req, user=admin)
    with (
        patch(
            "agentcc.services.mcp_approval_client.get_gateway_client", return_value=gw
        ),
        patch.object(
            httpx.Client, "request", return_value=_resp(409, "approval_not_pending")
        ),
    ):
        deny_resp = MCPApprovalDecisionView.as_view()(deny_req, approval_id="appr-1")
    assert deny_resp.status_code == 409

    list_req = factory.get("/agentcc/mcp/approvals/?status=pending")
    list_req.organization = org
    force_authenticate(list_req, user=admin)
    with (
        patch(
            "agentcc.services.mcp_approval_client.get_gateway_client", return_value=gw
        ),
        patch.object(
            httpx.Client, "request", return_value=_resp(503, "approval_unavailable")
        ),
    ):
        list_resp = MCPApprovalListView.as_view()(list_req)
    assert list_resp.status_code == 503
