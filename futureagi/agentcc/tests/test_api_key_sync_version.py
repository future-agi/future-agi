"""Each API key change reaches the gateway at its version.

update_key and revoke_key save the change, and the database raises the key's
sync_version with it. Once the change commits, the gateway is sent the key's
state at that version (the fast path); only a 2xx confirms it. Anything else
leaves the row unconfirmed, and the notice sweeper (sweep_gateway_key_notices)
sends the key's current state again, run after run, until the gateway
confirms it. Everything is logged by key ID, version and status only.
"""

import json
import threading
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
import structlog
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status
from temporalio.client import ScheduleOverlapPolicy

from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.views.api_key import (
    REVOKE_GATEWAY_PENDING_WARNING,
    REVOKED_KEY_UPDATE_MESSAGE,
    UPDATE_GATEWAY_PENDING_WARNING,
)
from tfc.temporal.common import registry
from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
from tfc.temporal.schedules import ALL_SCHEDULES

# The longest a thread or lock wait in these tests may take. Each is joined,
# waited on or polled against it, never slept on.
WAIT_SECONDS = 20

UPDATE_FIELDS = {"name", "owner", "models", "providers", "metadata"}


class FakeGateway:
    """A new gateway, as far as notices go: a notice applies only above the
    version it has for the key, and an equal or older one is answered 200
    and changes nothing.

    ``answers`` maps ``(method, key_id)`` or ``key_id`` to what that key's
    next notices get, in order: an exception to raise, or None for a 2xx.
    Once those are used up, every notice gets ``otherwise`` (None: a 2xx).
    ``sent`` lists each notice as (method, key_id, sync_version).
    """

    def __init__(self):
        self.keys = {}
        self.sent = []
        self.answers = {}
        self.otherwise = None

    def _answer(self, method, key_id):
        queued = self.answers.get((method, key_id)) or self.answers.get(key_id)
        error = queued.pop(0) if queued else self.otherwise
        if error is not None:
            raise error

    def _apply(self, key_id, version, **state):
        known = self.keys.get(key_id)
        if known is None or version > known["version"]:
            self.keys[key_id] = {"version": version, **state}

    def update_key(self, key_id, timeout=None, sync_version=None, **fields):
        self.sent.append(("PUT", key_id, sync_version))
        self._answer("PUT", key_id)
        self._apply(key_id, sync_version, disabled=False, fields=fields)
        return {}

    def revoke_key(self, key_id, sync_version=None, timeout=None):
        self.sent.append(("DELETE", key_id, sync_version))
        self._answer("DELETE", key_id)
        self._apply(key_id, sync_version, disabled=True, fields=None)
        return {}


def _no_answer():
    return GatewayClientError(
        "Cannot connect to gateway at http://gateway.internal:8080"
    )


def _answered(status_code, error_code=None):
    return GatewayClientError(
        f"Gateway returned {status_code}: upstream body text",
        status_code=status_code,
        error_code=error_code,
    )


@pytest.fixture(autouse=True)
def sweeper_state():
    """The test cache outlives a test: start and end each with no sweeper
    state."""
    names = [
        auth_bridge.NOTICE_SWEEP_CURSOR_KEY,
        auth_bridge.NOTICE_SWEEP_FAILED_RUNS_KEY,
    ]
    cache.delete_many(names)
    yield
    cache.delete_many(names)


@pytest.fixture
def fake_gateway():
    """auth_bridge's gateway, as a FakeGateway."""
    gateway = FakeGateway()
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=gateway):
        yield gateway


@pytest.fixture
def gateway_client():
    """auth_bridge's gateway client, as a mock."""
    with patch("agentcc.services.auth_bridge.get_gateway_client") as get_client:
        client = MagicMock()
        client.create_key.return_value = {
            "id": "gw-versioned-new",
            "key": "sk-agentcc-versioned-raw-key-1",
            "key_prefix": "sk-agentcc-v",
            "models": [],
            "providers": [],
        }
        client.import_keys.return_value = {"received": 0, "loaded": 0}
        client.list_keys.return_value = {"data": []}
        get_client.return_value = client
        yield client


@pytest.fixture
def http_requests():
    """The requests a GatewayClient sends, in place of its HTTP transport;
    the response is a 200 with an empty JSON body unless a test changes it."""
    with patch("agentcc.services.gateway_client.httpx.Client") as client_cls:
        response = MagicMock(status_code=200, content=b"{}")
        response.json.return_value = {}
        transport = MagicMock()
        transport.__enter__ = MagicMock(return_value=transport)
        transport.__exit__ = MagicMock(return_value=False)
        transport.request.return_value = response
        client_cls.return_value = transport
        yield transport.request


@pytest.fixture
def real_client():
    """auth_bridge's gateway, as a real GatewayClient (see http_requests)."""
    client = GatewayClient("http://gateway.test", "token")
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=client):
        yield client


@pytest.fixture
def clock(monkeypatch):
    """The wall clock the sweeper's backoff reads, moved by the test."""
    now = SimpleNamespace(value=1_000_000.0)
    monkeypatch.setattr(
        auth_bridge,
        "time",
        SimpleNamespace(time=lambda: now.value, monotonic=time.monotonic),
    )
    return now


def _key(organization, workspace, gateway_key_id, **fields):
    """A live key the gateway loads, allowed two models."""
    fields.setdefault("key_hash", "a" * 64)
    fields.setdefault("key_prefix", "sk-agentcc-k")
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        organization=organization,
        workspace=workspace,
        allowed_models=["gpt-4o", "gpt-4o-mini"],
        **fields,
    )


def _numbered(organization, workspace, n, **fields):
    """Key ``n``, whose primary key sorts where ``n`` does."""
    return _key(organization, workspace, f"gw-sweep-{n}", id=uuid.UUID(int=n), **fields)


