"""Unit and webhook ingestion tests for AgentccToolCall and mcp-tool-call-v1."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.services.log_ingestion import ingest_request_logs


def _tool_call_event(
    *,
    event_id: str,
    org_id: str,
    started_at: datetime,
    server_id: str = "slack",
    tool: str = "post_message",
    outcome: str = "success",
    latency_ms: int = 85,
    api_key_id: str = "",
    user_id: str = "",
    virtual_server_id: str = "",
    gateway_id: str = "",
    billing_mode: str = "byok",
    credential_type: str = "oauth2",
    denied_by: str = "",
    error_code: str = "",
    error_message: str = "",
    session_id: str = "",
    content_mode: str | None = None,
):
    record = {
        "v": 1,
        "kind": "tool_call",
        "event_id": event_id,
        "tool_call_id": event_id,
        "org_id": org_id,
        "started_at": started_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "server_id": server_id,
        "virtual_server_id": virtual_server_id,
        "tool": tool,
        "outcome": outcome,
        "is_error": outcome in {"error", "is_error"},
        "latency_ms": latency_ms,
        "api_key_id": api_key_id,
        "user_id": user_id,
        "session_id": session_id,
        "billing_mode": billing_mode,
        "credential_type": credential_type,
        "denied_by": denied_by,
        "error_code": error_code,
        "error_message": error_message,
    }
    if gateway_id:
        record["gateway_id"] = gateway_id
    if content_mode is not None:
        record["content_mode"] = content_mode
    return record


@pytest.mark.integration
@pytest.mark.api
class TestMcpToolCallIngestion:
    def test_webhook_ingests_mixed_batch_projects_denials_and_dedups_replay(
        self, api_client, organization
    ):
        now = timezone.now()
        org_id = str(organization.id)
        batch = [
            {
                "request_id": "req-mixed-1",
                "model": "gpt-4o-mini",
                "provider": "openai",
                "latency_ms": 40,
                "status_code": 200,
                "metadata": {"org_id": org_id},
            },
            _tool_call_event(
                event_id="evt_managed_1",
                org_id=org_id,
                started_at=now,
                server_id="fagi.search",
                tool="web_search",
                billing_mode="managed",
                credential_type="managed_oauth",
            ),
            _tool_call_event(
                event_id="evt_denied_1",
                org_id=org_id,
                started_at=now,
                server_id="github",
                tool="delete_repo",
                outcome="denied",
                denied_by="policy",
                error_code="policy_denied",
                error_message="blocked by org policy",
            ),
        ]

        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "wh-secret"):
            first = api_client.post(
                "/agentcc/webhook/logs/",
                {"logs": batch},
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            assert first.status_code == status.HTTP_200_OK
            assert first.json()["result"]["ingested"] == 3

            replay = api_client.post(
                "/agentcc/webhook/logs/",
                {"logs": batch},
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            assert replay.status_code == status.HTTP_200_OK
            assert replay.json()["result"]["ingested"] == 0

        assert AgentccToolCall.objects.filter(organization=organization).count() == 2
        assert AgentccRequestLog.no_workspace_objects.filter(
            organization=organization, request_id="mcp_evt_denied_1"
        ).exists()

    def test_unknown_org_and_cross_org_event_id_are_isolated(self, organization):
        now = timezone.now()
        peer_org = Organization.objects.create(name="Peer Isolation Org")
        mixed = [
            {
                "request_id": "req-valid-only",
                "model": "gpt-4o-mini",
                "provider": "openai",
                "status_code": 200,
                "metadata": {"org_id": str(organization.id)},
            },
            _tool_call_event(
                event_id="evt_bad_uuid",
                org_id="not-a-uuid",
                started_at=now,
            ),
            _tool_call_event(
                event_id="evt_missing_org",
                org_id="00000000-0000-0000-0000-000000000000",
                started_at=now,
            ),
        ]
        assert ingest_request_logs(mixed) == 1
        assert (
            AgentccToolCall.objects.filter(
                event_id__in=["evt_bad_uuid", "evt_missing_org"]
            ).count()
            == 0
        )

        assert (
            ingest_request_logs(
                [
                    _tool_call_event(
                        event_id="evt_cross_org",
                        org_id=str(organization.id),
                        started_at=now,
                    )
                ]
            )
            == 1
        )
        assert (
            ingest_request_logs(
                [
                    _tool_call_event(
                        event_id="evt_cross_org",
                        org_id=str(peer_org.id),
                        started_at=now,
                    )
                ]
            )
            == 0
        )
        assert AgentccToolCall.objects.filter(organization=peer_org).count() == 0
        assert (
            AgentccToolCall.objects.filter(
                organization=organization, event_id="evt_cross_org"
            ).count()
            == 1
        )

    def test_oversized_fields_clamp_or_drop_and_model_str(self, organization):
        now = timezone.now()
        long_evt = "e" * 64
        long_id = "k" * 255
        inserted = ingest_request_logs(
            [
                _tool_call_event(
                    event_id=long_evt,
                    org_id=str(organization.id),
                    started_at=now,
                    outcome="denied",
                    denied_by="policy",
                    api_key_id=long_id,
                    user_id=long_id,
                    session_id=long_id,
                    error_message="x" * 2000,
                    latency_ms=2**40,
                    content_mode="full",
                )
            ]
        )
        assert inserted == 1
        row = AgentccToolCall.objects.get(organization=organization, event_id=long_evt)
        assert row.error_message == "x" * 511 + "…"
        assert row.latency_ms is None
        assert row.api_key_id == long_id
        assert str(row) == f"{long_evt} slack/post_message denied"
        assert AgentccRequestLog.no_workspace_objects.filter(
            organization=organization, request_id=f"mcp_{long_evt}"
        ).exists()

    def test_an_error_message_of_exactly_the_limit_is_not_cut(self, organization):
        record = _tool_call_event(
            event_id="evt_exact",
            org_id=str(organization.id),
            started_at=timezone.now(),
            outcome="error",
            error_message="x" * 512,
            content_mode="full",
        )
        assert ingest_request_logs([record]) == 1
        row = AgentccToolCall.objects.get(
            organization=organization, event_id="evt_exact"
        )
        assert row.error_message == "x" * 512

    @pytest.mark.parametrize(
        ("content_mode", "keeps_message"),
        [
            ("full", True),
            ("metadata", False),
            ("none", False),
            (None, False),
        ],
    )
    def test_error_message_text_stored_only_in_full_content_mode(
        self, organization, content_mode, keeps_message
    ):
        canary = "CANARY-ome1874-arg-7f3d"
        event_id = f"evt_err_text_{content_mode or 'absent'}"
        record = _tool_call_event(
            event_id=event_id,
            org_id=str(organization.id),
            started_at=timezone.now(),
            outcome="denied",
            denied_by="policy",
            error_code="upstream_error",
            error_message=f"invalid argument 'query': {canary}",
            content_mode=content_mode,
        )
        record["error_class"] = "upstream"
        record["error_origin"] = "upstream"

        assert ingest_request_logs([record]) == 1

        row = AgentccToolCall.objects.get(organization=organization, event_id=event_id)
        log = AgentccRequestLog.no_workspace_objects.get(
            organization=organization, request_id=f"mcp_{event_id}"
        )
        assert row.error_code == "upstream_error"
        assert row.error_class == "upstream"
        assert row.error_origin == "upstream"
        if keeps_message:
            assert canary in row.error_message
            assert canary in log.error_message
        else:
            assert row.error_message == ""
            assert log.error_message == "upstream_error"
            assert canary not in str(log.metadata)
            assert canary not in str(row.arguments)

    def test_only_a_guardrail_block_is_a_guardrail_match_in_the_request_log(
        self, auth_client, organization
    ):
        """An access rule and a guardrail are both denied_by policy."""
        now = timezone.now()
        lists = {"checked": [], "blocked": [], "masked": [], "shadow": []}
        named = {**lists, "checked": ["blocked_tools"], "blocked": ["blocked_tools"]}
        refusals = {
            "access": ("policy", "tool_denied", lists),
            "approval": ("policy", "approval_required", lists),
            "limit": ("rate_limit", "tool_rate_limited", lists),
            "call": ("policy", "tool_call_blocked", named),
            "result": (
                "policy",
                "tool_result_blocked",
                {**lists, "blocked": ["validate_outputs"]},
            ),
            "old_gateway": ("policy", "tool_call_blocked", lists),
        }
        records = []
        for event_id, (denied_by, error_code, guardrail) in refusals.items():
            record = _tool_call_event(
                event_id=event_id,
                org_id=str(organization.id),
                started_at=now,
                outcome="denied",
                denied_by=denied_by,
                error_code=error_code,
            )
            record["guardrail"] = guardrail
            records.append(record)
        assert ingest_request_logs(records) == len(refusals)

        def result_of(path):
            response = auth_client.get(path)
            assert response.status_code == status.HTTP_200_OK
            return response.json()

        logs = AgentccRequestLog.no_workspace_objects.filter(organization=organization)
        assert set(logs.values_list("error_category", flat=True)) == {"denied"}
        listed = result_of("/agentcc/request-logs/?guardrail_triggered=true")
        rule_and_action = {
            row["request_id"]: (
                row["metadata"].get("guardrail_name"),
                row["metadata"].get("guardrail_action"),
            )
            for row in listed["results"]
        }
        assert rule_and_action == {
            "mcp_call": ("blocked_tools", "blocked"),
            "mcp_result": ("validate_outputs", "blocked"),
            "mcp_old_gateway": (None, "blocked"),
        }
        access = logs.get(request_id="mcp_access")
        assert access.guardrail_results is None
        assert "guardrail_action" not in access.metadata
        overview = result_of("/agentcc/analytics/guardrail-overview/")["result"]
        assert overview["total_requests"] == len(refusals)
        assert overview["guardrail_triggered"] == 3
        assert overview["block_count"] == 2
        rules = result_of("/agentcc/analytics/guardrail-rules/")["result"]["rules"]
        assert {rule["rule"]: rule["avg_latency_ms"] for rule in rules} == {
            "blocked_tools": None,
            "validate_outputs": None,
        }

    def test_webhook_gateway_id_envelope_applies_only_when_unset(
        self, api_client, organization
    ):
        now = timezone.now()
        org_id = str(organization.id)
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "wh-secret"):
            r_phys = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": "gw-phys-1",
                    "logs": [
                        _tool_call_event(
                            event_id="evt_env_1", org_id=org_id, started_at=now
                        ),
                        _tool_call_event(
                            event_id="evt_env_2",
                            org_id=org_id,
                            started_at=now,
                            gateway_id="gw-explicit",
                        ),
                    ],
                },
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            assert r_phys.status_code == status.HTTP_200_OK
            r_def = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": "default",
                    "logs": [
                        _tool_call_event(
                            event_id="evt_env_3",
                            org_id=org_id,
                            started_at=now,
                            virtual_server_id="vs-1",
                        ),
                    ],
                },
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            assert r_def.status_code == status.HTTP_200_OK

        assert (
            AgentccToolCall.objects.get(event_id="evt_env_1").evidence["gateway_id"]
            == "gw-phys-1"
        )
        assert (
            AgentccToolCall.objects.get(event_id="evt_env_2").evidence["gateway_id"]
            == "gw-explicit"
        )
        assert "gateway_id" not in (
            AgentccToolCall.objects.get(event_id="evt_env_3").evidence or {}
        )
