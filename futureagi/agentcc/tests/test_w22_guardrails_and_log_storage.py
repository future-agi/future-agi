"""W22 regression tests for C1413 (guardrail sync & Lookups) and C0940 (Gateway Log Storage ZDR OFF & ON byte billing)."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from accounts.models import Organization
from agentcc.services import config_push, log_ingestion
from agentcc.views.guardrail_policy import AgentccGuardrailPolicyViewSet
from ee.usage.models.retention_policy import (
    GatewayLogStorageModeChoices,
    RetentionDataTypeChoices,
)
from ee.usage.schemas.event_types import BillingEventType


def _fake_org(org_id=None):
    return Organization(id=org_id or uuid.uuid4(), name="W22 Test Org")


class TestC1413GuardrailSyncAndLookups:
    def test_transform_guardrails_accepts_policies_and_isolates_org(self):
        org_a = uuid.uuid4()
        org_b = uuid.uuid4()
        pol_a_id = uuid.uuid4()
        pol_b_id = uuid.uuid4()

        pol_a = SimpleNamespace(
            id=pol_a_id,
            organization_id=org_a,
            deleted=False,
            encrypted_check_configs=b"enc-blob-a",
        )
        pol_b = SimpleNamespace(
            id=pol_b_id,
            organization_id=org_b,
            deleted=False,
            encrypted_check_configs=b"enc-blob-b",
        )
        pol_deleted = SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=org_a,
            deleted=True,
            encrypted_check_configs=b"enc-blob-deleted",
        )

        guardrails = {
            "checks": {
                "input-validation": {
                    "enabled": True,
                    "action": "block",
                    "config": {
                        "deny_patterns": ["secret\\d+"],
                        "max_message_length": 4096,
                    },
                },
                "lakera-guard": {
                    "enabled": True,
                    "action": "block",
                    "_policy": str(pol_a_id),
                    "config": {
                        "api_key": "__encrypted__",
                    },
                },
                "foreign-check": {
                    "enabled": True,
                    "action": "block",
                    "_policy": str(pol_b_id),
                    "config": {
                        "api_key": "__encrypted__",
                    },
                },
            }
        }

        def fake_decrypt(blob):
            if blob == b"enc-blob-a":
                return {"lakera-guard": {"api_key": "resolved-org-a-key"}}
            if blob == b"enc-blob-b":
                return {"foreign-check": {"api_key": "leaked-org-b-key"}}
            return {}

        with patch(
            "integrations.services.credentials.CredentialManager.decrypt",
            side_effect=fake_decrypt,
        ):
            transformed = config_push._transform_guardrails(
                guardrails,
                org_id=org_a,
                policies=[pol_a, pol_b, pol_deleted],
            )

        checks = transformed["checks"]
        assert checks["input-validation"]["config"]["deny_patterns"] == ["secret\\d+"]
        assert checks["input-validation"]["config"]["max_message_length"] == 4096
        assert checks["lakera-guard"]["config"]["api_key"] == "resolved-org-a-key"
        assert "_policy" not in checks["lakera-guard"]
        # Foreign-org policy MUST NOT be decrypted into org_a's check (sentinel stripped).
        assert "api_key" not in checks["foreign-check"]["config"]

    def test_guardrail_policy_viewset_serializer_context_uses_lookups_constructor(self):
        org = _fake_org()
        user_id = uuid.uuid4()
        user = SimpleNamespace(id=user_id, pk=user_id, is_authenticated=True)
        request = SimpleNamespace(user=user)
        vs = AgentccGuardrailPolicyViewSet()
        ctx = vs._serializer_context(request, org)

        assert ctx["organization"] is org
        assert ctx["outbound_lookups"].organization == str(org.id)
        assert ctx["outbound_lookups"].account == str(user.pk)


class TestC0940GatewayLogStorageZDRAndBilling:
    def _make_entry(self, req_id="req-1", *, billing_mode="byok", prompt="hello world"):
        return {
            "request_id": req_id,
            "model": "gpt-6.2-sol",
            "provider": "openai",
            "resolved_model": "gpt-6.2-sol",
            "status_code": 200,
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "total_tokens": 165,
            "billing_mode": billing_mode,
            "timestamp": "2026-12-10T15:00:00Z",
            "request_body": {"messages": [{"role": "user", "content": prompt}]},
            "response_body": {"choices": [{"message": {"content": "response text"}}]},
            "metadata": {"org_id": "org-1"},
        }

    def test_gateway_log_storage_mode_queries_retention_policy_with_gateway_logs_filter(self):
        org = _fake_org()
        qs = MagicMock()
        qs.values_list.return_value.first.return_value = GatewayLogStorageModeChoices.OFF

        with patch(
            "ee.usage.models.retention_policy.OrganizationRetentionPolicy.objects.filter",
            return_value=qs,
        ) as mock_filter:
            assert log_ingestion._gateway_log_storage_mode(org) == "off"
            assert log_ingestion._gateway_log_storage_disabled(org) is True
            mock_filter.assert_called_with(
                organization=org,
                data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
                deleted=False,
            )

    def test_log_storage_off_stores_zero_rows_and_emits_zero_storage_billing_events(self):
        org = _fake_org()
        entries = [
            self._make_entry("req-zdr-1", billing_mode="managed", prompt="top secret"),
            self._make_entry("req-zdr-2", billing_mode="byok", prompt="also secret"),
        ]

        emitted = []
        with (
            patch.object(log_ingestion, "_gateway_log_storage_mode", return_value="off"),
            patch.object(log_ingestion, "_retention_cutoff", return_value=None),
            patch.object(log_ingestion.transaction, "atomic", return_value=nullcontext()),
            patch.object(log_ingestion, "_lock_org_ingestion"),
            patch.object(log_ingestion, "_existing_request_ids", return_value=set()),
            patch.object(log_ingestion, "_store_new_entries") as mock_store,
            patch.object(log_ingestion, "_after_ingest") as mock_after,
            patch.object(log_ingestion, "_platform_key_ids", return_value=frozenset()),
            patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            added = log_ingestion._ingest_org_logs(org, entries)

        assert added == 0
        mock_store.assert_not_called()
        mock_after.assert_not_called()
        # Managed request still meters request count; zero GATEWAY_LOG_BYTES events emitted.
        assert all(ev.event_type != BillingEventType.GATEWAY_LOG_BYTES for ev in emitted)
        assert any(ev.event_type == BillingEventType.GATEWAY_REQUEST for ev in emitted)

    def test_log_storage_on_meters_exact_utf8_bytes_for_raw_and_observe_modes(self):
        org = _fake_org()
        e1 = self._make_entry("req-store-1", billing_mode="byok", prompt="alpha " * 40)
        e2 = self._make_entry("req-store-2", billing_mode="managed", prompt="beta " * 60)

        for mode, expected_rate in (("raw_050", "0.50"), ("observe_100", "1.00")):
            emitted = []
            stored_rows = []

            def fake_store(o, new_entries):
                pairs = [(e, log_ingestion._log_row(o, e)) for e in new_entries]
                stored_rows.extend(pairs)
                return pairs

            with (
                patch.object(log_ingestion, "_gateway_log_storage_mode", return_value=mode),
                patch.object(log_ingestion, "_retention_cutoff", return_value=None),
                patch.object(log_ingestion.transaction, "atomic", return_value=nullcontext()),
                patch.object(log_ingestion, "_lock_org_ingestion"),
                patch.object(log_ingestion, "_existing_request_ids", return_value=set()),
                patch.object(log_ingestion, "_store_new_entries", side_effect=fake_store),
                patch.object(log_ingestion, "_record_alert_events"),
                patch.object(log_ingestion, "_dispatch_webhook_events"),
                patch.object(log_ingestion, "_ensure_sessions_exist"),
                patch.object(log_ingestion, "_platform_key_ids", return_value=frozenset()),
                patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
                patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
            ):
                added = log_ingestion._ingest_org_logs(org, [e1, e2])

            assert added == 2
            storage_events = [
                ev for ev in emitted if ev.event_type == BillingEventType.GATEWAY_LOG_BYTES
            ]
            assert len(storage_events) == 1
            ev = storage_events[0]
            assert ev.event_type == "gateway_log_bytes"
            expected_bytes = sum(
                log_ingestion._stored_log_payload_bytes(e, r) for e, r in stored_rows
            )
            assert ev.amount == expected_bytes
            assert ev.amount > 400
            assert ev.properties["dimension"] == "gateway_logs_gb"
            assert ev.properties["unit"] == "bytes"
            assert ev.properties["storage_mode"] == mode
            assert ev.properties["rate_usd_per_gb"] == expected_rate
            assert ev.properties["log_count"] == 2
            assert ev.properties["bytes"] == expected_bytes
            expected_usd = Decimal(expected_bytes) / Decimal("1000000000") * Decimal(expected_rate)
            assert ev.properties["estimated_usd"] == f"{expected_usd:.8f}"

    def test_log_storage_duplicate_redelivery_is_not_double_billed(self):
        org = _fake_org()
        entry = self._make_entry("req-dup-1", billing_mode="byok", prompt="payload")
        emitted = []

        with (
            patch.object(log_ingestion, "_gateway_log_storage_mode", return_value="raw_050"),
            patch.object(log_ingestion, "_retention_cutoff", return_value=None),
            patch.object(log_ingestion.transaction, "atomic", return_value=nullcontext()),
            patch.object(log_ingestion, "_lock_org_ingestion"),
            patch.object(log_ingestion, "_existing_request_ids", return_value={"req-dup-1"}),
            patch.object(log_ingestion, "_store_new_entries", return_value=[]) as mock_store,
            patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            added = log_ingestion._ingest_org_logs(org, [entry])

        assert added == 0
        mock_store.assert_called_once_with(org, [])
        assert emitted == []

    def test_internal_service_entries_excluded_from_log_storage_billing(self):
        org = _fake_org()
        internal_entry = self._make_entry("req-int-1", billing_mode="byok")
        internal_entry["request_origin"] = "fa_internal_service"
        row = log_ingestion._log_row(org, internal_entry)
        emitted = []

        with (
            patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            log_ingestion._emit_log_storage_usage_events(org, [internal_entry], [row], "observe_100")

        assert emitted == []

    def test_config_push_privacy_payload_injects_gateway_log_storage_mode_and_validates(self):
        org_id = uuid.uuid4()
        qs = MagicMock()
        qs.values_list.return_value.first.return_value = GatewayLogStorageModeChoices.OFF

        with patch(
            "ee.usage.models.retention_policy.OrganizationRetentionPolicy.objects.filter",
            return_value=qs,
        ):
            privacy = config_push._privacy_payload(org_id, {"content_mode": "full"})

        assert privacy == {"content_mode": "full", "gateway_log_storage_mode": "off"}
        # Must satisfy the shared agentcc-admin JSON schema & Pydantic contract!
        dumped = config_push.dump_stored_org_config({"privacy": privacy})
        assert dumped["privacy"]["gateway_log_storage_mode"] == "off"
        assert dumped["privacy"]["content_mode"] == "full"

    def test_missing_retention_row_and_failing_lookup_fail_closed_to_off(self):
        org = _fake_org()
        entry = self._make_entry("req-fail-closed-1", billing_mode="managed", prompt="secret")

        # 1) Missing retention policy row defaults to 'off' (matching model & billing.yaml).
        empty_qs = MagicMock()
        empty_qs.values_list.return_value.first.return_value = None
        with patch(
            "ee.usage.models.retention_policy.OrganizationRetentionPolicy.objects.filter",
            return_value=empty_qs,
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "off"
            assert config_push._privacy_payload(org.id, None) == {
                "gateway_log_storage_mode": "off"
            }

        # 2) Lookup exception logs an error and FAILS CLOSED to 'off' — storing 0 rows!
        emitted = []
        with (
            patch(
                "ee.usage.models.retention_policy.OrganizationRetentionPolicy.objects.filter",
                side_effect=RuntimeError("db lookup failed"),
            ),
            patch.object(log_ingestion, "_retention_cutoff", return_value=None),
            patch.object(log_ingestion.transaction, "atomic", return_value=nullcontext()),
            patch.object(log_ingestion, "_lock_org_ingestion"),
            patch.object(log_ingestion, "_existing_request_ids", return_value=set()),
            patch.object(log_ingestion, "_store_new_entries") as mock_store,
            patch.object(log_ingestion, "_platform_key_ids", return_value=frozenset()),
            patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "off"
            assert config_push._privacy_payload(org.id, {"content_mode": "full"}) == {
                "content_mode": "full",
                "gateway_log_storage_mode": "off",
            }
            added = log_ingestion._ingest_org_logs(org, [entry])

        assert added == 0
        mock_store.assert_not_called()
        assert any(ev.event_type == BillingEventType.GATEWAY_REQUEST for ev in emitted)
        assert all(ev.event_type != BillingEventType.GATEWAY_LOG_BYTES for ev in emitted)

    def test_push_active_org_config_passes_org_id_and_config_to_push_org_config(self):
        org_id = uuid.uuid4()
        active_cfg = SimpleNamespace(version=3, organization_id=org_id)
        qs = MagicMock()
        qs.first.return_value = active_cfg

        with (
            patch(
                "agentcc.services.config_push.AgentccOrgConfig.no_workspace_objects.filter",
                return_value=qs,
            ),
            patch.object(config_push, "push_org_config", return_value=True) as mock_push,
        ):
            ok = config_push.push_active_org_config(str(org_id))

        assert ok is True
        mock_push.assert_called_once_with(str(org_id), active_cfg)

        # Even when the org has no AgentccOrgConfig yet, push_active_org_config builds a
        # minimal default config so gateway_log_storage_mode still reaches the gateway immediately.
        qs_empty = MagicMock()
        qs_empty.first.return_value = None
        with (
            patch(
                "agentcc.services.config_push.AgentccOrgConfig.no_workspace_objects.filter",
                return_value=qs_empty,
            ),
            patch.object(config_push, "push_org_config", return_value=True) as mock_push2,
        ):
            ok2 = config_push.push_active_org_config(str(org_id))

        assert ok2 is True
        assert mock_push2.call_count == 1
        called_org_id, called_cfg = mock_push2.call_args.args
        assert called_org_id == str(org_id)
        assert called_cfg.version == 0
