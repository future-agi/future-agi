"""Unit tests for coalescing multi-delta conversation event batches and event throttling."""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.services import hosted_harness_conversation as conv_svc


def _make_event(
    *,
    conversation_id: uuid.UUID,
    sequence: int,
    kind: str,
    message_id: uuid.UUID | None = None,
    payload: dict | None = None,
) -> dict:
    body: dict = {
        "event_id": str(uuid.uuid4()),
        "conversation_id": str(conversation_id),
        "sequence": sequence,
        "kind": kind,
        "message_id": str(message_id) if message_id is not None else None,
        "stage": "authoring",
        "invocation_id": None,
        "function_call_id": None,
        "payload": payload or {},
        "emitted_at": "2026-12-18T00:00:00Z",
    }
    body["digest"] = conv_svc.canonical_digest(body)
    return body


class _FakeMessage:
    def __init__(self, **kwargs):
        self.id = kwargs["id"]
        self.conversation = kwargs["conversation"]
        self.sequence = kwargs["sequence"]
        self.role = kwargs["role"]
        self.kind = kwargs["kind"]
        self.state = kwargs["state"]
        self.stage = kwargs["stage"]
        self.content = kwargs["content"]
        self.invocation_id = kwargs.get("invocation_id")
        self.save_calls: list[tuple[str, str, list[str] | None]] = []

    def save(self, update_fields=None):
        self.save_calls.append((self.content, self.state, list(update_fields or [])))


def _run_batch(
    events: list[dict], *, existing_messages: dict[str, _FakeMessage] | None = None
):
    conv_id = uuid.UUID(events[0]["conversation_id"])
    stored_messages: dict[str, _FakeMessage] = dict(existing_messages or {})
    created_events: list[dict] = []
    op_log: list[str] = []

    class _MessagesQS:
        def __init__(self, filter_id=None):
            self._filter_id = filter_id

        def filter(self, **kwargs):
            return _MessagesQS(filter_id=kwargs.get("id"))

        def order_by(self, *_a):
            return self

        def values_list(self, *_a, **_kw):
            return self

        def first(self):
            if self._filter_id is not None:
                return stored_messages.get(str(self._filter_id))
            return 0

        def update(self, **kwargs):
            op_log.append(f"messages.update:{kwargs.get('state')}")
            return 0

    conversation = SimpleNamespace(
        id=conv_id,
        job_id=uuid.uuid4(),
        job=SimpleNamespace(id=uuid.uuid4()),
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        command_acked_through=0,
        event_acked_through=0,
        next_event_sequence=1,
        next_message_sequence=1,
        state="idle",
        current_stage="authoring",
        active_invocation_id=None,
        blocking_input=None,
        last_activity_at=None,
        messages=_MessagesQS(),
        save=MagicMock(),
    )

    lease = SimpleNamespace(
        id=uuid.uuid4(),
        attempt_id=uuid.uuid4(),
        fence_hash="test-lease-fence",
        state="active",
        command_watermark=0,
        event_watermark=0,
        heartbeat_at=None,
        save=MagicMock(),
    )

    def _create_message(**kwargs):
        msg = _FakeMessage(**kwargs)
        orig_save = msg.save

        def _logged_save(update_fields=None):
            op_log.append(f"message.save:{msg.id}:{msg.content}")
            orig_save(update_fields=update_fields)

        msg.save = _logged_save  # type: ignore[method-assign]
        stored_messages[str(msg.id)] = msg
        return msg

    def _create_event(**kwargs):
        created_events.append(kwargs)
        return SimpleNamespace(**kwargs)

    conv_qs = MagicMock()
    conv_qs.select_for_update.return_value.get.return_value = conversation
    lease_qs = MagicMock()
    lease_qs.select_for_update.return_value.get.return_value = lease
    event_qs = MagicMock()
    event_qs.filter.return_value.first.return_value = None
    event_qs.create.side_effect = _create_event
    msg_mgr = MagicMock()
    msg_mgr.create.side_effect = _create_message

    with (
        patch.object(conv_svc, "validate_jsonb_strings"),
        patch.object(
            conv_svc.transaction, "atomic", side_effect=contextlib.nullcontext
        ),
        patch.object(conv_svc.transaction, "on_commit"),
        patch.object(
            conv_svc.HostedHarnessConversation, "no_workspace_objects", conv_qs
        ),
        patch.object(
            conv_svc.HostedHarnessConversationLease, "no_workspace_objects", lease_qs
        ),
        patch.object(
            conv_svc.HostedHarnessConversationEvent, "no_workspace_objects", event_qs
        ),
        patch.object(
            conv_svc.HostedHarnessConversationMessage, "no_workspace_objects", msg_mgr
        ),
        patch("simulate.services.harness_releases.adaptation_of", return_value=None),
        patch.object(conv_svc, "_close_open_question"),
        patch.object(conv_svc, "_clear_stale_blocking_input", create=True),
    ):
        result = conv_svc.ingest_conversation_events(
            conversation,
            acknowledged_through=0,
            events=events,
        )

    return result, stored_messages, created_events, op_log


