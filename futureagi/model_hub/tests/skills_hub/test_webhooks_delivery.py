"""Webhook delivery: signature, retry/backoff, claims, scoping and DNS pinning."""

import hashlib
import hmac
import json
import socket
import sys
import threading
import time
import traceback
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from django.db import connection, transaction
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEvent,
)
from model_hub.services.skills_hub.events import delivery as worker
from model_hub.services.skills_hub.events import outbox
from model_hub.services.skills_hub.events.endpoints import (
    create_endpoint,
    update_endpoint,
)
from model_hub.services.skills_hub.events.outbox import (
    LABEL_MOVED,
    enqueue_skill_event,
)
from model_hub.tests.skills_hub.webhook_support import (
    PUBLIC_ADDRESS,
    SECRET,
    address_info,
    make_endpoint,
    principal_for,
)

pytestmark = pytest.mark.django_db
LEAK = "token-leak-5e2a"


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def dns():
    # The patch replaces socket.getaddrinfo for the whole process, and psycopg
    # resolves the database host through it when a thread opens its own
    # connection. Only the synthetic receivers (.invalid) get the public test
    # address; any other name, such as the database host, resolves for real.
    real_getaddrinfo = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".invalid"):
            return address_info(PUBLIC_ADDRESS)
        return real_getaddrinfo(host, *args, **kwargs)

    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        side_effect=resolve,
    ) as resolver:
        yield resolver


@pytest.fixture
def pool(dns):
    connection = MagicMock()
    connection.request.return_value.status = 204
    with patch(
        "tfc.utils.webhook_delivery._open_pinned_pool", return_value=connection
    ) as opener:
        yield connection
    # Every send is pinned to the address resolved for that send.
    for call in opener.call_args_list:
        assert call.args[1] == PUBLIC_ADDRESS


@pytest.fixture
def no_jitter():
    with patch.object(worker.random, "uniform", return_value=1.0) as uniform:
        yield uniform


@pytest.fixture
def endpoint(workspace):
    return make_endpoint(
        workspace=workspace, url=f"https://receiver.invalid/hook?t={LEAK}"
    )


def enqueue(skill, label="production"):
    with transaction.atomic():
        return enqueue_skill_event(
            organization_id=skill.organization_id,
            workspace_id=skill.workspace_id,
            skill=skill,
            event_type=LABEL_MOVED,
            source_id=uuid4(),
            build_payload=lambda: {"label": label},
        )


def only_delivery():
    return HubSkillWebhookDelivery.objects.get()


def make_due(row):
    HubSkillWebhookDelivery.objects.filter(pk=row.pk).update(
        next_attempt_at=timezone.now() - timedelta(seconds=1)
    )


def expire_leases():
    HubSkillWebhookDelivery.objects.update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )


def set_enabled(user, workspace, endpoint, enabled):
    current = type(endpoint).objects.get(pk=endpoint.pk)
    return update_endpoint(
        principal=principal_for(user, workspace),
        endpoint_id=endpoint.pk,
        enabled=enabled,
        revision=current.revision,
    )


def accepted(status=204):
    response = MagicMock()
    response.status = status
    return response


def assert_no_leak(row):
    text = json.dumps(
        {
            "code": row.last_error_code,
            "status": row.status,
            "attempts": row.attempts,
        }
    )
    assert LEAK not in text
    assert "receiver" not in text


def test_success_signs_exact_body_with_endpoint_secret(hub_skill, endpoint, pool):
    event = enqueue(hub_skill)
    assert worker.deliver_due_webhooks()["succeeded"] == 1
    args, kwargs = pool.request.call_args
    assert args == ("POST", f"/hook?t={LEAK}")
    headers = kwargs["headers"]
    body = kwargs["body"]
    assert json.loads(body) == event.payload
    expected = hmac.new(
        SECRET.encode(),
        headers["X-FutureAGI-Timestamp"].encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    assert headers["X-FutureAGI-Signature"] == f"v1={expected}"
    assert headers["X-FutureAGI-Event-Id"] == str(event.pk)
    assert headers["X-FutureAGI-Event-Type"] == "skill.label.moved"
    assert headers["X-FutureAGI-Delivery-Id"] == str(only_delivery().pk)
    assert headers["User-Agent"] == "FutureAGI-Skills-Webhooks/1.0"
    assert headers["Host"] == "receiver.invalid"
    assert kwargs["redirect"] is False
    row = only_delivery()
    assert row.status == "succeeded"
    assert row.attempts == 1
    assert row.last_status_code == 204
    assert row.delivered_at is not None
    # A finished delivery is never sent again.
    pool.request.reset_mock()
    assert worker.deliver_due_webhooks()["claimed"] == 0
    pool.request.assert_not_called()


def receiver_accepts(secret, timestamp, body, signature):
    """A receiver's check: recompute over the raw body, compare in constant time."""
    expected = hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature, f"v1={expected}")


