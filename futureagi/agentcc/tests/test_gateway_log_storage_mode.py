"""Gateway log storage modes at ingestion (OME-1480).

Off keeps no request-log row and no body, but the requests are still metered,
still counted in the analytics overview and usage charts, and still raise
webhooks and email alerts (without the error text). A failing mode
lookup stores nothing. With storage on, the stored payload bytes are metered
as gateway log storage (``BillingEventType.GATEWAY_LOG_BYTES`` -> ``gateway_logs_gb``).
"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from agentcc.models import (
    AgentccAPIKey,
    AgentccEmailAlert,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
)
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services import analytics
from agentcc.services.log_ingestion import (
    MAX_BODY_SIZE,
    _gateway_log_storage_mode,
    _stored_payload_bytes,
    ingest_request_logs,
)
from ee.usage.models.usage import PlanEntitlement
from ee.usage.schemas.event_types import BillingEventType

KEY_ID = "key-storage-mode"
MODE_CODES = {"off": 0, "raw_050": 1, "observe_100": 2}


def _entry(org, request_id, **fields):
    extra_meta = fields.pop("metadata", None)
    metadata = {
        "cost_source": "provider_reported",
        "org_id": str(org.id),
        "key_org_id": str(org.id),
    }
    if isinstance(extra_meta, dict):
        metadata.update(extra_meta)
    return {
        "request_id": request_id,
        "auth_key_id": KEY_ID,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "latency_ms": 120,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.002,
        "metadata": metadata,
        "timestamp": datetime.now(UTC).isoformat(),
        "request_body": {"messages": [{"role": "user", "content": "secret prompt"}]},
        "response_body": {"choices": [{"message": {"content": "secret answer"}}]},
        "request_headers": {"authorization": "Bearer sk-test", "x-trace": "t1"},
        **fields,
    }


def _set_mode(organization, mode):
    PlanEntitlement.all_objects.update_or_create(
        organization=organization,
        feature="gateway_log_storage_mode",
        plan="custom",
        defaults={"value_int": MODE_CODES[mode], "value_bool": None, "deleted": False},
    )


def _events(mock_emit, event_type):
    return [
        call.args[0]
        for call in mock_emit.call_args_list
        if call.args[0].event_type == event_type.value
    ]


def _overview(organization):
    now = datetime.now(UTC)
    return analytics.get_overview_kpis(
        AgentccRequestLog.no_workspace_objects.filter(organization=organization),
        now - timedelta(hours=1),
        now + timedelta(minutes=5),
        metric_buckets=AgentccRequestMetricBucket.no_workspace_objects.filter(
            organization=organization
        ),
    )


@pytest.fixture
def gateway_key(organization):
    return AgentccAPIKey.objects.create(
        gateway_key_id=KEY_ID, name="storage-mode", organization=organization
    )


@pytest.mark.integration
@pytest.mark.usefixtures("gateway_key")
@patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
@patch("ee.usage.services.emitter.emit")
class TestLogStorageOff:
    @patch("agentcc.services.alert_dispatcher.record_request_events")
    @patch("agentcc.services.webhook_delivery.deliver_webhook_events")
    def test_off_still_sends_webhooks_and_email_alerts_without_error_text(
        self, mock_deliver, mock_record_alerts, mock_emit, _is_oss, organization
    ):
        _set_mode(organization, "off")
        AgentccWebhook.objects.create(
            organization=organization,
            name="errors",
            url="https://example.com/webhook",
            events=["error.occurred"],
            is_active=True,
        )
        alert = AgentccEmailAlert.objects.create(
            organization=organization,
            name="errors",
            recipients=["ops@example.com"],
            events=["error.occurred"],
            provider="sendgrid",
        )
        failed = _entry(
            organization,
            "off-failed",
            status_code=500,
            is_error=True,
            error_message="upstream rejected: secret prompt",
        )

        ingest_request_logs([_entry(organization, "off-ok"), failed])
        ingest_request_logs([failed])

        event = AgentccWebhookEvent.no_workspace_objects.get(organization=organization)
        assert event.event_type == "error.occurred"
        assert event.status == AgentccWebhookEvent.PENDING
        assert event.payload["request_id"] == "off-failed"
        assert event.payload["status_code"] == 500
        assert "secret" not in json.dumps(event.payload)
        # Ingest only records pending webhook events; background delivery sends them.
        mock_deliver.assert_not_called()
        mock_record_alerts.assert_called_once()
        recorded = mock_record_alerts.call_args.args[1][alert.id]
        assert [
            (item["event"], item["context"]["request_id"]) for item in recorded
        ] == [("error.occurred", "off-failed")]
        assert "secret" not in json.dumps(recorded)
        assert not AgentccRequestLog.all_objects.filter(
            organization=organization
        ).exists()

    def test_off_stores_no_row_or_body_and_still_meters(
        self, mock_emit, _is_oss, organization
    ):
        _set_mode(organization, "off")

        stored = ingest_request_logs(
            [_entry(organization, "off-1"), _entry(organization, "off-2")]
        )

        assert stored == 0
        assert not AgentccRequestLog.all_objects.filter(
            organization=organization
        ).exists()
        requests = _events(mock_emit, BillingEventType.GATEWAY_REQUEST)
        assert [e.amount for e in requests] == [2]
        assert _events(mock_emit, BillingEventType.GATEWAY_LOG_BYTES) == []

        bucket = AgentccRequestMetricBucket.objects.get(organization=organization)
        assert bucket.request_count == 2
        assert bucket.unpriced_request_count == 0
        assert bucket.input_tokens == 20
        assert bucket.output_tokens == 10
        assert bucket.total_tokens == 30
        assert bucket.latency_ms_sum == 240
        assert bucket.api_key_id == KEY_ID
        assert bucket.model == "gpt-4o-mini"

    def test_off_counts_a_resent_batch_once(self, mock_emit, _is_oss, organization):
        _set_mode(organization, "off")
        batch = [_entry(organization, "resend-1"), _entry(organization, "resend-2")]

        ingest_request_logs(batch)
        ingest_request_logs(batch)

        bucket = AgentccRequestMetricBucket.objects.get(organization=organization)
        assert bucket.request_count == 2
        requests = _events(mock_emit, BillingEventType.GATEWAY_REQUEST)
        assert sum(e.amount for e in requests) == 2

    def test_off_marks_the_key_used(self, mock_emit, _is_oss, organization):
        _set_mode(organization, "off")

        ingest_request_logs([_entry(organization, "key-1")])

        key = AgentccAPIKey.objects.get(gateway_key_id=KEY_ID)
        assert key.last_used_at is not None

    def test_off_tracks_unpriced_excludes_499_and_meters_semantic_cache_hits(
        self, mock_emit, _is_oss, organization
    ):
        _set_mode(organization, "off")
        ingest_request_logs(
            [
                _entry(
                    organization,
                    "unpriced-1",
                    cost=0,
                    model="unlisted-model",
                    metadata={"cost_source": "unpriced"},
                ),
                _entry(organization, "cancel-499", status_code=499, is_error=True),
                _entry(
                    organization,
                    "sem-hit-1",
                    cache_hit=True,
                    metadata={"cache_status": "hit_semantic"},
                ),
                _entry(
                    organization,
                    "exact-hit-1",
                    cache_hit=True,
                    metadata={"cache_status": "hit_exact"},
                ),
            ]
        )

        overview = _overview(organization)
        assert overview["total_requests"]["value"] == 4
        assert overview["total_cost"]["unpriced_requests"] == 1
        assert overview["total_cost"]["priced_requests"] == 3
        assert overview["error_rate"]["value"] == 0.0
        assert overview["cache_hit_rate"]["value"] == pytest.approx(50.0)

        reqs = _events(mock_emit, BillingEventType.GATEWAY_REQUEST)
        sem = _events(mock_emit, BillingEventType.GATEWAY_CACHE_HIT)
        assert [e.amount for e in reqs] == [3]
        assert reqs[0].properties["exact_or_conditional_cache_hits"] == 1
        assert [e.amount for e in sem] == [1]

    def test_overview_counts_requests_in_every_mode(
        self, mock_emit, _is_oss, organization
    ):
        totals = []
        for index, mode in enumerate(["off", "off", "raw_050", "off", "raw_050"]):
            _set_mode(organization, mode)
            ingest_request_logs([_entry(organization, f"probe-{index}")])
            totals.append(_overview(organization)["total_requests"]["value"])

        assert totals == [1, 2, 3, 4, 5]
        assert (
            AgentccRequestLog.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 2
        )
        overview = _overview(organization)
        assert overview["total_tokens"]["value"] == 75
        assert overview["avg_latency_ms"]["value"] == 120.0
        assert overview["active_models"]["value"] == 1
        assert overview["total_cost"]["value"] == "0.010000"

    def test_usage_timeseries_counts_unstored_requests(
        self, mock_emit, _is_oss, organization
    ):
        _set_mode(organization, "off")
        ingest_request_logs(
            [
                _entry(organization, "ts-1"),
                _entry(organization, "ts-2", status_code=500),
                _entry(organization, "ts-499", status_code=499, is_error=True),
            ]
        )
        _set_mode(organization, "raw_050")
        ingest_request_logs([_entry(organization, "ts-3")])

        now = datetime.now(UTC)
        result = analytics.get_usage_timeseries(
            AgentccRequestLog.no_workspace_objects.filter(organization=organization),
            now - timedelta(hours=1),
            now + timedelta(minutes=5),
            "hour",
            "model",
            metric_buckets=AgentccRequestMetricBucket.no_workspace_objects.filter(
                organization=organization
            ),
        )

        series = result["groups"]["gpt-4o-mini"]
        assert sum(row["request_count"] for row in series) == 4
        assert sum(row["error_count"] for row in series) == 1
        assert sum(row["total_tokens"] for row in series) == 60


@pytest.mark.integration
@pytest.mark.usefixtures("gateway_key")
class TestModeLookup:
    def test_a_failing_lookup_stores_no_row(self, organization):
        with (
            patch.object(
                PlanEntitlement.objects,
                "filter",
                side_effect=RuntimeError("database unavailable"),
            ),
            capture_logs() as logs,
        ):
            stored = ingest_request_logs([_entry(organization, "lookup-fails")])

        assert stored == 0
        assert not AgentccRequestLog.all_objects.filter(
            organization=organization
        ).exists()
        assert "gateway_log_storage_mode_lookup_failed" in [
            log["event"] for log in logs
        ]

    def test_no_setting_keeps_storing(self, organization):
        assert _gateway_log_storage_mode(organization) == "raw_050"
        assert ingest_request_logs([_entry(organization, "default-1")]) == 1

    @pytest.mark.parametrize(
        ("value_int", "value_bool", "mode"),
        [
            (0, None, "off"),
            (1, None, "raw_050"),
            (2, None, "observe_100"),
            (7, None, "off"),
            (None, False, "off"),
            (None, True, "raw_050"),
            (1, False, "off"),
        ],
    )
    def test_entitlement_values(self, organization, value_int, value_bool, mode):
        PlanEntitlement.all_objects.create(
            organization=organization,
            feature="gateway_log_storage_mode",
            plan="custom",
            value_int=value_int,
            value_bool=value_bool,
        )
        assert _gateway_log_storage_mode(organization) == mode

    def test_org_config_privacy_off(self, organization):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            privacy={"gateway_log_storage_mode": "zdr"},
        )
        assert _gateway_log_storage_mode(organization) == "off"
        assert ingest_request_logs([_entry(organization, "config-off")]) == 0

    def test_caller_metadata_cannot_turn_storage_off(self, organization):
        _set_mode(organization, "raw_050")
        entry = _entry(
            organization,
            "caller-off",
            metadata={"gateway_log_storage_mode": "off"},
        )
        assert ingest_request_logs([entry]) == 1


@pytest.mark.integration
@pytest.mark.usefixtures("gateway_key")
@patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
@patch("ee.usage.services.emitter.emit")
class TestStoredBytesMetering:
    @pytest.mark.parametrize("mode", ["raw_050", "observe_100"])
    def test_on_meters_the_stored_payload_bytes(
        self, mock_emit, _is_oss, organization, mode
    ):
        _set_mode(organization, mode)
        large = {"messages": [{"role": "user", "content": "x" * (MAX_BODY_SIZE + 10)}]}

        stored = ingest_request_logs(
            [
                _entry(organization, "bytes-1"),
                _entry(organization, "bytes-2", request_body=large),
            ]
        )

        assert stored == 2
        rows = list(
            AgentccRequestLog.no_workspace_objects.filter(organization=organization)
        )
        expected = sum(_stored_payload_bytes(row) for row in rows)
        truncated = next(row for row in rows if row.request_id == "bytes-2")
        assert truncated.request_body == {
            "_truncated": True,
            "_original_size": truncated.request_body["_original_size"],
        }
        assert expected < MAX_BODY_SIZE
        (event,) = _events(mock_emit, BillingEventType.GATEWAY_LOG_BYTES)
        assert event.amount == expected
        assert event.properties["gateway_log_storage_mode"] == mode
        assert event.properties["rows"] == 2
        assert event.properties["bytes"] == expected

    def test_a_resent_batch_meters_no_bytes_again(
        self, mock_emit, _is_oss, organization
    ):
        _set_mode(organization, "raw_050")
        batch = [_entry(organization, "again-1")]

        ingest_request_logs(batch)
        ingest_request_logs(batch)

        assert len(_events(mock_emit, BillingEventType.GATEWAY_LOG_BYTES)) == 1

    def test_stored_bytes_count_masked_headers(self, mock_emit, _is_oss, organization):
        _set_mode(organization, "raw_050")
        ingest_request_logs([_entry(organization, "masked-1")])

        row = AgentccRequestLog.no_workspace_objects.get(request_id="masked-1")
        assert row.request_headers["authorization"] == "***"
        (event,) = _events(mock_emit, BillingEventType.GATEWAY_LOG_BYTES)
        assert event.amount == _stored_payload_bytes(row)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("gateway_key")
class TestAnalyticsEndpoints:
    def test_overview_endpoint_counts_unstored_requests(
        self, auth_client, organization
    ):
        _set_mode(organization, "off")
        ingest_request_logs(
            [_entry(organization, "api-1"), _entry(organization, "api-2")]
        )
        _set_mode(organization, "raw_050")
        ingest_request_logs([_entry(organization, "api-3")])

        response = auth_client.get("/agentcc/analytics/overview/")
        assert response.status_code == 200
        assert response.json()["result"]["total_requests"]["value"] == 3

        response = auth_client.get(
            "/agentcc/analytics/overview/?api_key_id=another-key"
        )
        assert response.status_code == 200
        assert response.json()["result"]["total_requests"]["value"] == 0

        response = auth_client.get(f"/agentcc/analytics/overview/?api_key_id={KEY_ID}")
        assert response.json()["result"]["total_requests"]["value"] == 3

    def test_usage_timeseries_endpoint_counts_unstored_requests(
        self, auth_client, organization
    ):
        _set_mode(organization, "off")
        ingest_request_logs([_entry(organization, "api-ts-1")])

        response = auth_client.get("/agentcc/analytics/usage-timeseries/")
        assert response.status_code == 200
        series = response.json()["result"]["series"]
        assert sum(row["request_count"] for row in series) == 1

    def test_other_organizations_counters_are_not_shown(
        self, auth_client, organization
    ):
        from accounts.models import Organization

        other = Organization.objects.create(name="Other storage org")
        AgentccAPIKey.objects.create(
            gateway_key_id="key-other-org", name="other", organization=other
        )
        _set_mode(other, "off")
        ingest_request_logs([_entry(other, "other-org-1", auth_key_id="key-other-org")])

        response = auth_client.get("/agentcc/analytics/overview/")
        assert response.json()["result"]["total_requests"]["value"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize("storage_mode", ["raw_050", "off"])
@patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
@patch("ee.usage.services.emitter.emit")
def test_platform_funded_entries_are_excluded_from_gateway_billing(
    mock_emit, _is_oss, organization, storage_mode
):
    _set_mode(organization, storage_mode)
    prefix = f"pf-{storage_mode}"
    stored = ingest_request_logs(
        [
            _entry(
                organization,
                f"{prefix}-exempt",
                auth_key_id="gk-ephemeral-1",
                metadata={"key_billing": "platform_funded"},
            ),
            _entry(organization, f"{prefix}-regular", auth_key_id="gk-ephemeral-2"),
            _entry(
                organization,
                f"{prefix}-caller-field",
                auth_key_id="gk-ephemeral-3",
                metadata={"billing": "platform_funded"},
            ),
            _entry(
                organization,
                f"{prefix}-wrong-case",
                auth_key_id="gk-ephemeral-4",
                metadata={"key_billing": "Platform_Funded"},
            ),
        ]
    )

    requests = _events(mock_emit, BillingEventType.GATEWAY_REQUEST)
    assert [e.amount for e in requests] == [3]
    log_byte_events = _events(mock_emit, BillingEventType.GATEWAY_LOG_BYTES)
    if storage_mode == "raw_050":
        assert stored == 4
        billed_rows = AgentccRequestLog.no_workspace_objects.filter(
            organization=organization,
            request_id__in=[
                f"{prefix}-regular",
                f"{prefix}-caller-field",
                f"{prefix}-wrong-case",
            ],
        )
        assert [e.amount for e in log_byte_events] == [
            sum(_stored_payload_bytes(row) for row in billed_rows)
        ]
        assert AgentccRequestLog.no_workspace_objects.filter(
            organization=organization, request_id=f"{prefix}-exempt"
        ).exists()
    else:
        assert stored == 0
        assert log_byte_events == []

    mock_emit.reset_mock()
    ingest_request_logs(
        [
            _entry(
                organization,
                f"{prefix}-exempt-only",
                auth_key_id="gk-ephemeral-5",
                metadata={"key_billing": "platform_funded"},
            )
        ]
    )
    assert _events(mock_emit, BillingEventType.GATEWAY_REQUEST) == []
    assert _events(mock_emit, BillingEventType.GATEWAY_LOG_BYTES) == []
