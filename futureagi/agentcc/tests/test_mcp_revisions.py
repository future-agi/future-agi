"""DB, service, gateway-admin, API, and tenancy tests for MCP tool revisions."""

from datetime import UTC, datetime
from unittest.mock import patch

import httpx
import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccMCPToolRevision, AgentccOrgConfig
from agentcc.services import mcp_revisions
from agentcc.services.gateway_admin import mcp_revisions as gateway_revisions
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.services.org_config_writer import activate_config_version
from agentcc.views.mcp_revisions import (
    MCPRevisionApproveBaselineView,
    MCPRevisionApproveView,
    MCPRevisionListView,
    MCPRevisionRejectView,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import workspace_context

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


def _revision_record(
    org: Organization,
    *,
    server_id: str = "srv-1",
    tool: str = "search",
    revision: str = "1" * 64,
    previous_revision: str = "",
) -> dict[str, object]:
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return {
        "org_id": str(org.pk),
        "server_id": server_id,
        "tool": tool,
        "revision": revision,
        "previous_revision": previous_revision,
        "definition": {"name": tool, "description": "Search items"},
        "diff": [{"field": "description", "before": "Old", "after": "Search items"}],
        "first_seen_at": now,
        "reason": "changed" if previous_revision else "new",
    }


def _seed_mcp_config(
    org: Organization,
    *,
    server_id: str = "srv-1",
    mode: str = "quarantine",
    auto_baseline: bool = True,
    pins: dict[str, str] | None = None,
) -> AgentccOrgConfig:
    mcp: dict[str, object] = {
        "enabled": True,
        "servers": {server_id: {"url": "https://mcp.example.com"}},
        "pinning": {
            "mode": mode,
            "auto_baseline": auto_baseline,
            "pins": pins or {},
        },
    }
    return AgentccOrgConfig.objects.create(
        organization=org,
        version=1,
        is_active=True,
        mcp=mcp,
    )


def test_gateway_admin_list_revisions_validates_contract_and_org():
    org_a, _ = _make_org_and_user("rev-ga-a")
    org_b, _ = _make_org_and_user("rev-ga-b")
    valid = _revision_record(org_a)

    with patch.object(gateway_revisions, "_call", return_value={"revisions": [valid]}):
        rows = gateway_revisions.list_revisions(str(org_a.pk))
    assert len(rows) == 1
    assert rows[0]["tool"] == "search"

    # Cross-org payload from gateway must be refused
    wrong_org = _revision_record(org_b)
    with (
        patch.object(
            gateway_revisions, "_call", return_value={"revisions": [wrong_org]}
        ),
        pytest.raises(GatewayClientError, match="another org"),
    ):
        gateway_revisions.list_revisions(str(org_a.pk))

    # Non-list payload must be refused
    with (
        patch.object(gateway_revisions, "_call", return_value={"revisions": "bad"}),
        pytest.raises(GatewayClientError, match="no revisions list"),
    ):
        gateway_revisions.list_revisions(str(org_a.pk))


def test_gateway_admin_list_tools_normalizes_v1_and_legacy():
    with patch.object(
        gateway_revisions,
        "_call",
        return_value={
            "tools": [
                {"server_id": "srv-1", "upstream_name": "read", "revision": "a" * 64}
            ]
        },
    ):
        v1 = gateway_revisions.list_tools("org-1")
    assert v1[0]["server_id"] == "srv-1"

    with patch.object(
        gateway_revisions,
        "_call",
        return_value=[{"server": "srv-legacy", "upstream_name": "write"}],
    ):
        legacy = gateway_revisions.list_tools("org-1")
    assert legacy[0]["server_id"] == "srv-legacy"


def test_pull_records_pending_supersedes_vanished_and_auto_baselines():
    org, _ = _make_org_and_user("rev-pull")
    _seed_mcp_config(org, pins={"srv-1/existing": "0" * 64})
    stale = AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="old_tool",
        revision="9" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )

    rec = _revision_record(org, server_id="srv-1", tool="search", revision="2" * 64)
    with patch.object(gateway_revisions, "list_revisions", return_value=[rec]):
        summary = mcp_revisions.pull(org, baseline=False)

    assert summary["reported"] == 1
    assert summary["superseded"] == 1
    stale.refresh_from_db()
    assert stale.status == AgentccMCPToolRevision.Status.SUPERSEDED
    created = AgentccMCPToolRevision.objects.get(
        organization=org, server_id="srv-1", tool="search", revision="2" * 64
    )
    assert created.status == AgentccMCPToolRevision.Status.PENDING


