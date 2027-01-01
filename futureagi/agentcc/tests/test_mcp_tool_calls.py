"""DB, API, tenancy, pagination, CSV formula escaping, stats, and gateway-admin tests."""

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccOrgConfig, AgentccToolCall
from agentcc.services import mcp_tool_call_export, mcp_tool_stats
from agentcc.services.gateway_admin import mcp as gateway_mcp
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_tool_call_outcomes import outcomes
from agentcc.views.mcp_tool_calls import (
    MCPToolCallDetailView,
    MCPToolCallExportView,
    MCPToolCallListView,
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


def _create_call(
    org: Organization,
    event_id: str,
    *,
    tool: str = "gmail.search",
    upstream_tool: str = "search",
    server_id: str = "srv-1",
    agent_run_id: str = "run-1",
    outcome: str = "success",
    dispatched: bool = True,
    latency_ms: int = 42,
    billing_mode: str = "byok",
    content_mode: str = "metadata",
    arguments: dict[str, object] | None = None,
    result: dict[str, object] | None = None,
    error_class: str = "",
    error_code: str = "",
    approval_id: str = "",
    started_at: datetime | None = None,
) -> AgentccToolCall:
    return AgentccToolCall.objects.create(
        organization=org,
        event_id=event_id,
        tool_call_id=f"tc-{event_id}",
        request_id=f"req-{event_id}",
        agent_run_id=agent_run_id,
        server_id=server_id,
        tool=tool,
        upstream_tool=upstream_tool,
        outcome=outcome,
        dispatched=dispatched,
        latency_ms=latency_ms,
        billing_mode=billing_mode,
        content_mode=content_mode,
        arguments=arguments,
        result=result,
        error_class=error_class,
        error_code=error_code,
        approval_id=approval_id,
        started_at=started_at or datetime.now(UTC),
    )


def test_list_and_detail_enforce_tenancy_and_bounded_pagination():
    org_a, user_a = _make_org_and_user("tc-org-a")
    org_b, user_b = _make_org_and_user("tc-org-b")

    call_a = _create_call(org_a, "evt-a-1", tool="tool-a", latency_ms=50)
    call_b = _create_call(org_b, "evt-b-1", tool="tool-b", latency_ms=50)

    factory = APIRequestFactory()

    # Org A sees only Org A rows, never Org B rows
    req = factory.get("/agentcc/mcp/tool-calls/?limit=999")
    req.organization = org_a
    force_authenticate(req, user=user_a)
    resp = MCPToolCallListView.as_view()(req)
    assert resp.status_code == 200
    returned_ids = [item["id"] for item in resp.data["results"]]
    assert call_a.pk in returned_ids
    assert call_b.pk not in returned_ids

    # Non-member cannot read org A tool calls
    outsider_req = factory.get("/agentcc/mcp/tool-calls/")
    outsider_req.organization = org_a
    force_authenticate(outsider_req, user=user_b)
    assert MCPToolCallListView.as_view()(outsider_req).status_code == 403

    # Missing org returns empty list (never leaks or queries IS NULL)
    none_req = factory.get("/agentcc/mcp/tool-calls/")
    none_req.organization = None
    force_authenticate(none_req, user=user_a)
    none_resp = MCPToolCallListView.as_view()(none_req)
    assert none_resp.status_code == 200
    assert none_resp.data["results"] == []

    # Cross-org detail returns 404
    cross_detail = factory.get(f"/agentcc/mcp/tool-calls/{call_b.pk}/")
    cross_detail.organization = org_a
    force_authenticate(cross_detail, user=user_a)
    assert (
        MCPToolCallDetailView.as_view()(cross_detail, pk=call_b.pk).status_code == 404
    )

    # Pagination caps limit at max_page_size=100
    base_time = datetime.now(UTC)
    for i in range(105):
        _create_call(
            org_a,
            f"evt-page-{i}",
            started_at=base_time - timedelta(seconds=i + 1),
        )
    capped_req = factory.get("/agentcc/mcp/tool-calls/?limit=500")
    capped_req.organization = org_a
    force_authenticate(capped_req, user=user_a)
    capped_resp = MCPToolCallListView.as_view()(capped_req)
    assert capped_resp.status_code == 200
    assert len(capped_resp.data["results"]) == 100
    assert capped_resp.data["next"] is not None


def test_list_takes_the_scope_analytics_counts_calls_by():
    org, user = _make_org_and_user("tc-scope")
    personal = _create_call(org, "evt-personal")
    shared = _create_call(org, "evt-shared")
    AgentccToolCall.objects.filter(pk=personal.pk).update(credential_source="user")
    AgentccToolCall.objects.filter(pk=shared.pk).update(credential_source="shared")
    # No credential recorded: the server's own configured scope decides.
    by_server = _create_call(org, "evt-by-server", server_id="notes")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        mcp={"servers": {"notes": {"credential_scope": "personal"}}},
    )

    factory = APIRequestFactory()

    def listed(query, organization=org):
        request = factory.get(f"/agentcc/mcp/tool-calls/{query}")
        request.organization = organization
        force_authenticate(request, user=user)
        response = MCPToolCallListView.as_view()(request)
        if response.status_code != 200:
            return response.status_code
        return {row["id"] for row in response.data["results"]}

    assert listed("?scope=personal") == {personal.pk, by_server.pk}
    assert listed("?scope=workspace") == {shared.pk}
    assert listed("?scope=all") == {personal.pk, shared.pk, by_server.pk}
    assert listed("?scope=team") == 400
    assert listed("?scope=personal", organization=None) == set()


