"""Deliver outbox rows to workspace webhook endpoints, outside any transaction.

Claims are short transactions with ``skip_locked``, a lease and a fresh claim
token. Every later transition (start, release, cancel, success, failure) must
present that token and treats a zero-row update as a lost claim, so a worker
whose lease expired can never change the row a newer worker now owns. Each
claim is shared round-robin across workspaces, with a per-endpoint cap, so one
workspace's backlog or slow receivers delay another workspace's oldest due row
by at most one send.

Before sending, a short transaction locks the workspace row and then the
endpoint row (the order disabling and workspace deletion use), checks under
those locks that the workspace is still active and the endpoint still enabled
at the revision the delivery was enqueued for, and marks the send as started.
Disabling or deleting the workspace therefore either commits first, and the
delivery is cancelled unsent, or waits until the send is marked started.
Disabling cancels only sends that have not started; a started send records its
real outcome and is not retried while the endpoint is off. Every failed attempt
is recorded under the same two locks, so a disable that commits before the
outcome is recorded always leaves the delivery terminal.

Every send goes through ``post_webhook`` (HTTPS only, public, DNS-pinned, no
redirects) under one absolute deadline covering DNS, connection, TLS and the
response headers. Only fixed error codes are stored: never exception text, URLs
or response bodies. Delivery is at least once. Receivers verify the signature
over the raw body and deduplicate on the ``id`` inside that signed body; the
``X-FutureAGI-Event-Id`` header is an unsigned copy that must match it.
"""

from __future__ import annotations

import random
import time
import uuid
from datetime import timedelta

from django.db import transaction
from django.db.models import F, Q, Window
from django.db.models.functions import RowNumber
from django.utils import timezone
from urllib3.exceptions import NewConnectionError
from urllib3.exceptions import TimeoutError as Urllib3TimeoutError

from accounts.models.workspace import Workspace
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEndpoint,
    HubSkillWebhookEvent,
)
from model_hub.services.skills_hub.events.signing import (
    decrypt_secret,
    decrypt_url,
    signature_headers,
)
from tfc.routers import force_primary
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.webhook_delivery import WebhookRejected, post_webhook

Status = HubSkillWebhookDelivery.Status

# Delay after each failed attempt; the attempt after the last delay is final.
BACKOFF_SECONDS = (30, 120, 600, 1800, 7200, 21600)
MAX_ATTEMPTS = len(BACKOFF_SECONDS) + 1
JITTER = (0.8, 1.2)
# Absolute bound on one send: DNS, connect, TLS, request and response headers.
SEND_TIMEOUT_SECONDS = 10
LEASE_SECONDS = 150
# Stop starting new sends after this. A send started just before it ends within
# SEND_TIMEOUT_SECONDS, well inside the lease and the activity limit.
BATCH_BUDGET_SECONDS = 100
# Most rows one endpoint can hold in one claim. Claims also skip an endpoint
# that still has a send under a live lease, so a slow or unreachable receiver
# cannot fill a batch with its own retries. The cost is throughput for one
# healthy endpoint with a backlog: it drains at most this many rows per run
# (one run every 15 seconds), not a whole batch.
MAX_CLAIMS_PER_ENDPOINT = 3
USER_AGENT = "FutureAGI-Skills-Webhooks/1.0"
RETENTION_DAYS = 30
# One retention run drains batches until this budget is spent.
PURGE_BUDGET_SECONDS = 60

ERROR_DESTINATION_BLOCKED = "destination_blocked"
ERROR_HTTP = "http_error"
ERROR_TIMEOUT = "timeout"
ERROR_NETWORK = "network_error"
ERROR_SECRET_UNAVAILABLE = "secret_unavailable"
# A started send whose worker lost its lease before recording an outcome.
ERROR_INTERRUPTED = "interrupted"

CANCELLED = "cancelled"
LOST_CLAIM = "lost_claim"


def classify_error(exc: BaseException) -> tuple[str, int | None]:
    """Map a send failure to a fixed code. Order matters: both are ValueErrors."""
    if isinstance(exc, SsrfBlocked):
        return ERROR_DESTINATION_BLOCKED, None
    if isinstance(exc, WebhookRejected):
        status: int | None = exc.status
        if not isinstance(status, int) or not 0 <= status < 1000:
            status = None
        return ERROR_HTTP, status
    if isinstance(exc, NewConnectionError):
        # urllib3 derives this from its connect-timeout class; it is not a timeout.
        return ERROR_NETWORK, None
    if isinstance(exc, (TimeoutError, Urllib3TimeoutError)):
        return ERROR_TIMEOUT, None
    return ERROR_NETWORK, None