def flip_last(value):
    return value[:-1] + type(value)([value[-1] ^ 1])


def test_receiver_verification_fails_if_body_timestamp_or_secret_changes(
    hub_skill, endpoint, pool
):
    enqueue(hub_skill)
    worker.deliver_due_webhooks()
    _, kwargs = pool.request.call_args
    body = kwargs["body"]
    timestamp = kwargs["headers"]["X-FutureAGI-Timestamp"]
    signature = kwargs["headers"]["X-FutureAGI-Signature"]
    assert receiver_accepts(SECRET, timestamp, body, signature)
    # One changed byte in any signed input makes verification fail.
    assert not receiver_accepts(SECRET, timestamp, flip_last(body), signature)
    changed_timestamp = flip_last(timestamp.encode()).decode()
    assert not receiver_accepts(SECRET, changed_timestamp, body, signature)
    changed_secret = flip_last(SECRET.encode()).decode()
    assert not receiver_accepts(changed_secret, timestamp, body, signature)


def test_retries_follow_backoff_then_fail(hub_skill, endpoint, pool, no_jitter):
    pool.request.return_value.status = 500
    enqueue(hub_skill)
    for attempt, delay in enumerate(worker.BACKOFF_SECONDS, start=1):
        before = timezone.now()
        assert worker.deliver_due_webhooks()["retrying"] == 1
        after = timezone.now()
        row = only_delivery()
        assert row.status == "pending"
        assert row.attempts == attempt
        assert row.last_error_code == "http_error"
        assert row.last_status_code == 500
        assert row.lease_until is None
        assert (
            before + timedelta(seconds=delay)
            <= row.next_attempt_at
            <= after + timedelta(seconds=delay)
        )
        # Not due yet: nothing is claimed before the backoff elapses.
        assert worker.deliver_due_webhooks()["claimed"] == 0
        make_due(row)
    assert worker.deliver_due_webhooks()["failed"] == 1
    row = only_delivery()
    assert row.status == "failed"
    assert row.attempts == worker.MAX_ATTEMPTS == 7
    make_due(row)
    assert worker.deliver_due_webhooks()["claimed"] == 0
    assert pool.request.call_count == 7


def test_jitter_stays_within_twenty_percent(hub_skill, endpoint, pool):
    pool.request.return_value.status = 503
    enqueue(hub_skill)
    with patch.object(worker.random, "uniform", return_value=1.2) as uniform:
        before = timezone.now()
        worker.deliver_due_webhooks()
    uniform.assert_called_once_with(0.8, 1.2)
    assert only_delivery().next_attempt_at >= before + timedelta(seconds=36)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (TimeoutError(f"timed out https://receiver.invalid/?t={LEAK}"), "timeout"),
        (ConnectionRefusedError(f"refused {LEAK}"), "network_error"),
        (RuntimeError(f"unexpected {LEAK}"), "network_error"),
    ],
)
def test_transport_failures_store_fixed_codes_only(
    hub_skill, endpoint, pool, no_jitter, failure, code
):
    pool.request.side_effect = failure
    enqueue(hub_skill)
    worker.deliver_due_webhooks()
    row = only_delivery()
    assert row.last_error_code == code
    assert row.last_status_code is None
    assert row.status == "pending"
    assert_no_leak(row)


def test_urllib3_timeouts_are_timeouts():
    from urllib3.exceptions import NewConnectionError, ReadTimeoutError

    assert worker.classify_error(ReadTimeoutError(None, "/", "read")) == (
        "timeout",
        None,
    )
    assert worker.classify_error(NewConnectionError(None, "refused")) == (
        "network_error",
        None,
    )