def _rows():
    """Every key row, deleted ones included, with no workspace filter."""
    return AgentccAPIKey._base_manager.using("default")


def _stored(key):
    """``key``'s row as the writer has it."""
    return _rows().get(pk=key.pk)


def _versions(pk):
    """(sync_version, gateway_notified_version) of row ``pk``."""
    row = _rows().get(pk=pk)
    return row.sync_version, row.gateway_notified_version


def _unconfirmed(key):
    """Whether the gateway has yet to confirm ``key``'s row."""
    version, confirmed = _versions(key.pk)
    return version > confirmed


def _confirm(pk):
    """Mark row ``pk`` confirmed at its version, as an ack does."""
    _rows().filter(pk=pk).update(gateway_notified_version=F("sync_version"))


def _sweep():
    """One sweeper run, as the Temporal runner runs the activity's body."""
    return auth_bridge.sweep_gateway_key_notices._original_func()


def _failed_runs():
    return cache.get(auth_bridge.NOTICE_SWEEP_FAILED_RUNS_KEY)


def _logged(logs, event):
    """The entries of ``event`` among ``logs``."""
    return [log for log in logs if log["event"] == event]


def _response(status_code, body):
    """An HTTP response with ``body`` as its JSON."""
    text = json.dumps(body)
    response = MagicMock(status_code=status_code, content=text.encode(), text=text)
    response.json.return_value = body
    return response


class TestKeyNoticeOnTheWire:
    """GatewayClient: a key notice carries its version as a query parameter,
    which a gateway that predates versions ignores."""

    def test_versioned_notices_send_the_version_as_a_parameter(self, http_requests):
        client = GatewayClient("http://gateway.test", "token")

        client.create_key("k", sync_version=1)
        client.update_key("gw-k", sync_version=3, name="k")
        client.revoke_key("gw-k", sync_version=4)

        sent = [
            (request.args[0], request.kwargs["params"], request.kwargs["json"])
            for request in http_requests.call_args_list
        ]
        assert sent == [
            ("POST", {"sync_version": "1"}, {"name": "k"}),
            ("PUT", {"sync_version": "3"}, {"name": "k"}),
            ("DELETE", {"sync_version": "4"}, None),
        ]

    def test_unversioned_notices_send_no_parameter(self, http_requests):
        client = GatewayClient("http://gateway.test", "token")

        client.create_key("k")
        client.update_key("gw-k", name="k")
        client.revoke_key("gw-k")

        params = [request.kwargs["params"] for request in http_requests.call_args_list]
        assert params == [None, None, None]

    def test_an_import_sends_no_sync_version(self, http_requests):
        key = {"id": "key_1", "key_hash": "a" * 64, "sync_version": 5}

        GatewayClient("http://gateway.test", "token").import_keys([key])

        assert http_requests.call_args.kwargs["json"] == {
            "keys": [{"id": "key_1", "key_hash": "a" * 64}]
        }
        # The caller's payload is left as it was.
        assert key["sync_version"] == 5

    def test_a_gateway_error_carries_the_gateways_code(self, http_requests):
        http_requests.return_value = _response(
            404, {"error": {"code": "key_not_found", "message": "Key not found"}}
        )

        with pytest.raises(GatewayClientError) as raised:
            GatewayClient("http://gateway.test", "token").revoke_key("gw-k")

        error = raised.value
        assert (error.status_code, error.error_code) == (404, "key_not_found")

    def test_an_error_without_a_gateway_body_has_no_code(self, http_requests):
        response = MagicMock(status_code=404, content=b"404 page", text="404 page")
        response.json.side_effect = ValueError("not JSON")
        http_requests.return_value = response

        with pytest.raises(GatewayClientError) as raised:
            GatewayClient("http://gateway.test", "token").revoke_key("gw-k")

        error = raised.value
        assert (error.status_code, error.error_code) == (404, None)

    def test_a_redirect_is_never_a_success(self, http_requests):
        http_requests.return_value = _response(302, {})

        with pytest.raises(GatewayClientError) as raised:
            GatewayClient("http://gateway.test", "token").revoke_key("gw-k")

        assert raised.value.status_code == 302


class TestSweeperSchedule:
    def test_sweeper_schedule_is_registered_and_activity_importable(self):
        sweep = auth_bridge.sweep_gateway_key_notices
        (config,) = [
            schedule
            for schedule in ALL_SCHEDULES
            if schedule.schedule_id == "agentcc-gateway-key-notices"
        ]

        assert config.activity_name == sweep._activity_name
        assert (config.interval_seconds, config.queue) == (30, "default")
        # One run at a time.
        assert config.overlap_policy == ScheduleOverlapPolicy.SKIP
        assert sweep._metadata["max_retries"] == 0
        assert sweep._metadata["time_limit"] == 120
        assert sweep._metadata["queue"] == "default"
        assert "agentcc.services.auth_bridge" in registry.TEMPORAL_ACTIVITY_MODULES
        activities = registry.get_activities_for_queue("default")
        assert _ACTIVITY_WRAPPERS["sweep_gateway_key_notices"] in activities

    def test_the_orphan_disable_retry_is_bounded(self):
        metadata = auth_bridge.retry_orphan_gateway_key_disable._metadata

        assert metadata["max_retries"] == auth_bridge.KEY_NOTICE_MAX_RETRIES
        assert metadata["retry_delay"] == auth_bridge.KEY_NOTICE_RETRY_DELAY