def next_delay(attempts: int) -> timedelta:
    """Delay before the next try after ``attempts`` failed attempts (1-based)."""
    base = BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]
    return timedelta(seconds=base * random.uniform(*JITTER))


def _owned(delivery_id, token):
    """The row only while this claim still owns it."""
    return HubSkillWebhookDelivery.objects.filter(
        pk=delivery_id, claim_token=token, status=Status.IN_FLIGHT
    )


def _due(now) -> Q:
    pending = Q(status=Status.PENDING, next_attempt_at__lte=now)
    expired = Q(status=Status.IN_FLIGHT, lease_until__lt=now)
    return pending | expired


def claim_due_deliveries(*, batch_size: int) -> tuple[uuid.UUID, list]:
    """Claim due rows under a new token. Returns (token, ids).

    Rows are taken round-robin across workspaces by their age rank within the
    workspace, and the batch is sent in claim order. No endpoint gets more than
    MAX_CLAIMS_PER_ENDPOINT, and an endpoint with a send still under a live
    lease gets none until that claim ends. A backlog or many slow endpoints in
    one workspace therefore put at most one of its sends ahead of another
    workspace's oldest due row, and its later rows queue behind other
    workspaces' rows of the same rank.

    A row reclaimed after its lease expired gets the new token, so the expired
    worker can no longer change it. If that row's send had started, its
    outcome is unknown: it counts as an interrupted attempt, which keeps a
    crash loop within MAX_ATTEMPTS.
    """
    now = timezone.now()
    token = uuid.uuid4()
    busy = HubSkillWebhookDelivery.objects.filter(
        status=Status.IN_FLIGHT, lease_until__gte=now
    ).values("endpoint_id")
    with force_primary(), transaction.atomic():
        ranked = (
            HubSkillWebhookDelivery.objects.filter(_due(now))
            .exclude(endpoint_id__in=busy)
            .annotate(
                endpoint_rank=Window(
                    RowNumber(),
                    partition_by=[F("endpoint_id")],
                    order_by=[F("next_attempt_at").asc(), F("id").asc()],
                ),
                workspace_rank=Window(
                    RowNumber(),
                    partition_by=[F("workspace_id")],
                    order_by=[F("next_attempt_at").asc(), F("id").asc()],
                ),
            )
            .filter(endpoint_rank__lte=MAX_CLAIMS_PER_ENDPOINT)
            .order_by("workspace_rank", "next_attempt_at", "id")
            .values_list("pk", "endpoint_rank", "workspace_rank")
        )
        candidates = [pk for pk, _, _ in ranked[:batch_size]]
        # Rows another worker holds are skipped. The due check is repeated
        # because another worker may have claimed a row since the read above.
        locked = set(
            HubSkillWebhookDelivery.objects.select_for_update(skip_locked=True)
            .filter(_due(now), pk__in=candidates)
            .values_list("pk", flat=True)
        )
        ids = [pk for pk in candidates if pk in locked]
        if ids:
            HubSkillWebhookDelivery.objects.filter(
                pk__in=ids, status=Status.IN_FLIGHT, dispatched_at__isnull=False
            ).update(
                attempts=F("attempts") + 1,
                last_attempt_at=F("dispatched_at"),
                last_status_code=None,
                last_error_code=ERROR_INTERRUPTED,
            )
            HubSkillWebhookDelivery.objects.filter(pk__in=ids).update(
                status=Status.IN_FLIGHT,
                lease_until=now + timedelta(seconds=LEASE_SECONDS),
                claim_token=token,
                dispatched_at=None,
            )
    return token, ids


def _release(ids: list, token) -> int:
    """Hand this claim's unsent rows back without counting an attempt."""
    if not ids:
        return 0
    return HubSkillWebhookDelivery.objects.filter(
        pk__in=ids,
        claim_token=token,
        status=Status.IN_FLIGHT,
        dispatched_at__isnull=True,
    ).update(status=Status.PENDING, lease_until=None, claim_token=None)


