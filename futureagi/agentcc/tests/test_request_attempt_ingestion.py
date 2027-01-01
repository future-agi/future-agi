"""Log-entry-v2 upstream attempts (AgentccRequestAttempt) ingestion, API and retention."""

from datetime import UTC, datetime, timedelta

import pytest

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig, AgentccRequestAttempt, AgentccRequestLog
from agentcc.serializers.request_log import AgentccRequestLogDetailSerializer
from agentcc.services.log_ingestion import MAX_ATTEMPTS, ingest_request_logs
from agentcc.services.retention import RetentionPolicy, purge_org_request_records


def _entry(request_id, organization, **fields):
    return {
        "request_id": request_id,
        "timestamp": "2026-10-20T09:00:00Z",
        "model": "gpt-4o-mini",
        "provider": "openai",
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "total_tokens": 150,
        "status_code": 200,
        "auth_key_id": "key-att",
        "metadata": {"org_id": str(organization.id)},
        **fields,
    }


def _attempt(request_id, index, **overrides):
    data = {
        "attempt_id": f"{request_id}.{index}",
        "index": index,
        "kind": "primary" if index == 1 else "retry",
        "reason": "" if index == 1 else "rate_limit",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "endpoint_id": "ep-1",
        "upstream_provider": "openai",
        "served_upstream_provider": "openai",
        "upstream_key_id": "kh-1",
        "credential_type": "managed",
        "status_code": 200,
        "outcome": "success",
        "error_class": "",
        "error_origin": "",
        "error_message": "",
        "started_at": "2026-10-20T09:00:00Z",
        "latency_ms": 210,
        "ttfb_ms": 45,
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "cached_tokens": 10,
        "cache_write_tokens": 0,
        "reasoning_tokens": 5,
        "upstream_cost_micros": 1200,
        "billed_cost_micros": 1500,
        "landed_cost_micros": 1300,
        "upstream_fee_bps": 100,
        "processing_fee_bps": 290,
        "cost_source": "catalog",
        "usage_estimated": False,
        "billable": True,
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
class TestRequestAttemptIngestion:
    def test_ingests_attempts_in_order_including_hollow_and_replay_idempotency(
        self, organization
    ):
        entry = _entry(
            "req-att-1",
            organization,
            attempt_count=2,
            attempts=[
                _attempt(
                    "req-att-1",
                    1,
                    kind="primary",
                    outcome="hollow",
                    status_code=200,
                    error_class="empty_response",
                    error_origin="provider",
                    billable=False,
                ),
                _attempt(
                    "req-att-1",
                    2,
                    kind="retry",
                    reason="hollow_response",
                    outcome="success",
                    billable=True,
                ),
            ],
        )

        assert ingest_request_logs([entry]) == 1
        # Replay of the same request must not duplicate log or attempts.
        assert ingest_request_logs([entry]) == 0

        log = AgentccRequestLog.objects.get(
            organization=organization, request_id="req-att-1"
        )
        attempts = list(
            AgentccRequestAttempt.objects.filter(
                organization=organization, request_id="req-att-1"
            ).order_by("index")
        )
        assert len(attempts) == 2
        assert attempts[0].request_log_id == log.id
        assert attempts[0].outcome == AgentccRequestAttempt.Outcome.HOLLOW
        assert attempts[0].billable is False
        assert attempts[1].kind == AgentccRequestAttempt.Kind.RETRY
        assert attempts[1].reason == "hollow_response"
        assert attempts[1].outcome == AgentccRequestAttempt.Outcome.SUCCESS
        assert attempts[1].landed_cost_micros == 1300

    def test_caps_attempts_at_max_attempts(self, organization):
        entry = _entry(
            "req-att-cap",
            organization,
            attempts=[_attempt("req-att-cap", i) for i in range(1, MAX_ATTEMPTS + 5)],
        )

        assert ingest_request_logs([entry]) == 1
        assert (
            AgentccRequestAttempt.objects.filter(
                organization=organization, request_id="req-att-cap"
            ).count()
            == MAX_ATTEMPTS
        )

    def test_skips_malformed_and_sanitizes_oversized_or_nul_fields(self, organization):
        entry = _entry(
            "req-att-dirty",
            organization,
            attempts=[
                "not-a-dict",
                {"attempt_id": "", "index": 1},
                {"attempt_id": "req-att-dirty.0", "index": 0},
                {"attempt_id": "a" * 301, "index": 1},
                _attempt(
                    "req-att-dirty",
                    1,
                    error_message="x" * 900,
                    reason="bad\x00reason",
                ),
            ],
        )

        assert ingest_request_logs([entry]) == 1
        (attempt,) = AgentccRequestAttempt.objects.filter(
            organization=organization, request_id="req-att-dirty"
        )
        assert attempt.attempt_id == "req-att-dirty.1"
        assert len(attempt.error_message) == 512
        assert attempt.reason == ""

    def test_storage_off_stores_no_attempts(self, organization):
        AgentccOrgConfig.objects.update_or_create(
            organization=organization,
            defaults={"privacy": {"gateway_log_storage_mode": "off"}},
        )
        entry = _entry(
            "req-att-off",
            organization,
            attempts=[_attempt("req-att-off", 1)],
        )

        ingest_request_logs([entry])

        assert not AgentccRequestLog.objects.filter(
            organization=organization, request_id="req-att-off"
        ).exists()
        assert not AgentccRequestAttempt.objects.filter(
            organization=organization, request_id="req-att-off"
        ).exists()

    def test_retention_purge_deletes_expired_attempts_by_attempt_days(
        self, organization
    ):
        other = Organization.objects.create(name="other-attempt-retention-org")
        now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
        old = AgentccRequestAttempt.objects.create(
            organization=organization,
            request_id="req-old",
            attempt_id="req-old.1",
            index=1,
            kind=AgentccRequestAttempt.Kind.PRIMARY,
            outcome=AgentccRequestAttempt.Outcome.SUCCESS,
        )
        fresh = AgentccRequestAttempt.objects.create(
            organization=organization,
            request_id="req-fresh",
            attempt_id="req-fresh.1",
            index=1,
            kind=AgentccRequestAttempt.Kind.PRIMARY,
            outcome=AgentccRequestAttempt.Outcome.SUCCESS,
        )
        other_old = AgentccRequestAttempt.objects.create(
            organization=other,
            request_id="req-other",
            attempt_id="req-other.1",
            index=1,
            kind=AgentccRequestAttempt.Kind.PRIMARY,
            outcome=AgentccRequestAttempt.Outcome.SUCCESS,
        )
        AgentccRequestAttempt.objects.filter(pk__in=[old.pk, other_old.pk]).update(
            created_at=now - timedelta(days=10)
        )
        AgentccRequestAttempt.objects.filter(pk=fresh.pk).update(
            created_at=now - timedelta(days=2)
        )

        counts = purge_org_request_records(
            organization,
            RetentionPolicy(request_log_days=30, attempt_days=7),
            now=now,
        )

        assert counts["attempts"] == 1
        assert not AgentccRequestAttempt.objects.filter(pk=old.pk).exists()
        assert AgentccRequestAttempt.objects.filter(pk=fresh.pk).exists()
        assert AgentccRequestAttempt.objects.filter(pk=other_old.pk).exists()


@pytest.mark.django_db
class TestRequestAttemptSerializer:
    def test_detail_serializer_orders_attempts_and_gates_staff_fields(
        self, organization, workspace
    ):
        log = AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-ser-1",
            model="gpt-4o-mini",
            status_code=200,
        )
        AgentccRequestAttempt.objects.create(
            organization=organization,
            request_log=log,
            request_id="req-ser-1",
            attempt_id="req-ser-1.2",
            index=2,
            kind=AgentccRequestAttempt.Kind.RETRY,
            outcome=AgentccRequestAttempt.Outcome.SUCCESS,
            billed_cost_micros=1500,
            landed_cost_micros=1300,
            upstream_fee_bps=100,
            processing_fee_bps=290,
        )
        AgentccRequestAttempt.objects.create(
            organization=organization,
            request_log=log,
            request_id="req-ser-1",
            attempt_id="req-ser-1.1",
            index=1,
            kind=AgentccRequestAttempt.Kind.PRIMARY,
            outcome=AgentccRequestAttempt.Outcome.ERROR,
            status_code=429,
            error_class="rate_limit",
            billed_cost_micros=0,
            landed_cost_micros=0,
            upstream_fee_bps=0,
            processing_fee_bps=0,
        )

        customer_data = AgentccRequestLogDetailSerializer(log).data
        assert [a["index"] for a in customer_data["attempts"]] == [1, 2]
        for field in ("landed_cost_micros", "upstream_fee_bps", "processing_fee_bps"):
            assert field not in customer_data["attempts"][0]
            assert field not in customer_data["attempts"][1]

        class _StaffUser:
            is_staff = True

        class _StaffRequest:
            user = _StaffUser()

        staff_data = AgentccRequestLogDetailSerializer(
            log, context={"request": _StaffRequest()}
        ).data
        assert staff_data["attempts"][1]["landed_cost_micros"] == 1300
        assert staff_data["attempts"][1]["upstream_fee_bps"] == 100
        assert staff_data["attempts"][1]["processing_fee_bps"] == 290