class TestProvision:
    def test_a_new_key_is_created_at_version_one_and_confirmed(
        self, organization, gateway_client
    ):
        api_key, _ = auth_bridge.provision_key(
            name="versioned", organization=organization
        )

        assert gateway_client.create_key.call_args.kwargs["sync_version"] == 1
        assert _versions(api_key.pk) == (1, 1)

    def test_provision_existing_row_never_writes_literal_version(
        self, organization, workspace, gateway_client
    ):
        # A deleted row already had the ID the gateway issues, at version 5.
        deleted = _key(
            organization,
            workspace,
            "gw-versioned-new",
            deleted=True,
            sync_version=5,
        )

        api_key, _ = auth_bridge.provision_key(
            name="versioned", organization=organization
        )

        assert api_key.pk != deleted.pk
        # Above the deleted row, and unconfirmed above the create's version,
        # so the sweeper sends the key at its own version.
        assert _versions(api_key.pk) == (6, 1)

    def test_a_row_a_racing_sync_stored_is_completed_and_left_unconfirmed(
        self, organization, workspace, gateway_client
    ):
        raced = _key(
            organization, workspace, "gw-versioned-new", key_hash="", key_prefix=""
        )
        _confirm(raced.pk)

        api_key, _ = auth_bridge.provision_key(
            name="versioned", organization=organization
        )

        assert api_key.pk == raced.pk
        stored = _stored(raced)
        assert stored.key_hash != ""
        assert (stored.sync_version, stored.gateway_notified_version) == (2, 1)

    def test_a_failed_orphan_disable_is_retried_and_delivered(
        self, organization, workspace, gateway_client, monkeypatch
    ):
        # A live row already has the ID the gateway issues, for another key:
        # the new key's row cannot be stored, and the gateway's key is an
        # orphan.
        _key(organization, workspace, "gw-versioned-new")
        gateway_client.revoke_key.side_effect = [_no_answer(), {}]
        started = []
        monkeypatch.setattr(
            auth_bridge.retry_orphan_gateway_key_disable,
            "apply_async",
            lambda args=None, **options: started.append(args),
        )

        with structlog.testing.capture_logs() as logs:
            with pytest.raises(auth_bridge.GatewayKeyIdCollision):
                auth_bridge.provision_key(name="orphan", organization=organization)

        (entry,) = _logged(logs, "gateway_orphan_key_disable_failed")
        assert entry == {
            "event": "gateway_orphan_key_disable_failed",
            "log_level": "warning",
            "key_id": "gw-versioned-new",
        }
        assert started == [["gw-versioned-new"]]

        outcome = auth_bridge.retry_orphan_gateway_key_disable._original_func(
            "gw-versioned-new"
        )

        assert outcome == "delivered"
        first, retried = gateway_client.revoke_key.call_args_list
        expected = call(
            "gw-versioned-new",
            sync_version=auth_bridge.ORPHAN_KEY_SYNC_VERSION,
            timeout=auth_bridge.GATEWAY_KEY_NOTICE_TIMEOUT,
        )
        assert first == retried == expected