def test_approve_pins_revision_in_new_config_version_and_blocks_reapproval():
    org, admin = _make_org_and_user("rev-approve")
    _seed_mcp_config(org)
    rev_a = AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="search",
        revision="a" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )
    rev_older = AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="search",
        revision="b" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )

    with (
        patch("agentcc.services.config_push.validate_org_config"),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        out = mcp_revisions.approve(org, rev_a.pk, admin)

    assert out["status"] == AgentccMCPToolRevision.Status.APPROVED
    assert out["version"] == 2
    assert out["gateway_synced"] is True
    rev_a.refresh_from_db()
    rev_older.refresh_from_db()
    assert rev_a.status == AgentccMCPToolRevision.Status.APPROVED
    assert rev_older.status == AgentccMCPToolRevision.Status.SUPERSEDED
    active = AgentccOrgConfig.objects.get(organization=org, is_active=True)
    assert active.version == 2
    assert mcp_revisions.pins_of(active.mcp)["srv-1/search"] == "a" * 64

    with pytest.raises(mcp_revisions.RevisionConflict):
        mcp_revisions.approve(org, rev_a.pk, admin)


def test_reject_and_approve_baseline_lifecycle():
    org, admin = _make_org_and_user("rev-reject")
    _seed_mcp_config(org)
    rev_1 = AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="t1",
        revision="c" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )
    rev_2 = AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="t2",
        revision="d" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )

    rejected = mcp_revisions.reject(org, rev_1.pk, admin)
    assert rejected["status"] == AgentccMCPToolRevision.Status.REJECTED
    with pytest.raises(mcp_revisions.RevisionConflict):
        mcp_revisions.reject(org, rev_1.pk, admin)

    with (
        patch("agentcc.services.config_push.validate_org_config"),
        patch("agentcc.services.config_push.push_org_config", return_value=False),
    ):
        baseline_out = mcp_revisions.approve_baseline(org, "srv-1", admin)

    assert baseline_out["server_id"] == "srv-1"
    assert len(baseline_out["approved"]) == 1
    assert baseline_out["approved"][0]["id"] == rev_2.pk
    assert baseline_out["gateway_synced"] is False


REV_A, REV_B = "a" * 64, "b" * 64


def _tick(org, *records):
    """One pull while the gateway holds ``records``."""
    with patch.object(gateway_revisions, "list_revisions", return_value=list(records)):
        return mcp_revisions.pull(org)


def _approve(org, row, admin, *, synced=True):
    with patch("agentcc.services.config_push.push_org_config", return_value=synced):
        return mcp_revisions.approve(org, row.pk, admin)


def _row(org, revision):
    return AgentccMCPToolRevision.objects.get(organization=org, revision=revision)


def _pinned(org):
    active = AgentccOrgConfig.objects.get(organization=org, is_active=True)
    return mcp_revisions.pins_of(active.mcp).get("srv-1/search")


def test_a_held_tool_that_was_not_listed_for_one_tick_can_be_accepted():
    org, admin = _make_org_and_user("rev-back")
    _seed_mcp_config(org, pins={"srv-1/search": "0" * 64})
    _tick(org, _revision_record(org, revision=REV_A, previous_revision="0" * 64))
    _tick(org)
    assert _row(org, REV_A).status == "superseded"

    _tick(org, _revision_record(org, revision=REV_A, previous_revision="0" * 64))
    assert _row(org, REV_A).status == "pending"
    assert _approve(org, _row(org, REV_A), admin)["status"] == "approved"
    assert _pinned(org) == REV_A


