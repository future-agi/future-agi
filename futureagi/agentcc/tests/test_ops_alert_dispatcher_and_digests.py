"""Unit and integration tests for alert_dispatcher and email_sender digests."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from agentcc.models import AgentccEmailAlert, AgentccRequestLog
from agentcc.services import alert_dispatcher, email_sender
from tfc.temporal.schedules.agentcc_alerts import (
    evaluate_agentcc_email_alerts_activity,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


class TestEmailSenderDigests:
    def test_public_error_sanitizes_unknown_provider_text(self):
        assert (
            email_sender.public_error(email_sender.SMTP_AUTH_FAILED)
            == email_sender.SMTP_AUTH_FAILED
        )
        assert (
            email_sender.public_error("raw smtp secret 535 user=admin@internal")
            == email_sender.SEND_FAILED
        )

    def test_send_alert_digest_formats_single_and_multi_events(self, organization):
        alert = AgentccEmailAlert.objects.create(
            organization=organization,
            name="Ops <Primary>",
            recipients=["ops@example.com"],
            events=["error.occurred", "cost.threshold"],
            provider="sendgrid",
            cooldown_minutes=10,
        )
        pending = {
            "error.occurred": {
                "count": 3,
                "first_at": "2026-12-18T10:00:00Z",
                "last_at": "2026-12-18T10:02:00Z",
                "context": {"Model": "gpt-4o", "Detail": "<script>x</script>"},
            },
            "cost.threshold": {
                "count": 2,
                "first_at": "2026-12-18T10:01:00Z",
                "last_at": "2026-12-18T10:02:00Z",
                "context": {"Spend": "$12.50"},
            },
        }
        with patch.object(
            email_sender, "deliver_email", return_value={"success": True}
        ) as deliver_mock:
            res = email_sender.send_alert_digest(alert, pending)

        assert res == {"success": True}
        deliver_mock.assert_called_once()
        _, recipients, subject, body = deliver_mock.call_args.args
        assert recipients == ["ops@example.com"]
        assert "Ops <Primary>" in subject
        assert "&lt;script&gt;x&lt;/script&gt;" in body
        assert "Checks over threshold" in body
        assert "Occurrences" in body

    def test_deliver_email_handles_missing_recipients_and_unknown_provider(
        self, organization
    ):
        no_rcpt = AgentccEmailAlert.objects.create(
            organization=organization,
            name="Empty Recipients",
            recipients=[],
            events=["error.occurred"],
            provider="sendgrid",
        )
        assert email_sender.deliver_email(no_rcpt, [], "subj", "<p>hi</p>") == {
            "success": False,
            "error": email_sender.NO_RECIPIENTS,
        }

        bad_provider = AgentccEmailAlert.objects.create(
            organization=organization,
            name="Unknown Provider",
            recipients=["ops@example.com"],
            events=["error.occurred"],
            provider="unknown_mailer",
        )
        res = email_sender.deliver_email(
            bad_provider, ["ops@example.com"], "subj", "<p>hi</p>"
        )
        assert res["success"] is False
        assert res["error"] == email_sender.SEND_FAILED


class TestAlertDispatcher:
    def test_threshold_validation_and_budget_dedup(self):
        assert (
            alert_dispatcher.threshold_errors(
                {"error_rate_percent": 15, "latency_ms": 2000, "cost_usd": 50}
            )
            == []
        )
        bad = alert_dispatcher.threshold_errors(
            {"error_rate_percent": 150, "window_minutes": 0, "unknown_key": 1}
        )
        joined = " ".join(bad)
        assert "error_rate_percent" in joined
        assert "window_minutes" in joined
        assert len(bad) == 2

        now = timezone.now()
        keys: dict[str, str] = {}
        exp = now + timedelta(hours=1)
        keys, claimed_1 = alert_dispatcher.claim_budget_key(keys, "b1", exp, now)
        assert claimed_1 is True
        keys, claimed_2 = alert_dispatcher.claim_budget_key(keys, "b1", exp, now)
        assert claimed_2 is False

    def test_record_cooldown_batching_failure_retention_and_recovery(
        self, organization
    ):
        now = timezone.now()
        alert = AgentccEmailAlert.objects.create(
            organization=organization,
            name="Error Digest Alert",
            recipients=["ops@example.com"],
            events=["error.occurred"],
            provider="sendgrid",
            cooldown_minutes=10,
            last_error="stale error",
            last_error_at=now - timedelta(hours=1),
        )

        # Record two occurrences of the same event; they coalesce in dispatch_state.
        with patch.object(alert_dispatcher, "start_dispatch"):
            recorded = alert_dispatcher.record_request_events(
                organization,
                [
                    {
                        "event": "error.occurred",
                        "at": now.isoformat(),
                        "context": {"Model": "gpt-4o", "Status": 500},
                    },
                    {
                        "event": "error.occurred",
                        "at": now.isoformat(),
                        "context": {"Model": "gpt-4o", "Status": 502},
                    },
                ],
            )
        assert recorded == 1
        alert.refresh_from_db()
        assert alert.dispatch_state["pending"]["error.occurred"]["count"] == 2

        # Failed provider send retains pending events and records sanitized last_error.
        with patch.object(
            email_sender,
            "send_alert_digest",
            return_value={
                "success": False,
                "error": "raw-internal-secret-error",
                "detail": "500 upstream",
            },
        ):
            fail_res = alert_dispatcher.dispatch_pending(
                org_id=organization.pk, now=now
            )
        assert fail_res["failed"] == 1
        alert.refresh_from_db()
        assert alert.dispatch_state["pending"]["error.occurred"]["count"] == 2
        assert alert.last_error == email_sender.SEND_FAILED
        assert alert.last_error_at is not None

        # Failed send restores previous last_triggered_at so retry succeeds on next tick.
        with patch.object(
            email_sender, "send_alert_digest", return_value={"success": True}
        ) as mock_send:
            sent_res = alert_dispatcher.dispatch_pending(
                org_id=organization.pk, now=now + timedelta(minutes=1)
            )
        assert sent_res == {"sent": 1, "failed": 0}
        mock_send.assert_called_once()
        refreshed = AgentccEmailAlert.objects.get(pk=alert.pk)
        assert refreshed.dispatch_state.get("pending") in (None, {})
        assert refreshed.last_error == ""
        assert refreshed.last_error_at is None
        assert refreshed.last_triggered_at == now + timedelta(minutes=1)

        # Record a new event during cooldown -> dispatch_pending waits until cooldown ends.
        with patch.object(alert_dispatcher, "start_dispatch"):
            alert_dispatcher.record_request_events(
                organization,
                [
                    {
                        "event": "error.occurred",
                        "at": (now + timedelta(minutes=2)).isoformat(),
                        "context": {"Model": "gpt-4o", "Status": 503},
                    }
                ],
            )
        with patch.object(
            email_sender, "send_alert_digest", return_value={"success": True}
        ) as mock_send:
            cooling_res = alert_dispatcher.dispatch_pending(
                org_id=organization.pk, now=now + timedelta(minutes=3)
            )
        assert cooling_res == {"sent": 0, "failed": 0}
        mock_send.assert_not_called()

        # After cooldown expires, the queued event is sent.
        with patch.object(
            email_sender, "send_alert_digest", return_value={"success": True}
        ) as mock_send:
            after_res = alert_dispatcher.dispatch_pending(
                org_id=organization.pk, now=now + timedelta(minutes=15)
            )
        assert after_res == {"sent": 1, "failed": 0}
        mock_send.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    def test_evaluate_email_alerts_detects_threshold_breaches(self, organization):
        now = timezone.now()
        alert = AgentccEmailAlert.objects.create(
            organization=organization,
            name="Threshold Alert",
            recipients=["ops@example.com"],
            events=["error.rate_spike", "latency.spike", "cost.threshold"],
            provider="sendgrid",
            cooldown_minutes=0,
            thresholds={
                "window_minutes": 15,
                "error_rate_percent": 10,
                "latency_ms": 500,
                "cost_usd": 1.0,
            },
        )
        for idx in range(5):
            AgentccRequestLog.objects.create(
                organization=organization,
                request_id=f"req-thr-{idx}",
                model="gpt-4o",
                provider="openai",
                status_code=500 if idx < 2 else 200,
                latency_ms=1200,
                cost=Decimal("0.50"),
                is_error=idx < 2,
                started_at=now - timedelta(minutes=2),
            )

        with patch.object(
            email_sender, "send_alert_digest", return_value={"success": True}
        ) as mock_send:
            res = evaluate_agentcc_email_alerts_activity()

        assert res["evaluated"] >= 1
        assert res["sent"] >= 1
        mock_send.assert_called()
        sent_alert, sent_pending = mock_send.call_args.args
        assert sent_alert.pk == alert.pk
        assert set(sent_pending.keys()) == {
            "error.rate_spike",
            "latency.spike",
            "cost.threshold",
        }
