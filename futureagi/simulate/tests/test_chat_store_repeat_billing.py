"""What a chat is billed when a turn's store runs again, or after the charge."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone
from temporalio.testing import ActivityEnvironment

from simulate.models import HostedHarnessJob
from simulate.models.test_execution import CallExecution
from simulate.services.test_executor import TestExecutor
from simulate.tasks.chat_sim import store_chat_messages
from simulate.tests.test_chat_completion_charge_atomicity import _make_chat_call
from tfc.temporal.drop_in.decorator import _create_real_activity

pytestmark = [
    pytest.mark.integration,
    # The activity runs in its own thread, with its own database connection.
    pytest.mark.django_db(transaction=True),
    pytest.mark.requires_ee,
]


@pytest.fixture
def usage_events(monkeypatch):
    from ee.usage.services import emitter

    events = []
    monkeypatch.setattr(emitter, "emit", events.append)
    return events


@pytest.fixture(autouse=True)
def legacy_charge():
    """Everything the store starts besides the charge, stood in for."""
    with (
        patch("simulate.tasks.chat_sim.notify_simulation_update"),
        patch(
            "simulate.utils.chat_simulation._calculate_csat_score", return_value=None
        ),
        patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async"),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
        patch("simulate.services.test_executor.deduct_cost_for_request") as charge,
    ):
        yield charge


@pytest.fixture
def chat_call(organization, workspace):
    return _make_chat_call(organization, workspace)


def _send(call, *, tokens, text="Hello", ended=False, sent_at=None):
    """The store's arguments for one send of ``tokens`` tokens."""
    run_test = call.test_execution.run_test
    return (
        str(call.id),
        str(run_test.organization_id),
        str(run_test.workspace_id),
        [{"role": "user", "content": text}],
        [{"role": "assistant", "content": f"Re: {text}"}],
        ended,
        "sess-1",
        sent_at or timezone.now(),
        {"input_tokens": tokens - 1000, "output_tokens": 1000},
    )


def _run_activity(args, *, activity_type="store_chat_messages"):
    """One attempt of the store on a worker, with the arguments as the
    dispatch turns them into JSON."""
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, activity_type=activity_type)
    store = _create_real_activity(
        "store_chat_messages", store_chat_messages._original_func
    )
    payload = {"args": json.loads(json.dumps(args, default=str)), "kwargs": {}}
    return asyncio.run(env.run(store, payload))


def _run_with_retries(args):
    """The store as its workflow runs it: a failed attempt is run again."""
    for attempt in range(3):
        try:
            return _run_activity(args)
        except RuntimeError:
            if attempt == 2:
                raise


def _billed(events):
    return sum(e.amount for e in events if e.event_type == "text_call")


def test_a_turn_stored_by_two_attempts_is_billed_once(chat_call, usage_events):
    turn = _send(chat_call, tokens=5000)
    _run_activity(turn)
    # The worker was lost before it reported back.
    _run_activity(turn)
    _run_activity(_send(chat_call, tokens=2000, text="Bye", ended=True))

    assert _billed(usage_events) == 7000
    assert chat_call.chat_messages.count() == 4


def test_a_turn_queued_and_also_stored_in_the_request_is_billed_once(
    chat_call, usage_events
):
    """A dispatch that timed out after it was queued: the request stores the
    turn from the datetime, the worker from its text."""
    turn = _send(chat_call, tokens=5000)
    assert store_chat_messages._original_func(*turn) is True
    _run_activity(turn)
    _run_activity(_send(chat_call, tokens=2000, text="Bye", ended=True))

    assert _billed(usage_events) == 7000


def test_sends_with_the_same_words_or_the_same_time_are_all_billed(
    chat_call, usage_events
):
    now = timezone.now()
    _run_activity(_send(chat_call, tokens=3000, text="Yes", sent_at=now))
    _run_activity(
        _send(chat_call, tokens=3000, text="Yes", sent_at=now + timedelta(seconds=1))
    )
    _run_activity(_send(chat_call, tokens=3000, text="No", sent_at=now))
    _run_activity(_send(chat_call, tokens=2000, text="Bye", ended=True))

    assert _billed(usage_events) == 11000


@pytest.mark.parametrize("fails_at", ["before_the_rows", "after_the_rows"])
def test_a_chat_ended_store_that_fails_once_still_bills_the_chat_once(
    chat_call, usage_events, legacy_charge, fails_at
):
    from simulate.models.chat_message import ChatMessageModel
    from simulate.tasks import chat_sim

    CallExecution.objects.filter(id=chat_call.id).update(
        status=CallExecution.CallStatus.ANALYZING
    )
    if fails_at == "before_the_rows":
        owner, name = ChatMessageModel.objects, "bulk_create"
    else:
        owner, name = chat_sim, "merge_call_metadata_preserving_watermark"
    real = getattr(owner, name)
    calls = []

    def fails_once(*args, **kwargs):
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError("database away")
        return real(*args, **kwargs)

    with patch.object(owner, name, side_effect=fails_once):
        _run_with_retries(_send(chat_call, tokens=40_000, ended=True))

    # A charge sent before a rollback is sent again under its first id, which
    # the billing consumer counts once.
    amounts = {e.event_id: e.amount for e in usage_events}
    assert list(amounts.values()) == [40_000]
    chat_call.refresh_from_db()
    assert chat_call.status == CallExecution.CallStatus.COMPLETED
    assert chat_call.call_metadata["billed_text_tokens"] == 40_000