def test_list_filters_and_detail_withholds_refused_arguments():
    org, user = _make_org_and_user("tc-filter")
    refused = _create_call(
        org,
        "evt-refused",
        outcome="denied",
        dispatched=False,
        billing_mode="managed",
        content_mode="full",
        arguments={"secret": "should-never-appear"},
        error_class="budget",
        error_code="budget_exceeded",
        approval_id="",
    )
    held = _create_call(
        org,
        "evt-held",
        outcome="denied",
        dispatched=False,
        billing_mode="managed",
        approval_id="appr-ref-1",
    )
    ok_call = _create_call(
        org,
        "evt-ok",
        outcome="success",
        billing_mode="byok",
        latency_ms=120,
    )

    factory = APIRequestFactory()
    bad_req = factory.get("/agentcc/mcp/tool-calls/?billing_mode=invalid")
    bad_req.organization = org
    force_authenticate(bad_req, user=user)
    assert MCPToolCallListView.as_view()(bad_req).status_code == 400

    bad_lat = factory.get("/agentcc/mcp/tool-calls/?min_latency_ms=notanint")
    bad_lat.organization = org
    force_authenticate(bad_lat, user=user)
    assert MCPToolCallListView.as_view()(bad_lat).status_code == 400

    filt_req = factory.get(
        "/agentcc/mcp/tool-calls/?billing_mode=byok&min_latency_ms=100"
    )
    filt_req.organization = org
    force_authenticate(filt_req, user=user)
    filt_resp = MCPToolCallListView.as_view()(filt_req)
    assert filt_resp.status_code == 200
    assert [row["id"] for row in filt_resp.data["results"]] == [ok_call.pk]

    # Detail on refused call must withhold raw arguments
    det_req = factory.get(f"/agentcc/mcp/tool-calls/{refused.pk}/")
    det_req.organization = org
    force_authenticate(det_req, user=user)
    det_resp = MCPToolCallDetailView.as_view()(det_req, pk=refused.pk)
    assert det_resp.status_code == 200
    assert "should-never-appear" not in json.dumps(det_resp.data, default=str)
    assert det_resp.data["result"]["outcomes"]["limits"]["stopped_by"] == "budget"

    held_req = factory.get(f"/agentcc/mcp/tool-calls/{held.pk}/")
    held_req.organization = org
    force_authenticate(held_req, user=user)
    held_resp = MCPToolCallDetailView.as_view()(held_req, pk=held.pk)
    assert held_resp.status_code == 200
    assert held_resp.data["result"]["outcomes"]["approval"] == {
        "approval_id": "appr-ref-1",
        "status": None,
    }