def test_a_tool_that_goes_back_to_an_earlier_revision_can_be_accepted_again():
    org, admin = _make_org_and_user("rev-return")
    _seed_mcp_config(org, pins={"srv-1/search": "0" * 64})
    for revision in (REV_A, REV_B):
        _tick(org, _revision_record(org, revision=revision))
        _approve(org, _row(org, revision), admin)
    row = _row(org, REV_A)
    assert (row.status, row.decided_by) == ("superseded", admin)

    record = _revision_record(org, revision=REV_A, previous_revision=REV_B)
    record["definition"] = {"name": "search", "description": "Back again"}
    record["diff"] = [{"field": "description", "before": "B", "after": "Back again"}]
    _tick(org, record)
    row = _row(org, REV_A)
    assert row.status == "pending"
    assert (row.decided_by, row.decided_at) == (None, None)
    assert row.previous_revision == REV_B
    assert (row.definition, row.diff) == (record["definition"], record["diff"])

    _approve(org, row, admin)
    assert _pinned(org) == REV_A
    assert _row(org, REV_B).status == "superseded"


def test_an_accepted_revision_can_be_accepted_again_after_a_config_restore():
    org, admin = _make_org_and_user("rev-restore")
    first = _seed_mcp_config(org, pins={"srv-1/search": REV_A})
    held = _revision_record(org, revision=REV_B, previous_revision=REV_A)
    _tick(org, held)
    _approve(org, _row(org, REV_B), admin)
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        activate_config_version(first)
    assert (_row(org, REV_B).status, _pinned(org)) == ("approved", REV_A)

    held["diff"] = [{"field": "description", "before": "A", "after": "B"}]
    _tick(org, held)
    row = _row(org, REV_B)
    assert (row.status, row.decided_by, row.decided_at) == ("pending", None, None)
    assert (row.previous_revision, row.diff) == (REV_A, held["diff"])
    rows = list(AgentccMCPToolRevision.objects.filter(organization=org).values())
    _tick(org, held)
    assert rows == list(
        AgentccMCPToolRevision.objects.filter(organization=org).values()
    )
    _approve(org, row, admin)
    assert _pinned(org) == REV_B


def test_a_rejected_revision_stays_rejected_when_it_is_listed_again():
    org, admin = _make_org_and_user("rev-stay-rejected")
    _seed_mcp_config(org, pins={"srv-1/search": "0" * 64})
    record = _revision_record(org, revision=REV_A)
    _tick(org, record)
    mcp_revisions.reject(org, _row(org, REV_A).pk, admin)
    _tick(org)
    _tick(org, record)
    row = _row(org, REV_A)
    assert (row.status, row.decided_by) == ("rejected", admin)


def test_a_tick_before_the_gateway_has_the_new_pin_keeps_the_accepted_revision():
    org, admin = _make_org_and_user("rev-late-pin")
    _seed_mcp_config(org, pins={"srv-1/search": "0" * 64})
    before = [_revision_record(org, revision=r) for r in (REV_A, REV_B)]
    _tick(org, *before)
    assert not _approve(org, _row(org, REV_B), admin, synced=False)["gateway_synced"]

    _tick(org, *before)
    row = _row(org, REV_B)
    assert (row.status, row.decided_by, _pinned(org)) == ("approved", admin, REV_B)
    # The gateway has the pin now and holds nothing.
    _tick(org)
    assert _row(org, REV_A).status == "superseded"
    assert (_row(org, REV_B).status, _pinned(org)) == ("approved", REV_B)


def test_the_pinned_revision_is_not_held_again():
    org, _ = _make_org_and_user("rev-pinned")
    _seed_mcp_config(org, pins={"srv-1/search": REV_A})
    AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="search",
        revision=REV_A,
        status="superseded",
    )
    _tick(org, _revision_record(org, revision=REV_A))
    assert _row(org, REV_A).status == "superseded"


