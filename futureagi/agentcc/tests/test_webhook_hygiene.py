"""Tests for off-ingest webhook delivery, queue capping, pending expiry, and purging."""

from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from agentcc.models import AgentccAPIKey, AgentccWebhook, AgentccWebhookEvent
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.services.webhook_delivery import (
    deliver_webhook_events,
    shown_delivery_error,
)
from agentcc.services.webhook_hygiene import (
    PENDING_CAP_EXCEEDED_ERROR,
    PENDING_EXPIRED_ERROR,
    WEBHOOK_INACTIVE_OR_DELETED_ERROR,
    cancel_orphaned_webhook_events,
    enforce_pending_cap,
    expire_stale_pending_events,
    purge_webhook_events,
)


def _create_webhook(org, name="alerts", *, is_active=True, deleted=False):
    hook = AgentccWebhook.objects.create(
        organization=org,
        name=name,
        url="https://example.com/hook",
        events=["request.completed"],
        is_active=is_active,
    )
    if deleted:
        AgentccWebhook.no_workspace_objects.filter(pk=hook.pk).update(deleted=True)
        hook.refresh_from_db()
    return hook


def _create_event(org, webhook, *, status=AgentccWebhookEvent.PENDING, age_hours=0):
    event = AgentccWebhookEvent.no_workspace_objects.create(
        organization=org,
        webhook=webhook,
        event_type="request.completed",
        payload={"request_id": f"req-{age_hours}"},
        status=status,
    )
    if age_hours:
        ts = timezone.now() - timedelta(hours=age_hours)
        AgentccWebhookEvent.no_workspace_objects.filter(pk=event.pk).update(
            created_at=ts
        )
        event.refresh_from_db()
    return event


