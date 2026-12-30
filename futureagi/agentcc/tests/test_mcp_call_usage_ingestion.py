"""Tests for routing gateway kind=mcp_call usage events to EE Billing V2 usage ingest."""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
import structlog.testing
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.services.managed_tool_pricing import (
    BYO_EXECUTION_FEE_MICROS,
    DEFAULT_MANAGED_TOOL_MARKUP_BPS,
    MANAGED_EXECUTION_FEE_MICROS,
)

pytest.importorskip("ee.usage.models.usage")

from ee.usage.models.managed_credits import ManagedCreditEntry  # noqa: E402
from ee.usage.models.usage import UsageEventLog, UsageSummary  # noqa: E402
from ee.usage.schemas.event_types import V2BillingEventType  # noqa: E402
from ee.usage.services import managed_credits  # noqa: E402


def _mcp_call_event(
    *,
    org_id: str,
    tool_call_id: str = "tc_01",
    connector_class: str = "byo",
    calls: int = 1,
    upstream_usd: float = 0.0,
    upstream_cost_micros: int = 0,
    billed_cost_micros: int = 0,
    markup_bps: int = 0,
    ts_ms: int | None = None,
    event_id: str | None = None,
    server_id: str = "crm",
    tool: str = "search",
    outcome: str = "success",
) -> dict[str, object]:
    now_ms = int(datetime.now(UTC).timestamp() * 1000) if ts_ms is None else ts_ms
    dimension = (
        "mcp_managed_calls"
        if connector_class in ("managed", "managed_oauth", "oauth")
        else "mcp_byo_calls"
    )
    return {
        "kind": "mcp_call",
        "v": 1,
        "event_id": f"mcp_call:{tool_call_id}" if event_id is None else event_id,
        "tool_call_id": tool_call_id,
        "org_id": org_id,
        "request_id": f"req_{tool_call_id}",
        "dimension": dimension,
        "connector_class": connector_class,
        "calls": calls,
        "upstream_usd": upstream_usd,
        "upstream_cost_micros": upstream_cost_micros,
        "billed_cost_micros": billed_cost_micros,
        "markup_bps": markup_bps,
        "server_id": server_id,
        "tool": tool,
        "outcome": outcome,
        "ts_ms": now_ms,
    }


