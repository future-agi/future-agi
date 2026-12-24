"""The tool-revision schedule pulls every org's held tools and pins first listings.

The gateway is faked at the admin seam (``list_revisions`` and ``list_tools``)
and the config push at the gateway client.
"""

import copy
import threading
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.db import connection, transaction

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.services import mcp_revisions
from agentcc.services.gateway_admin import mcp_revisions as gateway_revisions
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.org_config_writer import lock_org, write_config_version
from agentcc.views.connector_catalog import _persist_org_mcp_server

SERVICE = "agentcc.services.mcp_revisions"
REVISION, OTHER_REVISION = "a" * 64, "b" * 64
JOIN_TIMEOUT = 30


def _tick():
    """One tick, as the worker runs it: the activity the schedule names."""
    from tfc.temporal.schedules import ALL_SCHEDULES, agentcc_mcp_revisions

    found = [s for s in ALL_SCHEDULES if s.schedule_id == "agentcc-mcp-revisions-pull"]
    assert len(found) == 1, "the tool-revision pull is not scheduled"
    assert (found[0].interval_seconds, found[0].paused) == (60, False)
    return getattr(agentcc_mcp_revisions, found[0].activity_name)._original_func()


class Gateway:
    """What the gateway holds and lists; ``fail`` maps an org id to an error."""

    def __init__(self):
        self.tools = [
            {"server_id": "srv-1", "upstream_name": "search", "revision": REVISION}
        ]
        self.fail = {}
        self.asked = []
        self.on_ask = None

    def list_revisions(self, org_id):
        self.asked.append(org_id)
        if self.on_ask is not None:
            self.on_ask()
        if error := self.fail.get(org_id) or self.fail.get("*"):
            raise error
        return []

    def list_tools(self, org_id):
        return copy.deepcopy(self.tools)


@pytest.fixture
def gateway():
    fake = Gateway()
    with (
        patch.object(gateway_revisions, "list_revisions", fake.list_revisions),
        patch.object(gateway_revisions, "list_tools", fake.list_tools),
        patch("random.shuffle", lambda orgs: None),
    ):
        yield fake


@pytest.fixture
def push():
    client = MagicMock()
    with patch("agentcc.services.config_push.get_gateway_client", return_value=client):
        yield client.set_org_config


def _org(name, *, servers=("srv-1",), **pinning):
    org = Organization.objects.create(name=name)
    mcp = {
        "enabled": True,
        "servers": {
            server: {"url": f"https://{server}.example.com/mcp", "transport": "http"}
            for server in servers
        },
    }
    if pinning:
        mcp["pinning"] = pinning
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, mcp=mcp
    )
    return org


def _active(org):
    return AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)


def _pins(org):
    return mcp_revisions.pins_of(_active(org).mcp)


@pytest.mark.django_db
class TestTick:
    def test_pins_a_server_without_pins_once(self, gateway, push):
        org = _org("rev tick baseline")
        assert _tick()["pulled"] == 1
        assert _pins(org) == {"srv-1/search": REVISION}
        assert _active(org).version == 2
        # A changed tool is not a first listing: the pin stays, and no version
        # is written.
        gateway.tools[0]["revision"] = OTHER_REVISION
        assert _tick()["pulled"] == 1
        assert _pins(org) == {"srv-1/search": REVISION}
        assert _active(org).version == 2
        assert push.call_count == 1

    def test_leaves_a_pinned_server_alone(self, gateway, push):
        org = _org(
            "rev tick mixed",
            servers=("srv-1", "srv-2"),
            pins={"srv-1/search": OTHER_REVISION},
        )
        gateway.tools.append(
            {"server_id": "srv-2", "upstream_name": "read", "revision": REVISION}
        )
        _tick()
        assert _pins(org) == {
            "srv-1/search": OTHER_REVISION,
            "srv-2/read": REVISION,
        }

    @pytest.mark.parametrize("pinning", [{"mode": "off"}, {"auto_baseline": False}])
    def test_writes_nothing_where_first_listings_are_not_trusted(
        self, gateway, push, pinning
    ):
        org = _org("rev tick off", **pinning)
        assert _tick()["pulled"] == 1
        assert _active(org).version == 1
        push.assert_not_called()

    def test_goes_on_after_one_org_fails(self, gateway, push):
        bad, good = _org("rev tick bad"), _org("rev tick good")
        # This org's own 404: the gateway has not loaded its config yet.
        gateway.fail[str(bad.pk)] = GatewayClientError(
            "no", status_code=404, error_code="org_not_found"
        )
        result = _tick()
        assert (result["pulled"], result["failed"], result["deferred"]) == (1, 1, 0)
        assert _pins(good) and not _pins(bad)

    @pytest.mark.parametrize("status_code", [401, 404, None])
    def test_stops_when_every_org_would_fail(self, gateway, push, status_code):
        """A gateway with no MCP has no such route; one that is down answers
        no org. Neither is worth a call and an error per org each minute."""
        for i in range(3):
            _org(f"rev tick stop {i}")
        error = GatewayClientError("no", status_code=status_code)
        if status_code is None:
            error.__cause__ = httpx.ConnectError("refused")
        gateway.fail["*"] = error
        result = _tick()
        assert len(gateway.asked) == 1
        assert (result["failed"], result["deferred"]) == (1, 2)

    def test_starts_no_org_past_its_time_budget(self, gateway, push, monkeypatch):
        for i in range(3):
            _org(f"rev tick budget {i}")
        now = [1000.0]
        monkeypatch.setattr(f"{SERVICE}._now", lambda: now[0], raising=False)

        def slow():
            now[0] += 31  # the budget is 60 s

        gateway.on_ask = slow
        result = _tick()
        assert (result["pulled"], result["deferred"]) == (2, 1)


