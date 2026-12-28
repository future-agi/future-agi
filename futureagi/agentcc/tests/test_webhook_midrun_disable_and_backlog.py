"""Tests for mid-run webhook disable/delete guards and backlog age logging."""

from __future__ import annotations

import json
from concurrent.futures import Future
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services import webhook_delivery
from agentcc.services.webhook_delivery import (
    WEBHOOK_INACTIVE,
    deliver_webhook_events,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


class _InlinePool:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def submit(self, fn, *args):
        fut: Future = Future()
        try:
            fut.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001
            fut.set_exception(exc)
        return fut


def _make_webhook(org: Organization, name: str, url: str) -> AgentccWebhook:
    return AgentccWebhook.objects.create(
        organization=org,
        name=name,
        url=url,
        events=["request.completed"],
        is_active=True,
    )


def _make_event(
    org: Organization, webhook: AgentccWebhook, seq: int, *, age_seconds: int = 0
) -> AgentccWebhookEvent:
    ev = AgentccWebhookEvent.objects.create(
        organization=org,
        webhook=webhook,
        event_type="request.completed",
        payload={"seq": seq},
        status=AgentccWebhookEvent.PENDING,
    )
    if age_seconds:
        AgentccWebhookEvent.no_workspace_objects.filter(pk=ev.pk).update(
            created_at=timezone.now() - timedelta(seconds=age_seconds)
        )
        ev.refresh_from_db()
    return ev


@pytest.mark.parametrize("mutation", ["disable", "delete"])
def test_midrun_webhook_disable_or_delete_stops_subsequent_posts(
    monkeypatch, mutation: str
):
    org = Organization.objects.create(name=f"Webhook Midrun Org {mutation}")
    hook = _make_webhook(
        org, f"hook-{mutation}", f"https://hooks.example.com/{mutation}"
    )
    ev1 = _make_event(org, hook, 1, age_seconds=20)
    ev2 = _make_event(org, hook, 2, age_seconds=10)

    sent_seqs: list[int] = []

    class _Session:
        def post(self, url, data, **kwargs):
            payload = json.loads(data)
            sent_seqs.append(payload["seq"])
            if payload["seq"] == 1:
                if mutation == "disable":
                    AgentccWebhook.no_workspace_objects.filter(pk=hook.pk).update(
                        is_active=False
                    )
                else:
                    AgentccWebhook.no_workspace_objects.filter(pk=hook.pk).update(
                        deleted=True
                    )
            return SimpleNamespace(status_code=200, close=lambda: None)

        def close(self):
            pass

    monkeypatch.setattr(webhook_delivery, "ThreadPoolExecutor", _InlinePool)
    with (
        patch.object(webhook_delivery, "ensure_public_http_url"),
        patch.object(
            webhook_delivery, "build_ssrf_safe_session", lambda *_, **__: _Session()
        ),
    ):
        result = deliver_webhook_events(org_id=org.id, limit=10)

    assert sent_seqs == [1]
    assert result["delivered"] == 1
    ev1.refresh_from_db()
    ev2.refresh_from_db()
    assert ev1.status == AgentccWebhookEvent.DELIVERED
    assert ev2.status == AgentccWebhookEvent.DEAD_LETTER
    assert ev2.last_error == WEBHOOK_INACTIVE


def test_deliver_webhook_events_logs_oldest_pending_age_seconds(monkeypatch):
    org = Organization.objects.create(name="Webhook Backlog Age Org")
    hook = _make_webhook(org, "hook-backlog", "https://hooks.example.com/backlog")
    _make_event(org, hook, 1, age_seconds=120)
    _make_event(org, hook, 2, age_seconds=90)

    class _Session:
        def post(self, url, data, **kwargs):
            return SimpleNamespace(status_code=200, close=lambda: None)

        def close(self):
            pass

    monkeypatch.setattr(webhook_delivery, "ThreadPoolExecutor", _InlinePool)
    with (
        patch.object(webhook_delivery, "ensure_public_http_url"),
        patch.object(
            webhook_delivery, "build_ssrf_safe_session", lambda *_, **__: _Session()
        ),
        patch.object(webhook_delivery.logger, "info") as log_info,
    ):
        deliver_webhook_events(org_id=org.id, limit=1)

    processed_calls = [
        call
        for call in log_info.call_args_list
        if call.args and call.args[0] == "webhook_events_processed"
    ]
    assert len(processed_calls) == 1
    age = processed_calls[0].kwargs.get("oldest_pending_age_seconds")
    assert isinstance(age, float)
    assert age >= 85.0