def _cancel(delivery_id, token) -> str:
    updated = _owned(delivery_id, token).update(
        status=Status.CANCELLED, lease_until=None, claim_token=None
    )
    return CANCELLED if updated else LOST_CLAIM


def _record_success(delivery, token, status_code: int) -> str:
    now = timezone.now()
    updated = _owned(delivery.pk, token).update(
        status=Status.SUCCEEDED,
        attempts=delivery.attempts + 1,
        delivered_at=now,
        last_attempt_at=now,
        last_status_code=status_code,
        last_error_code="",
        lease_until=None,
        claim_token=None,
        dispatched_at=None,
    )
    return str(Status.SUCCEEDED) if updated else LOST_CLAIM


def _record_failure(
    delivery, token, code: str, status_code: int | None, *, retry: bool = True
) -> str:
    """Record one failed attempt. Without ``retry`` the delivery ends cancelled."""
    now = timezone.now()
    attempts = delivery.attempts + 1
    changes = {
        "attempts": attempts,
        "last_attempt_at": now,
        "last_status_code": status_code,
        "last_error_code": code,
        "lease_until": None,
        "claim_token": None,
        "dispatched_at": None,
    }
    if not retry:
        outcome = CANCELLED
        changes["status"] = Status.CANCELLED
    elif attempts >= MAX_ATTEMPTS:
        outcome = str(Status.FAILED)
        changes["status"] = Status.FAILED
    else:
        outcome = "retrying"
        changes["status"] = Status.PENDING
        changes["next_attempt_at"] = now + next_delay(attempts)
    updated = _owned(delivery.pk, token).update(**changes)
    return outcome if updated else LOST_CLAIM


def _scoped_endpoint(delivery):
    return HubSkillWebhookEndpoint.objects.filter(
        pk=delivery.endpoint_id,
        organization_id=delivery.organization_id,
        workspace_id=delivery.workspace_id,
    )


def _locked_dispatch_scope(delivery, event):
    """Lock the workspace, then the endpoint; return the endpoint if still live.

    Must run inside a transaction. Lock order matches update_endpoint
    (workspace, endpoint, then delivery rows). The workspace lock conflicts
    with the update that deletes (deactivates) a workspace, and the endpoint
    lock with disabling, so both checks below see committed state that cannot
    change until this transaction ends. The workspace lock is a no-key lock so
    rows that merely reference the workspace can still be inserted meanwhile.
    Returns None when the delivery must not be sent (or retried).
    """
    workspace = (
        Workspace.no_workspace_objects.select_for_update(no_key=True)
        .filter(pk=delivery.workspace_id, organization_id=delivery.organization_id)
        .first()
    )
    endpoint = _scoped_endpoint(delivery).select_for_update().first()
    if (
        workspace is None
        or not workspace.is_active
        or endpoint is None
        or not endpoint.enabled
        or endpoint.revision != delivery.endpoint_revision
        or (event.organization_id, event.workspace_id)
        != (delivery.organization_id, delivery.workspace_id)
    ):
        return None
    return endpoint


def _start_send(delivery, event, token) -> tuple[HubSkillWebhookEndpoint | None, str]:
    """Serialize with disable and workspace deletion, then mark the send started.

    Returns (endpoint, "") when the send may go ahead, else (None, outcome).
    No DNS or HTTP runs here; the send itself happens after this commits.
    """
    with transaction.atomic():
        endpoint = _locked_dispatch_scope(delivery, event)
        if endpoint is None:
            return None, _cancel(delivery.pk, token)
        started = (
            _owned(delivery.pk, token)
            .filter(dispatched_at__isnull=True, lease_until__gt=timezone.now())
            .update(dispatched_at=timezone.now())
        )
        if not started:
            return None, LOST_CLAIM
    return endpoint, ""


def _finish_failure(delivery, event, token, code: str, status_code: int | None) -> str:
    """Record a failed attempt under the same locks as the dispatch check.

    A disable (or workspace deletion) that committed first is seen here and the
    delivery ends cancelled, keeping the attempt and its error. A disable that
    comes later waits for this commit and then cancels the pending retry; a
    later workspace deletion leaves it to the next dispatch check, which
    cancels it unsent.
    """
    with transaction.atomic():
        retry = _locked_dispatch_scope(delivery, event) is not None
        return _record_failure(delivery, token, code, status_code, retry=retry)


