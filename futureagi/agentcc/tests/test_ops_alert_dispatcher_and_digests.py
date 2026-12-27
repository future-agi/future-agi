"""Unit and integration tests for alert_dispatcher and email_sender digests."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from agentcc.models import AgentccEmailAlert, AgentccRequestLog
from agentcc.serializers.email_alert import AgentccEmailAlertWriteSerializer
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
                {
                    alert.pk: [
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
                    ]
                },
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

        # The next ticks do not try the mail server again; one 5 minutes later does.
        with patch.object(email_sender, "send_alert_digest") as mock_send:
            for minutes in (1, 4):
                assert alert_dispatcher.dispatch_pending(
                    org_id=organization.pk, now=now + timedelta(minutes=minutes)
                ) == {"sent": 0, "failed": 0}
        mock_send.assert_not_called()
        now += timedelta(minutes=4)

        # Failed send restores previous last_triggered_at, so no cooldown applies.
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
                {
                    alert.pk: [
                        {
                            "event": "error.occurred",
                            "at": (now + timedelta(minutes=2)).isoformat(),
                            "context": {"Model": "gpt-4o", "Status": 503},
                        }
                    ]
                },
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

    def test_a_threshold_alert_repeats_only_while_the_threshold_is_crossed(
        self, organization
    ):
        start = timezone.now()
        AgentccEmailAlert.objects.create(
            organization=organization,
            name="Latency",
            recipients=["ops@example.com"],
            events=["latency.spike"],
            provider="sendgrid",
            cooldown_minutes=10,
            thresholds={"window_minutes": 2, "latency_ms": 500, "min_requests": 1},
        )

        def slow_request(minute):
            AgentccRequestLog.objects.create(
                organization=organization,
                request_id=f"slow-{minute}",
                model="gpt-4o",
                provider="openai",
                status_code=200,
                latency_ms=1200,
                started_at=start + timedelta(minutes=minute),
            )

        def emails(minutes):
            with patch.object(
                email_sender, "send_alert_digest", return_value={"success": True}
            ) as send:
                sent_at = []
                for minute in minutes:
                    before = send.call_count
                    alert_dispatcher.evaluate_email_alerts(
                        now=start + timedelta(minutes=minute)
                    )
                    if send.call_count > before:
                        sent_at.append(minute)
            return sent_at

        # Crossed until minute 5, then recovered: one email.
        for minute in range(5):
            slow_request(minute)
        assert emails(range(20)) == [0]

        # Crossed all the time: again after each cooldown.
        for minute in range(20, 35):
            slow_request(minute)
        assert emails(range(20, 35)) == [20, 30]

    def test_another_threshold_crossed_in_the_cooldown_is_in_the_next_email(
        self, organization
    ):
        start = timezone.now()
        AgentccEmailAlert.objects.create(
            organization=organization,
            name="Errors and cost",
            recipients=["ops@example.com"],
            events=["error.rate_spike", "cost.threshold"],
            provider="sendgrid",
            cooldown_minutes=60,
            thresholds={"window_minutes": 2, "cost_usd": 10, "min_requests": 1},
        )

        def request(minute, **fields):
            AgentccRequestLog.objects.create(
                organization=organization,
                request_id=f"request-{minute}",
                model="gpt-4o",
                provider="openai",
                started_at=start + timedelta(minutes=minute),
                **fields,
            )

        # Both have recovered long before the cooldown ends.
        request(0, status_code=500, is_error=True)
        request(1, status_code=500, is_error=True)
        request(20, status_code=200, cost=Decimal("25"))

        emails = {}
        with patch.object(
            email_sender,
            "send_alert_digest",
            side_effect=lambda alert, pending: {"success": True},
        ) as send:
            for minute in range(0, 180):
                before = send.call_count
                alert_dispatcher.evaluate_email_alerts(
                    now=start + timedelta(minutes=minute)
                )
                if send.call_count > before:
                    emails[minute] = sorted(send.call_args.args[1])

        assert emails == {0: ["error.rate_spike"], 60: ["cost.threshold"]}

    @staticmethod
    def _failing_alert(organization):
        return AgentccEmailAlert.objects.create(
            organization=organization,
            name="Budget",
            recipients=["ops@example.com"],
            events=["budget.exceeded"],
            provider="sendgrid",
            cooldown_minutes=0,
            dispatch_state={"pending": {"budget.exceeded": {"count": 1}}},
        )

    @staticmethod
    def _tries(start, minutes, success=False):
        """The minutes at which a tick called the mail provider."""
        tried = []
        with patch.object(
            email_sender, "send_alert_digest", return_value={"success": success}
        ) as send:
            for minute in minutes:
                before = send.call_count
                alert_dispatcher.dispatch_pending(now=start + timedelta(minutes=minute))
                if send.call_count > before:
                    tried.append(minute)
        return tried

    def test_the_wait_after_a_failed_email_doubles_up_to_an_hour(self, organization):
        alert = self._failing_alert(organization)
        start = timezone.now()

        tried = self._tries(start, range(200))

        assert tried == [0, 5, 15, 35, 75, 135, 195]
        # A send that works ends the count: the next failure waits 5 minutes.
        assert self._tries(start, [255], success=True) == [255]
        alert.refresh_from_db()
        assert alert.dispatch_state["retry"] == {}
        alert.dispatch_state["pending"] = {"budget.exceeded": {"count": 1}}
        alert.save()
        assert self._tries(start, range(300, 310)) == [300, 305]

    def test_events_stay_pending_after_a_hundred_failed_emails(self, organization):
        alert = self._failing_alert(organization)
        start = timezone.now()
        alert.dispatch_state["retry"] = {"failures": 99, "at": start.isoformat()}
        alert.save()

        assert self._tries(start, range(61)) == [0, 60]

        alert.refresh_from_db()
        assert alert.dispatch_state["pending"]["budget.exceeded"]["count"] == 1
        assert alert.dispatch_state["retry"]["failures"] == 101

    def test_corrected_mail_settings_are_tried_at_once(self, organization):
        alert = self._failing_alert(organization)
        start = timezone.now()
        assert self._tries(start, range(40)) == [0, 5, 15, 35]

        def edit(**data):
            alert.refresh_from_db()
            serializer = AgentccEmailAlertWriteSerializer(
                alert, data=data, partial=True
            )
            serializer.is_valid(raise_exception=True)
            serializer.save()

        settings = {"api_key": "corrected", "from_email": "ops@example.com"}
        edit(provider_config=settings)
        assert self._tries(start, [40]) == [40]

        # Another edit keeps the wait.
        edit(name="Budget alert")
        assert self._tries(start, [41]) == []

    def test_a_run_starts_no_send_after_its_time_is_up(self, organization):
        now = timezone.now()
        for n in range(3):
            AgentccEmailAlert.objects.create(
                organization=organization,
                name=f"Alert {n}",
                recipients=["ops@example.com"],
                events=["error.occurred"],
                provider="smtp",
                dispatch_state={"pending": {"error.occurred": {"count": 1}}},
            )
        clock = SimpleNamespace(seconds=0.0)

        def slow_send(alert, pending):
            clock.seconds += 45
            return {"success": True}

        with (
            patch.object(email_sender, "send_alert_digest", side_effect=slow_send),
            patch.object(
                alert_dispatcher,
                "time",
                SimpleNamespace(monotonic=lambda: clock.seconds),
            ),
        ):
            assert alert_dispatcher.evaluate_email_alerts(now=now)["sent"] == 2
            assert alert_dispatcher.evaluate_email_alerts(now=now)["sent"] == 1
