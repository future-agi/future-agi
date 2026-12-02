"""Datadog sync exports persisted request logs without inventing model fields."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import pytest
import requests

from agentcc.models import AgentccRequestLog
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
    SyncLog,
    SyncStatus,
)
from integrations.services.credentials import CredentialManager
from integrations.temporal.activities import (
    DATADOG_EXPORTED_UNTIL_KEY,
    DATADOG_PENDING_KEY,
    _export_run_lock,
    _ExportLock,
    _sync_export_integration,
    sync_integration_connection,
)

BASE = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def datadog_connection(integration_connection):
    connection = integration_connection
    connection.platform = IntegrationPlatform.DATADOG
    connection.project = None
    connection.last_synced_at = datetime.now(UTC) - timedelta(minutes=5)
    connection.encrypted_credentials = CredentialManager.encrypt(
        {"api_key": "test-datadog-key", "site": "us1"}
    )
    connection.save(
        update_fields=["platform", "project", "last_synced_at", "encrypted_credentials"]
    )
    return connection


@pytest.mark.django_db(transaction=True)
def test_datadog_sync_exports_request_log(datadog_connection):
    connection = datadog_connection
    checkpoint = connection.last_synced_at
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=connection.organization,
        workspace=connection.workspace,
        request_id="datadog-request-1",
        model="gpt-4o-mini",
        provider="openai",
        resolved_model="gpt-4o-mini",
        started_at=checkpoint + timedelta(minutes=1),
        latency_ms=123,
        input_tokens=10,
        output_tokens=5,
        total_tokens=15,
        cost=Decimal("0.001500"),
        status_code=200,
    )
    # Exports cover rows written before the settle margin; place this one there.
    AgentccRequestLog.no_workspace_objects.filter(pk=log.pk).update(
        created_at=checkpoint + timedelta(minutes=1)
    )

    with patch("integrations.services.datadog_service.requests.post") as post:
        sync_integration_connection(str(connection.id))

    sync_log = SyncLog.objects.get(connection=connection)
    assert sync_log.error_message is None
    assert sync_log.status == SyncStatus.SUCCESS
    assert sync_log.traces_fetched == 1
    assert sync_log.traces_created == 1
    assert sync_log.spans_synced == 5
    connection.refresh_from_db()
    assert connection.status == ConnectionStatus.ACTIVE
    assert connection.status_message == ""
    assert connection.last_synced_at > checkpoint

    assert post.call_count == 2
    logs_call, metrics_call = post.call_args_list
    assert logs_call.args == ("https://http-intake.logs.datadoghq.com/api/v2/logs",)
    assert logs_call.kwargs["headers"]["DD-API-KEY"] == "test-datadog-key"
    (payload,) = logs_call.kwargs["json"]
    assert payload["ddtags"] == "model:gpt-4o-mini,provider:openai,status_code:200"
    assert payload["status"] == "info"
    assert payload["date"] == log.started_at.isoformat()
    assert payload["attributes"]["request_id"] == log.request_id
    assert payload["attributes"]["total_tokens"] == 15
    assert payload["attributes"]["cost"] == 0.0015
    assert metrics_call.args == ("https://api.datadoghq.com/api/v2/series",)
    assert {
        series["metric"]: series["points"][0]["value"]
        for series in metrics_call.kwargs["json"]["series"]
    } == {
        "agentcc.gateway.requests": 1,
        "agentcc.gateway.latency_ms": 123.0,
        "agentcc.gateway.input_tokens": 10,
        "agentcc.gateway.output_tokens": 5,
        "agentcc.gateway.cost": 0.0015,
    }


@pytest.mark.django_db(transaction=True)
def test_datadog_sync_empty_window_still_advances_checkpoint(datadog_connection):
    connection = datadog_connection
    checkpoint = connection.last_synced_at

    with patch("integrations.services.datadog_service.requests.post") as post:
        sync_integration_connection(str(connection.id))

    post.assert_not_called()
    sync_log = SyncLog.objects.get(connection=connection)
    assert sync_log.status == SyncStatus.NO_NEW_DATA
    assert sync_log.error_message is None
    assert sync_log.traces_fetched == 0
    assert sync_log.spans_synced == 0
    connection.refresh_from_db()
    assert connection.status == ConnectionStatus.ACTIVE
    assert connection.last_synced_at > checkpoint


# ---------------------------------------------------------------------------
# Non-overlapping windows and one exporter per connection
# ---------------------------------------------------------------------------


@pytest.fixture
def windowed(integration_connection):
    """Datadog connection last synced at BASE, with a recording sink."""
    connection = integration_connection
    connection.platform = IntegrationPlatform.DATADOG
    connection.project = None
    connection.last_synced_at = BASE
    connection.sync_cursor = {"unrelated": "preserve"}
    connection.save(
        update_fields=["platform", "project", "last_synced_at", "sync_cursor"]
    )
    service = Mock()
    service.export_logs.side_effect = lambda credentials, logs: {"sent": len(logs)}
    service.export_metrics.side_effect = lambda credentials, series: {
        "sent": len(series)
    }
    with patch(
        "integrations.services.base.get_integration_service", return_value=service
    ):
        yield connection, service


class _Clock(datetime):
    offset = timedelta(0)

    @classmethod
    def now(cls, tz=None):
        return BASE + cls.offset


def run_at(connection, seconds):
    """Run one export as if the current time were BASE + seconds."""
    clock = type("Clock", (_Clock,), {"offset": timedelta(seconds=seconds)})
    with patch("integrations.temporal.activities.datetime", clock):
        _sync_export_integration(connection)
    connection.refresh_from_db()


def create_log(connection, request_id, created, started="same", **fields):
    """Create a request log written at BASE + created seconds."""
    if started == "same":
        started = created
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=connection.organization,
        workspace=connection.workspace,
        request_id=request_id,
        started_at=None if started is None else BASE + timedelta(seconds=started),
        latency_ms=100,
        input_tokens=10,
        output_tokens=5,
        total_tokens=15,
        cost=Decimal("0.2"),
        **fields,
    )
    AgentccRequestLog.no_workspace_objects.filter(pk=log.pk).update(
        created_at=BASE + timedelta(seconds=created)
    )
    return log


def sent_request_ids(service):
    return [
        log["attributes"]["request_id"]
        for call in service.export_logs.call_args_list
        for log in call.args[1]
    ]


def metric_values(service, name):
    return [
        series["points"][0]["value"]
        for call in service.export_metrics.call_args_list
        for series in call.args[1]
        if series["metric"] == f"agentcc.gateway.{name}"
    ]


def rate_limited():
    return requests.exceptions.HTTPError(
        "429 Too Many Requests", response=Mock(status_code=429)
    )


@pytest.mark.django_db(transaction=True)
def test_successive_runs_send_and_count_each_row_once(windowed):
    connection, service = windowed
    create_log(connection, "first", created=30, is_error=True)
    # Inside a one-minute look-back of the first run's end: a look-back
    # window would send it twice.
    create_log(connection, "second", created=90)

    run_at(connection, 120)
    run_at(connection, 180)

    assert sent_request_ids(service) == ["first", "second"]
    assert metric_values(service, "requests") == [1, 1]
    assert metric_values(service, "errors") == [1]
    assert metric_values(service, "input_tokens") == [10, 10]
    assert connection.status == ConnectionStatus.ACTIVE
    assert connection.last_synced_at == BASE + timedelta(seconds=180)
    # The second run covered [BASE+60s, BASE+120s); other cursor keys survive.
    assert connection.sync_cursor == {
        "unrelated": "preserve",
        DATADOG_EXPORTED_UNTIL_KEY: (BASE + timedelta(seconds=120)).isoformat(),
    }
    windows = list(
        SyncLog.objects.filter(connection=connection)
        .order_by("started_at")
        .values_list("sync_from", "sync_to")
    )
    assert windows == [
        (BASE, BASE + timedelta(seconds=60)),
        (BASE + timedelta(seconds=60), BASE + timedelta(seconds=120)),
    ]


@pytest.mark.django_db(transaction=True)
def test_row_inside_settle_margin_is_sent_once_on_the_next_run(windowed):
    connection, service = windowed
    create_log(connection, "settling", created=100)

    run_at(connection, 120)
    assert sent_request_ids(service) == []

    run_at(connection, 180)
    run_at(connection, 240)

    assert sent_request_ids(service) == ["settling"]
    assert metric_values(service, "requests") == [1]


@pytest.mark.django_db(transaction=True)
def test_logs_and_request_count_cover_the_same_rows(windowed):
    connection, service = windowed
    create_log(connection, "no-start", created=30, started=None)
    create_log(connection, "started-before-window", created=31, started=-600)
    create_log(connection, "written-after-window", created=90, started=30)
    # Outside the coarse started_at bounds: never exported (documented loss).
    create_log(connection, "started-over-an-hour-early", created=32, started=-3601)
    create_log(connection, "started-over-an-hour-late", created=33, started=3661)

    run_at(connection, 120)

    assert sent_request_ids(service) == ["no-start", "started-before-window"]
    assert metric_values(service, "requests") == [2]
    no_start = service.export_logs.call_args_list[0].args[1][0]
    assert no_start["date"] == (BASE + timedelta(seconds=30)).isoformat()


@pytest.mark.django_db(transaction=True)
def test_overlapping_run_is_skipped_while_another_holds_the_connection(windowed):
    connection, service = windowed
    create_log(connection, "first", created=30)
    reentered = []

    def accept(credentials, logs):
        if not reentered:
            reentered.append(True)
            # A second dispatch of the same connection arrives mid-export.
            _sync_export_integration(
                IntegrationConnection.no_workspace_objects.get(pk=connection.pk)
            )
        return {"sent": len(logs)}

    service.export_logs.side_effect = accept
    run_at(connection, 120)

    assert reentered == [True]
    assert sent_request_ids(service) == ["first"]
    assert metric_values(service, "requests") == [1]
    assert SyncLog.objects.filter(connection=connection).count() == 1
    assert connection.status == ConnectionStatus.ACTIVE


@pytest.mark.django_db(transaction=True)
def test_stale_connection_copy_does_not_resend_an_exported_window(windowed):
    connection, service = windowed
    create_log(connection, "first", created=30)
    stale = IntegrationConnection.no_workspace_objects.get(pk=connection.pk)

    run_at(connection, 120)
    run_at(stale, 125)

    assert sent_request_ids(service) == ["first"]
    assert metric_values(service, "requests") == [1]
    assert stale.sync_cursor[DATADOG_EXPORTED_UNTIL_KEY] == (
        (BASE + timedelta(seconds=65)).isoformat()
    )


@pytest.mark.django_db(transaction=True)
def test_failed_run_keeps_the_window_and_releases_the_lock(windowed):
    connection, service = windowed
    create_log(connection, "first", created=30)
    service.export_logs.side_effect = RuntimeError("synthetic sink failure")

    run_at(connection, 120)

    assert connection.last_synced_at == BASE
    assert DATADOG_EXPORTED_UNTIL_KEY not in connection.sync_cursor
    assert DATADOG_PENDING_KEY not in connection.sync_cursor
    with _export_run_lock(connection) as acquired:
        assert acquired


@pytest.mark.django_db(transaction=True)
def test_failed_batch_resumes_after_the_last_accepted_batch(windowed):
    connection, service = windowed
    for i in range(5):
        create_log(connection, f"row-{i}", created=10 + i)
    accepted = []
    calls = []

    def flaky(credentials, logs):
        calls.append(len(logs))
        if len(calls) == 2:
            raise rate_limited()
        accepted.extend(log["attributes"]["request_id"] for log in logs)
        return {"sent": len(logs)}

    service.export_logs.side_effect = flaky
    with patch("integrations.temporal.activities.DATADOG_BATCH_SIZE", 2):
        run_at(connection, 120)

        assert accepted == ["row-0", "row-1"]
        assert connection.status == ConnectionStatus.ACTIVE
        assert DATADOG_EXPORTED_UNTIL_KEY not in connection.sync_cursor
        assert connection.sync_cursor[DATADOG_PENDING_KEY]["sync_to"] == (
            (BASE + timedelta(seconds=60)).isoformat()
        )
        service.export_metrics.assert_not_called()

        run_at(connection, 300)

    assert accepted == ["row-0", "row-1", "row-2", "row-3", "row-4"]
    assert metric_values(service, "requests") == [5]
    # The unfinished window is resumed as it was, not widened.
    assert connection.sync_cursor == {
        "unrelated": "preserve",
        DATADOG_EXPORTED_UNTIL_KEY: (BASE + timedelta(seconds=60)).isoformat(),
    }
    windows = list(
        SyncLog.objects.filter(connection=connection)
        .order_by("started_at")
        .values_list("sync_from", "sync_to")
    )
    assert windows == [(BASE, BASE + timedelta(seconds=60))] * 2


@pytest.mark.django_db(transaction=True)
def test_failed_metrics_post_does_not_resend_accepted_logs(windowed):
    connection, service = windowed
    create_log(connection, "first", created=30)
    service.export_metrics.side_effect = [rate_limited(), {"sent": 5}]

    run_at(connection, 120)
    assert DATADOG_EXPORTED_UNTIL_KEY not in connection.sync_cursor
    run_at(connection, 300)

    assert sent_request_ids(service) == ["first"]
    assert service.export_metrics.call_count == 2
    retried = {
        series["metric"]: series["points"][0]["value"]
        for series in service.export_metrics.call_args_list[1].args[1]
    }
    assert retried["agentcc.gateway.requests"] == 1
    assert DATADOG_PENDING_KEY not in connection.sync_cursor
    assert connection.sync_cursor[DATADOG_EXPORTED_UNTIL_KEY] == (
        (BASE + timedelta(seconds=60)).isoformat()
    )


@pytest.mark.django_db(transaction=True)
def test_paging_sends_each_row_once_in_created_order(windowed):
    connection, service = windowed
    created = {"a": 10, "b": 20, "c": 20, "d": 30, "e": 40}
    for request_id, seconds in created.items():
        create_log(connection, request_id, created=seconds)

    with patch("integrations.temporal.activities.DATADOG_BATCH_SIZE", 2):
        run_at(connection, 120)

    sent = sent_request_ids(service)
    assert sorted(sent) == sorted(created)
    order = [created[request_id] for request_id in sent]
    assert order == sorted(order)
    assert service.export_logs.call_count == 3
    assert metric_values(service, "requests") == [5]


@pytest.mark.django_db(transaction=True)
def test_lost_lock_stops_without_moving_the_window(windowed):
    connection, service = windowed
    create_log(connection, "first", created=30)

    with patch.object(_ExportLock, "is_held", return_value=False):
        run_at(connection, 120)

    service.export_metrics.assert_not_called()
    assert connection.status == ConnectionStatus.ACTIVE
    assert connection.last_synced_at == BASE
    assert connection.sync_cursor == {"unrelated": "preserve"}
    assert SyncLog.objects.get(connection=connection).status == SyncStatus.FAILED


@pytest.mark.django_db(transaction=True)
def test_export_lock_reports_a_lost_session(windowed):
    connection, _ = windowed
    with _export_run_lock(connection) as lock:
        assert lock.is_held()
        # A new session (for example after a reconnect) holds no lock.
        lock._db.close()
        assert not lock.is_held()
    with _export_run_lock(connection) as again:
        assert again


@pytest.mark.django_db(transaction=True)
def test_lock_is_released_when_the_run_raises(windowed):
    connection, _ = windowed
    with (
        patch(
            "integrations.temporal.activities._run_export_integration",
            side_effect=RuntimeError("synthetic failure"),
        ),
        pytest.raises(RuntimeError),
    ):
        _sync_export_integration(connection)

    with _export_run_lock(connection) as acquired:
        assert acquired


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "change", [{"status": ConnectionStatus.PAUSED}, {"deleted": True}]
)
def test_connection_paused_or_deleted_before_the_lock_is_not_exported(
    windowed, change
):
    connection, service = windowed
    create_log(connection, "first", created=30)
    dispatched = IntegrationConnection.no_workspace_objects.get(pk=connection.pk)
    IntegrationConnection.no_workspace_objects.filter(pk=connection.pk).update(
        **change
    )

    # Refused before any window is worked out, so the real clock is fine.
    _sync_export_integration(dispatched)

    service.export_logs.assert_not_called()
    service.export_metrics.assert_not_called()
    assert not SyncLog.objects.filter(connection=connection).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("backfill_from", "expected_from"),
    [
        (BASE - timedelta(hours=2), BASE - timedelta(hours=2)),
        (None, BASE + timedelta(seconds=120) - timedelta(hours=24)),
    ],
)
def test_first_export_starts_at_backfill_from_or_a_day_back(
    windowed, backfill_from, expected_from
):
    connection, service = windowed
    connection.last_synced_at = None
    connection.backfill_from = backfill_from
    connection.save(update_fields=["last_synced_at", "backfill_from"])
    create_log(connection, "earlier", created=-1800)

    run_at(connection, 120)

    assert sent_request_ids(service) == ["earlier"]
    assert SyncLog.objects.get(connection=connection).sync_from == expected_from
    assert connection.sync_cursor[DATADOG_EXPORTED_UNTIL_KEY] == (
        (BASE + timedelta(seconds=60)).isoformat()
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "cursor",
    [
        {DATADOG_EXPORTED_UNTIL_KEY: "not-a-time"},
        {DATADOG_EXPORTED_UNTIL_KEY: "2026-01-01T00:00:00"},
        {DATADOG_EXPORTED_UNTIL_KEY: 5},
        {DATADOG_PENDING_KEY: {"sync_from": "2026-01-01T00:00:00+00:00"}},
        # A bad pending record falls back to a readable window end.
        {DATADOG_PENDING_KEY: "garbage", DATADOG_EXPORTED_UNTIL_KEY: BASE.isoformat()},
        ["not", "an", "object"],
    ],
)
def test_unreadable_cursor_falls_back_without_sticking_in_syncing(windowed, cursor):
    connection, service = windowed
    # A previous run at BASE + 60s ended its window at BASE.
    connection.last_synced_at = BASE + timedelta(seconds=60)
    connection.sync_cursor = cursor
    connection.save(update_fields=["last_synced_at", "sync_cursor"])
    create_log(connection, "first", created=30)

    run_at(connection, 120)

    assert sent_request_ids(service) == ["first"]
    assert connection.status == ConnectionStatus.ACTIVE
    sync_log = SyncLog.objects.get(connection=connection)
    assert (sync_log.sync_from, sync_log.sync_to) == (
        BASE,
        BASE + timedelta(seconds=60),
    )
    assert connection.sync_cursor[DATADOG_EXPORTED_UNTIL_KEY] == (
        (BASE + timedelta(seconds=60)).isoformat()
    )
    assert DATADOG_PENDING_KEY not in connection.sync_cursor


@pytest.mark.django_db(transaction=True)
def test_export_lock_admits_one_holder_at_a_time(windowed):
    connection, _ = windowed
    with _export_run_lock(connection) as first:
        with _export_run_lock(connection) as second:
            assert first
            assert not second
    with _export_run_lock(connection) as again:
        assert again


@pytest.mark.django_db(transaction=True)
def test_other_export_platforms_keep_their_existing_lookback(windowed):
    connection, _ = windowed
    connection.platform = IntegrationPlatform.POSTHOG
    connection.save(update_fields=["platform"])

    with patch(
        "integrations.temporal.activities._export_posthog",
        return_value={"logs_sent": 0},
    ) as export:
        run_at(connection, 120)

    assert export.call_args.args[3:] == (
        BASE - timedelta(minutes=1),
        BASE + timedelta(seconds=120),
    )
    assert connection.sync_cursor == {"unrelated": "preserve"}
