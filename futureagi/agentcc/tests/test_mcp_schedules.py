"""The two every-minute MCP jobs: accepting a new server's first tool list, and
retrying the removal of a shared key a gateway has not confirmed."""

import uuid
from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import AgentccMCPCredential, AgentccOrgConfig
from agentcc.services import config_push, mcp_revisions
from agentcc.services import mcp_shared_credential_lifecycle as lifecycle
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.gateway_admin import mcp_revisions as gateway
from agentcc.services.gateway_client import GatewayClientError
from tfc.temporal.common import registry
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import get_all_schedules

pytestmark = [pytest.mark.django_db]

REVISION = "a" * 64


@pytest.mark.parametrize(
    ("schedule_id", "activity"),
    [
        (
            "agentcc-mcp-shared-evictions-retry",
            "retry_agentcc_mcp_shared_evictions_activity",
        ),
        ("agentcc-mcp-revisions-pull", "pull_agentcc_mcp_revisions_activity"),
    ],
)
def test_the_job_is_scheduled_and_a_worker_can_run_it(schedule_id, activity):
    config = {c.schedule_id: c for c in get_all_schedules()}[schedule_id]
    assert (config.activity_name, config.interval_seconds) == (activity, 60)
    registry._import_temporal_activity_modules()
    assert activity in _ACTIVITY_REGISTRY


def _org(*servers, added=None, enabled=True, **mcp):
    org = Organization.objects.create(name=f"Sched-{uuid.uuid4().hex[:8]}")
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        mcp={
            "enabled": enabled,
            "servers": {s: {"url": f"https://{s}.example/mcp"} for s in servers},
            **mcp,
        },
    )
    if added is not None:
        AgentccOrgConfig.no_workspace_objects.filter(pk=config.pk).update(
            created_at=timezone.now() - added
        )
    return org


@pytest.fixture
def calls(monkeypatch):
    """The gateway's answers: no held revision, one tool per server."""
    seen = []

    def list_revisions(org_id):
        seen.append(("revisions", org_id))
        return []

    def list_tools(org_id):
        seen.append(("tools", org_id))
        config = AgentccOrgConfig.no_workspace_objects.get(
            organization_id=org_id, is_active=True
        )
        return [
            {"server_id": s, "upstream_name": "search", "revision": REVISION}
            for s in config.mcp["servers"]
        ]

    monkeypatch.setattr(gateway, "list_revisions", list_revisions)
    monkeypatch.setattr(gateway, "list_tools", list_tools)
    monkeypatch.setattr(config_push, "push_org_config", lambda *_a, **_k: True)
    return seen


def _pins(org):
    config = AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)
    return (config.mcp.get("pinning") or {}).get("pins", {})


def test_a_new_servers_first_tool_list_is_accepted_once(calls):
    org = _org("docs")
    assert mcp_revisions.pull_all()["pulled"] == 1
    assert _pins(org) == {"docs/search": REVISION}
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=org)
    assert versions.count() == 2
    # Nothing left to write: later ticks only read, and add no version.
    mcp_revisions.pull_all()
    assert versions.count() == 2


def test_a_server_from_before_is_left_to_its_admins(calls):
    org = _org("docs", added=timedelta(days=30))
    mcp_revisions.pull_all()
    assert _pins(org) == {}

    # One added to it now is accepted; the older one still is not.
    config = AgentccOrgConfig.no_workspace_objects.get(organization=org)
    config.is_active = False
    config.save()
    servers = {**config.mcp["servers"], "new": {"url": "https://new.example/mcp"}}
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=2,
        is_active=True,
        mcp={**config.mcp, "servers": servers},
    )
    mcp_revisions.pull_all()
    assert _pins(org) == {"new/search": REVISION}

    # An admin who opens Tool revisions accepts the rest.
    mcp_revisions.pull(org)
    assert set(_pins(org)) == {"docs/search", "new/search"}