def test_an_ordinary_turn_whose_store_fails_once_is_still_billed(
    chat_call, usage_events
):
    from simulate.models.chat_message import ChatMessageModel

    manager = ChatMessageModel.objects
    real = manager.bulk_create
    answers = [RuntimeError("database away"), None]

    def fails_once(*args, **kwargs):
        error = answers.pop(0)
        if error:
            raise error
        return real(*args, **kwargs)

    with patch.object(manager, "bulk_create", side_effect=fails_once):
        _run_with_retries(_send(chat_call, tokens=5000))
    _run_activity(_send(chat_call, tokens=2000, text="Bye", ended=True))

    assert _billed(usage_events) == 7000


def test_a_store_inside_another_activity_or_a_request_answers_none(chat_call):
    """A prompt chat stores inside its own activity and charges a failed store
    itself, so the error must not reach it."""
    with patch(
        "simulate.tasks.chat_sim._aggregate_chat_metrics",
        side_effect=RuntimeError("metrics failed"),
    ):
        send = _send(chat_call, tokens=5000, ended=True)
        assert store_chat_messages._original_func(*send) is None
        inside = _run_activity(send, activity_type="run_single_prompt_chat")
    assert inside["result"] is None


def _store(send):
    assert store_chat_messages._original_func(*send) is True


def test_a_turn_stored_after_the_charge_is_billed_as_the_difference(
    chat_call, usage_events, legacy_charge
):
    late = _send(chat_call, tokens=6000, text="turn 9")
    _store(_send(chat_call, tokens=30_000, text="turns before"))
    _store(_send(chat_call, tokens=7000, text="turn 10", ended=True))
    assert _billed(usage_events) == 37_000

    _store(late)
    _store(late)  # its activity runs again

    assert [e.amount for e in usage_events] == [37_000, 6000]
    assert len({e.event_id for e in usage_events}) == 2
    # The charge itself, with its older ledger entry, was made once.
    assert legacy_charge.call_count == 1


def test_a_turn_stored_while_the_chat_is_being_charged_is_billed(
    chat_call, usage_events
):
    """The total was read, the charge is not committed yet, and the turn's rows
    arrive: its store waits for the charge and then sends the difference."""
    late = _send(chat_call, tokens=6000, text="turn 9")
    real_charge = TestExecutor._deduct_call_cost
    stored = threading.Event()

    def store_late():
        try:
            _store(late)
        finally:
            stored.set()
            connection.close()

    thread = threading.Thread(target=store_late)

    def charge_then_late_turn(call, **kwargs):
        real_charge(call, **kwargs)
        thread.start()
        deadline = time.monotonic() + 20
        while call.chat_messages.count() < 4 and time.monotonic() < deadline:
            time.sleep(0.05)
        # Long enough for a store that does not wait to have looked and left.
        stored.wait(1)

    with patch.object(TestExecutor, "_deduct_call_cost", charge_then_late_turn):
        _store(_send(chat_call, tokens=7000, text="turn 10", ended=True))
    thread.join(20)

    assert not thread.is_alive()
    assert _billed(usage_events) == 13_000


@pytest.mark.parametrize(
    "status", [CallExecution.CallStatus.ONGOING, CallExecution.CallStatus.CANCELLED]
)
def test_a_turn_of_a_chat_not_charged_sends_nothing(chat_call, usage_events, status):
    CallExecution.objects.filter(id=chat_call.id).update(status=status)
    _store(_send(chat_call, tokens=6000))
    assert usage_events == []


def test_a_turn_of_a_new_attempt_waits_for_that_attempts_charge(
    chat_call, usage_events
):
    _store(_send(chat_call, tokens=7000, ended=True))
    CallExecution.objects.filter(id=chat_call.id).update(
        started_at=timezone.now() + timedelta(seconds=1),
        status=CallExecution.CallStatus.ONGOING,
    )
    _store(_send(chat_call, tokens=6000, text="again"))
    assert _billed(usage_events) == 7000


@pytest.mark.parametrize("driven_by", ["alk_runner", "hosted_job"])
def test_a_turn_of_a_call_an_outside_runner_drives_sends_nothing(
    chat_call, usage_events, driven_by
):
    _store(_send(chat_call, tokens=7000, ended=True))
    if driven_by == "alk_runner":
        chat_call.refresh_from_db()
        chat_call.call_metadata["external_runner"] = "alk"
        chat_call.save(update_fields=["call_metadata"])
    else:
        run_test = chat_call.test_execution.run_test
        HostedHarnessJob.no_workspace_objects.create(
            organization=run_test.organization,
            workspace=run_test.workspace,
            run_test=run_test,
            test_execution=chat_call.test_execution,
            name="hosted-run",
            run_id=uuid.uuid4(),
            idempotency_key=uuid.uuid4().hex,
            request_digest=uuid.uuid4().hex,
            schema_version="1.6",
            seed=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            scenario_count=1,
            payload={"source": {"kind": "github"}, "metadata": {}},
        )
    _store(_send(chat_call, tokens=6000, text="late"))
    assert _billed(usage_events) == 7000
