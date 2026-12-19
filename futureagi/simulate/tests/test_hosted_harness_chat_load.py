"""Load cases for the hosted-harness chat sandbox lifecycle.

Four groups: history size, concurrency, queue depth, and pending-stop marker retry.
Small sizes run by default; large sizes carry the ``chat_load`` marker, which the
default ``-m`` deselects (run explicitly with ``-m chat_load``).

Each case appends one JSON record to ``CHAT_LOAD_REPORT`` (or prints it when unset).
Wall time is recorded, never asserted; assertions check constant query counts and
concurrency invariants (one sandbox, one check message, one Stop settlement, nothing lost).
"""

from __future__ import annotations

import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from time import perf_counter
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import (
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
)
from simulate.services import chat_sandbox_cleanup, hosted_harness
from simulate.services import hosted_harness_conversation as conversation_service
from simulate.services.harness_versioning import rebuild
from simulate.services.hosted_harness_conversation import (
    COMMAND_LIMIT,
    _unacked_commands,
    enqueue_message,
    pending_commands,
    platform_landing_pending,
    settle_stop_only_queue,
)
from simulate.tasks import harness_nudges as nudge_tasks
from simulate.tests import test_hosted_harness_check_sandbox as sandbox_tests
from simulate.tests.test_hosted_harness_check_sandbox import (
    ENSURE,
    URL,
    _built,
    _checked,
    _conversation,
    _ensure,
    _finished,
    _gateway,
    _job,
    _lease,
    _names,
    _sandbox,
    _turn,
)

inline = sandbox_tests.inline
storage = sandbox_tests.storage

Lease = HostedHarnessConversationLease
Message = HostedHarnessConversationMessage
Event = HostedHarnessConversationEvent
Conversation = HostedHarnessConversation

chat_load = pytest.mark.chat_load

BATCH = 5_000
HISTORY_BASELINE_ROWS = 1
QUEUE_BASELINE_DEPTH = 3


@pytest.fixture(autouse=True)
def public_url(settings):
    settings.HARNESS_PUBLIC_BASE_URL = URL


def _report(case, size, **fields):
    record = {"case": case, "size": size, **fields}
    line = json.dumps(record, sort_keys=True, default=str)
    path = os.environ.get("CHAT_LOAD_REPORT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    else:
        print(line)


def _measure(call):
    """The call's result, its query count, and its wall time in milliseconds."""
    with CaptureQueriesContext(connection) as captured:
        began = perf_counter()
        result = call()
        wall = (perf_counter() - began) * 1000
    return result, len(captured), round(wall, 3)


def _p95(values):
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)], 3)


def _bulk(model, make, count):
    """Write ``count`` rows built by ``make(index)`` in ``BATCH``-sized chunks."""
    for first in range(0, count, BATCH):
        model.no_workspace_objects.bulk_create(
            [make(index) for index in range(first, min(first + BATCH, count))],
            batch_size=BATCH,
        )


def _race(count, prepare, work):
    """Run ``work`` on ``count`` threads behind a barrier, each on its own DB connection."""
    barrier = Barrier(count)

    def run(_index):
        close_old_connections()
        try:
            prepared = prepare()
            barrier.wait(timeout=30)
            began = perf_counter()
            result = work(prepared)
            return result, (perf_counter() - began) * 1000
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(run, index) for index in range(count)]
        outcomes = [future.result(timeout=120) for future in futures]
    return [result for result, _ in outcomes], [took for _, took in outcomes]


# 1. History size


