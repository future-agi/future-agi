"""Datadog sync exports persisted request logs without inventing model fields."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from agentcc.models import AgentccRequestLog
from integrations.models import (
    ConnectionStatus,
    IntegrationPlatform,
    SyncLog,
    SyncStatus,
)
from integrations.services.credentials import CredentialManager
from integrations.temporal.activities import (
    DATADOG_LOG_WINDOW,
    sync_integration_connection,
)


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


# A failed run must not resend the log batches Datadog already accepted, and
# the next series still counts their rows exactly once. All destination calls
# are synthetic; no destination is contacted.

_ACTIVITIES = "integrations.temporal.activities"


def _bulk_logs(connection, count, created_at, started_at):
    from uuid import UUID

    rows = [
        AgentccRequestLog(
            id=UUID(int=i),
            organization=connection.organization,
            workspace=connection.workspace,
            request_id=f"dd-{i:04d}",
            model="synthetic-model",
            provider="openai",
            status_code=200,
            started_at=started_at,
            input_tokens=1,
        )
        for i in range(1, count + 1)
    ]
    AgentccRequestLog.no_workspace_objects.bulk_create(rows)
    AgentccRequestLog.no_workspace_objects.filter(
        organization=connection.organization
    ).update(created_at=created_at)


def _run(connection, now, *, fail_log_call=None, fail_series=False):
    from unittest.mock import MagicMock

    delivered, series_sent = [], []
    calls = {"logs": 0}
    service = MagicMock()

    def export_logs(credentials, payload):
        calls["logs"] += 1
        if calls["logs"] == fail_log_call:
            raise RuntimeError("synthetic log refusal")
        delivered.extend(p["attributes"]["request_id"] for p in payload)
        return {"sent": len(payload)}

    def export_metrics(credentials, series):
        if fail_series:
            raise RuntimeError("synthetic series refusal")
        series_sent.extend(series)
        return {"sent": len(series)}

    service.export_logs.side_effect = export_logs
    service.export_metrics.side_effect = export_metrics
    with (
        patch(f"{_ACTIVITIES}.datetime", wraps=datetime) as clock,
        patch(
            "integrations.services.base.get_integration_service", return_value=service
        ),
    ):
        clock.now.return_value = now
        sync_integration_connection(str(connection.id), retry=True)
    connection.refresh_from_db()
    requests = {
        s["metric"]: s["points"][0]["value"]
        for s in series_sent
        if s["metric"] == "agentcc.gateway.requests"
    }
    return delivered, requests.get("agentcc.gateway.requests")


@pytest.mark.django_db(transaction=True)
def test_later_log_batch_failure_does_not_resend_accepted_batch(datadog_connection):
    connection = datadog_connection
    now = datetime.now(UTC)
    _bulk_logs(connection, 501, now - timedelta(minutes=1), now - timedelta(minutes=2))

    delivered, requests = _run(connection, now, fail_log_call=2)
    assert delivered == [f"dd-{i:04d}" for i in range(1, 501)]
    assert requests is None
    assert connection.status == ConnectionStatus.ERROR
    acknowledged = connection.sync_cursor["request_logs"]["datadog_logs_acknowledged"]
    assert acknowledged["count"] == 500
    assert acknowledged["id"].endswith("01f4")
    # The ingestion watermark itself waits for a whole successful run.
    assert set(connection.sync_cursor["request_logs"]) == {
        "from",
        "datadog_logs_acknowledged",
    }

    delivered, requests = _run(connection, now + timedelta(minutes=5))
    assert delivered == ["dd-0501"]
    assert requests == 501
    assert connection.status == ConnectionStatus.ACTIVE
    assert connection.total_traces_synced == 501
    assert "datadog_logs_acknowledged" not in connection.sync_cursor["request_logs"]
    last_log = SyncLog.objects.filter(connection=connection).latest("started_at")
    assert last_log.status == SyncStatus.SUCCESS
    assert last_log.traces_fetched == 501

    assert _run(connection, now + timedelta(minutes=10)) == ([], None)
    assert connection.total_traces_synced == 501


@pytest.mark.django_db(transaction=True)
def test_series_failure_retries_the_series_without_resending_logs(
    datadog_connection,
):
    connection = datadog_connection
    now = datetime.now(UTC)
    _bulk_logs(connection, 3, now - timedelta(minutes=1), now - timedelta(minutes=2))

    delivered, requests = _run(connection, now, fail_series=True)
    assert delivered == ["dd-0001", "dd-0002", "dd-0003"]
    assert requests is None
    assert connection.status == ConnectionStatus.ERROR

    delivered, requests = _run(connection, now + timedelta(minutes=5))
    assert delivered == []
    assert requests == 3
    assert connection.total_traces_synced == 3
    assert "datadog_logs_acknowledged" not in connection.sync_cursor["request_logs"]

    assert _run(connection, now + timedelta(minutes=10)) == ([], None)


@pytest.mark.django_db(transaction=True)
def test_accepted_logs_aged_past_the_window_still_count_once(datadog_connection):
    connection = datadog_connection
    now = datetime.now(UTC)
    _bulk_logs(connection, 2, now - timedelta(minutes=1), now - timedelta(minutes=2))

    _run(connection, now, fail_series=True)
    # The retry runs after the logs' event time left Datadog's intake window.
    delivered, requests = _run(connection, now + timedelta(hours=19))
    assert delivered == []
    assert requests == 2
    last_log = SyncLog.objects.filter(connection=connection).latest("started_at")
    assert last_log.status == SyncStatus.SUCCESS
    assert not last_log.error_message
    assert connection.total_traces_synced == 2


@pytest.mark.django_db(transaction=True)
def test_retry_does_not_count_expired_rows_before_acknowledged_batch(
    datadog_connection,
):
    from uuid import UUID

    connection = datadog_connection
    now = datetime.now(UTC)
    expired_at = now - timedelta(hours=20)
    fresh_at = now - timedelta(minutes=2)

    connection.sync_cursor = {
        "request_logs": {"from": (now - timedelta(hours=30)).isoformat()}
    }
    connection.save(update_fields=["sync_cursor"])

    expired_ids = [UUID(int=100 + i) for i in range(1, 4)]
    fresh_ids = [UUID(int=200 + i) for i in range(1, 3)]
    AgentccRequestLog.no_workspace_objects.bulk_create(
        [
            AgentccRequestLog(
                id=row_id,
                organization=connection.organization,
                workspace=connection.workspace,
                request_id=f"dd-expired-{idx}",
                model="synthetic-model",
                provider="openai",
                status_code=200,
                started_at=expired_at,
                input_tokens=1,
            )
            for idx, row_id in enumerate(expired_ids, start=1)
        ]
        + [
            AgentccRequestLog(
                id=row_id,
                organization=connection.organization,
                workspace=connection.workspace,
                request_id=f"dd-fresh-{idx}",
                model="synthetic-model",
                provider="openai",
                status_code=200,
                started_at=fresh_at,
                input_tokens=1,
            )
            for idx, row_id in enumerate(fresh_ids, start=1)
        ]
    )
    AgentccRequestLog.no_workspace_objects.filter(id__in=expired_ids).update(
        created_at=expired_at
    )
    AgentccRequestLog.no_workspace_objects.filter(id__in=fresh_ids).update(
        created_at=fresh_at
    )

    delivered, requests = _run(connection, now, fail_series=True)
    assert delivered == ["dd-fresh-1", "dd-fresh-2"]
    assert requests is None
    assert connection.status == ConnectionStatus.ERROR

    delivered, requests = _run(connection, now + timedelta(minutes=5))
    assert delivered == []
    assert requests == 2
    assert connection.status == ConnectionStatus.ACTIVE
    assert connection.total_traces_synced == 2
    assert "datadog_logs_acknowledged" not in connection.sync_cursor["request_logs"]
    last_log = SyncLog.objects.filter(connection=connection).latest("started_at")
    assert last_log.status == SyncStatus.PARTIAL
    assert "3 request logs" in (last_log.error_message or "")
    assert "were not sent" in (last_log.error_message or "")
    assert last_log.traces_fetched == 2


@pytest.mark.django_db(transaction=True)
def test_subsequent_failed_run_preserves_first_window_start(datadog_connection):
    from uuid import UUID

    connection = datadog_connection
    now = datetime.now(UTC)
    first_window_start = now - DATADOG_LOG_WINDOW
    _bulk_logs(connection, 501, now - timedelta(minutes=1), now - timedelta(minutes=2))

    # Run 1 delivers batch 1 (500 logs) and fails on batch 2.
    delivered, requests = _run(connection, now, fail_log_call=2)
    assert len(delivered) == 500
    assert requests is None
    ack1 = connection.sync_cursor["request_logs"]["datadog_logs_acknowledged"]
    assert ack1["window_start"] == first_window_start.isoformat()

    # Add 1 expired row before batch 1 and make Run 2 fail on series 2 hours later.
    expired_id = UUID(int=9999)
    expired_at = now - timedelta(hours=20)
    AgentccRequestLog.no_workspace_objects.create(
        id=expired_id,
        organization=connection.organization,
        workspace=connection.workspace,
        request_id="dd-expired-earlier",
        model="synthetic-model",
        provider="openai",
        status_code=200,
        started_at=expired_at,
        input_tokens=1,
    )
    AgentccRequestLog.no_workspace_objects.filter(id=expired_id).update(
        created_at=expired_at
    )
    connection.sync_cursor["request_logs"]["from"] = (
        now - timedelta(hours=30)
    ).isoformat()
    connection.save(update_fields=["sync_cursor"])

    delivered, requests = _run(connection, now + timedelta(hours=2), fail_series=True)
    assert delivered == ["dd-0501"]
    assert requests is None
    ack2 = connection.sync_cursor["request_logs"]["datadog_logs_acknowledged"]
    assert ack2["count"] == 501
    assert ack2["window_start"] == first_window_start.isoformat()

    # Run 3 after 19h still counts all 501 delivered rows and skips the 1 expired row.
    delivered, requests = _run(connection, now + timedelta(hours=19))
    assert delivered == []
    assert requests == 501
    last_log = SyncLog.objects.filter(connection=connection).latest("started_at")
    assert last_log.status == SyncStatus.PARTIAL
    assert "1 request log from before Datadog's 18-hour window was not sent" in (
        last_log.error_message or ""
    )