@pytest.mark.parametrize(
    "mcp",
    [{"pinning": {"mode": "off"}}, {"pinning": {"auto_baseline": False}}],
)
def test_an_org_that_switched_review_off_is_not_pinned(calls, mcp):
    org = _org("docs", **mcp)
    mcp_revisions.pull_all()
    assert _pins(org) == {}


def test_orgs_without_running_servers_are_not_asked_about(calls):
    _org()
    _org("docs", enabled=False)
    assert mcp_revisions.pull_all()["pulled"] == 0
    assert calls == []


def _unreachable_error():
    error = GatewayClientError("down")
    error.__cause__ = httpx.ConnectError("down")
    return error


@pytest.mark.parametrize(
    "error",
    [
        _unreachable_error(),
        GatewayClientError("no such route", status_code=404),
    ],
    ids=["unreachable", "mcp-off"],
)
def test_a_gateway_that_cannot_answer_ends_the_tick(calls, monkeypatch, error):
    for _ in range(3):
        _org("docs", added=timedelta(days=30))

    def refuse(org_id):
        calls.append(org_id)
        raise error

    monkeypatch.setattr(gateway, "list_revisions", refuse)
    result = mcp_revisions.pull_all()
    assert (len(calls), result["failed"], result["deferred"]) == (1, 1, 2)


def test_an_org_the_gateway_does_not_know_yet_is_passed_over(calls, monkeypatch):
    for _ in range(2):
        _org("docs", added=timedelta(days=30))

    def unknown(org_id):
        calls.append(org_id)
        raise GatewayClientError("x", status_code=404, error_code="org_not_found")

    monkeypatch.setattr(gateway, "list_revisions", unknown)
    assert mcp_revisions.pull_all()["failed"] == 0
    assert len(calls) == 2


def test_a_tick_starts_no_org_after_its_budget(calls, monkeypatch):
    for _ in range(3):
        _org("docs", added=timedelta(days=30))
    clock = iter([0, 0, mcp_revisions.PULL_BUDGET_SECONDS])
    monkeypatch.setattr(mcp_revisions, "_now", lambda: next(clock))
    result = mcp_revisions.pull_all()
    assert (result["pulled"], result["deferred"]) == (1, 2)


def test_an_unconfirmed_key_removal_is_sent_again_until_confirmed(monkeypatch):
    org = _org("docs")
    row = AgentccMCPCredential.objects.create(
        organization=org,
        server_id="docs",
        scope=AgentccMCPCredential.Scope.SHARED,
        kind=AgentccMCPCredential.Kind.BEARER,
        encrypted_secret=encrypt_token("token-1"),
        status=AgentccMCPCredential.Status.REVOKED,
        grant_revision=3,
        gateway_purge_pending=True,
    )
    asked, answers = [], iter([False, True])

    def purge(org_id, server_id, user_id=None, *, revision=None):
        asked.append((org_id, server_id, revision))
        return next(answers)

    monkeypatch.setattr(lifecycle.gateway, "purge", purge)
    assert lifecycle.retry_pending()["pending"] == 1
    assert lifecycle.retry_pending()["confirmed"] == 1
    assert asked == [(str(org.pk), "docs", 3)] * 2
    row.refresh_from_db()
    assert row.gateway_purge_pending is False
    # Nothing pending: nothing is asked.
    assert lifecycle.retry_pending()["slots"] == 0
    assert len(asked) == 2


def test_the_pins_of_a_removed_server_go_with_it():
    mcp = {
        "servers": {"docs": {}},
        "pinning": {"mode": "warn", "pins": {"docs/a": REVISION, "gone/a": REVISION}},
    }
    mcp_revisions.drop_stale_pins(mcp)
    assert mcp["pinning"] == {"mode": "warn", "pins": {"docs/a": REVISION}}
    untouched = {"servers": {"docs": {}}}
    mcp_revisions.drop_stale_pins(untouched)
    assert untouched == {"servers": {"docs": {}}}