def _seed_history(ctx, rows):
    """Insert ``rows`` completed messages and ``rows`` events behind the build."""
    began = perf_counter()
    conversation = _conversation(ctx)
    first_message = conversation.next_message_sequence
    first_event = conversation.event_acked_through + 1
    now = timezone.now()

    def message(index):
        return Message(
            conversation_id=conversation.id,
            client_request_id=f"hist-{index}",
            sequence=first_message + index,
            role=Message.Role.USER,
            kind=Message.Kind.MESSAGE,
            state=Message.State.COMPLETED,
            content=f"earlier message {index}",
            payload={"command_kind": "user_message"},
        )

    def event(index):
        step = index % 3
        if step == 0:
            kind, payload = "turn_started", {"command_message_id": str(uuid4())}
        elif step == 1:
            kind, payload = "checkpoint_committed", {"digest": f"sha256:{index:064x}"}
        else:
            kind = "turn_completed"
            payload = {"command_message_id": str(uuid4()), "outcome": "success"}
        return Event(
            event_id=f"hist-{conversation.id}-{index}",
            conversation_id=conversation.id,
            sequence=first_event + index,
            kind=kind,
            stage="scenarios",
            invocation_id=f"hist-{index // 3}",
            payload=payload,
            digest=f"sha256:{index:064x}",
            emitted_at=now,
        )

    _bulk(Message, message, rows)
    _bulk(Event, event, rows)
    Conversation.no_workspace_objects.filter(id=conversation.id).update(
        next_message_sequence=first_message + rows,
        command_acked_through=first_message + rows - 1,
        next_event_sequence=first_event + rows,
        event_acked_through=first_event + rows - 1,
    )
    return round((perf_counter() - began) * 1000, 1)


def _history_run(organization, capture, rows):
    """Measure query counts across lifecycle steps with ``rows`` prior messages and events."""
    ctx = _built(organization, capture)
    _finished(ctx)
    seed_ms = _seed_history(ctx, rows)
    hosted_harness._ask_builder_to_check(str(ctx.job.id), str(ctx.attempt.id))
    ctx.check = Message.no_workspace_objects.get(
        conversation=ctx.conversation, client_request_id=f"check-{ctx.attempt.id}"
    )
    _sandbox(ctx, "sandbox-check", after=ctx.build.sequence)
    _turn(ctx, ctx.check)
    assert _lease(ctx).state == Lease.State.EXPIRED

    steps = {}
    stop = enqueue_message(
        ctx.job, content="", client_request_id="stop-1", kind="interrupt"
    )[1]
    settled, *steps["settle_stop_only_queue"] = _measure(
        lambda: settle_stop_only_queue(_conversation(ctx))
    )
    assert settled is True
    stop.refresh_from_db()
    assert stop.state == Message.State.COMPLETED

    go = enqueue_message(ctx.job, content="go", client_request_id="go-1")[1]
    job = _job(ctx)
    conversation = _conversation(ctx)
    pending, *steps["platform_landing_pending"] = _measure(
        lambda: platform_landing_pending(job=job, conversation=conversation)
    )
    assert pending is False
    replay_ok, *steps["replay_finished_well"] = _measure(
        lambda: rebuild._replay_finished_well(
            str(ctx.conversation.id),
            ctx.turn_sequence + 1,
            {"command_message_id": str(ctx.check.id), "replayed": True},
        )
    )
    assert replay_ok is True
    polled, *steps["pending_commands"] = _measure(
        lambda: pending_commands(conversation, after=ctx.check.sequence)
    )
    assert [command["sequence"] for command in polled["commands"]] == [go.sequence]
    ensured, *steps["ensure_conversation_runtime"] = _measure(lambda: _ensure(ctx))
    _result, start, _delete = ensured
    start.assert_called_once()
    return {"seed_ms": seed_ms, "steps": steps}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "rows",
    [10, pytest.param(1_000, marks=chat_load), pytest.param(100_000, marks=chat_load)],
)
def test_history_size_does_not_change_the_query_count(
    organization, inline, django_capture_on_commit_callbacks, rows
):
    capture = django_capture_on_commit_callbacks
    _history_run(organization, capture, HISTORY_BASELINE_ROWS)
    baseline = _history_run(organization, capture, HISTORY_BASELINE_ROWS)
    sized = _history_run(organization, capture, rows)

    queries = {step: counts[0] for step, counts in sized["steps"].items()}
    baseline_queries = {step: counts[0] for step, counts in baseline["steps"].items()}
    _report(
        "history_size",
        rows,
        queries=queries,
        baseline_rows=HISTORY_BASELINE_ROWS,
        baseline_queries=baseline_queries,
        wall_ms={step: counts[1] for step, counts in sized["steps"].items()},
        baseline_wall_ms={
            step: counts[1] for step, counts in baseline["steps"].items()
        },
        seed_ms=sized["seed_ms"],
    )
    assert queries == baseline_queries


# 2. Concurrency