@pytest.mark.django_db(transaction=True)
class TestFastPath:
    """update_key and revoke_key send the gateway the change once it
    commits. Transactional: the notices run after the commit, as in a
    request."""

    def test_an_update_sends_the_five_fields_after_the_commit(
        self, organization, workspace, gateway_client
    ):
        key = _key(organization, workspace, "gw-after-commit")
        seen = {}

        def notice(gateway_key_id, **kwargs):
            # No transaction is open, and the row read now is the saved one.
            seen["in_transaction"] = transaction.get_connection().in_atomic_block
            seen["stored_models"] = _stored(key).allowed_models
            return {}

        gateway_client.update_key.side_effect = notice

        api_key, pending = auth_bridge.update_key(
            key, allowed_models=["gpt-4o-mini"], metadata={"env": "prod"}
        )

        assert pending is False
        assert seen == {"in_transaction": False, "stored_models": ["gpt-4o-mini"]}
        gateway_client.update_key.assert_called_once_with(
            "gw-after-commit",
            timeout=auth_bridge.GATEWAY_KEY_NOTICE_TIMEOUT,
            sync_version=2,
            name="gw-after-commit",
            owner="",
            models=["gpt-4o-mini"],
            providers=[],
            metadata={"env": "prod", "org_id": str(organization.id)},
        )
        assert api_key.sync_version == 2
        assert _versions(key.pk) == (2, 2)

    def test_after_commit_failure_leaves_row_pending_then_swept(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-after-commit-fails")
        fake_gateway.answers["gw-after-commit-fails"] = [_no_answer()]

        api_key, pending = auth_bridge.update_key(key, allowed_models=["o1"])

        assert pending is True
        assert _versions(key.pk) == (2, 0)

        _sweep()

        assert fake_gateway.sent == [
            ("PUT", "gw-after-commit-fails", 2),
            ("PUT", "gw-after-commit-fails", 2),
        ]
        fields = fake_gateway.keys["gw-after-commit-fails"]["fields"]
        assert fields["models"] == ["o1"]
        assert _versions(key.pk) == (2, 2)

    def test_fast_path_404_leaves_row_pending(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-fast-404")
        fake_gateway.answers["gw-fast-404"] = [_answered(404, "key_not_found")]

        with structlog.testing.capture_logs() as logs:
            _, pending = auth_bridge.update_key(key, name="renamed")

        assert pending is True
        assert _versions(key.pk) == (2, 0)
        (entry,) = _logged(logs, "gateway_key_notice_failed")
        assert entry == {
            "event": "gateway_key_notice_failed",
            "log_level": "warning",
            "key_id": "gw-fast-404",
            "sync_version": 2,
            "status": "key_not_found",
        }

    def test_a_revoke_whose_notice_fails_is_swept_as_a_disable(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-revoke-swept")
        fake_gateway.answers["gw-revoke-swept"] = [_no_answer()]

        api_key, failed = auth_bridge.revoke_key(key)

        assert failed is True
        assert api_key.status == _stored(key).status == AgentccAPIKey.REVOKED
        _sweep()
        assert fake_gateway.sent == [
            ("DELETE", "gw-revoke-swept", 2),
            ("DELETE", "gw-revoke-swept", 2),
        ]
        assert fake_gateway.keys["gw-revoke-swept"]["disabled"] is True
        assert _versions(key.pk) == (2, 2)

    def test_an_update_after_a_revoke_is_refused(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-update-after-revoke")
        # A copy read before the revoke, as a request in flight has it.
        stale = AgentccAPIKey.no_workspace_objects.get(pk=key.pk)
        auth_bridge.revoke_key(key)

        with pytest.raises(auth_bridge.APIKeyRevoked):
            auth_bridge.update_key(stale, name="late")

        stored = _stored(key)
        assert (stored.name, stored.sync_version) == ("gw-update-after-revoke", 2)
        assert [notice[0] for notice in fake_gateway.sent] == ["DELETE"]

    def test_an_update_of_a_deleted_key_is_refused(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-update-after-delete")
        stale = AgentccAPIKey.no_workspace_objects.get(pk=key.pk)
        key.delete()

        with pytest.raises(auth_bridge.APIKeyRevoked):
            auth_bridge.update_key(stale, name="late")

        assert _stored(key).name == "gw-update-after-delete"
        assert fake_gateway.sent == []


def test_dropped_on_commit_callbacks_are_swept(
    organization, workspace, fake_gateway, django_capture_on_commit_callbacks
):
    # The change commits, but its notice never runs: the process ends after
    # the commit, or the commit raises after it is durable.
    key = _key(organization, workspace, "gw-dropped-callback")
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        _, pending = auth_bridge.update_key(key, name="renamed")

    assert len(callbacks) == 1
    assert pending is True
    assert fake_gateway.sent == []

    _sweep()

    assert fake_gateway.sent == [("PUT", "gw-dropped-callback", 2)]
    assert fake_gateway.keys["gw-dropped-callback"]["fields"]["name"] == "renamed"
    assert _versions(key.pk) == (2, 2)


class TestSweeper:
    def test_sweeper_sends_disable_for_deleted_row(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-sweep-deleted")
        _confirm(key.pk)
        # A soft delete, as the API's destroy and the admin do it.
        key.delete()

        _sweep()

        assert fake_gateway.sent == [("DELETE", "gw-sweep-deleted", 2)]
        assert _versions(key.pk) == (2, 2)

    def test_the_sweeper_sends_the_row_as_read_now(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-sweep-current")
        _rows().filter(pk=key.pk).update(allowed_models=["o1"])

        _sweep()

        # One notice, of the current state at the current version.
        assert fake_gateway.sent == [("PUT", "gw-sweep-current", 2)]
        assert fake_gateway.keys["gw-sweep-current"]["fields"]["models"] == ["o1"]

    def test_sweeper_never_gives_up(self, organization, workspace, fake_gateway, clock):
        key = _key(organization, workspace, "gw-sweep-never")
        fake_gateway.answers["gw-sweep-never"] = [_no_answer()] * 20

        for _ in range(20):
            clock.value += auth_bridge.NOTICE_SWEEP_BACKOFF_MAX_SECONDS + 1
            _sweep()
            assert _unconfirmed(key)
        clock.value += auth_bridge.NOTICE_SWEEP_BACKOFF_MAX_SECONDS + 1
        _sweep()

        assert not _unconfirmed(key)
        assert len(fake_gateway.sent) == 21
        assert _failed_runs() is None

    def test_sweeper_ends_run_when_gateway_gives_no_response(
        self, organization, workspace, fake_gateway
    ):
        keys = [_numbered(organization, workspace, n) for n in range(1, 4)]
        fake_gateway.otherwise = _no_answer()

        summary = _sweep()

        assert len(fake_gateway.sent) == 1
        assert all(_unconfirmed(key) for key in keys)
        assert summary["failed"] == 1
        assert _failed_runs()["count"] == 1

    def test_sweeper_backoff_grows_and_resets(
        self, organization, workspace, fake_gateway, clock
    ):
        _key(organization, workspace, "gw-sweep-backoff")
        fake_gateway.otherwise = _no_answer()

        _sweep()
        assert len(fake_gateway.sent) == 1
        # 30 s after one run ended early, then 60 s after two.
        clock.value += 29
        assert _sweep() == {"deferred": True}
        clock.value += 2
        _sweep()
        assert len(fake_gateway.sent) == 2
        clock.value += 59
        assert _sweep() == {"deferred": True}
        clock.value += 2
        _sweep()
        assert len(fake_gateway.sent) == 3
        assert _failed_runs()["count"] == 3
        # At most 300 s, however many runs ended early.
        cache.set(
            auth_bridge.NOTICE_SWEEP_FAILED_RUNS_KEY,
            {"count": 12, "at": clock.value},
        )
        clock.value += 299
        assert _sweep() == {"deferred": True}
        clock.value += 2
        fake_gateway.otherwise = None
        _sweep()

        assert len(fake_gateway.sent) == 4
        assert _failed_runs() is None
        # The next run waits for nothing.
        _key(organization, workspace, "gw-sweep-backoff-next")
        _sweep()
        assert len(fake_gateway.sent) == 5

    def test_one_failing_row_never_starves_the_others(
        self, organization, workspace, fake_gateway
    ):
        first, second, third = [
            _numbered(organization, workspace, n) for n in range(1, 4)
        ]
        fake_gateway.answers[first.gateway_key_id] = [_answered(503)] * 2

        _sweep()

        assert _unconfirmed(first)
        assert not _unconfirmed(second)
        assert not _unconfirmed(third)
        assert _failed_runs() is None

    def test_a_run_ended_by_server_errors_starts_the_next_after_them(
        self, organization, workspace, fake_gateway, clock
    ):
        keys = [_numbered(organization, workspace, n) for n in range(1, 7)]
        for key in keys[:5]:
            fake_gateway.answers[key.gateway_key_id] = [_answered(503)] * 2

        _sweep()

        sent = [key_id for _, key_id, _ in fake_gateway.sent]
        assert sent == [key.gateway_key_id for key in keys[:5]]
        assert _unconfirmed(keys[5])
        assert _failed_runs()["count"] == 1

        clock.value += auth_bridge.NOTICE_SWEEP_BACKOFF_SECONDS + 1
        _sweep()

        # The last run ended at the fifth key, so this one starts after it.
        assert fake_gateway.sent[5][1] == keys[5].gateway_key_id
        assert not _unconfirmed(keys[5])

    def test_key_not_found_404_stays_pending_until_a_2xx(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-sweep-not-found")
        not_found = _answered(404, "key_not_found")
        fake_gateway.answers["gw-sweep-not-found"] = [not_found] * 3

        for _ in range(3):
            summary = _sweep()
            assert summary["not_found"] == 1
            assert _unconfirmed(key)
            assert _failed_runs() is None
        _sweep()

        assert not _unconfirmed(key)
        assert len(fake_gateway.sent) == 4

    def test_key_not_found_404_never_delays_other_rows(
        self, organization, workspace, fake_gateway
    ):
        missing = _numbered(organization, workspace, 1)
        others = [_numbered(organization, workspace, n) for n in (2, 3)]
        not_found = _answered(404, "key_not_found")
        fake_gateway.answers[missing.gateway_key_id] = [not_found] * 2

        for _ in range(2):
            summary = _sweep()
            assert summary["failed"] == 0
            assert _failed_runs() is None

        assert _unconfirmed(missing)
        assert not any(_unconfirmed(key) for key in others)

    def test_route_404_without_code_ends_the_run(
        self, organization, workspace, fake_gateway
    ):
        keys = [_numbered(organization, workspace, n) for n in (1, 2)]
        fake_gateway.otherwise = _answered(404)

        _sweep()

        assert len(fake_gateway.sent) == 1
        assert all(_unconfirmed(key) for key in keys)
        assert _failed_runs()["count"] == 1

    def test_a_redirect_is_never_an_ack(
        self, organization, workspace, real_client, http_requests
    ):
        key = _key(organization, workspace, "gw-sweep-redirect")
        http_requests.return_value = _response(302, {})

        _sweep()

        assert http_requests.call_count == 1
        assert _unconfirmed(key)
        assert _failed_runs()["count"] == 1

    def test_another_4xx_leaves_the_row_and_the_run_goes_on(
        self, organization, workspace, fake_gateway
    ):
        refused, accepted = [_numbered(organization, workspace, n) for n in (1, 2)]
        fake_gateway.answers[refused.gateway_key_id] = [_answered(400)]

        summary = _sweep()

        assert _unconfirmed(refused)
        assert not _unconfirmed(accepted)
        assert summary["failed_keys"] == [[refused.gateway_key_id, 1, 400]]
        assert _failed_runs() is None

    def test_a_notice_that_cannot_be_built_never_ends_the_run(
        self, organization, workspace, fake_gateway
    ):
        broken, fine = [_numbered(organization, workspace, n) for n in (1, 2)]
        fake_gateway.answers[broken.gateway_key_id] = [ValueError("bad field")]

        summary = _sweep()

        assert _unconfirmed(broken)
        assert not _unconfirmed(fine)
        assert summary["failed_keys"] == [[broken.gateway_key_id, 1, "error"]]
        assert _failed_runs() is None

    def test_update_notice_body_has_only_update_contract_fields(
        self, organization, workspace, real_client, http_requests
    ):
        key = _key(organization, workspace, "gw-sweep-body")
        _confirm(key.pk)
        # Edits only a walk row carries; they still raise the version.
        _rows().filter(pk=key.pk).update(
            expires_at=timezone.now() + timedelta(days=10), key_hash="b" * 64
        )

        _sweep()

        (request,) = http_requests.call_args_list
        assert request.args[0] == "PUT"
        assert set(request.kwargs["json"]) == UPDATE_FIELDS
        assert request.kwargs["params"] == {"sync_version": "2"}
        assert not _unconfirmed(key)

    def test_sweeper_logs_key_id_version_and_status_only(
        self, organization, workspace, fake_gateway
    ):
        key = _key(
            organization,
            workspace,
            "gw-sweep-logs",
            key_hash="f" * 64,
            key_prefix="sk-logprefix",
            metadata={"env": "logged-nowhere"},
        )
        fake_gateway.answers["gw-sweep-logs"] = [_answered(503)]

        with structlog.testing.capture_logs() as logs:
            summary = _sweep()

        text = repr(logs) + repr(summary)
        for never_logged in (
            "upstream body text",
            "gateway.internal",
            "f" * 64,
            "sk-logprefix",
            "logged-nowhere",
        ):
            assert never_logged not in text
        (entry,) = _logged(logs, "gateway_key_notice_failed")
        assert entry == {
            "event": "gateway_key_notice_failed",
            "log_level": "warning",
            "key_id": "gw-sweep-logs",
            "sync_version": 1,
            "status": 503,
        }
        (result,) = _logged(logs, "gateway_key_notice_sweep_result")
        assert result["failed_keys"] == [[key.gateway_key_id, 1, 503]]
        assert (result["sent"], result["acked"], result["failed"]) == (1, 0, 1)

    def test_unconfirmed_rows_are_counted_and_warned_after_five_minutes(
        self, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-sweep-old")
        _rows().filter(pk=key.pk).update(
            updated_at=timezone.now() - timedelta(seconds=400)
        )
        fake_gateway.otherwise = _answered(503)

        with structlog.testing.capture_logs() as logs:
            _sweep()

        (pending,) = _logged(logs, "gateway_key_notices_pending")
        assert pending["log_level"] == "warning"
        assert pending["count"] >= 1
        assert pending["oldest_age_seconds"] >= 400

    def test_an_unreadable_cache_never_delays_delivery(
        self, organization, workspace, fake_gateway, monkeypatch
    ):
        key = _key(organization, workspace, "gw-sweep-no-cache")

        def unreadable(*args, **kwargs):
            raise ConnectionError("cache unreachable")

        monkeypatch.setattr(
            auth_bridge,
            "cache",
            SimpleNamespace(get=unreadable, set=unreadable, delete=unreadable),
        )

        _sweep()

        assert not _unconfirmed(key)

    def test_ack_is_monotonic_under_out_of_order_acks(self, organization, workspace):
        key = _key(organization, workspace, "gw-ack-order", sync_version=3)

        auth_bridge._ack(key.pk, 3)
        auth_bridge._ack(key.pk, 2)
        assert _versions(key.pk) == (3, 3)

        _rows().filter(pk=key.pk).update(name="renamed")
        # A late ack of the older version leaves the newer one to be sent.
        auth_bridge._ack(key.pk, 3)
        assert _versions(key.pk) == (4, 3)

    def test_a_deleted_row_beside_a_live_row_never_sends_a_disable(
        self, organization, workspace, fake_gateway
    ):
        deleted = _key(organization, workspace, "gw-pair", deleted=True, sync_version=4)
        live = _key(organization, workspace, "gw-pair")
        # The deleted row is even edited after the live row was created.
        _rows().filter(pk=deleted.pk).update(name="edited-after-delete")
        assert (_versions(deleted.pk), _versions(live.pk)) == ((6, 0), (5, 0))

        _sweep()

        # Only the live row's state is sent, and the one ack clears both.
        assert fake_gateway.sent == [("PUT", "gw-pair", 5)]
        assert fake_gateway.keys["gw-pair"]["disabled"] is False
        assert (_versions(deleted.pk), _versions(live.pk)) == ((6, 6), (5, 5))

    def test_a_key_with_only_deleted_rows_sends_its_highest_rows_disable(
        self, organization, workspace, fake_gateway
    ):
        older = _key(organization, workspace, "gw-gone", deleted=True, sync_version=2)
        newer = _key(organization, workspace, "gw-gone", deleted=True)

        _sweep()

        assert fake_gateway.sent == [("DELETE", "gw-gone", 3)]
        assert (_versions(older.pk), _versions(newer.pk)) == ((2, 2), (3, 3))


class TestSyncKeys:
    """sync_keys reads every row of a key, deleted ones included, never
    creates or re-activates a key Django has only as revoked or deleted,
    and sends the gateway nothing itself."""

    @staticmethod
    def _gateway_reports_active(gateway_client, organization, *key_ids):
        gateway_client.list_keys.return_value = {
            "data": [
                {
                    "id": key_id,
                    "key_prefix": "sk-agentcc-k",
                    "status": "active",
                    "metadata": {"org_id": str(organization.id)},
                }
                for key_id in key_ids
            ]
        }

    @pytest.mark.parametrize("confirmed", [True, False])
    def test_sync_keys_skips_soft_deleted_key(
        self, organization, workspace, gateway_client, confirmed
    ):
        row = _key(
            organization, workspace, "gw-sync-deleted", deleted=True, sync_version=3
        )
        if confirmed:
            _confirm(row.pk)
        self._gateway_reports_active(gateway_client, organization, "gw-sync-deleted")

        with structlog.testing.capture_logs() as logs:
            auth_bridge.sync_keys(org=organization)

        (stored,) = _rows().filter(gateway_key_id="gw-sync-deleted")
        assert stored.pk == row.pk
        assert stored.deleted is True
        # Confirmed: one raise, so the sweeper sends a disable above it.
        # Unconfirmed: no write at all; the sweeper already sends it.
        assert _versions(row.pk) == ((4, 3) if confirmed else (3, 0))
        gateway_client.revoke_key.assert_not_called()
        gateway_client.update_key.assert_not_called()
        entries = _logged(logs, "sync_keys_skip_deleted")
        assert [entry["key_id"] for entry in entries] == ["gw-sync-deleted"]
        assert set(entries[0]) == {"event", "log_level", "key_id"}

    @pytest.mark.parametrize("confirmed", [True, False])
    def test_sync_keys_repair_bumps_when_notified_and_gateway_active(
        self, organization, workspace, gateway_client, confirmed
    ):
        row = _key(
            organization,
            workspace,
            "gw-sync-revoked",
            status=AgentccAPIKey.REVOKED,
        )
        if confirmed:
            _confirm(row.pk)
        self._gateway_reports_active(gateway_client, organization, "gw-sync-revoked")

        auth_bridge.sync_keys(org=organization)

        stored = _stored(row)
        assert stored.status == AgentccAPIKey.REVOKED
        assert _versions(row.pk) == ((2, 1) if confirmed else (1, 0))
        gateway_client.revoke_key.assert_not_called()

    def test_sync_keys_raises_the_live_revoked_row_beside_a_higher_deleted_one(
        self, organization, workspace, gateway_client
    ):
        deleted = _key(
            organization, workspace, "gw-sync-pair", deleted=True, sync_version=2
        )
        live = _key(
            organization, workspace, "gw-sync-pair", status=AgentccAPIKey.REVOKED
        )
        _rows().filter(pk=deleted.pk).update(name="edited-after-delete")
        _confirm(deleted.pk)
        _confirm(live.pk)
        assert (_versions(deleted.pk), _versions(live.pk)) == ((4, 4), (3, 3))
        self._gateway_reports_active(gateway_client, organization, "gw-sync-pair")

        auth_bridge.sync_keys(org=organization)

        # The live row speaks for the key, so it is the one raised, above
        # every row of the key.
        assert _versions(live.pk) == (5, 3)
        assert _versions(deleted.pk) == (4, 4)
        gateway = FakeGateway()
        auth_bridge._sweep(gateway)
        assert gateway.sent == [("DELETE", "gw-sync-pair", 5)]

    def test_sync_keys_inserts_an_unknown_key_unconfirmed(
        self, organization, gateway_client
    ):
        self._gateway_reports_active(gateway_client, organization, "gw-sync-unknown")

        auth_bridge.sync_keys(org=organization)

        (row,) = _rows().filter(gateway_key_id="gw-sync-unknown")
        assert (row.sync_version, row.gateway_notified_version) == (1, 0)
        assert row.status == AgentccAPIKey.ACTIVE
        gateway_client.revoke_key.assert_not_called()
        gateway_client.update_key.assert_not_called()

    def test_a_revoke_the_gateway_reports_is_saved_and_raised(
        self, organization, workspace, gateway_client
    ):
        row = _key(organization, workspace, "gw-sync-gateway-revoked")
        _confirm(row.pk)
        gateway_client.list_keys.return_value = {
            "data": [
                {
                    "id": "gw-sync-gateway-revoked",
                    "key_prefix": "sk-agentcc-k",
                    "status": "revoked",
                    "metadata": {"org_id": str(organization.id)},
                }
            ]
        }

        auth_bridge.sync_keys(org=organization)

        stored = _stored(row)
        assert stored.status == AgentccAPIKey.REVOKED
        assert _versions(row.pk) == (2, 1)


def _backend_pid():
    """The Postgres backend of this thread's database connection."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def _blocked_by_this_connection(pid, thread):
    """Whether backend ``pid`` comes to wait for a lock this thread's
    connection has, before ``thread`` ends or WAIT_SECONDS pass."""
    own_pid = _backend_pid()
    deadline = time.monotonic() + WAIT_SECONDS
    with connection.cursor() as cursor:
        while thread.is_alive() and time.monotonic() < deadline:
            cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [own_pid, pid])
            if cursor.fetchone()[0]:
                return True
            thread.join(0.05)
    return False


@pytest.mark.django_db(transaction=True)
def test_a_revoke_during_an_update_ends_above_it_and_the_gateway_disabled(
    organization, workspace, fake_gateway, monkeypatch
):
    key = _key(organization, workspace, "gw-b1")
    # The revoke's own notice gets no answer: the sweeper sends it.
    fake_gateway.answers[("DELETE", "gw-b1")] = [_no_answer()]
    revoker = {}
    started = threading.Event()

    def revoke():
        try:
            revoker["pid"] = _backend_pid()
            started.set()
            revoker["result"] = auth_bridge.revoke_key(
                AgentccAPIKey.no_workspace_objects.get(pk=key.pk)
            )
        except Exception as error:  # noqa: BLE001 - reported by the test below
            revoker["error"] = error
        finally:
            started.set()
            connection.close()

    thread = threading.Thread(target=revoke, daemon=True)
    platform_key_metadata = auth_bridge.platform_key_metadata

    def metadata_while_the_row_is_locked(*args, **kwargs):
        # update_key has the key's row locked here. The revoke starts now, on
        # its own connection, and waits for that row.
        if thread.ident is None:
            thread.start()
            assert started.wait(WAIT_SECONDS)
            blocked = False
            if "pid" in revoker:
                blocked = _blocked_by_this_connection(revoker["pid"], thread)
            revoker["blocked"] = blocked
        return platform_key_metadata(*args, **kwargs)

    monkeypatch.setattr(
        auth_bridge, "platform_key_metadata", metadata_while_the_row_is_locked
    )
    try:
        api_key, pending = auth_bridge.update_key(key, metadata={"env": "prod"})
    finally:
        if thread.ident is not None:
            thread.join(WAIT_SECONDS)

    assert not thread.is_alive()
    assert "error" not in revoker, revoker.get("error")
    assert revoker["blocked"]
    revoked, failed = revoker["result"]
    assert (api_key.sync_version, revoked.sync_version) == (2, 3)
    assert (pending, failed) == (False, True)
    assert _stored(key).status == AgentccAPIKey.REVOKED

    _sweep()

    assert ("DELETE", "gw-b1", 3) in fake_gateway.sent
    assert fake_gateway.keys["gw-b1"] == {
        "version": 3,
        "disabled": True,
        "fields": None,
    }
    # The update's notice, arriving again late, changes nothing.
    fake_gateway.update_key("gw-b1", sync_version=2, name="gw-b1")
    assert fake_gateway.keys["gw-b1"]["disabled"] is True
    assert _versions(key.pk) == (3, 3)


class _OldGatewayFleet:
    """Two replicas of a gateway that predates versions, behind a load
    balancer that sends each key's notices to them in turn.

    A replica ignores the sync_version parameter, refuses a body field
    outside the update contract with a 400, and answers 404 key_not_found
    for a key it lacks. Once ``upgraded``, every replica answers as a new
    gateway does: a versioned notice for a key it lacks is recorded, and
    answered 200.
    """

    def __init__(self, *replicas):
        self.replicas = replicas
        self.turns = {}
        self.upgraded = False
        self.requests = []

    def request(self, method, url, **kwargs):
        key_id = url.rsplit("/", 1)[1]
        turn = self.turns.get(key_id, 0)
        self.turns[key_id] = turn + 1
        replica = self.replicas[turn % len(self.replicas)]
        body = kwargs.get("json")
        self.requests.append((method, key_id, kwargs.get("params"), body))
        if method == "PUT" and set(body) - UPDATE_FIELDS:
            return _response(400, {"error": {"code": "invalid_request"}})
        if self.upgraded or key_id in replica:
            return _response(200, {"id": key_id})
        return _response(404, {"error": {"code": "key_not_found"}})


@pytest.fixture
def old_gateway_fleet(real_client):
    """auth_bridge's gateway, as two old replicas (see _OldGatewayFleet);
    only the second has gw-old-held."""
    fleet = _OldGatewayFleet(set(), {"gw-old-held"})
    with patch("agentcc.services.gateway_client.httpx.Client") as client_cls:
        transport = MagicMock()
        transport.__enter__ = MagicMock(return_value=transport)
        transport.__exit__ = MagicMock(return_value=False)
        transport.request.side_effect = fleet.request
        client_cls.return_value = transport
        yield fleet


class TestMixedVersions:
    def test_an_old_fleets_404_is_sent_again_until_a_replica_with_the_key_confirms(
        self, organization, workspace, old_gateway_fleet
    ):
        held = _key(organization, workspace, "gw-old-held")
        nowhere = _key(organization, workspace, "gw-old-nowhere")

        _sweep()
        # Both reached the replica without them.
        assert _unconfirmed(held)
        assert _unconfirmed(nowhere)
        _sweep()
        # The replica with the key confirmed it.
        assert not _unconfirmed(held)
        assert _unconfirmed(nowhere)
        _sweep()
        assert _unconfirmed(nowhere)
        assert _failed_runs() is None

        old_gateway_fleet.upgraded = True
        _sweep()

        assert not _unconfirmed(nowhere)
        for method, _, params, body in old_gateway_fleet.requests:
            assert method == "PUT"
            assert params == {"sync_version": "1"}
            assert set(body) == UPDATE_FIELDS

    def test_code_rollback_writes_are_filled_raised_and_swept(
        self, organization, workspace, fake_gateway
    ):
        existing = _key(organization, workspace, "gw-rollback-existing")
        _confirm(existing.pk)
        inserted = uuid.uuid4()

        # An older release of this code knows neither version column.
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO agentcc_api_key (id, created_at, updated_at, deleted, "
                "organization_id, workspace_id, gateway_key_id, key_prefix, "
                "key_hash, name, owner, status, allowed_models, "
                "allowed_providers, metadata) VALUES (%s, now(), now(), false, "
                "%s, %s, %s, '', %s, %s, '', 'active', '[]'::jsonb, "
                "'[]'::jsonb, '{}'::jsonb)",
                [
                    inserted,
                    organization.id,
                    workspace.id,
                    "gw-rollback-new",
                    "c" * 64,
                    "gw-rollback-new",
                ],
            )
            cursor.execute(
                "UPDATE agentcc_api_key SET name = %s, updated_at = now() "
                "WHERE id = %s",
                ["renamed-by-older-code", existing.pk],
            )

        assert _versions(inserted) == (1, 0)
        assert _versions(existing.pk) == (2, 1)

        _sweep()

        assert ("PUT", "gw-rollback-new", 1) in fake_gateway.sent
        assert ("PUT", "gw-rollback-existing", 2) in fake_gateway.sent
        assert _versions(inserted) == (1, 1)
        assert _versions(existing.pk) == (2, 2)


@pytest.mark.django_db(transaction=True)
class TestAPIKeyViewGatewayPending:
    """PATCH /agentcc/api-keys/<id>/ and POST /agentcc/api-keys/<id>/revoke/
    when the gateway has yet to confirm the change: saved, with a warning."""

    def test_patch_succeeds_with_a_warning_when_the_notice_fails(
        self, auth_client, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-view-pending")
        fake_gateway.answers["gw-view-pending"] = [_no_answer()]

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"allowed_models": ["gpt-4o-mini"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["warning"] == UPDATE_GATEWAY_PENDING_WARNING
        assert result["allowed_models"] == ["gpt-4o-mini"]
        assert _stored(key).allowed_models == ["gpt-4o-mini"]
        assert _unconfirmed(key)

    def test_patch_has_no_warning_once_the_gateway_confirms(
        self, auth_client, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-view-confirmed")

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"allowed_models": ["gpt-4o-mini"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert "warning" not in response.json()["result"]
        assert fake_gateway.sent == [("PUT", "gw-view-confirmed", 2)]

    def test_revoke_succeeds_with_a_warning_when_the_notice_fails(
        self, auth_client, organization, workspace, fake_gateway
    ):
        key = _key(organization, workspace, "gw-view-revoke-pending")
        fake_gateway.answers["gw-view-revoke-pending"] = [_no_answer()]

        response = auth_client.post(f"/agentcc/api-keys/{key.id}/revoke/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["warning"] == REVOKE_GATEWAY_PENDING_WARNING
        assert result["status"] == AgentccAPIKey.REVOKED
        assert _unconfirmed(key)

    def test_patch_of_a_key_revoked_meanwhile_is_refused(
        self, auth_client, organization, workspace
    ):
        key = _key(organization, workspace, "gw-view-revoked-meanwhile")

        with patch(
            "agentcc.views.api_key.auth_bridge.update_key",
            side_effect=auth_bridge.APIKeyRevoked(REVOKED_KEY_UPDATE_MESSAGE),
        ):
            response = auth_client.patch(
                f"/agentcc/api-keys/{key.id}/",
                {"name": "late"},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert REVOKED_KEY_UPDATE_MESSAGE in response.json()["result"]
