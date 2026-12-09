"""Per-notice webhook delivery outcomes for one deployment (value-free read).

EE forwards each deployment run notice to FA, which stores it as a webhooks
``Event`` with ``source_key = "b8:<deployment_id>:<notice_id>"``. This module
answers, for up to ``MAX_NOTICES`` notice ids, whether each notice reached the
organization's endpoints. Only the link's workspace's events count: a deployment
id relinked in another workspace never reads the old workspace's notices. It
never returns an endpoint URL or name, a payload, headers, a signature, a
response body, or any stored error text.

Delivery status (+ final outcome) to ``outcome``:

    succeeded                                  -> delivered
    pending, sending, paused                   -> pending
    retrying                                   -> retrying
    failed, final_outcome max_attempts or
        max_age_exceeded (retries ran out)     -> gave_up
    failed, any other final_outcome            -> failed
    skipped, cancelled                         -> failed

Last attempt outcome to ``last_error_class`` (a fixed enum; the attempt's
``error_detail`` and ``staff_detail`` are never read):

    success                                    -> null
    timeout                                    -> timeout
    connect_error, dns_error                   -> connect
    tls_error                                  -> tls
    ssrf_blocked                               -> refused
    http_error, rejected, rate_limited,
        redirect_refused, gone                 -> http_error
    anything else (worker_lost, superseded..)  -> other
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from webhooks.models import Attempt, Delivery, Event
from webhooks.retention import org_log_days

MAX_NOTICES = 50
SOURCE_KEY_PREFIX = "b8"

_GAVE_UP = frozenset({"max_attempts", "max_age_exceeded"})
_PENDING = frozenset({"pending", "sending", "paused"})

_ERROR_CLASS = {
    "timeout": "timeout",
    "connect_error": "connect",
    "dns_error": "connect",
    "tls_error": "tls",
    "ssrf_blocked": "refused",
    "http_error": "http_error",
    "rejected": "http_error",
    "rate_limited": "http_error",
    "redirect_refused": "http_error",
    "gone": "http_error",
}


def source_key(deployment_id: str, notice_id: str) -> str:
    return f"{SOURCE_KEY_PREFIX}:{deployment_id}:{notice_id}"


def delivery_outcome(status: str, final_outcome: str) -> str:
    if status == "succeeded":
        return "delivered"
    if status in _PENDING:
        return "pending"
    if status == "retrying":
        return "retrying"
    if status == "failed" and final_outcome in _GAVE_UP:
        return "gave_up"
    return "failed"


def error_class(attempt_outcome: str | None) -> str | None:
    if not attempt_outcome or attempt_outcome == "success":
        return None
    return _ERROR_CLASS.get(attempt_outcome, "other")


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def run_event_outcomes(
    organization_id, workspace_id, deployment_id: str, notice_ids: list[str]
):
    """Results for the notices with an event row in the workspace; others are absent.

    Three queries at most: events, deliveries, and the latest attempt of each
    delivery.
    """
    keys = {source_key(deployment_id, n): n for n in notice_ids}
    since = timezone.now() - timedelta(days=org_log_days(organization_id))
    events = {
        e.id: (e, keys[e.source_key])
        for e in Event.objects.filter(
            organization_id=organization_id,
            workspace_id=workspace_id,
            source_key__in=list(keys),
            is_test=False,
            created_at__gte=since,
        )
    }
    if not events:
        return []
    deliveries: dict[str, list[Delivery]] = {}
    for d in Delivery.objects.filter(
        organization_id=organization_id, event_id__in=list(events), is_test=False
    ).order_by("created_at", "id"):
        deliveries.setdefault(d.event_id, []).append(d)
    latest = {
        a.delivery_id: a
        for a in Attempt.objects.filter(
            organization_id=organization_id,
            delivery_id__in=[d.id for rows in deliveries.values() for d in rows],
        )
        .order_by("delivery_id", "-n", "-started_at")
        .distinct("delivery_id")
    }
    results = []
    for notice_id in notice_ids:
        match = next((v for v in events.values() if v[1] == notice_id), None)
        if match is None:
            continue
        event = match[0]
        rows = deliveries.get(event.id, [])
        results.append(
            {
                "notice_id": notice_id,
                "event_id": event.id,
                "webhook": "targeted" if rows else "unmatched",
                "deliveries": [_represent(d, latest.get(d.id)) for d in rows],
            }
        )
    return results


def _represent(delivery: Delivery, attempt: Attempt | None) -> dict:
    outcome = delivery_outcome(delivery.status, delivery.final_outcome)
    return {
        "endpoint_id": delivery.endpoint_id,
        "outcome": outcome,
        "attempts": delivery.attempts_count,
        "last_attempt_at": _iso(attempt and (attempt.settled_at or attempt.started_at)),
        "last_http_status": attempt.response_status if attempt else None,
        "last_error_class": error_class(attempt.outcome if attempt else None),
        "next_retry_at": (
            _iso(delivery.next_attempt_at) if outcome == "retrying" else None
        ),
    }
