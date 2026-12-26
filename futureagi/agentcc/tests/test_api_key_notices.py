"""Versioned API key notices: the sweep and the key sync's versions map.

A change the gateway has not confirmed is sent at its version, built from the
key's row as read now, until the gateway confirms it; a notice that fails
leaves it for the next run.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone
from rest_framework.test import APIClient

from agentcc.models import AgentccAPIKey
from agentcc.services import key_notices
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _fresh_sweep_state():
    for state in (
        key_notices.NOTICE_SWEEP_CURSOR_KEY,
        key_notices.NOTICE_SWEEP_FAILED_RUNS_KEY,
    ):
        cache.delete(state)
    yield


def _rows():
    return AgentccAPIKey._base_manager.using("default")


def _key(organization, workspace, gateway_key_id, **fields):
    fields.setdefault("key_hash", "a" * 64)
    fields.setdefault("name", gateway_key_id)
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        organization=organization,
        workspace=workspace,
        **fields,
    )


def _versions(pk):
    row = _rows().get(pk=pk)
    return row.sync_version, row.gateway_notified_version


def _confirmed(organization, workspace, gateway_key_id, **fields):
    key = _key(organization, workspace, gateway_key_id, **fields)
    _rows().filter(pk=key.pk).update(gateway_notified_version=F("sync_version"))
    return key


def _client():
    return MagicMock(spec=GatewayClient)


def _error(status, code=None):
    return GatewayClientError("gateway said no", status_code=status, error_code=code)


def test_a_changed_key_is_sent_at_its_version_and_confirmed(organization, workspace):
    key = _confirmed(organization, workspace, "gw-notice-update")
    expires_at = timezone.now() + timedelta(days=1)
    _rows().filter(pk=key.pk).update(
        name="renamed", metadata_enforcement="reject", expires_at=expires_at
    )
    assert _versions(key.pk) == (2, 1)
    client = _client()

    summary = key_notices.sweep(client)

    client.update_key.assert_called_once()
    args, kwargs = client.update_key.call_args
    assert args == ("gw-notice-update",)
    assert kwargs["sync_version"] == 2
    assert kwargs["name"] == "renamed"
    assert kwargs["metadata_enforcement"] == "reject"
    assert kwargs["expires_at"] == expires_at
    assert kwargs["metadata"]["org_id"] == str(organization.id)
    assert "user_id" not in kwargs["metadata"]
    assert summary["acked"] == 1
    assert _versions(key.pk) == (2, 2)

    # Confirmed: the next run sends nothing.
    client.reset_mock()
    key_notices.sweep(client)
    client.update_key.assert_not_called()


def test_a_revoked_key_is_disabled_at_its_version(organization, workspace):
    key = _confirmed(organization, workspace, "gw-notice-revoke")
    _rows().filter(pk=key.pk).update(status=AgentccAPIKey.REVOKED)
    client = _client()

    key_notices.sweep(client)

    client.revoke_key.assert_called_once_with(
        "gw-notice-revoke",
        sync_version=2,
        timeout=key_notices.GATEWAY_KEY_NOTICE_TIMEOUT,
    )
    client.update_key.assert_not_called()
    assert _versions(key.pk) == (2, 2)


@pytest.mark.parametrize(
    "error",
    [_error(404, "key_not_found"), _error(503, "key_not_held_tombstoned")],
    ids=["not-held", "tombstoned"],
)
def test_a_disable_the_gateway_already_has_is_confirmed(organization, workspace, error):
    key = _confirmed(organization, workspace, "gw-notice-gone")
    _rows().filter(pk=key.pk).update(status=AgentccAPIKey.REVOKED)
    client = _client()
    client.revoke_key.side_effect = error

    key_notices.sweep(client)

    assert _versions(key.pk) == (2, 2)


def test_a_replica_without_the_key_is_given_it_by_hash(organization, workspace):
    key = _confirmed(organization, workspace, "gw-notice-import")
    _rows().filter(pk=key.pk).update(owner="someone")
    client = _client()
    client.update_key.side_effect = _error(404, "key_not_found")

    key_notices.sweep(client)

    client.import_keys.assert_called_once()
    [payload] = client.import_keys.call_args.args[0]
    assert payload["id"] == "gw-notice-import"
    assert "sync_version" not in payload
    assert _versions(key.pk) == (2, 2)


def test_a_failed_notice_stays_pending_and_backs_off(organization, workspace):
    key = _confirmed(organization, workspace, "gw-notice-down")
    _rows().filter(pk=key.pk).update(name="renamed")
    client = _client()
    client.update_key.side_effect = _error(None)

    summary = key_notices.sweep(client)

    assert summary["failed"] == 1
    assert _versions(key.pk) == (2, 1)
    # The next run waits rather than send again at once.
    client.reset_mock()
    assert key_notices.sweep(client) == {"deferred": True}
    client.update_key.assert_not_called()

    # Once the wait is over and the gateway answers, the change is confirmed.
    cache.delete(key_notices.NOTICE_SWEEP_FAILED_RUNS_KEY)
    client.update_key.side_effect = None
    key_notices.sweep(client)
    assert _versions(key.pk) == (2, 2)


def test_server_errors_leave_the_key_pending(organization, workspace):
    key = _confirmed(organization, workspace, "gw-notice-5xx")
    _rows().filter(pk=key.pk).update(name="renamed")
    client = _client()
    client.update_key.side_effect = _error(503, "revocation_not_broadcast")

    key_notices.sweep(client)

    assert _versions(key.pk) == (2, 1)


def test_the_notice_is_built_from_the_live_row(organization, workspace):
    old = _key(organization, workspace, "gw-notice-rows")
    old.delete()
    live = _key(organization, workspace, "gw-notice-rows", name="live-row")
    client = _client()

    key_notices.sweep(client)

    client.revoke_key.assert_not_called()
    assert client.update_key.call_count == 1
    assert client.update_key.call_args.kwargs["name"] == "live-row"
    live_version = _versions(live.pk)[0]
    assert client.update_key.call_args.kwargs["sync_version"] == live_version
    assert _versions(live.pk) == (live_version, live_version)
    old_version = _versions(old.pk)[0]
    assert _versions(old.pk) == (old_version, old_version)


def test_a_confirmed_key_is_not_sent(organization, workspace):
    _confirmed(organization, workspace, "gw-notice-quiet")
    client = _client()

    summary = key_notices.sweep(client)

    assert summary["sent"] == 0
    client.update_key.assert_not_called()
    client.revoke_key.assert_not_called()


def test_the_key_sync_lists_each_keys_version(organization, workspace):
    key = _confirmed(organization, workspace, "gw-notice-bulk")
    _rows().filter(pk=key.pk).update(name="renamed")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")

    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        body = client.get("/agentcc/api-keys/bulk/").json()

    assert body["versions"]["gw-notice-bulk"] == 2
    served = [item for item in body["result"] if item["id"] == "gw-notice-bulk"]
    assert served and "sync_version" not in served[0]


def test_the_sweep_is_scheduled_one_run_at_a_time():
    from temporalio.client import ScheduleOverlapPolicy

    from tfc.temporal.schedules import ALL_SCHEDULES
    from tfc.temporal.schedules.agentcc_key_notices import (
        GATEWAY_KEY_NOTICES_SCHEDULE_ID,
    )

    [schedule] = [
        s for s in ALL_SCHEDULES if s.schedule_id == GATEWAY_KEY_NOTICES_SCHEDULE_ID
    ]
    assert schedule.activity_name == "sweep_gateway_key_notices_activity"
    assert schedule.overlap_policy == ScheduleOverlapPolicy.SKIP


def test_a_versioned_notice_carries_its_version_as_a_query_parameter():
    client = GatewayClient("http://gateway.invalid", admin_token="t")
    with patch.object(client, "_request", return_value={}) as request:
        client.revoke_key("gw-1", sync_version=4, timeout=3.0)
        client.update_key("gw-1", sync_version=5, name="n")
        client.revoke_key("gw-1")

    revoke, update, plain = request.call_args_list
    assert revoke.kwargs == {"params": {"sync_version": "4"}, "timeout": 3.0}
    assert update.kwargs["params"] == {"sync_version": "5"}
    assert update.kwargs["json_body"] == {"name": "n"}
    assert plain.args == ("DELETE", "/-/keys/gw-1") and plain.kwargs == {}


def test_sweep_resends_immediately_when_key_narrows_in_flight(organization, workspace):
    key = _confirmed(organization, workspace, "gw-notice-rollout")
    _rows().filter(pk=key.pk).update(allowed_models=["gpt-4o", "claude-3"])
    v_wide, _ = _versions(key.pk)

    applied_models = []

    def simulate_older_gateway_update(gateway_key_id, **kwargs):
        # Older gateway ignores sync_version and applies the payload as received.
        applied_models.append((kwargs["sync_version"], list(kwargs["models"])))
        if kwargs["sync_version"] == v_wide:
            # Concurrent narrowing commit lands while the wider notice is in flight.
            _rows().filter(pk=key.pk).update(allowed_models=["gpt-4o"])
        return {}

    client = _client()
    client.update_key.side_effect = simulate_older_gateway_update

    summary = key_notices.sweep(client)

    v_narrow, notified = _versions(key.pk)
    assert v_narrow > v_wide
    assert notified == v_narrow
    assert summary["sent"] == 2
    assert summary["acked"] == 2
    assert applied_models == [
        (v_wide, ["gpt-4o", "claude-3"]),
        (v_narrow, ["gpt-4o"]),
    ]


def test_sweep_exhausting_version_resends_does_not_fail_or_abort(
    organization, workspace
):
    key = _confirmed(organization, workspace, "gw-notice-churn")
    _rows().filter(pk=key.pk).update(allowed_models=["m0"])
    calls = 0

    def churn_during_send(gateway_key_id, **kwargs):
        nonlocal calls
        calls += 1
        _rows().filter(pk=key.pk).update(allowed_models=[f"m{calls}"])
        return {}

    client = _client()
    client.update_key.side_effect = churn_during_send

    summary = key_notices.sweep(client)

    expected = key_notices.MAX_VERSION_RESENDS + 1
    assert summary["sent"] == expected
    assert summary["acked"] == expected
    assert summary["failed"] == 0
    assert summary["failed_keys"] == []
    assert cache.get(key_notices.NOTICE_SWEEP_FAILED_RUNS_KEY) is None