def test_private_resolution_is_blocked_before_connecting(
    hub_skill, endpoint, no_jitter
):
    enqueue(hub_skill)
    for address in ("127.0.0.1", "10.0.0.7", "169.254.169.254"):
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info(address),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as opener,
        ):
            make_due(only_delivery())
            worker.deliver_due_webhooks()
        opener.assert_not_called()
        row = only_delivery()
        assert row.last_error_code == "destination_blocked"
        assert_no_leak(row)


def test_public_at_create_private_at_send_is_blocked(
    hub_skill, user, workspace, no_jitter
):
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        return_value=address_info(PUBLIC_ADDRESS),
    ):
        create_endpoint(
            principal=principal_for(user, workspace),
            request={"url": "https://rebinding.invalid/hook"},
            idempotency_key=uuid4(),
        )
    enqueue(hub_skill)
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=address_info("10.1.2.3"),
        ),
        patch("tfc.utils.webhook_delivery._open_pinned_pool") as opener,
    ):
        worker.deliver_due_webhooks()
    opener.assert_not_called()
    assert only_delivery().last_error_code == "destination_blocked"


def test_expired_lease_is_reclaimed_and_live_lease_is_skipped(
    hub_skill, endpoint, pool
):
    enqueue(hub_skill)
    now = timezone.now()
    HubSkillWebhookDelivery.objects.update(
        status="in_flight", lease_until=now + timedelta(seconds=60)
    )
    assert worker.deliver_due_webhooks()["claimed"] == 0
    pool.request.assert_not_called()
    HubSkillWebhookDelivery.objects.update(lease_until=now - timedelta(seconds=1))
    assert worker.deliver_due_webhooks()["succeeded"] == 1
    assert only_delivery().status == "succeeded"


def test_disabled_endpoint_is_cancelled_at_send(hub_skill, endpoint, pool):
    enqueue(hub_skill)
    type(endpoint).objects.filter(pk=endpoint.pk).update(enabled=False)
    assert worker.deliver_due_webhooks()["cancelled"] == 1
    pool.request.assert_not_called()
    assert only_delivery().status == "cancelled"


def test_endpoint_outside_the_event_scope_is_never_sent(
    hub_skill, endpoint, pool, hub_other_workspace
):
    enqueue(hub_skill)
    # Even if a row pointed at another workspace's endpoint, it is not sent.
    type(endpoint).objects.filter(pk=endpoint.pk).update(workspace=hub_other_workspace)
    assert worker.deliver_due_webhooks()["cancelled"] == 1
    pool.request.assert_not_called()


def test_other_workspace_endpoint_gets_no_delivery(
    hub_skill, pool, hub_other_workspace
):
    make_endpoint(workspace=hub_other_workspace)
    assert enqueue(hub_skill) is None
    assert not HubSkillWebhookDelivery.objects.exists()
    worker.deliver_due_webhooks()
    pool.request.assert_not_called()


def test_undecryptable_secret_is_recorded_without_sending(
    hub_skill, endpoint, pool, no_jitter, settings
):
    enqueue(hub_skill)
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    worker.deliver_due_webhooks()
    pool.request.assert_not_called()
    row = only_delivery()
    assert row.last_error_code == "secret_unavailable"
    assert row.attempts == 1
    assert row.status == "pending"


def test_claims_past_the_batch_budget_are_released_unsent(hub_skill, endpoint, pool):
    enqueue(hub_skill)
    with patch.object(worker, "BATCH_BUDGET_SECONDS", -1):
        result = worker.deliver_due_webhooks()
    assert result["released"] == 1
    pool.request.assert_not_called()
    row = only_delivery()
    assert (row.status, row.attempts, row.lease_until) == ("pending", 0, None)


def enqueue_in(workspace, label="production"):
    with transaction.atomic():
        return enqueue_skill_event(
            organization_id=workspace.organization_id,
            workspace_id=workspace.pk,
            skill=None,
            event_type=LABEL_MOVED,
            source_id=uuid4(),
            build_payload=lambda: {"label": label},
        )