def test_views_enforce_tenancy_membership_admin_and_query_validation():
    org_a, admin_a = _make_org_and_user("rev-view-a", level=Level.ADMIN)
    org_b, admin_b = _make_org_and_user("rev-view-b", level=Level.ADMIN)
    member_a = User.objects.create_user(
        email="rev-view-member-a@example.com",
        password="test-password-123",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        organization=org_a, user=member_a, level=Level.MEMBER
    )

    _seed_mcp_config(org_a)
    _seed_mcp_config(org_b)
    row_a = AgentccMCPToolRevision.objects.create(
        organization=org_a,
        server_id="srv-1",
        tool="tool_a",
        revision="e" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )
    row_b = AgentccMCPToolRevision.objects.create(
        organization=org_b,
        server_id="srv-1",
        tool="tool_b",
        revision="f" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )

    factory = APIRequestFactory()

    # Outsider cannot read org_a revisions
    outsider_req = factory.get("/agentcc/mcp/revisions/")
    outsider_req.organization = org_a
    force_authenticate(outsider_req, user=admin_b)
    assert MCPRevisionListView.as_view()(outsider_req).status_code == 403

    # Missing org fails closed with 400
    no_org_req = factory.get("/agentcc/mcp/revisions/")
    no_org_req.organization = None
    force_authenticate(no_org_req, user=admin_a)
    assert MCPRevisionListView.as_view()(no_org_req).status_code == 400

    # Org A sees only Org A rows, never Org B rows
    list_req = factory.get("/agentcc/mcp/revisions/?status=pending")
    list_req.organization = org_a
    force_authenticate(list_req, user=admin_a)
    with patch.object(
        gateway_revisions,
        "list_revisions",
        side_effect=GatewayClientError("unreachable"),
    ):
        list_resp = MCPRevisionListView.as_view()(list_req)
    assert list_resp.status_code == 200
    assert list_resp.data["result"]["gateway_synced"] is False
    ids = [item["id"] for item in list_resp.data["result"]["revisions"]]
    assert row_a.pk in ids
    assert row_b.pk not in ids

    # Non-admin member cannot approve or reject
    member_post = factory.post(
        f"/agentcc/mcp/revisions/{row_a.pk}/approve/", {}, format="json"
    )
    member_post.organization = org_a
    force_authenticate(member_post, user=member_a)
    assert (
        MCPRevisionApproveView.as_view()(member_post, revision_id=row_a.pk).status_code
        == 403
    )

    # Cross-org reject returns 404
    cross_req = factory.post(
        f"/agentcc/mcp/revisions/{row_b.pk}/reject/", {}, format="json"
    )
    cross_req.organization = org_a
    force_authenticate(cross_req, user=admin_a)
    assert (
        MCPRevisionRejectView.as_view()(cross_req, revision_id=row_b.pk).status_code
        == 404
    )

    # Approve baseline for org_a pins row_a via admin POST
    base_req = factory.post(
        "/agentcc/mcp/revisions/approve-baseline/",
        {"server_id": "srv-1"},
        format="json",
    )
    base_req.organization = org_a
    force_authenticate(base_req, user=admin_a)
    with (
        patch("agentcc.services.config_push.validate_org_config"),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        base_resp = MCPRevisionApproveBaselineView.as_view()(base_req)
    assert base_resp.status_code == 200
    assert [r["id"] for r in base_resp.data["result"]["approved"]] == [row_a.pk]


def test_approve_in_non_default_workspace_deactivates_org_config():
    org, admin = _make_org_and_user("rev-ws", level=Level.ADMIN)
    initial = _seed_mcp_config(org, mode="quarantine", auto_baseline=False)
    assert initial.workspace_id is None
    non_default_ws = Workspace.objects.create(
        name="Non-Default Rev WS",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=admin,
    )
    row = AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="ws_tool",
        revision="9" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )

    with (
        workspace_context(non_default_ws, organization=org, user=admin),
        patch("agentcc.services.config_push.validate_org_config"),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        result = mcp_revisions.approve(org, row.pk, admin)

    assert result["status"] == AgentccMCPToolRevision.Status.APPROVED
    assert result["version"] == 2
    assert result["gateway_synced"] is True
    initial.refresh_from_db()
    assert initial.is_active is False
    active = AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)
    assert active.version == 2
    assert active.mcp["pinning"]["pins"]["srv-1/ws_tool"] == "9" * 64