@pytest.mark.django_db
class TestMcpCallUsageIngestion:
    def test_byo_mcp_call_routed_to_v2_usage_and_never_dropped_as_no_org(
        self, organization
    ):
        event = _mcp_call_event(
            org_id=str(organization.id),
            tool_call_id="tc_byo_1",
            connector_class="byo",
            calls=1,
            upstream_usd=0.0,
        )

        with structlog.testing.capture_logs() as cap_logs:
            count = ingest_request_logs([event])

        assert count == 1
        assert not any(
            log.get("event") == "log_ingestion_skipped_no_org" for log in cap_logs
        )
        assert (
            AgentccRequestLog.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 0
        )

        rows = list(UsageEventLog.objects.filter(organization=organization))
        assert len(rows) == 1
        row = rows[0]
        assert row.event_type == V2BillingEventType.MCP_BYO_CALLS.value
        assert row.dimension == V2BillingEventType.MCP_BYO_CALLS.value
        assert row.amount_display == Decimal("1")
        assert row.properties["connector_class"] == "byo"
        assert row.properties["execution_fee_micros"] == BYO_EXECUTION_FEE_MICROS
        assert (
            row.properties["managed_tool_markup_bps"] == DEFAULT_MANAGED_TOOL_MARKUP_BPS
        )

        summary = UsageSummary.objects.get(
            organization=organization,
            dimension=V2BillingEventType.MCP_BYO_CALLS.value,
            period=row.period,
        )
        assert summary.total_usage == Decimal("1")

    def test_managed_mcp_call_charges_execution_fee_only_without_upstream_passthrough(
        self, organization
    ):
        event = _mcp_call_event(
            org_id=str(organization.id),
            tool_call_id="tc_managed_1",
            connector_class="managed",
            calls=1,
            upstream_usd=0.005,
            upstream_cost_micros=5000,
            billed_cost_micros=5000,
            markup_bps=0,
            server_id="fagi.exa",
            tool="search",
        )

        count = ingest_request_logs([event])
        assert count == 1

        by_dim = {
            row.dimension: row
            for row in UsageEventLog.objects.filter(organization=organization)
        }
        assert set(by_dim) == {V2BillingEventType.MCP_MANAGED_CALLS.value}
        exec_row = by_dim[V2BillingEventType.MCP_MANAGED_CALLS.value]
        assert exec_row.amount_display == Decimal("1")
        assert (
            exec_row.properties["execution_fee_micros"] == MANAGED_EXECUTION_FEE_MICROS
        )
        assert (
            exec_row.properties["managed_tool_markup_bps"]
            == DEFAULT_MANAGED_TOOL_MARKUP_BPS
        )

        exec_summary = UsageSummary.objects.get(
            organization=organization,
            dimension=V2BillingEventType.MCP_MANAGED_CALLS.value,
            period=exec_row.period,
        )
        assert exec_summary.total_usage == Decimal("1")
        assert not UsageSummary.objects.filter(
            organization=organization,
            dimension="paid_tool_upstream_usd",
        ).exists()

    def test_mixed_managed_tool_call_and_mcp_call_charges_upstream_once(
        self, organization
    ):
        managed_credits.grant(
            organization,
            1_000_000,
            idempotency_key="seed:managed-mixed-batch",
            actor=None,
            note="seed managed credit wallet for mixed batch test",
        )
        org_id = str(organization.id)
        tool_call_id = "tc_managed_mix_1"
        now_ms = int(datetime.now(UTC).timestamp() * 1000)

        tool_call_event = {
            "kind": "tool_call",
            "v": 1,
            "event_id": tool_call_id,
            "tool_call_id": tool_call_id,
            "org_id": org_id,
            "request_id": f"req_{tool_call_id}",
            "server_id": "fagi.exa",
            "tool": "fagi.exa__search",
            "upstream_tool": "search",
            "outcome": "success",
            "dispatched": True,
            "billing_mode": "managed",
            "credential_type": "managed",
            "cost_source": "price_table",
            "upstream_cost_micros": 5000,
            "billed_cost_micros": 5000,
            "markup_bps": 0,
            "ts_ms": now_ms,
        }
        mcp_call_event = _mcp_call_event(
            org_id=org_id,
            tool_call_id=tool_call_id,
            connector_class="managed",
            calls=1,
            upstream_usd=0.005,
            upstream_cost_micros=5000,
            billed_cost_micros=5000,
            markup_bps=0,
            server_id="fagi.exa",
            tool="search",
            ts_ms=now_ms,
        )

        # Single webhook batch carrying both tool_call and mcp_call for the same call.
        count = ingest_request_logs([tool_call_event, mcp_call_event])
        assert count == 2

        # Upstream cost is settled exactly once via managed credits on tool_call.
        spends = list(
            ManagedCreditEntry.objects.filter(
                organization=organization,
                kind=ManagedCreditEntry.Kind.SPEND,
            )
        )
        assert len(spends) == 1
        assert spends[0].amount_micros == -5000
        assert spends[0].idempotency_key == f"tool:{org_id}:{tool_call_id}"

        # mcp_call records only the execution-fee meter, with zero pass-through row.
        exec_rows = list(
            UsageEventLog.objects.filter(
                organization=organization,
                dimension=V2BillingEventType.MCP_MANAGED_CALLS.value,
            )
        )
        assert len(exec_rows) == 1
        assert exec_rows[0].amount_display == Decimal("1")
        assert not UsageEventLog.objects.filter(
            organization=organization,
            dimension="paid_tool_upstream_usd",
        ).exists()
        assert not UsageSummary.objects.filter(
            organization=organization,
            dimension="paid_tool_upstream_usd",
        ).exists()

        # Replaying the mixed batch is idempotent and creates no additional charges.
        assert ingest_request_logs([dict(tool_call_event), dict(mcp_call_event)]) == 0
        assert (
            ManagedCreditEntry.objects.filter(
                organization=organization,
                kind=ManagedCreditEntry.Kind.SPEND,
            ).count()
            == 1
        )
        assert (
            UsageEventLog.objects.filter(
                organization=organization,
                dimension=V2BillingEventType.MCP_MANAGED_CALLS.value,
            ).count()
            == 1
        )
        assert not UsageEventLog.objects.filter(
            organization=organization,
            dimension="paid_tool_upstream_usd",
        ).exists()

    def test_duplicate_delivery_is_idempotent_in_batch_and_on_retry(self, organization):
        event = _mcp_call_event(
            org_id=str(organization.id),
            tool_call_id="tc_dup_1",
            connector_class="managed",
            calls=1,
            upstream_usd=0.01,
            upstream_cost_micros=10000,
            billed_cost_micros=10000,
        )

        # Duplicate within the same webhook batch is charged once (execution fee only).
        first_count = ingest_request_logs([event, dict(event)])
        assert first_count == 1

        # Retry delivery is idempotent and adds zero new charges.
        retry_count = ingest_request_logs([dict(event)])
        assert retry_count == 0

        assert (
            UsageEventLog.objects.filter(
                organization=organization,
                dimension=V2BillingEventType.MCP_MANAGED_CALLS.value,
            ).count()
            == 1
        )
        assert (
            UsageEventLog.objects.filter(
                organization=organization,
                dimension="paid_tool_upstream_usd",
            ).count()
            == 0
        )
        exec_summary = UsageSummary.objects.get(
            organization=organization,
            dimension=V2BillingEventType.MCP_MANAGED_CALLS.value,
        )
        assert exec_summary.total_usage == Decimal("1")
        assert not UsageSummary.objects.filter(
            organization=organization,
            dimension="paid_tool_upstream_usd",
        ).exists()

    def test_missing_or_invalid_org_id_and_missing_key_rejected_safely(
        self, organization
    ):
        other_org = Organization.objects.create(name="Isolated Peer Org")
        bad_events = [
            _mcp_call_event(org_id="", tool_call_id="tc_empty_org"),
            _mcp_call_event(org_id="not-a-uuid", tool_call_id="tc_bad_uuid"),
            _mcp_call_event(org_id=str(uuid4()), tool_call_id="tc_unknown_org"),
            _mcp_call_event(
                org_id=str(organization.id),
                tool_call_id="",
                event_id="",
            ),
            _mcp_call_event(
                org_id=str(organization.id),
                tool_call_id="tc_neg_upstream",
                upstream_usd=-1.0,
            ),
        ]
        valid_event = _mcp_call_event(
            org_id=str(organization.id),
            tool_call_id="tc_valid_after_bad",
            connector_class="byo",
        )

        with structlog.testing.capture_logs() as cap_logs:
            count = ingest_request_logs([*bad_events, valid_event])

        assert count == 1
        rejected = [
            log for log in cap_logs if log.get("event") == "mcp_call_usage_rejected"
        ]
        assert len(rejected) == 5
        assert not any(
            log.get("event") == "log_ingestion_skipped_no_org" for log in cap_logs
        )
        assert UsageEventLog.objects.filter(organization=organization).count() == 1
        assert UsageEventLog.objects.filter(organization=other_org).count() == 0

    def test_mixed_webhook_batch_keeps_request_logs_and_tool_calls_unchanged(
        self, api_client, organization
    ):
        now = timezone.now()
        org_id = str(organization.id)
        payload = {
            "logs": [
                {
                    "request_id": "req_llm_1",
                    "model": "gpt-4o",
                    "provider": "openai",
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                    "status_code": 200,
                    "latency_ms": 42,
                    "timestamp": now.isoformat(),
                    "metadata": {"org_id": org_id, "key_org_id": org_id},
                },
                {
                    "kind": "tool_call",
                    "v": 1,
                    "event_id": "evt_tc_mix_1",
                    "tool_call_id": "evt_tc_mix_1",
                    "org_id": org_id,
                    "server_id": "crm",
                    "tool": "crm__search",
                    "upstream_tool": "search",
                    "outcome": "success",
                    "dispatched": True,
                    "ts_ms": int(now.timestamp() * 1000),
                },
                _mcp_call_event(
                    org_id=org_id,
                    tool_call_id="evt_tc_mix_1",
                    connector_class="byo",
                ),
            ]
        }

        with (
            patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "wh-secret"),
            patch(
                "agentcc.services.log_ingestion._resolve_gateway_log_storage",
                return_value=("raw_050", False),
            ),
        ):
            resp = api_client.post(
                "/agentcc/webhook/logs/",
                payload,
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )

        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["result"]["ingested"] == 3
        assert AgentccRequestLog.no_workspace_objects.filter(
            organization=organization, request_id="req_llm_1"
        ).exists()
        assert AgentccToolCall.objects.filter(
            organization=organization, event_id="evt_tc_mix_1"
        ).exists()
        assert (
            UsageEventLog.objects.filter(
                organization=organization,
                dimension=V2BillingEventType.MCP_BYO_CALLS.value,
            ).count()
            == 1
        )

    def test_cloud_v2_usage_ingest_delegation_passes_canonical_payload(
        self, organization
    ):
        captured: list[dict[str, object]] = []

        def _fake_ingest_v2(events):
            captured.extend(events)
            return {
                "accepted": len(events),
                "duplicates": 0,
                "skipped": 0,
                "errors": [],
            }

        fake_mod = types.ModuleType("ee.cloud.billing.v2_usage_ingest")
        fake_mod.ingest_v2_usage_events = _fake_ingest_v2  # type: ignore[attr-defined]
        fake_cloud = types.ModuleType("ee.cloud")
        fake_billing = types.ModuleType("ee.cloud.billing")

        ts_ms = 1_765_533_600_000
        events = [
            _mcp_call_event(
                org_id=str(organization.id),
                tool_call_id="tc_cloud_1",
                connector_class="managed",
                calls=2,
                upstream_usd=0.25,
                upstream_cost_micros=250_000,
                billed_cost_micros=250_000,
                ts_ms=ts_ms,
            ),
            _mcp_call_event(
                org_id=str(organization.id),
                tool_call_id="tc_cloud_2",
                connector_class="managed_oauth",
                calls=1,
                upstream_usd=0.05,
                upstream_cost_micros=50_000,
                billed_cost_micros=50_000,
                ts_ms=ts_ms,
            ),
            _mcp_call_event(
                org_id=str(organization.id),
                tool_call_id="tc_cloud_3",
                connector_class="oauth",
                calls=1,
                upstream_usd=0.02,
                upstream_cost_micros=20_000,
                billed_cost_micros=20_000,
                ts_ms=ts_ms,
            ),
        ]

        with patch.dict(
            sys.modules,
            {
                "ee.cloud": fake_cloud,
                "ee.cloud.billing": fake_billing,
                "ee.cloud.billing.v2_usage_ingest": fake_mod,
            },
        ):
            count = ingest_request_logs(events)

        assert count == 3
        assert len(captured) == 3
        sent = captured[0]
        assert sent["kind"] == "mcp_call"
        assert sent["org_id"] == str(organization.id)
        assert sent["idempotency_key"] == "mcp_call:tc_cloud_1"
        assert sent["connector_class"] == "managed"
        assert sent["calls"] == 2
        # Managed upstream cost is settled by tool_call; Cloud V2 must receive 0
        # so it emits only mcp_managed_calls without paid_tool_upstream_usd.
        assert [row["upstream_usd"] for row in captured] == ["0", "0", "0"]
        assert sent["timestamp"] == datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)

    def test_oss_without_ee_handler_drops_mcp_call_safely_without_error(
        self, organization
    ):
        from agentcc.services.mcp_usage_registry import (
            NullMCPUsageIngestPort,
            get_mcp_usage_ingest_port,
            register_mcp_usage_ingest_port,
        )

        previous = get_mcp_usage_ingest_port()
        register_mcp_usage_ingest_port(NullMCPUsageIngestPort())
        try:
            with structlog.testing.capture_logs() as cap_logs:
                count = ingest_request_logs(
                    [
                        _mcp_call_event(
                            org_id=str(organization.id),
                            tool_call_id="tc_oss_1",
                        )
                    ]
                )
        finally:
            register_mcp_usage_ingest_port(previous)

        assert count == 0
        assert not any(
            log.get("event") == "log_ingestion_skipped_no_org" for log in cap_logs
        )
        assert UsageEventLog.objects.filter(organization=organization).count() == 0

    def test_platform_connector_class_is_not_billed(self, organization):
        event = _mcp_call_event(
            org_id=str(organization.id),
            tool_call_id="tc_platform_1",
            connector_class="platform",
            calls=5,
        )
        with structlog.testing.capture_logs() as cap_logs:
            assert ingest_request_logs([event]) == 0
        assert not any(
            log.get("event") == "log_ingestion_skipped_no_org" for log in cap_logs
        )
        assert UsageEventLog.objects.filter(organization=organization).count() == 0