def test_a_timing_out_endpoint_does_not_delay_another_workspace(
    workspace, hub_other_workspace, pool, no_jitter
):
    slow = make_endpoint(workspace=workspace, url="https://tarpit.invalid/hook")
    other = make_endpoint(workspace=hub_other_workspace)
    for index in range(12):
        enqueue_in(workspace, label=f"label-{index}")
    # The slow endpoint's backlog is all older than the other workspace's row.
    HubSkillWebhookDelivery.objects.update(
        next_attempt_at=timezone.now() - timedelta(minutes=5)
    )
    enqueue_in(hub_other_workspace)
    hosts = []

    def tarpit(*args, **kwargs):
        host = kwargs["headers"]["Host"]
        hosts.append(host)
        if host == "tarpit.invalid":
            raise TimeoutError("timed out")
        return accepted()

    pool.request.side_effect = tarpit
    result = worker.deliver_due_webhooks(batch_size=10)
    cap = worker.MAX_CLAIMS_PER_ENDPOINT
    assert result["claimed"] == cap + 1
    assert result["succeeded"] == 1
    assert result["retrying"] == cap
    # Round-robin: the other workspace is served right after the oldest row.
    expected = ["tarpit.invalid", "receiver.invalid"] + ["tarpit.invalid"] * (cap - 1)
    assert hosts == expected
    assert HubSkillWebhookDelivery.objects.get(endpoint=other).status == "succeeded"
    untouched = HubSkillWebhookDelivery.objects.filter(
        endpoint=slow, status="pending", attempts=0
    )
    assert untouched.count() == 12 - cap


def test_many_timing_out_endpoints_in_one_workspace_do_not_delay_another(
    workspace, hub_other_workspace, pool, no_jitter
):
    for index in range(outbox.MAX_ENDPOINTS_PER_WORKSPACE):
        make_endpoint(workspace=workspace, url=f"https://tarpit-{index}.invalid/h")
    other = make_endpoint(workspace=hub_other_workspace)
    for index in range(3):
        enqueue_in(workspace, label=f"label-{index}")
    # Every slow row is older than the other workspace's rows.
    HubSkillWebhookDelivery.objects.update(
        next_attempt_at=timezone.now() - timedelta(minutes=5)
    )
    enqueue_in(hub_other_workspace)
    enqueue_in(hub_other_workspace, label="staging")
    hosts = []
    # Each slow send uses its whole timeout on the worker's clock.
    skew = [0.0]
    clock = SimpleNamespace(
        time=time.time, monotonic=lambda: time.monotonic() + skew[0]
    )

    def tarpit(*args, **kwargs):
        host = kwargs["headers"]["Host"]
        hosts.append(host)
        if host.startswith("tarpit-"):
            skew[0] += worker.SEND_TIMEOUT_SECONDS
            raise TimeoutError("timed out")
        return accepted()

    pool.request.side_effect = tarpit
    # Room for three slow sends. Ranked by endpoint alone, the ten slow
    # endpoints' oldest rows would fill the batch ahead of the other
    # workspace's second row.
    budget = 3 * worker.SEND_TIMEOUT_SECONDS - 1
    with (
        patch.object(worker, "time", clock),
        patch.object(worker, "BATCH_BUDGET_SECONDS", budget),
    ):
        result = worker.deliver_due_webhooks(batch_size=10)
    assert result["claimed"] == 10
    assert result["succeeded"] == 2
    assert result["retrying"] == 3
    assert result["released"] == 5
    # Round-robin across workspaces, each slow send costing a full timeout.
    slow = [host.startswith("tarpit-") for host in hosts]
    assert slow == [True, False, True, False, True]
    other_rows = HubSkillWebhookDelivery.objects.filter(endpoint=other)
    assert sorted(other_rows.values_list("status", flat=True)) == ["succeeded"] * 2


def test_an_endpoint_with_a_live_claim_gets_no_new_claims(hub_skill, endpoint, pool):
    enqueue(hub_skill)
    enqueue(hub_skill, label="staging")
    token, [first] = worker.claim_due_deliveries(batch_size=1)
    # The other row is due, but its endpoint still has a send in flight.
    assert worker.claim_due_deliveries(batch_size=10)[1] == []
    assert worker.deliver_one(first, token) == "succeeded"
    _, [second] = worker.claim_due_deliveries(batch_size=10)
    assert second != first