@pytest.mark.django_db
class TestWebhookDeliveryOffIngestAndHygiene:
    def test_ingest_enqueues_and_caps_pending_without_inline_http_delivery(
        self, organization, settings
    ):
        settings.AGENTCC_WEBHOOK_MAX_PENDING_PER_WEBHOOK = 2
        AgentccAPIKey.objects.create(
            gateway_key_id="off-ingest-key",
            name="off-ingest-key",
            organization=organization,
        )
        webhook = _create_webhook(organization, name="capped-hook")

        logs = [
            {
                "request_id": f"off-ingest-{idx}",
                "model": "gpt-4o",
                "provider": "openai",
                "status_code": 200,
                "auth_key_id": "off-ingest-key",
                "metadata": {"org_id": str(organization.id)},
            }
            for idx in range(4)
        ]

        with patch(
            "agentcc.services.webhook_delivery.deliver_webhook_events"
        ) as mock_deliver:
            assert ingest_request_logs(logs) == 4
            mock_deliver.assert_not_called()

        pending = AgentccWebhookEvent.no_workspace_objects.filter(
            webhook=webhook, status=AgentccWebhookEvent.PENDING
        )
        dead = AgentccWebhookEvent.no_workspace_objects.filter(
            webhook=webhook, status=AgentccWebhookEvent.DEAD_LETTER
        )
        assert pending.count() == 2
        assert dead.count() == 2
        assert all(ev.last_error == PENDING_CAP_EXCEEDED_ERROR for ev in dead)
        assert shown_delivery_error(PENDING_CAP_EXCEEDED_ERROR) == (
            PENDING_CAP_EXCEEDED_ERROR
        )

    def test_enforce_pending_cap_zero_disables_limit(self, organization):
        webhook = _create_webhook(organization, name="uncapped-hook")
        for idx in range(3):
            _create_event(organization, webhook, age_hours=idx)

        assert enforce_pending_cap([webhook.id], max_pending=0) == 0
        assert (
            AgentccWebhookEvent.no_workspace_objects.filter(
                webhook=webhook, status=AgentccWebhookEvent.PENDING
            ).count()
            == 3
        )

    @patch("agentcc.services.webhook_delivery.ensure_public_http_url")
    @patch("agentcc.services.webhook_delivery.build_ssrf_safe_session")
    def test_deliver_expires_stale_pending_events_without_posting(
        self, mock_build_session, _mock_url_check, organization, settings
    ):
        settings.AGENTCC_WEBHOOK_PENDING_MAX_AGE_HOURS = 24
        webhook = _create_webhook(organization, name="expiry-hook")
        stale = _create_event(organization, webhook, age_hours=48)
        fresh = _create_event(organization, webhook, age_hours=1)

        http = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        http.post.return_value = resp
        mock_build_session.return_value = http

        result = deliver_webhook_events(org_id=organization.id, limit=10)

        stale.refresh_from_db()
        fresh.refresh_from_db()
        assert result == {"delivered": 1, "failed": 0}
        assert stale.status == AgentccWebhookEvent.DEAD_LETTER
        assert stale.last_error == PENDING_EXPIRED_ERROR
        assert shown_delivery_error(PENDING_EXPIRED_ERROR) == PENDING_EXPIRED_ERROR
        assert fresh.status == AgentccWebhookEvent.DELIVERED
        assert http.post.call_count == 1

    def test_expire_stale_pending_zero_disables_expiry(self, organization):
        webhook = _create_webhook(organization, name="no-expiry-hook")
        stale = _create_event(organization, webhook, age_hours=72)

        assert expire_stale_pending_events(max_age_hours=0) == 0
        stale.refresh_from_db()
        assert stale.status == AgentccWebhookEvent.PENDING

    def test_cancel_orphaned_webhook_events(self, organization):
        deleted_hook = _create_webhook(organization, name="deleted-hook", deleted=True)
        inactive_hook = _create_webhook(
            organization, name="inactive-hook", is_active=False
        )
        active_hook = _create_webhook(organization, name="active-hook", is_active=True)

        ev_deleted = _create_event(organization, deleted_hook)
        ev_inactive = _create_event(organization, inactive_hook)
        ev_active = _create_event(organization, active_hook)

        cancelled = cancel_orphaned_webhook_events(org_id=organization.id)

        assert cancelled == 2
        ev_deleted.refresh_from_db()
        ev_inactive.refresh_from_db()
        ev_active.refresh_from_db()
        assert ev_deleted.status == AgentccWebhookEvent.DEAD_LETTER
        assert ev_deleted.last_error == WEBHOOK_INACTIVE_OR_DELETED_ERROR
        assert ev_inactive.status == AgentccWebhookEvent.DEAD_LETTER
        assert ev_active.status == AgentccWebhookEvent.PENDING

    def test_purge_webhook_events_and_management_command(self, organization):
        active_hook = _create_webhook(organization, name="purge-active")
        deleted_hook = _create_webhook(organization, name="purge-deleted", deleted=True)

        old_delivered = _create_event(
            organization,
            active_hook,
            status=AgentccWebhookEvent.DELIVERED,
            age_hours=24 * 40,
        )
        recent_delivered = _create_event(
            organization,
            active_hook,
            status=AgentccWebhookEvent.DELIVERED,
            age_hours=2,
        )
        old_dead = _create_event(
            organization,
            active_hook,
            status=AgentccWebhookEvent.DEAD_LETTER,
            age_hours=24 * 40,
        )
        pending = _create_event(
            organization,
            active_hook,
            status=AgentccWebhookEvent.PENDING,
            age_hours=24 * 40,
        )
        orphan_ev = _create_event(
            organization,
            deleted_hook,
            status=AgentccWebhookEvent.PENDING,
            age_hours=1,
        )

        # Dry-run counts without deleting.
        dry_counts = purge_webhook_events(
            delivered_older_than_days=30,
            terminal_older_than_days=30,
            deleted_webhooks=True,
            organization_id=organization.id,
            dry_run=True,
        )
        assert dry_counts == {"delivered": 1, "deleted_webhooks": 1, "terminal": 1}
        assert (
            AgentccWebhookEvent.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 5
        )

        # Validation error when no purge criteria specified.
        with pytest.raises(CommandError):
            call_command("purge_agentcc_webhook_events")

        # Real purge via management command.
        out = StringIO()
        call_command(
            "purge_agentcc_webhook_events",
            "--delivered-older-than-days",
            "30",
            "--terminal-older-than-days",
            "30",
            "--deleted-webhooks",
            "--organization",
            str(organization.id),
            "--sleep-seconds",
            "0",
            stdout=out,
        )
        assert "Deleted 3 webhook events" in out.getvalue()

        remaining_ids = set(
            AgentccWebhookEvent.no_workspace_objects.filter(
                organization=organization
            ).values_list("id", flat=True)
        )
        assert remaining_ids == {recent_delivered.id, pending.id}
        assert old_delivered.id not in remaining_ids
        assert old_dead.id not in remaining_ids
        assert orphan_ev.id not in remaining_ids


def test_agentcc_webhook_schedules_and_registry_wired():
    from tfc.celery import celery_app
    from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES
    from tfc.temporal.schedules import ALL_SCHEDULES

    schedule_ids = {s.schedule_id for s in ALL_SCHEDULES}
    assert "agentcc-webhook-delivery" in schedule_ids
    assert "agentcc-webhook-maintenance" in schedule_ids
    assert "tfc.temporal.schedules.agentcc_webhooks" in TEMPORAL_ACTIVITY_MODULES
    assert "agentcc_process_webhook_events" in celery_app.conf.beat_schedule
    assert "agentcc_maintain_webhook_events" in celery_app.conf.beat_schedule