def deliver_one(delivery_id, token) -> str:
    """Send one delivery this claim owns. Never raises for receiver or network faults."""
    delivery = (
        _owned(delivery_id, token)
        .filter(dispatched_at__isnull=True)
        .select_related("event")
        .first()
    )
    if delivery is None:
        return LOST_CLAIM
    event: HubSkillWebhookEvent = delivery.event
    if delivery.attempts >= MAX_ATTEMPTS:
        # Interrupted sends used up the budget; nothing more is sent.
        updated = _owned(delivery.pk, token).update(
            status=Status.FAILED, lease_until=None, claim_token=None
        )
        return str(Status.FAILED) if updated else LOST_CLAIM
    endpoint, outcome = _start_send(delivery, event, token)
    if endpoint is None:
        return outcome
    try:
        secret = decrypt_secret(endpoint.secret_ciphertext)
        url = decrypt_url(endpoint.url_ciphertext)
    except ValueError:
        return _finish_failure(delivery, event, token, ERROR_SECRET_UNAVAILABLE, None)

    def signer(body: bytes) -> dict:
        return signature_headers(secret, str(int(time.time())), body)

    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "X-FutureAGI-Event-Id": str(event.pk),
        "X-FutureAGI-Event-Type": event.event_type,
        "X-FutureAGI-Delivery-Id": str(delivery.pk),
    }
    try:
        status_code = post_webhook(
            url,
            json=event.payload,
            headers=headers,
            timeout=SEND_TIMEOUT_SECONDS,
            signer=signer,
            require_https=True,
            deadline=time.monotonic() + SEND_TIMEOUT_SECONDS,
            # The receiver's URL can carry its own token: export no client span.
            suppress_tracing=True,
        )
    except Exception as exc:  # noqa: BLE001 - classified; text may contain the URL
        code, failed_status = classify_error(exc)
        # A send that started before a disable records its attempt but is not
        # retried; the subscription is checked under the endpoint lock.
        return _finish_failure(delivery, event, token, code, failed_status)
    return _record_success(delivery, token, status_code)


def deliver_due_webhooks(*, batch_size: int = 10) -> dict:
    if type(batch_size) is not int or not 1 <= batch_size <= 100:
        raise ValueError("Invalid webhook batch size")
    with force_primary():
        token, ids = claim_due_deliveries(batch_size=batch_size)
        counts = {"claimed": len(ids), "released": 0}
        deadline = time.monotonic() + BATCH_BUDGET_SECONDS
        for index, delivery_id in enumerate(ids):
            if time.monotonic() >= deadline:
                counts["released"] = _release(ids[index:], token)
                break
            outcome = deliver_one(delivery_id, token)
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def _eligible_events(cutoff):
    return HubSkillWebhookEvent.objects.filter(created_at__lt=cutoff).exclude(
        deliveries__status__in=[Status.PENDING, Status.IN_FLIGHT]
    )


def _purge_batch(cutoff, batch_size: int) -> int:
    with transaction.atomic():
        ids = list(
            _eligible_events(cutoff)
            .select_for_update(skip_locked=True)
            .order_by("created_at")
            .values_list("pk", flat=True)[:batch_size]
        )
        if not ids:
            return 0
        HubSkillWebhookEvent.objects.filter(pk__in=ids).delete()
    return len(ids)


def purge_webhook_events(
    *, batch_size: int = 500, budget_seconds: float = PURGE_BUDGET_SECONDS
) -> dict:
    """Delete old events whose deliveries are all terminal; deliveries cascade.

    Drains bounded batches until none is full or the budget is spent, and
    reports whether eligible events remain and how old the oldest one is.
    """
    if type(batch_size) is not int or not 1 <= batch_size <= 1000:
        raise ValueError("Invalid retention batch size")
    now = timezone.now()
    cutoff = now - timedelta(days=RETENTION_DAYS)
    deadline = time.monotonic() + budget_seconds
    deleted = 0
    with force_primary():
        while True:
            purged = _purge_batch(cutoff, batch_size)
            deleted += purged
            if purged < batch_size or time.monotonic() >= deadline:
                break
        oldest = (
            _eligible_events(cutoff)
            .order_by("created_at")
            .values_list("created_at", flat=True)
            .first()
        )
    return {
        "deleted": deleted,
        "remaining": oldest is not None,
        "oldest_eligible_age_seconds": (
            int((now - oldest).total_seconds()) if oldest is not None else None
        ),
    }