def test_multi_delta_batch_coalesces_into_single_message_save():
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    chunks = ["Hello", " ", "world", " from", " agent!"]
    events = [
        _make_event(
            conversation_id=conv_id,
            sequence=i,
            kind="assistant_delta",
            message_id=msg_id,
            payload={"text": chunk},
        )
        for i, chunk in enumerate(chunks, start=1)
    ]

    result, stored, created_events, _ = _run_batch(events)

    assert result == {"acked_through_sequence": 5}
    assert len(created_events) == 5
    msg = stored[str(msg_id)]
    assert msg.content == "Hello world from agent!"
    assert msg.state == conv_svc.HostedHarnessConversationMessage.State.STREAMING
    assert len(msg.save_calls) == 1
    assert msg.save_calls[0][2] == ["content", "state", "updated_at"]


def test_deltas_followed_by_assistant_message_save_once_as_completed():
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    events = [
        _make_event(
            conversation_id=conv_id,
            sequence=1,
            kind="assistant_delta",
            message_id=msg_id,
            payload={"text": "Part 1 "},
        ),
        _make_event(
            conversation_id=conv_id,
            sequence=2,
            kind="assistant_delta",
            message_id=msg_id,
            payload={"text": "Part 2"},
        ),
        _make_event(
            conversation_id=conv_id,
            sequence=3,
            kind="assistant_message",
            message_id=msg_id,
            payload={"text": "Part 1 Part 2"},
        ),
    ]

    _, stored, _, _ = _run_batch(events)

    msg = stored[str(msg_id)]
    assert msg.content == "Part 1 Part 2"
    assert msg.state == conv_svc.HostedHarnessConversationMessage.State.COMPLETED
    assert len(msg.save_calls) == 1


def test_non_assistant_event_flushes_pending_deltas_before_running():
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    events = [
        _make_event(
            conversation_id=conv_id,
            sequence=1,
            kind="assistant_delta",
            message_id=msg_id,
            payload={"text": "alpha"},
        ),
        _make_event(
            conversation_id=conv_id,
            sequence=2,
            kind="assistant_delta",
            message_id=msg_id,
            payload={"text": "beta"},
        ),
        _make_event(
            conversation_id=conv_id,
            sequence=3,
            kind="turn_started",
            payload={"command_message_id": str(uuid.uuid4())},
        ),
    ]

    _, stored, _, op_log = _run_batch(events)

    msg = stored[str(msg_id)]
    assert len(msg.save_calls) == 1
    assert msg.content == "alphabeta"
    save_idx = op_log.index(f"message.save:{msg_id}:alphabeta")
    update_idx = next(
        i for i, entry in enumerate(op_log) if entry.startswith("messages.update:")
    )
    assert save_idx < update_idx


def test_interleaved_message_ids_save_once_per_message():
    conv_id = uuid.uuid4()
    msg_a = uuid.uuid4()
    msg_b = uuid.uuid4()
    events = [
        _make_event(
            conversation_id=conv_id,
            sequence=1,
            kind="assistant_delta",
            message_id=msg_a,
            payload={"text": "A1"},
        ),
        _make_event(
            conversation_id=conv_id,
            sequence=2,
            kind="assistant_delta",
            message_id=msg_b,
            payload={"text": "B1"},
        ),
        _make_event(
            conversation_id=conv_id,
            sequence=3,
            kind="assistant_delta",
            message_id=msg_a,
            payload={"text": "A2"},
        ),
        _make_event(
            conversation_id=conv_id,
            sequence=4,
            kind="assistant_delta",
            message_id=msg_b,
            payload={"text": "B2"},
        ),
    ]

    _, stored, _, _ = _run_batch(events)

    assert stored[str(msg_a)].content == "A1A2"
    assert len(stored[str(msg_a)].save_calls) == 1
    assert stored[str(msg_b)].content == "B1B2"
    assert len(stored[str(msg_b)].save_calls) == 1


def test_conversation_events_throttle_keys_by_conversation_and_is_wired_on_view():
    from simulate.throttles import HarnessConversationEventsThrottle
    from simulate.views.hosted_harness_conversation import (
        HostedHarnessConversationViewSet,
    )

    throttle = HarnessConversationEventsThrottle()
    assert throttle.scope == "harness_conversation_events"
    assert throttle.rate == "240/min"

    conv_id = uuid.uuid4()
    req_with_auth = SimpleNamespace(
        auth=SimpleNamespace(id=conv_id), META={}, headers={}
    )
    key = throttle.get_cache_key(req_with_auth, None)
    assert key == f"throttle_harness_conversation_events_{conv_id}"

    req_no_auth = SimpleNamespace(
        auth=None, META={"REMOTE_ADDR": "10.0.0.5"}, headers={}
    )
    fallback_key = throttle.get_cache_key(req_no_auth, None)
    assert fallback_key == "throttle_harness_conversation_events_10.0.0.5"

    events_action = HostedHarnessConversationViewSet.events
    assert HarnessConversationEventsThrottle in events_action.kwargs.get(
        "throttle_classes", []
    )