def test_purge_removes_only_old_settled_events(hub_skill, endpoint, pool):
    settled = enqueue(hub_skill)
    worker.deliver_due_webhooks()
    open_event = enqueue(hub_skill, label="staging")
    old = timezone.now() - timedelta(days=worker.RETENTION_DAYS + 1)
    HubSkillWebhookEvent.objects.update(created_at=old)
    result = worker.purge_webhook_events(batch_size=10)
    assert result == {
        "deleted": 1,
        "remaining": False,
        "oldest_eligible_age_seconds": None,
    }
    assert not HubSkillWebhookEvent.objects.filter(pk=settled.pk).exists()
    assert HubSkillWebhookEvent.objects.filter(pk=open_event.pk).exists()


def settled_old_events(skill, count):
    for index in range(count):
        enqueue(skill, label=f"label-{index}")
    HubSkillWebhookDelivery.objects.update(status="succeeded")
    HubSkillWebhookEvent.objects.update(
        created_at=timezone.now() - timedelta(days=worker.RETENTION_DAYS + 2)
    )


def test_purge_drains_a_backlog_larger_than_one_batch(hub_skill, endpoint):
    settled_old_events(hub_skill, 5)
    result = worker.purge_webhook_events(batch_size=2)
    assert result["deleted"] == 5
    assert result["remaining"] is False
    assert not HubSkillWebhookEvent.objects.exists()
    assert not HubSkillWebhookDelivery.objects.exists()


def test_purge_reports_what_remains_when_its_budget_runs_out(hub_skill, endpoint):
    settled_old_events(hub_skill, 5)
    result = worker.purge_webhook_events(batch_size=2, budget_seconds=0)
    # One batch always runs; the rest is reported for the next run.
    assert result["deleted"] == 2
    assert result["remaining"] is True
    assert result["oldest_eligible_age_seconds"] > worker.RETENTION_DAYS * 86400
    assert HubSkillWebhookEvent.objects.count() == 3


def test_an_expired_claim_cannot_change_the_row_a_newer_claim_owns(
    hub_skill, endpoint, pool
):
    enqueue(hub_skill)
    first, [delivery_id] = worker.claim_due_deliveries(batch_size=10)
    # The first worker stalls past its lease and a second worker reclaims.
    expire_leases()
    second, ids = worker.claim_due_deliveries(batch_size=10)
    assert ids == [delivery_id]
    assert second != first
    stale = only_delivery()
    assert worker._release([delivery_id], first) == 0
    assert worker._cancel(delivery_id, first) == "lost_claim"
    assert worker._record_success(stale, first, 204) == "lost_claim"
    assert worker._record_failure(stale, first, "timeout", None) == "lost_claim"
    assert worker.deliver_one(delivery_id, first) == "lost_claim"
    pool.request.assert_not_called()
    row = only_delivery()
    assert (row.status, row.claim_token, row.attempts) == ("in_flight", second, 0)
    assert worker.deliver_one(delivery_id, second) == "succeeded"
    # Resuming after the newer claim finished changes nothing either.
    assert worker._record_failure(stale, first, "timeout", None) == "lost_claim"
    assert worker._release([delivery_id], first) == 0
    row = only_delivery()
    assert (row.status, row.attempts) == ("succeeded", 1)
    assert pool.request.call_count == 1


def test_an_expired_claim_resuming_during_the_newer_send_changes_nothing(
    hub_skill, endpoint, pool
):
    enqueue(hub_skill)
    first, [delivery_id] = worker.claim_due_deliveries(batch_size=10)
    expire_leases()
    second, _ = worker.claim_due_deliveries(batch_size=10)

    def first_worker_wakes_up(*args, **kwargs):
        stale = only_delivery()
        assert worker._release([delivery_id], first) == 0
        assert worker._record_failure(stale, first, "timeout", None) == "lost_claim"
        assert only_delivery().status == "in_flight"
        return accepted()

    pool.request.side_effect = first_worker_wakes_up
    assert worker.deliver_one(delivery_id, second) == "succeeded"
    row = only_delivery()
    assert (row.status, row.attempts, row.claim_token) == ("succeeded", 1, None)