# --- With the org's config writers ----------------------------------------------


def _start(target, results, name):
    def run():
        try:
            results[name] = ("ok", target())
        except Exception as error:  # recorded for the assertion message
            results[name] = ("error", f"{type(error).__name__}: {error}")
        finally:
            connection.close()

    thread = threading.Thread(target=run, name=name)
    thread.start()
    return thread


def _a_backend_waits_on_this_connection():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks"
            " WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        )
        return cursor.fetchone()[0] > 0


def _save_through_the_writer(org):
    """How the catalog, the vault and provisioning save."""
    write_config_version(
        org,
        {
            "mcp": {
                "servers": {
                    "srv-new": {
                        "url": "https://srv-new.example.com/mcp",
                        "transport": "http",
                    }
                }
            }
        },
    )


def _save_through_the_console(org):
    _persist_org_mcp_server(
        org,
        server_id="srv-new",
        server_entry={"url": "https://srv-new.example.com/mcp", "transport": "http"},
        actor=None,
        change_description="Add a server",
    )


@pytest.mark.django_db(transaction=True)
class TestTickAndConfigSaves:
    @pytest.mark.parametrize(
        "save", [_save_through_the_writer, _save_through_the_console]
    )
    def test_a_save_during_a_tick_keeps_both_changes(self, gateway, push, save):
        org = _org("rev tick save race")
        pushing, saved, results = threading.Event(), threading.Event(), {}

        def on_push(*args, **kwargs):
            # The tick has written its version and not committed it: let the
            # save run until it waits for the tick, or ends.
            if threading.current_thread().name == "tick":
                pushing.set()
                deadline = time.monotonic() + JOIN_TIMEOUT
                while not (saved.is_set() or _a_backend_waits_on_this_connection()):
                    assert time.monotonic() < deadline, (
                        "the save neither waited nor ended"
                    )
                    time.sleep(0.02)
            return MagicMock()

        push.side_effect = on_push

        def save_during_the_tick():
            assert pushing.wait(JOIN_TIMEOUT)
            try:
                save(org)
            finally:
                saved.set()

        threads = [
            _start(_tick, results, "tick"),
            _start(save_during_the_tick, results, "save"),
        ]
        for thread in threads:
            thread.join(JOIN_TIMEOUT)
        assert results["save"] == ("ok", None), results
        assert results["tick"][0] == "ok" and results["tick"][1]["pulled"] == 1, results
        active = _active(org)
        assert active.version == 3
        assert set(active.mcp["servers"]) == {"srv-1", "srv-new"}
        assert mcp_revisions.pins_of(active.mcp) == {"srv-1/search": REVISION}

    @pytest.mark.parametrize(
        "lock", [lock_org, mcp_revisions.config_push.lock_org_payload]
    )
    def test_a_tick_skips_an_org_that_is_being_saved(
        self, gateway, push, lock, monkeypatch
    ):
        monkeypatch.setattr(f"{SERVICE}.PULL_LOCK_WAIT", "100ms", raising=False)
        busy, free = _org("rev tick busy"), _org("rev tick free")
        held, release, results = threading.Event(), threading.Event(), {}

        def writer():
            with transaction.atomic():
                lock(busy.pk)
                held.set()
                release.wait(JOIN_TIMEOUT)

        thread = _start(writer, results, "writer")
        try:
            assert held.wait(JOIN_TIMEOUT)
            tick = _start(_tick, results, "tick")
            tick.join(JOIN_TIMEOUT / 3)
            waited = tick.is_alive()
        finally:
            release.set()
            thread.join(JOIN_TIMEOUT)
            tick.join(JOIN_TIMEOUT)
        assert not waited, "the tick waited for a config save"
        result = results["tick"][1]
        assert (result["pulled"], result["skipped_locked"]) == (1, 1), results
        assert _pins(free) and not _pins(busy)

    def test_a_tick_beside_a_writer_that_takes_both_locks(
        self, gateway, push, monkeypatch
    ):
        # The policy repair command holds the organization row, then takes the
        # payload lock. A tick that took them the other way round would deadlock.
        monkeypatch.setattr(f"{SERVICE}.PULL_LOCK_WAIT", "20s")
        org = _org("rev tick both locks")
        held, results = threading.Event(), {}

        def writer():
            with transaction.atomic():
                lock_org(org.pk)
                held.set()
                deadline = time.monotonic() + JOIN_TIMEOUT
                while not _a_backend_waits_on_this_connection():
                    assert time.monotonic() < deadline, "the tick did not wait"
                    time.sleep(0.02)
                mcp_revisions.config_push.lock_org_payload(org.pk)

        thread = _start(writer, results, "writer")
        assert held.wait(JOIN_TIMEOUT)
        tick = _start(_tick, results, "tick")
        for each in (thread, tick):
            each.join(JOIN_TIMEOUT)
        assert results["writer"] == ("ok", None), results
        assert results["tick"][1]["pulled"] == 1, results
        assert _pins(org)