def _race_ensures(ctx, count):
    gateway = _gateway()
    lock = Lock()
    starts, deletes, settles = [], [], []
    real_settle = conversation_service.settle_stop_only_queue

    def start(*_args, **_kwargs):
        with lock:
            starts.append(1)
        return MagicMock(name="started")

    def delete(provider_ref, _conversation_id):
        with lock:
            deletes.append(provider_ref)
        return True

    def settle(conversation):
        settled = real_settle(conversation)
        if settled:
            with lock:
                settles.append(1)
        return settled

    def prepare():
        return _job(ctx), _conversation(ctx)

    def work(prepared):
        job, conversation = prepared
        return gateway.ensure_conversation_runtime(
            job, conversation=conversation, endpoint_base_url=URL
        )

    with (
        patch.object(gateway, "_start_chat_sandbox", start),
        patch.object(gateway, "_delete_chat_sandbox", delete),
        patch.object(conversation_service, "settle_stop_only_queue", settle),
    ):
        results, took = _race(count, prepare, work)
    return results, took, len(starts), len(deletes), len(settles)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("count", [2, 8, pytest.param(20, marks=chat_load)])
def test_concurrent_starts_on_a_fresh_lease_create_one_sandbox(
    organization, inline, django_capture_on_commit_callbacks, count
):
    ctx = _built(organization, django_capture_on_commit_callbacks)
    _finished(ctx)
    message = enqueue_message(ctx.job, content="go", client_request_id="go-1")[1]

    results, took, starts, deletes, _settles = _race_ensures(ctx, count)

    leases = Lease.no_workspace_objects.filter(conversation=ctx.conversation)
    message.refresh_from_db()
    _report(
        "concurrent_ensure",
        count,
        p95_ms=_p95(took),
        max_ms=round(max(took), 3),
        sandbox_creates=starts,
        deleted_sandboxes=deletes,
        leases=leases.count(),
    )
    assert starts == 1
    assert all(result is not None for result in results)
    assert leases.count() == 1
    assert leases.get().state == Lease.State.STARTING
    assert message.state == Message.State.QUEUED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("count", [2, 8, pytest.param(20, marks=chat_load)])
def test_concurrent_build_check_requests_ask_the_check_once(
    organization, inline, django_capture_on_commit_callbacks, count
):
    ctx = _built(organization, django_capture_on_commit_callbacks)
    _finished(ctx)
    scheduled_before = len(_names(inline, ENSURE))
    job_id, attempt_id = str(ctx.job.id), str(ctx.attempt.id)

    _results, took = _race(
        count,
        lambda: None,
        lambda _prepared: hosted_harness._ask_builder_to_check(job_id, attempt_id),
    )

    checks = Message.no_workspace_objects.filter(
        conversation=ctx.conversation, client_request_id__startswith="check-"
    ).count()
    dispatches = len(_names(inline, ENSURE)) - scheduled_before
    _report(
        "concurrent_build_check",
        count,
        p95_ms=_p95(took),
        max_ms=round(max(took), 3),
        check_messages=checks,
        schedule_dispatches=dispatches,
    )
    assert checks == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("count", [2, 8, pytest.param(20, marks=chat_load)])