def test_csv_export_escapes_formula_injection_and_ndjson_excludes_content():
    org, user = _make_org_and_user("tc-export")
    other_org, _ = _make_org_and_user("tc-export-other")
    _create_call(other_org, "evt-other-exp", tool="other-tool")

    formula_tools = [
        "=sum",
        "+1",
        "-2",
        "@user",
    ]
    for idx, payload in enumerate(formula_tools):
        _create_call(
            org,
            f"evt-csv-{idx}",
            tool=payload,
            content_mode="full",
            arguments={"secret_arg": "never-exported"},
            result={"secret_res": "never-exported"},
        )

    # Also verify _cell directly for tab/CR starts
    for raw in ("=1+1", "+2", "-3", "@SUM(1)", "\t=1", "\r+1"):
        assert mcp_tool_call_export._cell(raw) == "'" + raw
    assert mcp_tool_call_export._cell("safe_tool") == "safe_tool"

    factory = APIRequestFactory()
    csv_req = factory.get("/agentcc/mcp/tool-calls/export/?export_format=csv")
    csv_req.organization = org
    force_authenticate(csv_req, user=user)
    with patch(
        "agentcc.services.mcp_tool_call_export.audit.log_audit", return_value=object()
    ):
        csv_resp = MCPToolCallExportView.as_view()(csv_req)
    assert csv_resp.status_code == 200
    assert 'filename="mcp-tool-calls.csv"' in csv_resp["Content-Disposition"]
    body = b"".join(csv_resp.streaming_content).decode("utf-8")
    assert "never-exported" not in body
    assert "other-tool" not in body
    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == len(formula_tools)
    exported_tools = {row["tool"] for row in rows}
    assert "'-2" in exported_tools
    for payload in formula_tools:
        assert payload not in exported_tools

    # NDJSON export respects max_rows and excludes arguments/result
    nd_req = factory.get(
        "/agentcc/mcp/tool-calls/export/?export_format=json&max_rows=2"
    )
    nd_req.organization = org
    force_authenticate(nd_req, user=user)
    with patch(
        "agentcc.services.mcp_tool_call_export.audit.log_audit", return_value=object()
    ):
        nd_resp = MCPToolCallExportView.as_view()(nd_req)
    assert nd_resp.status_code == 200
    assert 'filename="mcp-tool-calls.ndjson"' in nd_resp["Content-Disposition"]
    lines = [
        json.loads(line)
        for line in b"".join(nd_resp.streaming_content).decode("utf-8").splitlines()
        if line
    ]
    assert len(lines) == 2
    assert "arguments" not in lines[0]
    assert "result" not in lines[0]


def test_export_error_boundaries_empty_audit_failure_and_missing_org():
    org, user = _make_org_and_user("tc-exp-err")
    factory = APIRequestFactory()

    # Empty result -> 400 export_empty
    empty_req = factory.get("/agentcc/mcp/tool-calls/export/")
    empty_req.organization = org
    force_authenticate(empty_req, user=user)
    empty_resp = MCPToolCallExportView.as_view()(empty_req)
    assert empty_resp.status_code == 400

    # Missing org -> 400
    no_org_req = factory.get("/agentcc/mcp/tool-calls/export/")
    no_org_req.organization = None
    force_authenticate(no_org_req, user=user)
    assert MCPToolCallExportView.as_view()(no_org_req).status_code == 400

    # Audit unavailable -> 503
    _create_call(org, "evt-exp-audit")
    audit_req = factory.get("/agentcc/mcp/tool-calls/export/")
    audit_req.organization = org
    force_authenticate(audit_req, user=user)
    with patch(
        "agentcc.services.mcp_tool_call_export.audit.log_audit", return_value=None
    ):
        audit_resp = MCPToolCallExportView.as_view()(audit_req)
    assert audit_resp.status_code == 503


def test_tool_stats_and_outcomes_and_gateway_admin_mcp():
    org, _ = _make_org_and_user("tc-stats")
    _create_call(
        org,
        "evt-s1",
        server_id="srv-1",
        upstream_tool="read",
        outcome="success",
        latency_ms=100,
    )
    _create_call(
        org,
        "evt-s2",
        server_id="srv-1",
        upstream_tool="read",
        outcome="error",
        latency_ms=200,
    )
    denied = _create_call(
        org,
        "evt-s3",
        server_id="srv-1",
        upstream_tool="read",
        outcome="denied",
        dispatched=False,
        latency_ms=1,
        error_code="tool_call_depth_exceeded",
    )

    enriched = mcp_tool_stats.with_tool_stats(
        org, [{"server_id": "srv-1", "upstream_name": "read"}]
    )
    entry = enriched[0]["stats"]
    assert entry["call_count"] == 3
    assert entry["error_count"] == 1
    assert entry["denied_count"] == 1
    assert entry["avg_latency_ms"] == 150.0

    out = outcomes(denied, {})
    assert out["limits"]["stopped_by"] == "depth"
    assert out["attempts"] == [
        {"step": "gateway", "result": "denied", "code": "tool_call_depth_exceeded"}
    ]

    with patch.object(
        gateway_mcp,
        "_call",
        return_value={"org_enabled": True, "servers": [{"id": "srv-1"}]},
    ):
        status = gateway_mcp.get_status(str(org.pk))
    assert gateway_mcp.is_org_scoped_status(status) is True
    assert status["servers"] == [{"id": "srv-1"}]

    with (
        patch.object(gateway_mcp, "_call", return_value="not-a-dict"),
        pytest.raises(GatewayClientError),
    ):
        gateway_mcp.get_status(str(org.pk))
