"""DB, API, tenancy, audit, and error-boundary tests for MCP run guard."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccToolCall
from agentcc.views.mcp_run_guard import (
    MCPRunGuardView,
    MCPRunResumeView,
    MCPRunStopView,
)
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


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


def _seed_run(
    org: Organization,
    event_id: str,
    *,
    run_id: str = "run-guard-1",
    budget_scope: str = "",
) -> AgentccToolCall:
    return AgentccToolCall.objects.create(
        organization=org,
        event_id=event_id,
        tool_call_id=f"tc-{event_id}",
        request_id=f"req-{event_id}",
        agent_run_id=run_id,
        budget_scope=budget_scope,
        server_id="srv-1",
        tool="search",
        upstream_tool="search",
        outcome="success",
        started_at=datetime.now(UTC),
    )


def _state(
    org: Organization, run_id: str, *, stopped: bool = False, stop_reason: str = ""
):
    return {
        "org_id": str(org.pk),
        "run_id": run_id,
        "stopped": stopped,
        "stop_reason": stop_reason,
        "calls": 3,
        "max_calls": 10,
        "on_breach": "stop",
        "paused": False,
    }


def test_run_guard_read_stop_resume_and_audit():
    org, admin = _make_org_and_user("rg-main", level=Level.ADMIN)
    _seed_run(org, "evt-rg-1", run_id="run-1")

    client = MagicMock()
    client.get_run_guard.return_value = _state(org, "run-1")
    client.stop_run.return_value = _state(
        org, "run-1", stopped=True, stop_reason="operator_halt"
    )
    client.resume_run.return_value = _state(org, "run-1", stopped=False)

    factory = APIRequestFactory()
    with patch("agentcc.views.mcp_run_guard.get_gateway_client", return_value=client):
        get_req = factory.get("/agentcc/mcp/runs/run-1/guard/")
        setattr(get_req, "organization", org)
        force_authenticate(get_req, user=admin)
        get_resp = MCPRunGuardView.as_view()(get_req, run_id="run-1")
        assert get_resp.status_code == 200
        assert get_resp["Cache-Control"] == "no-store"
        assert get_resp.data["calls"] == 3

        stop_req = factory.post(
            "/agentcc/mcp/runs/run-1/stop/",
            {"reason": "operator_halt"},
            format="json",
        )
        setattr(stop_req, "organization", org)
        force_authenticate(stop_req, user=admin)
        stop_resp = MCPRunStopView.as_view()(stop_req, run_id="run-1")
        assert stop_resp.status_code == 200
        assert stop_resp.data["stopped"] is True
        assert stop_resp["Cache-Control"] == "no-store"

        res_req = factory.post("/agentcc/mcp/runs/run-1/resume/", {}, format="json")
        setattr(res_req, "organization", org)
        force_authenticate(res_req, user=admin)
        res_resp = MCPRunResumeView.as_view()(res_req, run_id="run-1")
        assert res_resp.status_code == 200
        assert res_resp.data["stopped"] is False

    actions = set(
        AuditLog.objects.filter(organization=org).values_list("action", flat=True)
    )
    assert {"mcp_run_stop", "mcp_run_resume"}.issubset(actions)


def test_run_guard_enforces_admin_role_and_cross_org_isolation():
    org_a, admin_a = _make_org_and_user("rg-iso-a", level=Level.ADMIN)
    org_b, _ = _make_org_and_user("rg-iso-b", level=Level.ADMIN)
    member_a = User.objects.create_user(
        email="rg-member-a@example.com",
        password="test-password-123",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        organization=org_a, user=member_a, level=Level.MEMBER
    )

    _seed_run(org_a, "evt-iso-a", run_id="run-a")
    _seed_run(org_b, "evt-iso-b", run_id="run-b")

    factory = APIRequestFactory()

    # Non-admin member refused 403
    mem_req = factory.get("/agentcc/mcp/runs/run-a/guard/")
    setattr(mem_req, "organization", org_a)
    force_authenticate(mem_req, user=member_a)
    assert MCPRunGuardView.as_view()(mem_req, run_id="run-a").status_code == 403

    # Cross-org run returns 404
    cross_req = factory.get("/agentcc/mcp/runs/run-b/guard/")
    setattr(cross_req, "organization", org_a)
    force_authenticate(cross_req, user=admin_a)
    assert MCPRunGuardView.as_view()(cross_req, run_id="run-b").status_code == 404


def test_run_guard_ambiguous_scope_invalid_body_and_error_mapping():
    org, admin = _make_org_and_user("rg-edge", level=Level.ADMIN)
    _seed_run(org, "evt-amb-1", run_id="run-amb", budget_scope="scope-1")
    _seed_run(org, "evt-amb-2", run_id="run-amb", budget_scope="scope-2")
    _seed_run(org, "evt-one", run_id="run-one")

    factory = APIRequestFactory()

    # Ambiguous budget scopes -> 409
    amb_req = factory.get("/agentcc/mcp/runs/run-amb/guard/")
    setattr(amb_req, "organization", org)
    force_authenticate(amb_req, user=admin)
    assert MCPRunGuardView.as_view()(amb_req, run_id="run-amb").status_code == 409

    # Duplicate JSON keys in stop body -> 400
    dup_req = factory.post(
        "/agentcc/mcp/runs/run-one/stop/",
        data='{"reason":"a","reason":"b"}',
        content_type="application/json",
    )
    setattr(dup_req, "organization", org)
    force_authenticate(dup_req, user=admin)
    assert MCPRunStopView.as_view()(dup_req, run_id="run-one").status_code == 400

    # Gateway unreachable -> 502
    bad_client = MagicMock()
    bad_client.get_run_guard.side_effect = RuntimeError("gateway down")
    with patch(
        "agentcc.views.mcp_run_guard.get_gateway_client", return_value=bad_client
    ):
        err_req = factory.get("/agentcc/mcp/runs/run-one/guard/")
        setattr(err_req, "organization", org)
        force_authenticate(err_req, user=admin)
        assert MCPRunGuardView.as_view()(err_req, run_id="run-one").status_code == 502

    # Audit DB failure on stop -> 503
    ok_client = MagicMock()
    ok_client.stop_run.return_value = _state(org, "run-one", stopped=True)
    with (
        patch("agentcc.views.mcp_run_guard.get_gateway_client", return_value=ok_client),
        patch.object(
            AuditLog.no_workspace_objects, "create", side_effect=DatabaseError("db err")
        ),
    ):
        db_req = factory.post("/agentcc/mcp/runs/run-one/stop/", {}, format="json")
        setattr(db_req, "organization", org)
        force_authenticate(db_req, user=admin)
        assert MCPRunStopView.as_view()(db_req, run_id="run-one").status_code == 503