def test_a_started_send_whose_worker_vanished_counts_as_an_interrupted_attempt(
    hub_skill, endpoint, pool
):
    enqueue(hub_skill)
    worker.claim_due_deliveries(batch_size=10)
    HubSkillWebhookDelivery.objects.update(
        dispatched_at=timezone.now() - timedelta(minutes=3)
    )
    expire_leases()
    token, [delivery_id] = worker.claim_due_deliveries(batch_size=10)
    row = only_delivery()
    assert (row.attempts, row.last_error_code, row.dispatched_at) == (
        1,
        "interrupted",
        None,
    )
    assert worker.deliver_one(delivery_id, token) == "succeeded"
    assert only_delivery().attempts == 2


def test_interrupted_attempts_stop_at_the_attempt_limit(hub_skill, endpoint, pool):
    enqueue(hub_skill)
    worker.claim_due_deliveries(batch_size=10)
    HubSkillWebhookDelivery.objects.update(
        attempts=worker.MAX_ATTEMPTS - 1, dispatched_at=timezone.now()
    )
    expire_leases()
    assert worker.deliver_due_webhooks()["failed"] == 1
    pool.request.assert_not_called()
    row = only_delivery()
    assert (row.status, row.attempts) == ("failed", worker.MAX_ATTEMPTS)


def test_disable_after_claim_but_before_send_cancels_without_sending(
    hub_skill, endpoint, pool, user, workspace
):
    enqueue(hub_skill)
    token, [delivery_id] = worker.claim_due_deliveries(batch_size=10)
    set_enabled(user, workspace, endpoint, False)
    assert only_delivery().status == "cancelled"
    assert worker.deliver_one(delivery_id, token) == "lost_claim"
    pool.request.assert_not_called()
    assert only_delivery().status == "cancelled"


def test_disable_during_a_send_records_the_real_outcome(
    hub_skill, endpoint, pool, user, workspace
):
    enqueue(hub_skill)

    def disable_then_accept(*args, **kwargs):
        set_enabled(user, workspace, endpoint, False)
        # The started send is not cancelled underneath the worker.
        assert only_delivery().status == "in_flight"
        return accepted()

    pool.request.side_effect = disable_then_accept
    assert worker.deliver_due_webhooks()["succeeded"] == 1
    row = only_delivery()
    assert (row.status, row.attempts, row.last_status_code) == ("succeeded", 1, 204)


def test_a_send_that_fails_after_disable_is_recorded_and_not_retried(
    hub_skill, endpoint, pool, user, workspace, no_jitter
):
    enqueue(hub_skill)

    def disable_then_reject(*args, **kwargs):
        set_enabled(user, workspace, endpoint, False)
        return accepted(500)

    pool.request.side_effect = disable_then_reject
    assert worker.deliver_due_webhooks()["cancelled"] == 1
    row = only_delivery()
    assert (row.status, row.attempts, row.last_error_code, row.last_status_code) == (
        "cancelled",
        1,
        "http_error",
        500,
    )
    make_due(row)
    assert worker.deliver_due_webhooks()["claimed"] == 0
    assert pool.request.call_count == 1


def test_a_started_send_left_by_a_lost_worker_is_cancelled_after_disable(
    hub_skill, endpoint, pool, user, workspace
):
    enqueue(hub_skill)
    worker.claim_due_deliveries(batch_size=10)
    HubSkillWebhookDelivery.objects.update(dispatched_at=timezone.now())
    set_enabled(user, workspace, endpoint, False)
    assert only_delivery().status == "in_flight"
    expire_leases()
    assert worker.deliver_due_webhooks()["cancelled"] == 1
    pool.request.assert_not_called()
    assert only_delivery().status == "cancelled"


def test_a_retry_after_the_workspace_is_deleted_is_cancelled_unsent(
    hub_skill, endpoint, pool, workspace, no_jitter
):
    pool.request.return_value.status = 500
    enqueue(hub_skill)
    assert worker.deliver_due_webhooks()["retrying"] == 1
    # Deleting a workspace marks it inactive; its rows remain.
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)
    make_due(only_delivery())
    assert worker.deliver_due_webhooks()["cancelled"] == 1
    assert pool.request.call_count == 1
    assert only_delivery().status == "cancelled"


