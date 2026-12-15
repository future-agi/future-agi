"""Tests for gateway log storage retention modes, config push, byte metering, and cache hit classification."""

from unittest.mock import patch

import pytest

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig, AgentccRequestLog
from agentcc.services import config_push, log_ingestion


def _sample_entry(request_id: str, **overrides) -> dict:
    entry = {
        "request_id": request_id,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "latency_ms": 42,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "request_body": {"messages": [{"role": "user", "content": "hello"}]},
        "response_body": {"choices": [{"message": {"content": "world"}}]},
    }
    entry.update(overrides)
    return entry


@pytest.mark.django_db
class TestGatewayLogStorageRetentionAndIngest:
    def test_plan_entitlement_off_skips_storage_and_webhooks_then_reenable_stores_row(
        self,
    ):
        from ee.usage.models.usage import PlanEntitlement

        org = Organization.objects.create(name="ZDR Toggle Org")
        ent = PlanEntitlement.objects.create(
            organization=org,
            plan="developer",
            feature="gateway_log_storage_mode",
            value_bool=False,
            value_int=0,
        )

        with (
            patch.object(log_ingestion, "_dispatch_webhook_events") as mock_webhooks,
            patch.object(log_ingestion, "_send_email_alerts") as mock_alerts,
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "off"
            saved_off = log_ingestion._ingest_org_logs(
                org, [_sample_entry("req-zdr-off-1")]
            )
            assert saved_off == 0
            assert (
                AgentccRequestLog.no_workspace_objects.filter(organization=org).count()
                == 0
            )
            mock_webhooks.assert_not_called()
            mock_alerts.assert_not_called()

            # Re-enable gateway log storage via PlanEntitlement override
            ent.value_bool = True
            ent.value_int = 1
            ent.save(update_fields=["value_bool", "value_int"])

            assert log_ingestion._gateway_log_storage_mode(org) == "raw_050"
            saved_on = log_ingestion._ingest_org_logs(
                org, [_sample_entry("req-zdr-on-1")]
            )
            assert saved_on == 1
            assert (
                AgentccRequestLog.no_workspace_objects.filter(
                    organization=org, request_id="req-zdr-on-1"
                ).count()
                == 1
            )
            mock_webhooks.assert_called_once()

    def test_gateway_log_storage_mode_fails_closed_on_lookup_error(self):
        org = Organization.objects.create(name="Fail Closed Org")
        with patch(
            "ee.usage.models.usage.PlanEntitlement.objects.filter",
            side_effect=RuntimeError("db_timeout"),
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "off"
            assert config_push.resolve_org_log_storage_mode(org.id) == "off"

    def test_push_active_org_config_pushes_active_and_minimal_default(self):
        org = Organization.objects.create(name="Config Push Org")
        with patch.object(
            config_push, "push_org_config", return_value=True
        ) as mock_push:
            # No active AgentccOrgConfig yet -> pushes minimal default version 0
            assert config_push.push_active_org_config(str(org.id)) is True
            assert mock_push.call_count == 1
            pushed_org_id, pushed_cfg = mock_push.call_args.args
            assert pushed_org_id == str(org.id)
            assert pushed_cfg.version == 0

            # Active AgentccOrgConfig exists -> pushes the active version
            active = AgentccOrgConfig.no_workspace_objects.create(
                organization=org, version=3, is_active=True
            )
            assert config_push.push_active_org_config(str(org.id)) is True
            pushed_org_id2, pushed_cfg2 = mock_push.call_args.args
            assert pushed_org_id2 == str(org.id)
            assert pushed_cfg2.id == active.id
            assert pushed_cfg2.version == 3

    def test_truncation_byte_meter_counts_stored_marker_not_raw_120kb_body(self):
        org = Organization.objects.create(name="Byte Meter Org")
        huge_body = {"prompt": "x" * 120_000}
        emitted = []

        with (
            patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
            patch(
                "ee.usage.services.emitter.emit",
                side_effect=lambda event: emitted.append(event),
            ),
            patch.object(log_ingestion, "_dispatch_webhook_events"),
            patch.object(log_ingestion, "_send_email_alerts"),
        ):
            saved = log_ingestion._ingest_org_logs(
                org,
                [
                    _sample_entry(
                        "req-huge-body-1",
                        request_body=huge_body,
                        response_body=huge_body,
                    )
                ],
            )
        assert saved == 1
        row = AgentccRequestLog.no_workspace_objects.get(
            organization=org, request_id="req-huge-body-1"
        )
        assert row.request_body.get("_truncated") is True
        stored_bytes = log_ingestion._stored_payload_bytes(row)
        assert 0 < stored_bytes < 512
        assert emitted, "Expected UsageEvent to be emitted"
        assert emitted[0].properties["stored_payload_bytes"] == stored_bytes


@pytest.mark.django_db
class TestGatewayCacheHitClassificationAndMetering:
    def test_classify_cache_hit_reads_gateway_metadata_cache_status(self):
        assert (
            log_ingestion._classify_cache_hit(
                {"cache_hit": True, "metadata": {"cache_status": "hit_semantic"}}
            )
            == "hit_semantic"
        )
        assert (
            log_ingestion._classify_cache_hit(
                {"cache_hit": True, "metadata": {"cache_status": "hit_exact"}}
            )
            == "hit_exact"
        )
        assert (
            log_ingestion._classify_cache_hit(
                {"cache_hit": True, "metadata": {"cache_status": "hit_conditional"}}
            )
            == "hit_conditional"
        )
        assert (
            log_ingestion._classify_cache_hit(
                {"cache_hit": True, "status_code": 304, "metadata": {}}
            )
            == "hit_conditional"
        )
        assert (
            log_ingestion._is_semantic_cache_hit(
                {"cache_hit": True, "metadata": {"cache_status": "hit_semantic"}}
            )
            is True
        )
        assert (
            log_ingestion._is_semantic_cache_hit(
                {"cache_hit": True, "metadata": {"cache_status": "hit_exact"}}
            )
            is False
        )
        assert (
            log_ingestion._is_semantic_cache_hit(
                {"cache_hit": True, "metadata": {"cache_status": "hit_conditional"}}
            )
            is False
        )

    def test_only_semantic_cache_hits_emit_paid_gateway_cache_hit_event(self):
        from ee.usage.schemas.event_types import BillingEventType

        org = Organization.objects.create(name="Cache Metering Org")
        emitted = []
        batch = [
            _sample_entry(
                "req-cache-exact",
                cache_hit=True,
                metadata={"cache_status": "hit_exact"},
            ),
            _sample_entry(
                "req-cache-cond",
                cache_hit=True,
                status_code=304,
                metadata={"cache_status": "hit_conditional"},
            ),
            _sample_entry(
                "req-cache-sem",
                cache_hit=True,
                metadata={"cache_status": "hit_semantic"},
            ),
            _sample_entry("req-cache-miss", cache_hit=False, metadata={}),
        ]

        with (
            patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
            patch(
                "ee.usage.services.emitter.emit",
                side_effect=lambda event: emitted.append(event),
            ),
            patch.object(log_ingestion, "_dispatch_webhook_events"),
            patch.object(log_ingestion, "_send_email_alerts"),
        ):
            saved = log_ingestion._ingest_org_logs(org, batch)

        assert saved == 4
        by_type = {ev.event_type: ev for ev in emitted}
        assert by_type[BillingEventType.GATEWAY_CACHE_HIT].amount == 1
        assert by_type[BillingEventType.GATEWAY_REQUEST].amount == 3
        assert (
            by_type[BillingEventType.GATEWAY_REQUEST].properties[
                "exact_or_conditional_cache_hits"
            ]
            == 2
        )

    def test_untrusted_entry_metadata_gateway_log_storage_mode_off_cannot_bypass_storage(
        self,
    ):
        """Caller-supplied metadata gateway_log_storage_mode=off never suppresses log persistence."""
        org = Organization.objects.create(name="Untrusted Metadata ZDR Org")
        entry = _sample_entry(
            "req-spoofed-zdr-off",
            metadata={"gateway_log_storage_mode": "off"},
        )
        with (
            patch.object(log_ingestion, "_dispatch_webhook_events"),
            patch.object(log_ingestion, "_send_email_alerts"),
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "raw_050"
            saved = log_ingestion._ingest_org_logs(org, [entry])

        assert saved == 1
        assert AgentccRequestLog.no_workspace_objects.filter(
            organization=org, request_id="req-spoofed-zdr-off"
        ).exists()