@pytest.mark.parametrize(
    ("exc", "expected_message"),
    [
        (httpx.ReadError("connection reset"), "transport error"),
        (httpx.RemoteProtocolError("server disconnected"), "transport error"),
        (ValueError("Expecting value"), "not JSON"),
    ],
)
def test_gateway_admin_maps_transport_and_non_json_errors(exc, expected_message):
    with patch.object(GatewayClient, "_request", side_effect=exc):
        with pytest.raises(GatewayClientError, match=expected_message) as rev_err:
            gateway_revisions.list_revisions("org-1")
        assert rev_err.value.status_code is None

        with pytest.raises(GatewayClientError, match=expected_message) as tools_err:
            gateway_revisions.list_tools("org-1")
        assert tools_err.value.status_code is None


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadError("connection reset"),
        ValueError("Expecting value"),
    ],
)
def test_revision_list_view_falls_back_on_transport_and_non_json_errors(exc):
    org, admin = _make_org_and_user("rev-fallback", level=Level.ADMIN)
    _seed_mcp_config(org)
    stored = AgentccMCPToolRevision.objects.create(
        organization=org,
        server_id="srv-1",
        tool="cached_tool",
        revision="a" * 64,
        status=AgentccMCPToolRevision.Status.PENDING,
    )

    request = APIRequestFactory().get("/agentcc/mcp/revisions/?status=pending")
    request.organization = org
    force_authenticate(request, user=admin)
    with patch.object(GatewayClient, "_request", side_effect=exc):
        response = MCPRevisionListView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"]["gateway_synced"] is False
    assert [item["id"] for item in response.data["result"]["revisions"]] == [stored.pk]


def test_pull_calls_gateway_outside_org_lock_and_preserves_concurrent_pin():
    org, _ = _make_org_and_user("rev-pull-lock")
    cfg = _seed_mcp_config(org, pins={})
    cfg.mcp["servers"]["srv-2"] = {"url": "https://srv-2.example/mcp"}
    cfg.save(update_fields=["mcp"])

    events: list[str] = []
    lock_held = False
    orig_lock = mcp_revisions.org_config_writer.lock_org

    def tracked_lock(org_id):
        nonlocal lock_held
        events.append("lock_org")
        lock_held = True
        return orig_lock(org_id)

    def slow_list_revisions(_org_id):
        assert not lock_held, "list_revisions must run before lock_org"
        events.append("list_revisions")
        return []

    def slow_list_tools(_org_id):
        assert not lock_held, "list_tools must run before lock_org"
        events.append("list_tools")
        # Simulate a concurrent config save pinning srv-2 while gateway I/O runs.
        with (
            patch("agentcc.services.config_push.validate_org_config"),
            patch("agentcc.services.config_push.push_org_config", return_value=True),
        ):
            mcp_revisions.write_config_version_with(
                org,
                lambda c: mcp_revisions.set_pins(
                    c.mcp,
                    {**mcp_revisions.pins_of(c.mcp), "srv-2/concurrent": "c" * 64},
                ),
                description="Concurrent pin save",
            )
        events.append("concurrent_save_done")
        return [
            {
                "server_id": "srv-1",
                "upstream_name": "search",
                "revision": "a" * 64,
                "quarantined": False,
            }
        ]

    def tracked_push(_org_id, _config):
        events.append("push_org_config")
        return True

    with (
        patch.object(
            mcp_revisions.org_config_writer, "lock_org", side_effect=tracked_lock
        ),
        patch.object(
            gateway_revisions, "list_revisions", side_effect=slow_list_revisions
        ),
        patch.object(gateway_revisions, "list_tools", side_effect=slow_list_tools),
        patch("agentcc.services.config_push.validate_org_config"),
        patch(
            "agentcc.services.config_push.push_org_config", side_effect=tracked_push
        ),
    ):
        summary = mcp_revisions.pull(org, baseline=True)

    assert summary["baselined"] == ["srv-1"]
    assert summary["gateway_synced"] is True
    assert events.index("list_revisions") < events.index("lock_org")
    assert events.index("list_tools") < events.index("lock_org")
    assert events.index("concurrent_save_done") < events.index("push_org_config")
    assert events[-1] == "push_org_config"

    active = mcp_revisions._active_mcp(org)
    pins = mcp_revisions.pins_of(active)
    assert pins["srv-1/search"] == "a" * 64
    assert pins["srv-2/concurrent"] == "c" * 64