def run_in_thread(function, outcome, key):
    """Run ``function`` on its own database connection, recording its result."""

    def target():
        try:
            outcome[key] = function()
        except BaseException as error:  # noqa: BLE001 - reported by the test
            outcome[f"{key}_error"] = error
        finally:
            connection.close()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def stuck(message, thread, outcome):
    """For a missed signal: whether the thread still runs and what it recorded.

    Alive with nothing recorded means it is blocked, and its stack shows where;
    otherwise ``outcome`` holds its early return or its ``*_error``.
    """
    frame = sys._current_frames().get(thread.ident)
    where = "".join(traceback.format_stack(frame)) if frame is not None else ""
    state = f"thread alive: {thread.is_alive()}; outcome: {outcome!r}"
    return f"{message}; {state}\n{where}"


@pytest.mark.django_db(transaction=True)
def test_a_workspace_deletion_that_wins_the_race_cancels_the_send(
    hub_skill, endpoint, pool, workspace
):
    """A deletion that has deactivated the workspace but not yet committed
    holds the worker's start check until it commits; the delivery then ends
    cancelled and nothing is sent."""
    enqueue(hub_skill)
    token, [delivery_id] = worker.claim_due_deliveries(batch_size=10)
    deactivated = threading.Event()
    commit = threading.Event()
    outcome = {}

    def delete_workspace():
        with transaction.atomic():
            Workspace.no_workspace_objects.filter(pk=workspace.pk).update(
                is_active=False
            )
            deactivated.set()
            assert commit.wait(20), "The test never released the deletion"
        return "committed"

    deleter = run_in_thread(delete_workspace, outcome, "deleter")
    try:
        assert deactivated.wait(10), stuck("The deletion never ran", deleter, outcome)
        sender = run_in_thread(
            lambda: worker.deliver_one(delivery_id, token), outcome, "sender"
        )
        sender.join(timeout=1.5)
        blocked = sender.is_alive()
    finally:
        commit.set()
    deleter.join(timeout=10)
    sender.join(timeout=10)
    assert not deleter.is_alive(), stuck("The deletion never ended", deleter, outcome)
    assert not sender.is_alive(), stuck("The send never ended", sender, outcome)
    assert "deleter_error" not in outcome and "sender_error" not in outcome, outcome
    assert blocked, "The start check must wait for the uncommitted deletion"
    assert outcome == {"deleter": "committed", "sender": "cancelled"}
    pool.request.assert_not_called()
    row = only_delivery()
    assert (row.status, row.attempts, row.dispatched_at) == ("cancelled", 0, None)


@pytest.mark.django_db(transaction=True)
def test_a_disable_between_a_failed_send_and_its_outcome_leaves_the_row_terminal(
    hub_skill, endpoint, pool, user, workspace, no_jitter
):
    """The worker has decided to retry a failed send but not yet written it. A
    disable arriving then waits for that write and cancels the retry, so the
    row keeps the attempt and its error but is never left scheduled."""
    pool.request.return_value.status = 500
    enqueue(hub_skill)
    token, [delivery_id] = worker.claim_due_deliveries(batch_size=10)
    decided = threading.Event()
    release = threading.Event()
    real_record_failure = worker._record_failure
    outcome = {}

    def paused_record_failure(*args, **kwargs):
        decided.set()
        assert release.wait(20), "The test never released the worker"
        return real_record_failure(*args, **kwargs)

    with patch.object(worker, "_record_failure", side_effect=paused_record_failure):
        sender = run_in_thread(
            lambda: worker.deliver_one(delivery_id, token), outcome, "sender"
        )
        try:
            assert decided.wait(10), stuck("The send never failed", sender, outcome)
            disabler = run_in_thread(
                lambda: set_enabled(user, workspace, endpoint, False),
                outcome,
                "disabler",
            )
            disabler.join(timeout=1.5)
            blocked = disabler.is_alive()
        finally:
            release.set()
        sender.join(timeout=10)
        disabler.join(timeout=10)
    assert not sender.is_alive(), stuck("The send never ended", sender, outcome)
    assert not disabler.is_alive(), stuck("The disable never ended", disabler, outcome)
    assert "sender_error" not in outcome and "disabler_error" not in outcome, outcome
    assert blocked, "A disable must wait while the failed attempt is recorded"
    assert outcome["disabler"]["enabled"] is False
    row = only_delivery()
    assert (
        row.status,
        row.attempts,
        row.last_error_code,
        row.last_status_code,
        row.lease_until,
    ) == ("cancelled", 1, "http_error", 500, None)
    make_due(row)
    assert worker.deliver_due_webhooks()["claimed"] == 0
    assert pool.request.call_count == 1