def test_concurrent_starts_over_a_lone_stop_complete_it_once(
    organization, inline, django_capture_on_commit_callbacks, count
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    _turn(ctx, ctx.check)
    assert _lease(ctx).state == Lease.State.EXPIRED
    stop = enqueue_message(
        ctx.job, content="", client_request_id="stop-1", kind="interrupt"
    )[1]

    results, took, starts, deletes, settles = _race_ensures(ctx, count)

    stop.refresh_from_db()
    _report(
        "concurrent_stop",
        count,
        p95_ms=_p95(took),
        max_ms=round(max(took), 3),
        sandbox_creates=starts,
        stop_completions=settles,
        deleted_sandboxes=deletes,
    )
    assert settles == 1
    assert starts == 0
    assert results == [None] * count
    assert stop.state == Message.State.COMPLETED
    assert _conversation(ctx).state == Conversation.State.COLD
    assert _lease(ctx).state == Lease.State.EXPIRED


# 3. Queue depth


def _queue(ctx, depth):
    return [
        enqueue_message(ctx.job, content=f"m{index}", client_request_id=f"q{index}")[1]
        for index in range(depth)
    ]


def _polled(ctx, after):
    conversation = _conversation(ctx)
    pending_commands(conversation, after=after)
    return _measure(lambda: pending_commands(conversation, after=after))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "depth", [3, 20, pytest.param(100, marks=chat_load)], ids=lambda value: str(value)
)
def test_queued_messages_all_come_back_in_order_and_none_is_lost(
    organization, inline, django_capture_on_commit_callbacks, depth
):
    assert depth <= COMMAND_LIMIT
    capture = django_capture_on_commit_callbacks

    small = _built(organization, capture)
    _finished(small)
    _queue(small, QUEUE_BASELINE_DEPTH)
    _polled_small, baseline_queries, baseline_wall = _polled(
        small, small.build.sequence
    )

    ctx = _built(organization, capture)
    _finished(ctx)
    messages = _queue(ctx, depth)
    polled, queries, wall = _polled(ctx, ctx.build.sequence)
    assert [command["message_id"] for command in polled["commands"]] == [
        str(message.id) for message in messages
    ]
    assert [command["sequence"] for command in polled["commands"]] == [
        message.sequence for message in messages
    ]

    _result, start, _delete = _ensure(ctx)
    start.assert_called_once()
    _result, again, _delete = _ensure(ctx)
    again.assert_not_called()

    _sandbox(ctx, "sandbox-chat", after=ctx.build.sequence)
    began = perf_counter()
    for message in messages:
        _turn(ctx, message)
    turns_ms = round((perf_counter() - began) * 1000, 1)

    conversation = _conversation(ctx)
    assert conversation.command_acked_through == messages[-1].sequence
    assert not _unacked_commands(conversation).exists()
    states = [Message.no_workspace_objects.get(id=m.id).state for m in messages]
    assert all(
        state in (Message.State.DELIVERED, Message.State.COMPLETED) for state in states
    )

    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.EXPIRED
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        state=Conversation.State.COLD
    )
    stop = enqueue_message(
        ctx.job, content="", client_request_id="stop-1", kind="interrupt"
    )[1]
    result, third, _delete = _ensure(ctx)
    stop.refresh_from_db()

    _report(
        "queue_depth",
        depth,
        queries={"pending_commands": queries},
        baseline_depth=QUEUE_BASELINE_DEPTH,
        baseline_queries={"pending_commands": baseline_queries},
        wall_ms={"pending_commands": wall},
        baseline_wall_ms={"pending_commands": baseline_wall},
        turns_ms=turns_ms,
        sandbox_starts=1,
        commands_returned=len(polled["commands"]),
        messages_acked=conversation.command_acked_through,
        stop_state=stop.state,
    )
    assert queries == baseline_queries
    assert result is None
    third.assert_not_called()
    assert stop.state == Message.State.COMPLETED


# 4. Pending-stop marker retry


@pytest.mark.parametrize(
    "markers",
    [50, pytest.param(500, marks=chat_load)],
)
def test_pending_stop_markers_redispatch_and_break_on_first_failure(
    storage, monkeypatch, markers
):
    targets = [(str(uuid4()), f"sandbox-pending-{index}") for index in range(markers)]
    for conversation_id, provider_ref in targets:
        assert chat_sandbox_cleanup.retain_pending_sandbox_stop(
            conversation_id, provider_ref
        )

    attempts = []

    def fail_on_first(conversation_id, provider_ref):
        attempts.append((conversation_id, provider_ref))
        raise RuntimeError("scheduler down")

    monkeypatch.setattr(nudge_tasks, "schedule_sandbox_stop", fail_on_first)
    chat_sandbox_cleanup.retry_pending_sandbox_stops()
    # Outage stops dispatching after the first failure instead of hammering per marker.
    assert len(attempts) == 1

    sent = []
    monkeypatch.setattr(
        nudge_tasks,
        "schedule_sandbox_stop",
        lambda conversation_id, provider_ref: sent.append(
            (conversation_id, provider_ref)
        ),
    )
    began = perf_counter()
    chat_sandbox_cleanup.retry_pending_sandbox_stops()
    wall_ms = round((perf_counter() - began) * 1000, 3)

    _report(
        "pending_stop_retry",
        markers,
        dispatched=len(sent),
        outage_attempts=len(attempts),
        wall_ms=wall_ms,
    )
    assert set(sent) == set(targets)
    assert len(sent) == markers