def test_a_failed_credential_read_after_disable_is_terminal(
    hub_skill, endpoint, pool, user, workspace, settings
):
    """A decryption failure is recorded under the same check as a send failure:
    once the endpoint is off, the attempt is kept but nothing is scheduled."""
    enqueue(hub_skill)
    real_start = worker._start_send

    def start_then_disable_and_lose_the_key(*args, **kwargs):
        result = real_start(*args, **kwargs)
        set_enabled(user, workspace, endpoint, False)
        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        return result

    with patch.object(
        worker, "_start_send", side_effect=start_then_disable_and_lose_the_key
    ):
        assert worker.deliver_due_webhooks()["cancelled"] == 1
    pool.request.assert_not_called()
    row = only_delivery()
    assert (row.status, row.attempts, row.last_error_code) == (
        "cancelled",
        1,
        "secret_unavailable",
    )


def test_a_delivery_enqueued_across_a_disable_and_reenable_is_never_sent(
    hub_skill, endpoint, pool, user, workspace
):
    real = outbox.subscribed_endpoints

    def spanning_disable_and_reenable(**kwargs):
        selected = real(**kwargs)
        # The admin disables (sweeping nothing yet) and re-enables before the
        # producer's delivery row is written.
        set_enabled(user, workspace, endpoint, False)
        set_enabled(user, workspace, endpoint, True)
        return selected

    with patch.object(
        outbox, "subscribed_endpoints", side_effect=spanning_disable_and_reenable
    ):
        enqueue(hub_skill)
    row = only_delivery()
    assert row.status == "pending"
    assert row.endpoint_revision == 1
    assert type(endpoint).objects.get(pk=endpoint.pk).revision == 3
    assert worker.deliver_due_webhooks()["cancelled"] == 1
    pool.request.assert_not_called()


def test_a_slow_resolver_is_bounded_by_the_send_deadline(
    hub_skill, endpoint, no_jitter
):
    enqueue(hub_skill)
    release = threading.Event()

    def stalled_lookup(*args, **kwargs):
        release.wait(30)
        return address_info(PUBLIC_ADDRESS)

    try:
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=stalled_lookup
            ),
            patch.object(worker, "SEND_TIMEOUT_SECONDS", 0.2),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as opener,
        ):
            started = time.monotonic()
            assert worker.deliver_due_webhooks()["retrying"] == 1
            assert time.monotonic() - started < 5
    finally:
        # Free the shared resolver slot the stalled lookup still holds.
        release.set()
    opener.assert_not_called()
    row = only_delivery()
    assert row.last_error_code == "timeout"
    assert_no_leak(row)


def test_plain_http_destination_is_never_sent(hub_skill, workspace, pool, no_jitter):
    make_endpoint(workspace=workspace, url="http://receiver.invalid/hook")
    enqueue(hub_skill)
    worker.deliver_due_webhooks()
    pool.request.assert_not_called()
    assert only_delivery().last_error_code == "destination_blocked"


def test_batch_size_is_bounded():
    with pytest.raises(ValueError):
        worker.deliver_due_webhooks(batch_size=0)
    with pytest.raises(ValueError):
        worker.purge_webhook_events(batch_size=True)


def test_version_retry_keeps_signed_event_identity(hub_skill, publish_skill, pool):
    make_endpoint(workspace=hub_skill.workspace, event_types=["skill.version.created"])
    publish_skill(hub_skill)
    pool.request.return_value.status = 500
    assert worker.deliver_due_webhooks()["retrying"] == 1
    make_due(only_delivery())
    pool.request.return_value.status = 204
    assert worker.deliver_due_webhooks()["succeeded"] == 1
    worker.deliver_due_webhooks()
    first, retry = pool.request.call_args_list
    assert first.kwargs["body"] == retry.kwargs["body"]
    for name in ("X-FutureAGI-Event-Id", "X-FutureAGI-Delivery-Id"):
        assert first.kwargs["headers"][name] == retry.kwargs["headers"][name]
