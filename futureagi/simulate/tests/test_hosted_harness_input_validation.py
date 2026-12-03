from __future__ import annotations

import copy
import hashlib
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIClient

from simulate.models import (
    CallExecution,
    CallTranscript,
    HostedHarnessConversationTranscript,
    HostedHarnessEvent,
    HostedHarnessJob,
    HostedHarnessReceipt,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.serializers.hosted_harness import HarnessResultReceiptSerializer
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    record_cleanup,
    register_attempt,
    request_cancellation,
)
from simulate.services.hosted_harness_conversation import (
    append_provider_transcript,
    enqueue_message,
    ingest_conversation_events,
    issue_conversation_capability,
    load_provider_transcript,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_harness_ingestion import (
    _ingest_hosted_transcript,
    ingest_artifact,
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.tests.test_hosted_harness_channels import _headers as attempt_headers
from simulate.tests.test_hosted_harness_conversation import BASE, _headers, _payload

pytestmark = pytest.mark.django_db


@pytest.fixture
def conversation_channel(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="input-validation"
    )
    conversation, command, _ = enqueue_message(
        job, content="Synthetic request", client_request_id="input-validation"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="synthetic-sandbox",
        attempt=None,
        ttl_seconds=600,
    )
    return conversation, command, capability


def _event(conversation, sequence, payload):
    event = {
        "schema_version": "futureagi.harness-conversation-event.v1",
        "event_id": f"validation-event-{sequence}",
        "conversation_id": str(conversation.id),
        "sequence": sequence,
        "kind": "tool_result",
        "emitted_at": "2026-01-02T03:04:05Z",
        "payload": payload,
    }
    try:
        event["digest"] = canonical_digest(event)
    except UnicodeEncodeError:
        # Invalid surrogate input must be rejected before attempting UTF-8 hashing.
        event["digest"] = "sha256:" + "0" * 64
    return event


BAD_JSON = [
    {"nested": [{"text": "private-transcript\x00"}]},
    {"nested": [{"private-key\x00": "text"}]},
    {"nested": [{"text": "private-transcript\ud800"}]},
    {"nested": [{"private-key\udfff": "text"}]},
]


@pytest.mark.parametrize("bad", BAD_JSON)
@pytest.mark.parametrize("via_api", [False, True])
def test_transcript_rejects_unstorable_json_before_writes(
    conversation_channel, bad, via_api
):
    conversation, _, capability = conversation_channel
    entries = [
        {"type": "user", "uuid": "valid", "text": "hello"},
        {"type": "tool", **bad},
    ]
    original = copy.deepcopy(entries)
    if via_api:
        response = APIClient().generic(
            "POST",
            f"{BASE}/{conversation.id}/session-store/append/",
            json.dumps(
                {"project_key": "project", "session_id": "session", "entries": entries}
            ),
            content_type="application/json",
            **_headers(capability),
        )
        assert response.status_code == 400, response.content
        assert response.json()["retryable"] is False
        assert "private-" not in response.content.decode()
        assert "invalid_jsonb_string" in response.content.decode()
    else:
        with pytest.raises(HostedHarnessError) as error:
            append_provider_transcript(
                conversation,
                project_key="project",
                provider_session_id="session",
                subpath="",
                entries=entries,
            )
        assert error.value.status_code == 400
        assert error.value.code == "invalid_jsonb_string"
    assert entries == original
    assert not HostedHarnessConversationTranscript.no_workspace_objects.filter(
        conversation=conversation
    ).exists()


@pytest.mark.parametrize("bad", BAD_JSON)
@pytest.mark.parametrize("via_api", [False, True])
def test_event_batch_rejects_unstorable_json_without_acknowledging(
    conversation_channel, bad, via_api
):
    conversation, command, capability = conversation_channel
    events = [_event(conversation, 1, {"text": "hello"}), _event(conversation, 2, bad)]
    original = copy.deepcopy(events)
    if via_api:
        response = APIClient().generic(
            "POST",
            f"{BASE}/{conversation.id}/events/",
            json.dumps(
                {
                    "schema_version": events[0]["schema_version"],
                    "acknowledged_through": 1,
                    "events": events,
                }
            ),
            content_type="application/json",
            **_headers(capability),
        )
        assert response.status_code == 400, response.content
        assert response.json()["retryable"] is False
        assert "private-" not in response.content.decode()
    else:
        with pytest.raises(HostedHarnessError) as error:
            ingest_conversation_events(
                conversation, acknowledged_through=1, events=events
            )
        assert error.value.status_code == 400
    conversation.refresh_from_db()
    command.refresh_from_db()
    capability.lease.refresh_from_db()
    assert conversation.event_acked_through == 0
    assert conversation.command_acked_through == 0
    assert capability.lease.event_watermark == 0
    assert command.state == "queued"
    assert not conversation.events.exists()
    assert events == original
    corrected = _event(conversation, 1, {"text": "binary output encoded as AA=="})
    assert ingest_conversation_events(
        conversation, acknowledged_through=1, events=[corrected]
    ) == {"acked_through_sequence": 1}


def test_valid_unicode_and_literal_escape_round_trip_and_replay(conversation_channel):
    conversation, _, _ = conversation_channel
    payload = {"nested": [{"文😀": "café 😀 \\u0000"}]}
    entry = {"type": "tool", "uuid": "unicode-entry", **payload}
    key = {"project_key": "project", "provider_session_id": "session", "subpath": ""}
    assert append_provider_transcript(conversation, **key, entries=[entry]) == {
        "appended": 1
    }
    assert append_provider_transcript(conversation, **key, entries=[entry]) == {
        "appended": 0
    }
    assert load_provider_transcript(conversation, **key)["entries"] == [entry]
    event = _event(conversation, 1, payload)
    original = copy.deepcopy(event)
    for _ in range(2):
        assert ingest_conversation_events(
            conversation, acknowledged_through=1, events=[event]
        ) == {"acked_through_sequence": 1}
    assert event == original
    assert conversation.events.get().payload == payload
    changed = _event(conversation, 1, {"text": "different"})
    with pytest.raises(HostedHarnessError) as error:
        ingest_conversation_events(
            conversation, acknowledged_through=1, events=[changed]
        )
    assert error.value.code == "conversation_event_conflict"
    wrong_digest = {**_event(conversation, 2, payload), "digest": "sha256:" + "0" * 64}
    with pytest.raises(HostedHarnessError) as error:
        ingest_conversation_events(
            conversation, acknowledged_through=1, events=[wrong_digest]
        )
    assert error.value.code == "conversation_event_digest_mismatch"
    with pytest.raises(HostedHarnessError) as error:
        ingest_conversation_events(
            conversation,
            acknowledged_through=1,
            events=[_event(conversation, 3, payload)],
        )
    assert error.value.code == "conversation_event_out_of_order"


def test_transcript_entry_limit_rotates_and_preserves_order(
    conversation_channel, monkeypatch
):
    conversation, _, _ = conversation_channel
    monkeypatch.setattr(
        "simulate.services.hosted_harness_conversation.TRANSCRIPT_ENTRY_LIMIT", 1
    )
    key = {"project_key": "project", "provider_session_id": "session", "subpath": ""}
    entries = [{"type": "user"}, {"type": "assistant"}]
    assert append_provider_transcript(conversation, **key, entries=entries) == {
        "appended": 2
    }
    archive = HostedHarnessConversationTranscript.no_workspace_objects.get(
        conversation=conversation, project_key=""
    )
    assert archive.entries == entries[:1]
    assert load_provider_transcript(conversation, **key)["entries"] == entries


def test_transcript_byte_retention_limit_is_still_atomic(
    conversation_channel, monkeypatch
):
    conversation, _, _ = conversation_channel
    monkeypatch.setattr(
        "simulate.services.hosted_harness_conversation.TRANSCRIPT_BYTES_LIMIT", 1
    )
    with pytest.raises(HostedHarnessError) as error:
        append_provider_transcript(
            conversation,
            project_key="project",
            provider_session_id="session",
            subpath="",
            entries=[{"type": "user"}, {"type": "assistant"}],
        )
    assert error.value.status_code == 413
    assert error.value.code == "conversation_transcript_too_large"
    assert error.value.details["recovery_action"] == "reduce_entry_size"
    assert not HostedHarnessConversationTranscript.no_workspace_objects.filter(
        conversation=conversation
    ).exists()


@pytest.fixture
def receipt_channel(organization, workspace):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="receipt-validation",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    url = f"/simulate/api/harness/attempts/{capability.attempt.id}/scenarios/"
    provision = client.post(
        url,
        {
            "operation": "provision",
            "name": "Synthetic receipt",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "one",
                    "name": "Customer",
                    "situation": "Needs help",
                    "outcome": "Gets help",
                }
            ],
        },
        format="json",
        **attempt_headers(capability),
    )
    assert provision.status_code == 200, provision.content
    result = provision.json()["result"]
    begin = client.post(
        url,
        {
            "operation": "begin",
            "run_test_id": result["run_test_id"],
            "scenario_keys": ["one"],
        },
        format="json",
        **attempt_headers(capability),
    )
    assert begin.status_code == 200, begin.content
    body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "one",
        "scenario_id": result["scenarios"][0]["scenario_id"],
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "failure": None,
        "call": {
            "started_at": "2026-01-02T03:04:05Z",
            "ended_at": "2026-01-02T03:04:15Z",
            "duration_ms": 10000,
            "turns": 2,
            "recording_artifacts": [],
        },
    }
    return job, capability, body


@pytest.mark.parametrize("timestamp_mode", ["utc", "offset", "serializer"])
def test_receipt_replay_normalizes_timestamps_before_chat_arithmetic(
    receipt_channel, timestamp_mode
):
    job, capability, body = receipt_channel
    content = json.dumps(
        {
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi"},
                {"role": "user", "content": "Thanks"},
                {"role": "assistant", "content": "Welcome"},
            ]
        }
    ).encode()
    sha = hashlib.sha256(content).hexdigest()
    storage = MagicMock()
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        ingest_artifact(
            capability.attempt,
            digest=sha,
            kind="transcript",
            size=len(content),
            stream=io.BytesIO(content),
            content_type="application/json",
            scenario_key="one",
        )
    body["call"]["transcript_artifact"] = f"sha256:{sha}"
    if timestamp_mode == "offset":
        body["call"].update(
            started_at="2026-01-02T05:04:05+02:00", ended_at="2026-01-02T05:04:15+02:00"
        )
    body["digest"] = canonical_digest(body)
    original = copy.deepcopy(body)
    projected = body
    if timestamp_mode == "serializer":
        serializer = HarnessResultReceiptSerializer(data=body)
        serializer.is_valid(raise_exception=True)
        projected = serializer.validated_data
    storage.get_object.return_value.read.return_value = content
    scheduled_times = []
    bulk_create = ChatMessageModel.objects.bulk_create

    def store_rows(rows, **kwargs):
        # Observe the arithmetic before BaseModel's auto_now_add stamps inserts;
        # the real PostgreSQL insert still runs on both receipt deliveries.
        scheduled_times.append([row.created_at for row in rows])
        return bulk_create(rows, **kwargs)

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        patch.object(ChatMessageModel.objects, "bulk_create", side_effect=store_rows),
    ):
        receipt, created = ingest_result_receipt(
            capability.attempt, projected, digest_body=body, replay_usage=False
        )
        assert created
        first_delivery_times = list(
            ChatMessageModel.objects.filter(
                call_execution=job.scenario_registrations.get().call_execution
            )
            .order_by("created_at")
            .values_list("created_at", flat=True)
        )
        replay, created = ingest_result_receipt(
            capability.attempt, projected, digest_body=body, replay_usage=False
        )
        assert not created
    assert replay.id == receipt.id
    assert receipt.digest == original["digest"]
    assert body == original
    call = job.scenario_registrations.get().call_execution
    assert call.started_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert (
        call.completed_at == call.ended_at == datetime(2026, 1, 2, 3, 4, 15, tzinfo=UTC)
    )
    rows = list(
        ChatMessageModel.objects.filter(call_execution=call).order_by("created_at")
    )
    assert len(rows) == 4
    # Check the stored times, not the values handed to bulk_create: created_at
    # is auto_now_add, which used to discard the intended times on insert, so
    # ingestion now writes each row's own time back after the insert. Each
    # message gets its own time in conversation order from the receipt start.
    assert [len(times) for times in scheduled_times] == [4, 4]
    stored_times = [row.created_at for row in rows]
    assert [row.role for row in rows] == ["user", "assistant", "user", "assistant"]
    assert stored_times == first_delivery_times
    assert stored_times == [
        call.started_at + timedelta(seconds=offset) for offset in range(4)
    ]


def _ingest_text_receipt(job, capability, body, messages=None):
    content = json.dumps(
        {
            "messages": messages
            or [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi"},
                {"role": "user", "content": "Thanks"},
                {"role": "assistant", "content": "Welcome"},
            ]
        }
    ).encode()
    sha = hashlib.sha256(content).hexdigest()
    storage = MagicMock()
    storage.get_object.return_value.read.return_value = content
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        ingest_artifact(
            capability.attempt,
            digest=sha,
            kind="transcript",
            size=len(content),
            stream=io.BytesIO(content),
            content_type="application/json",
            scenario_key="one",
        )
        body["call"]["transcript_artifact"] = f"sha256:{sha}"
        body["digest"] = canonical_digest(body)
        serializer = HarnessResultReceiptSerializer(data=body)
        serializer.is_valid(raise_exception=True)
        ingest_result_receipt(
            capability.attempt,
            serializer.validated_data,
            digest_body=body,
            replay_usage=False,
        )
    return CallExecution.objects.get(
        id=job.scenario_registrations.get().call_execution_id
    )


def test_text_receipt_turns_become_the_call_turn_count(receipt_channel):
    from django.db import connection

    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from simulate.utils.sql_query import get_kpi_metrics_query

    job, capability, body = receipt_channel
    call = _ingest_text_receipt(job, capability, body)

    assert call.simulation_call_type == CallExecution.SimulationCallType.TEXT
    assert ChatMessageModel.objects.filter(call_execution=call).count() == 4
    assert call.conversation_metrics_data["turn_count"] == 2
    assert CallExecutionDetailSerializer().get_turn_count(call) == 2
    query, params = get_kpi_metrics_query(call.test_execution_id)
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        columns = [column[0] for column in cursor.description]
        metrics = dict(zip(columns, cursor.fetchone(), strict=True))
    assert metrics["avg_turn_count"] == 2


# Delivered at these epoch seconds: the agent answers the first turn in 1.5s, the second in 0.5s.
_TIMED_CHAT = [
    {"role": "user", "content": "Where is my order?", "at": 1767323046.0},
    {"role": "tool_calls", "content": "lookup", "at": 1767323046.5},
    {"role": "assistant", "content": "It ships today.", "at": 1767323047.5},
    {"role": "user", "content": "Thanks", "at": 1767323050.0},
    {"role": "assistant", "content": "Welcome", "at": 1767323050.5},
]


def _call_results(call):
    from simulate.services.run_results_v3_queries import run_calls_queryset

    # The run's call rows and its analytics read these two from the stored metrics.
    return (
        run_calls_queryset(call.test_execution)
        .filter(id=call.id)
        .values("result_tokens", "result_latency_ms")
        .get()
    )


def test_text_receipt_stores_the_chats_tokens_and_response_time(receipt_channel):
    from simulate.serializers.test_execution import CallExecutionDetailSerializer

    job, capability, body = receipt_channel
    call = _ingest_text_receipt(job, capability, body, _TIMED_CHAT)

    rows = ChatMessageModel.objects.filter(call_execution=call)
    simulator = sum(row.tokens for row in rows if row.role == "user")
    agent = sum(row.tokens for row in rows if row.role == "assistant")
    metrics = call.conversation_metrics_data
    assert simulator and agent
    assert (
        metrics["total_tokens"],
        metrics["input_tokens"],
        metrics["output_tokens"],
    ) == (simulator + agent, simulator, agent)
    # From each person's turn to the agent's first reply to it, tool calls in between.
    assert metrics["avg_latency_ms"] == 1000
    serializer = CallExecutionDetailSerializer()
    assert serializer.get_total_tokens(call) == simulator + agent
    assert serializer.get_avg_latency_ms(call) == 1000
    assert _call_results(call) == {
        "result_tokens": simulator + agent,
        "result_latency_ms": 1000,
    }


def test_an_untimed_chat_has_tokens_but_no_response_time(receipt_channel):
    job, capability, body = receipt_channel
    call = _ingest_text_receipt(job, capability, body)

    assert call.conversation_metrics_data["total_tokens"] > 0
    assert "avg_latency_ms" not in call.conversation_metrics_data
    assert _call_results(call)["result_latency_ms"] is None


def test_tokens_the_target_reported_win_over_the_chats_estimate(receipt_channel):
    job, capability, body = receipt_channel
    body["call"]["target_metrics"] = {
        "provider": "vapi",
        "usage": {"total_tokens": 4321},
    }
    call = _ingest_text_receipt(job, capability, body, _TIMED_CHAT)

    metrics = call.conversation_metrics_data
    assert metrics["total_tokens"] == 4321
    assert "input_tokens" not in metrics and "output_tokens" not in metrics
    assert metrics["avg_latency_ms"] == 1000


def test_a_receipt_without_a_chat_clears_the_last_attempts_response_time():
    from simulate.services.hosted_harness_ingestion import _apply_chat_metrics

    call = SimpleNamespace(
        conversation_metrics_data={"avg_latency_ms": 900, "turn_count": 2}
    )
    _apply_chat_metrics(call, chat_stored=False)
    assert call.conversation_metrics_data == {"turn_count": 2}


@pytest.mark.parametrize(
    ("call_data", "expected"),
    [({"turns": 2}, 2), ({"turns": 0}, 0), (None, None), ({}, None)],
)
def test_receipt_turn_count_replaces_the_previous_attempts(call_data, expected):
    from simulate.services.hosted_harness_ingestion import _apply_receipt_turn_count

    call = SimpleNamespace(
        conversation_metrics_data={"turn_count": 7, "total_tokens": 9}
    )
    _apply_receipt_turn_count(call, call_data)
    assert call.conversation_metrics_data.get("turn_count") == expected
    assert call.conversation_metrics_data["total_tokens"] == 9


@pytest.mark.parametrize("field", ["started_at", "ended_at"])
@pytest.mark.parametrize(
    "invalid",
    [None, "invalid-private-value", "2026-01-02T03:04:05", "2026-99-99T00:00:00Z", 123],
)
def test_receipt_rejects_invalid_timestamps_before_writes(
    receipt_channel, field, invalid
):
    job, capability, body = receipt_channel
    if invalid is None:
        del body["call"][field]
    else:
        body["call"][field] = invalid
    body["digest"] = canonical_digest(body)
    with pytest.raises(HostedHarnessError) as error:
        ingest_result_receipt(capability.attempt, body, replay_usage=False)
    assert error.value.status_code == 400
    assert error.value.code == "invalid_receipt_timestamp"
    assert "private-value" not in str(error.value)
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    assert not ChatMessageModel.objects.filter(
        call_execution=job.scenario_registrations.get().call_execution
    ).exists()


@pytest.mark.parametrize("call_data", [[], "invalid-private-value", False, {}])
def test_receipt_rejects_malformed_call_before_writes(receipt_channel, call_data):
    job, capability, body = receipt_channel
    body["call"] = call_data
    body["digest"] = canonical_digest(body)
    with pytest.raises(HostedHarnessError) as error:
        ingest_result_receipt(capability.attempt, body, replay_usage=False)
    assert error.value.status_code == 400
    assert error.value.code == "invalid_receipt_timestamp"
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_transcript_rejects_nonfinite_numbers(conversation_channel, value):
    conversation, _, _ = conversation_channel
    with pytest.raises(HostedHarnessError) as error:
        append_provider_transcript(
            conversation,
            project_key="project",
            provider_session_id="session",
            subpath="",
            entries=[{"type": "tool", "value": value}],
        )
    assert error.value.status_code == 400
    assert error.value.code == "invalid_jsonb_number"
    assert not HostedHarnessConversationTranscript.no_workspace_objects.filter(
        conversation=conversation
    ).exists()


@pytest.mark.parametrize(
    "reason", ["unknown", "x" * 32, "x" * 33, "", None, ["user_canceled"]]
)
@pytest.mark.parametrize("terminal", [False, True])
def test_invalid_cancellation_is_rejected_without_state_changes(
    organization, reason, terminal
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="cancel-validation"
    )
    if terminal:
        job.state = HostedHarnessJob.State.COMPLETED
        job.save(update_fields=["state"])
    initial_state = job.state
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(name="synthetic")
    for cancel in (
        lambda: request_cancellation(job, reason),
        lambda: gateway.cancel(job, reason=reason),
    ):
        with pytest.raises(HostedHarnessError) as error:
            cancel()
        assert error.value.status_code == 400
        assert error.value.code == "invalid_cancellation_reason"
        job.refresh_from_db()
        assert job.state == initial_state
        assert job.cancel_requested_at is None
        assert job.cancel_reason is None


@pytest.mark.parametrize(
    "reason",
    [
        "user_canceled",
        "ttl_exceeded",
        "environment_deleted",
        "fix_ended",
        "superseded_move",
        "validation_timed_out",
    ],
)
def test_supported_cancellation_persists_job_and_attempt_reason(organization, reason):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="valid-cancel")
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(name="synthetic")
    # Deletion cancellation hides the job once cleanup completes. Repeating the
    # request before that transition must retain the supported machine code.
    request_cancellation(job, reason)
    request_cancellation(job, reason)
    with patch("simulate.services.phone_telephony.cleanup_hosted_phone_rooms"):
        gateway.cancel(job, reason=reason)
    job.refresh_from_db()
    capability.attempt.refresh_from_db()
    assert job.cancel_reason == capability.attempt.terminal_reason == reason
    assert job.state == HostedHarnessJob.State.CANCELED


ATTEMPTS = "/simulate/api/harness/attempts"


@pytest.fixture
def attempt_channel(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="attempt-event-validation"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    return capability


def _attempt_event(capability, sequence, payload):
    attempt = capability.attempt
    event = {
        "event_id": f"attempt-validation-{sequence}",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": "2026-01-02T03:04:05Z",
        "stage": "running",
        "type": "log",
        "payload": payload,
    }
    try:
        event["digest"] = canonical_digest(payload)
    except UnicodeEncodeError:
        # Invalid surrogate input must be rejected before attempting UTF-8 hashing.
        event["digest"] = "sha256:" + "0" * 64
    return event


def _post_attempt_events(capability, events):
    return APIClient().generic(
        "POST",
        f"{ATTEMPTS}/{capability.attempt.id}/events/",
        json.dumps({"schema_version": "futureagi.harness-event.v1", "events": events}),
        content_type="application/json",
        **attempt_headers(capability),
    )


@pytest.mark.parametrize(
    "bad, stored",
    [
        ({"message": "private-tool \x00 output"}, {"message": "private-tool  output"}),
        (BAD_JSON[0], {"nested": [{"text": "private-transcript"}]}),
        (BAD_JSON[1], {"nested": [{"private-key": "text"}]}),
    ],
    ids=["log-message", "nested-value", "nested-key"],
)
@pytest.mark.parametrize("via_api", [False, True])
def test_attempt_event_batch_stores_nul_payload_text_cleaned(
    attempt_channel, bad, stored, via_api
):
    # One NUL in an event, such as an agent's crash output, must not jam the channel.
    capability = attempt_channel
    attempt = capability.attempt
    events = [
        _attempt_event(capability, 1, {"level": "info", "message": "valid"}),
        _attempt_event(capability, 2, {"level": "info", "message": "tool", **bad}),
        _attempt_event(capability, 3, {"level": "info", "message": "after"}),
    ]
    original = copy.deepcopy(events)
    if via_api:
        response = _post_attempt_events(capability, events)
        assert response.status_code == 200, response.content
        result = response.json()
    else:
        result = ingest_event_batch(attempt, events)
    assert result == {"acked_through_sequence": 3, "rejected": []}
    assert events == original
    event = HostedHarnessEvent.no_workspace_objects.get(attempt=attempt, sequence=2)
    assert event.accepted is True
    # The digest is the one the guest signed over the payload as sent.
    assert event.digest == original[1]["digest"]
    assert event.payload == {"level": "info", "message": "tool", **stored}
    # Redelivery of the same batch is idempotent, not a digest conflict.
    assert ingest_event_batch(attempt, events) == {
        "acked_through_sequence": 3,
        "rejected": [],
    }


@pytest.mark.parametrize("bad", BAD_JSON[2:], ids=["surrogate-value", "surrogate-key"])
@pytest.mark.parametrize("via_api", [False, True])
def test_attempt_event_batch_rejects_only_the_event_with_a_lone_surrogate(
    attempt_channel, bad, via_api
):
    capability = attempt_channel
    attempt = capability.attempt
    events = [
        _attempt_event(capability, 1, {"level": "info", "message": "valid"}),
        _attempt_event(capability, 2, {"level": "info", "message": "tool", **bad}),
        _attempt_event(capability, 3, {"level": "info", "message": "after"}),
    ]
    original = copy.deepcopy(events)
    if via_api:
        response = _post_attempt_events(capability, events)
        assert response.status_code == 200, response.content
        assert "private-" not in response.content.decode()
        result = response.json()
    else:
        result = ingest_event_batch(attempt, events)
    assert events == original
    assert result["acked_through_sequence"] == 3
    assert [(item["sequence"], item["code"]) for item in result["rejected"]] == [
        (2, "invalid_jsonb_string")
    ]
    stored = HostedHarnessEvent.no_workspace_objects.filter(attempt=attempt)
    assert list(
        stored.order_by("sequence").values_list("sequence", "accepted", "payload")
    ) == [
        (1, True, original[0]["payload"]),
        (2, False, None),
        (3, True, original[2]["payload"]),
    ]


def test_attempt_scenario_event_with_unstorable_key_is_rejected_alone(attempt_channel):
    capability = attempt_channel
    attempt = capability.attempt
    started = _lifecycle_event(
        capability,
        1,
        "scenario_started",
        "running",
        {"scenario_key": "one\x00", "world_index": 0, "scenario_attempt": 1},
    )
    after = _attempt_event(capability, 2, {"level": "info", "message": "after"})
    result = ingest_event_batch(attempt, [started, after])
    assert result["acked_through_sequence"] == 2
    assert [(item["sequence"], item["code"]) for item in result["rejected"]] == [
        (1, "event_payload_invalid")
    ]


def test_attempt_terminal_failure_with_nul_crash_output_arrives(attempt_channel):
    capability = attempt_channel
    failure = {
        "domain": "agent",
        "stage": "starting",
        "code": "agent_exited_before_ready",
        "message": "Traceback: private-\x00 crash",
    }
    terminal = _lifecycle_event(
        capability,
        1,
        "terminal",
        "failed",
        {"stage": "failed", "reason": None, "failure": failure},
    )
    response = _post_attempt_events(capability, [terminal])
    assert response.status_code == 200, response.content
    assert response.json() == {"acked_through_sequence": 1, "rejected": []}
    attempt = capability.attempt
    attempt.refresh_from_db()
    assert attempt.terminal_event_received is True
    assert attempt.terminal_stage == "failed"
    # The run's real failure arrives, cleaned, rather than an infrastructure one.
    assert attempt.terminal_failure == {
        **failure,
        "message": "Traceback: private- crash",
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"stage": "failed", "stage\x00": "completed", "reason": None},
        {"stage": "completed", "reason\x00": "anything"},
    ],
    ids=["colliding-stage", "unlisted-reason"],
)
def test_attempt_terminal_event_whose_keys_need_cleaning_is_rejected(
    attempt_channel, payload
):
    # Cleaned, these keys would read as a completed stage or an unchecked reason.
    capability = attempt_channel
    attempt = capability.attempt
    job_state = attempt.job.state
    terminal = _lifecycle_event(capability, 1, "terminal", payload["stage"], payload)
    result = ingest_event_batch(attempt, [terminal])
    assert [(item["sequence"], item["code"]) for item in result["rejected"]] == [
        (1, "event_payload_invalid")
    ]
    attempt.refresh_from_db()
    assert attempt.terminal_event_received is False
    assert attempt.terminal_stage is None
    # Left to the missing-terminal path (timeout or retry), not settled here.
    attempt.job.refresh_from_db()
    assert attempt.job.state == job_state


@pytest.mark.parametrize(
    "field, value, code",
    [
        ("stage", "running\x00", "invalid_jsonb_string"),
        (
            "payload",
            {"level": "info", "message": "tool", "at": float("nan")},
            "invalid_jsonb_number",
        ),
    ],
    ids=["envelope-nul", "payload-nonfinite"],
)
def test_attempt_event_batch_still_refuses_the_rest_without_acknowledging(
    attempt_channel, field, value, code
):
    capability = attempt_channel
    attempt = capability.attempt
    control = _attempt_event(capability, 1, {"level": "info", "message": "control"})
    assert ingest_event_batch(attempt, [control]) == {
        "acked_through_sequence": 1,
        "rejected": [],
    }
    attempt.refresh_from_db()
    heartbeat_at = attempt.heartbeat_at
    bad = _attempt_event(capability, 3, {"level": "info", "message": "tool"})
    bad[field] = value
    events = [
        _attempt_event(capability, 2, {"level": "info", "message": "valid"}),
        bad,
    ]
    with pytest.raises(HostedHarnessError) as error:
        ingest_event_batch(attempt, events)
    assert error.value.status_code == 400
    assert error.value.code == code
    attempt.refresh_from_db()
    assert attempt.event_watermark == 1
    assert attempt.heartbeat_at == heartbeat_at
    assert list(
        HostedHarnessEvent.no_workspace_objects.filter(attempt=attempt).values_list(
            "sequence", flat=True
        )
    ) == [1]


def test_attempt_event_batch_stores_valid_unicode_verbatim(attempt_channel):
    capability = attempt_channel
    payload = {"level": "info", "message": "café 😀 \\u0000", "文😀": ["é"]}
    event = _attempt_event(capability, 1, payload)
    response = _post_attempt_events(capability, [event])
    assert response.status_code == 200, response.content
    assert response.json() == {"acked_through_sequence": 1, "rejected": []}
    stored = HostedHarnessEvent.no_workspace_objects.get(attempt=capability.attempt)
    assert stored.accepted is True
    assert stored.payload == payload


def _artifact_storage(objects):
    """Object storage double that serves each uploaded artifact by its digest."""
    storage = MagicMock()

    def get_object(_bucket, object_key):
        response = MagicMock()
        response.read.return_value = objects[object_key.rsplit("/", 1)[-1]]
        return response

    storage.get_object.side_effect = get_object
    return storage


def _upload(capability, objects, content, kind):
    digest = hashlib.sha256(content).hexdigest()
    objects[digest] = content
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=_artifact_storage(objects),
    ):
        response = APIClient().generic(
            "PUT",
            f"{ATTEMPTS}/{capability.attempt.id}/artifacts/{digest}/",
            content,
            content_type="application/json",
            HTTP_X_ARTIFACT_KIND=kind,
            HTTP_X_ARTIFACT_SIZE=str(len(content)),
            HTTP_X_SCENARIO_KEY="one",
            **attempt_headers(capability),
        )
    assert response.status_code == 201, response.content
    return digest


def _transcript(*contents, tool_calls=None):
    messages = [
        {"role": ("user", "assistant")[index % 2], "content": content}
        for index, content in enumerate(contents)
    ]
    if tool_calls is not None:
        messages[-1]["tool_calls"] = tool_calls
    return json.dumps({"messages": messages}).encode()


# Each transcript holds text Postgres cannot store, with the reply as it is stored.
UNSTORABLE_TRANSCRIPTS = [
    (_transcript("Hello", "private-tool said \x00 here"), "private-tool said  here"),
    (_transcript("Hello", "private-reply \ud800"), "private-reply �"),
    (_transcript("Hello", "ok\x00"), "ok"),
    # Half of an emoji, as a JS agent's .slice() leaves it.
    (_transcript("Hello", "thanks \ud83d"), "thanks �"),
    (_transcript("Hello", "Hi", tool_calls=[{"private-key\x00": "lookup"}]), "Hi"),
    # Older guests upload rendered text rather than JSON.
    (b"customer: Hello\nagent: private-raw \x00 reply", "private-raw  reply"),
]


def _post_receipt(capability, objects, body, *, via_api):
    body["digest"] = canonical_digest(body)
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=_artifact_storage(objects),
    ):
        if via_api:
            return APIClient().generic(
                "POST",
                f"{ATTEMPTS}/{capability.attempt.id}/results/",
                json.dumps(body),
                content_type="application/json",
                **attempt_headers(capability),
            )
        return ingest_result_receipt(capability.attempt, body, replay_usage=False)


def _assert_receipt_rejected(capability, objects, body, *, via_api):
    if via_api:
        response = _post_receipt(capability, objects, body, via_api=True)
        assert response.status_code == 400, response.content
        assert response.json()["error"] == "invalid_jsonb_string"
        assert response.json()["retryable"] is False
        assert "private-" not in response.content.decode()
    else:
        with pytest.raises(HostedHarnessError) as error:
            _post_receipt(capability, objects, body, via_api=False)
        assert error.value.status_code == 400
        assert error.value.code == "invalid_jsonb_string"
        assert "private-" not in str(error.value)


def _call_state(call):
    call.refresh_from_db()
    return {
        "status": call.status,
        "started_at": call.started_at,
        "ended_at": call.ended_at,
        "transcript_available": call.transcript_available,
        "call_metadata": call.call_metadata,
        "provider_call_data": call.provider_call_data,
        "chat_rows": ChatMessageModel.objects.filter(call_execution=call).count(),
        "transcript_rows": CallTranscript.objects.filter(call_execution=call).count(),
    }


@pytest.mark.parametrize(("content", "stored_reply"), UNSTORABLE_TRANSCRIPTS)
@pytest.mark.parametrize("via_api", [False, True])
def test_receipt_keeps_its_verdict_when_the_transcript_has_unstorable_text(
    receipt_channel, content, stored_reply, via_api
):
    # The guest graded the trial: text Postgres cannot store must not refuse it.
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    objects = {}
    body["call"]["transcript_artifact"] = (
        f"sha256:{_upload(capability, objects, content, 'transcript')}"
    )
    signed = copy.deepcopy(body)
    if via_api:
        response = _post_receipt(capability, objects, body, via_api=True)
        assert response.status_code == 200, response.content
        assert response.json() == {"accepted": True, "duplicate": False}
    else:
        _, created = _post_receipt(capability, objects, body, via_api=False)
        assert created
    receipt = HostedHarnessReceipt.no_workspace_objects.get(job=job)
    assert receipt.status == "passed"
    # The signed receipt is stored as it was verified.
    assert receipt.digest == canonical_digest(signed)
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.COMPLETED
    assert call.call_metadata["harness_outcome_status"] == "passed"
    reply = ChatMessageModel.objects.get(call_execution=call, role="assistant")
    assert reply.messages == [stored_reply]
    user = ChatMessageModel.objects.get(call_execution=call, role="user")
    assert user.messages == ["Hello"]


def _lifecycle_event(capability, sequence, event_type, stage, payload):
    attempt = capability.attempt
    return {
        "event_id": f"lifecycle-{attempt.id}-{sequence}",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": "2026-01-02T03:04:05Z",
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _start_scenario(capability, key="one"):
    started = _lifecycle_event(
        capability,
        1,
        "scenario_started",
        "running",
        {"scenario_key": key, "world_index": 0, "scenario_attempt": 1},
    )
    response = _post_attempt_events(capability, [started])
    assert response.status_code == 200, response.content
    assert response.json()["rejected"] == []


def _complete_attempt(capability, sequence):
    """The guest's terminal completed event, then its complete manifest."""
    from simulate.tests.test_hosted_harness_channels import _upload_required_artifacts

    terminal = _lifecycle_event(
        capability,
        sequence,
        "terminal",
        "completed",
        {
            "stage": "completed",
            "reason": None,
            "failure": None,
            "scenario_counts": {"passed": 1, "failed": 0, "errored": 0, "skipped": 0},
        },
    )
    response = _post_attempt_events(capability, [terminal])
    assert response.status_code == 200, response.content
    assert response.json()["rejected"] == []
    client = APIClient()
    headers = attempt_headers(capability)
    entries, _ = _upload_required_artifacts(client, capability, headers)
    attempt = capability.attempt
    manifest = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "entries": entries,
        "complete": True,
    }
    manifest["digest"] = canonical_digest(manifest)
    response = client.post(
        f"{ATTEMPTS}/{attempt.id}/artifacts/manifest/",
        manifest,
        format="json",
        **headers,
    )
    assert response.status_code == 200, response.content


@pytest.mark.parametrize("reply", ["ok\x00", "\ud83d"], ids=["nul", "lone-surrogate"])
def test_a_graded_call_with_unstorable_reply_text_is_not_recorded_as_skipped(
    receipt_channel, reply
):
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    _start_scenario(capability)
    objects = {}
    digest = _upload(capability, objects, _transcript("Hello", reply), "transcript")
    body["call"]["transcript_artifact"] = f"sha256:{digest}"
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 200, response.content

    _complete_attempt(capability, 2)

    receipts = HostedHarnessReceipt.no_workspace_objects.filter(job=job)
    assert list(receipts.values_list("status", flat=True)) == ["passed"]
    assert not receipts.filter(status="skipped").exists()
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.COMPLETED
    assert call.call_metadata["harness_outcome_status"] == "passed"


@pytest.mark.parametrize("started", [True, False], ids=["started", "never-started"])
def test_a_started_call_whose_result_was_refused_is_a_platform_failure(
    receipt_channel, started
):
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    if started:
        _start_scenario(capability)
    # A receipt the platform still refuses: its transcript has an unsupported number.
    objects = {}
    content = b'{"messages": [{"role": "user", "content": "hello", "at": 1e999}]}'
    digest = _upload(capability, objects, content, "transcript")
    body["call"]["transcript_artifact"] = f"sha256:{digest}"
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 400, response.content
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()

    _complete_attempt(capability, 2 if started else 1)

    receipt = HostedHarnessReceipt.no_workspace_objects.get(job=job)
    call.refresh_from_db()
    if started:
        # The call ran: its lost result is the platform's failure, not a skip that
        # counts as delivered, so the call runs again.
        assert receipt.status == "errored"
        assert receipt.body["failure"]["domain"] in PLATFORM_FAILURE_DOMAINS
        assert receipt.body["failure"]["code"] == "result_not_received"
        assert call.status == CallExecution.CallStatus.FAILED
        _assert_a_platform_loss_not_the_agents(receipt, call)
    else:
        assert receipt.status == "skipped"
        assert receipt.body["failure"] is None
        assert call.status == CallExecution.CallStatus.CANCELLED


def _assert_a_platform_loss_not_the_agents(receipt, call):
    """The lost result is the platform's: never charged, never the agent's failure."""
    from simulate.services.harness_usage import is_billable_receipt

    domain = receipt.body["failure"]["domain"]
    assert domain == "platform_sync"
    assert not is_billable_receipt(receipt.status, receipt.body.get("call"), domain)
    # The run page reads this domain: anything but "agent" is not the agent failing.
    assert call.call_metadata["hosted_harness_receipt"]["failure"]["domain"] == domain


def _lose_a_started_calls_result(capability, objects, body):
    _start_scenario(capability)
    content = b'{"messages": [{"role": "user", "content": "hello", "at": 1e999}]}'
    digest = _upload(capability, objects, content, "transcript")
    body["call"]["transcript_artifact"] = f"sha256:{digest}"
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 400, response.content
    _complete_attempt(capability, 2)


def test_a_completed_run_with_a_lost_result_settles_completed_without_a_rerun(
    receipt_channel,
):
    job, capability, body = receipt_channel
    _lose_a_started_calls_result(capability, {}, body)

    record_cleanup(
        capability.attempt.id,
        provider_ref="sandbox-1",
        verified_absent=True,
        retry_pending=False,
    )

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.COMPLETED
    receipt = HostedHarnessReceipt.no_workspace_objects.get(job=job)
    call = job.scenario_registrations.get().call_execution
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.FAILED
    _assert_a_platform_loss_not_the_agents(receipt, call)


def test_an_unreachable_sandbox_with_a_lost_result_and_no_retry_left_fails_the_run(
    receipt_channel, monkeypatch
):
    """Deliberate: a started call has no result, so the run is not reported as
    completed even though the guest said it was."""
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.services.hosted_sandbox.base import SandboxProviderError
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    job, capability, body = receipt_channel
    _lose_a_started_calls_result(capability, {}, body)
    attempt = capability.attempt
    attempt.refresh_from_db()
    attempt.provider_ref = "sandbox-1"
    attempt.heartbeat_at = datetime.now(UTC) - timedelta(minutes=30)
    attempt.save(update_fields=["provider_ref", "heartbeat_at", "updated_at"])
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: (_ for _ in ()).throw(
            SandboxProviderError("toolbox unavailable", status_code=502)
        ),
    )
    monkeypatch.setattr(gateway, "_should_retry", lambda *args: False)

    def _delete(stale_attempt, *, retry_pending=False):
        assert retry_pending is False
        return record_cleanup(
            stale_attempt.id,
            provider_ref=str(stale_attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _delete)

    reconciled = gateway.reconcile_completed(attempt)

    assert reconciled.state == HostedHarnessJob.State.FAILED
    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "sandbox_unreachable"
    receipt = HostedHarnessReceipt.no_workspace_objects.get(job=job)
    call = job.scenario_registrations.get().call_execution
    call.refresh_from_db()
    _assert_a_platform_loss_not_the_agents(receipt, call)


@pytest.mark.parametrize(
    ("line", "stored"),
    [
        (
            {"name": "lookup", "result": "private-tool said \x00 here"},
            {"name": "lookup", "result": "private-tool said  here"},
        ),
        (
            {"name": "lookup", "result": "private-\udfff"},
            {"name": "lookup", "result": "private-\ufffd"},
        ),
        (
            {"name": "lookup", "private-key\x00": "result"},
            {"name": "lookup", "private-key": "result"},
        ),
    ],
)
@pytest.mark.parametrize("via_api", [False, True])
def test_receipt_stores_unstorable_tool_trace_in_a_storable_form(
    receipt_channel, line, stored, via_api
):
    job, capability, body = receipt_channel
    objects = {}
    trace = json.dumps({"name": "ping"}) + "\n" + json.dumps(line) + "\n"
    _upload(capability, objects, trace.encode(), "tool_trace")
    response = _post_receipt(capability, objects, body, via_api=via_api)
    if via_api:
        assert response.status_code == 200, response.content
    # The graded result is kept, with the trace text in a form JSONB can store.
    assert HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    call = job.scenario_registrations.get().call_execution
    call.refresh_from_db()
    assert call.provider_call_data["livekit"]["tool_calls"] == [
        {"name": "ping"},
        stored,
    ]


def test_receipt_stores_valid_unicode_transcript_and_tool_trace(receipt_channel):
    job, capability, body = receipt_channel
    text = "café 😀 \\u0000"
    objects = {}
    digest = _upload(capability, objects, _transcript("Hello", text), "transcript")
    body["call"]["transcript_artifact"] = f"sha256:{digest}"
    trace = json.dumps({"name": "lookup", "result": text}).encode()
    _upload(capability, objects, trace, "tool_trace")
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 200, response.content
    call = job.scenario_registrations.get().call_execution
    call.refresh_from_db()
    reply = ChatMessageModel.objects.get(call_execution=call, role="assistant")
    assert reply.messages == [text]
    assert call.provider_call_data["livekit"]["tool_calls"] == [
        {"name": "lookup", "result": text}
    ]


@pytest.mark.parametrize(
    ("document", "stored"),
    [
        (
            {"messages": [{"role": "user", "content": "private-caller \x00 said"}]},
            "private-caller  said",
        ),
        (
            {"messages": [{"role": "assistant", "content": "private-\ud800"}]},
            "private-�",
        ),
        ({"messages": [{"role": "assistant", "content": "ok\x00"}]}, "ok"),
        ({"messages": [{"role": "assistant", "content": "hi \ud83d"}]}, "hi �"),
        ({"transcript": "private-raw \x00 text"}, "private-raw  text"),
    ],
)
def test_voice_transcript_stores_unstorable_text_in_a_storable_form(
    receipt_channel, document, stored
):
    job, _, _ = receipt_channel
    call = job.scenario_registrations.get().call_execution
    call.simulation_call_type = CallExecution.SimulationCallType.VOICE
    call.save(update_fields=["simulation_call_type"])
    CallTranscript.objects.create(
        call_execution=call, speaker_role="user", content="earlier transcript"
    )
    response = MagicMock()
    response.read.return_value = json.dumps(document).encode()
    storage = MagicMock()
    storage.get_object.return_value = response
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        _ingest_hosted_transcript(call, SimpleNamespace(object_key="transcript.json"))
    assert list(call.transcripts.values_list("content", flat=True)) == [stored]
    response.close.assert_called_once_with()
    response.release_conn.assert_called_once_with()


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("ok\x00", "ok"),
        ("a\x00b\x00", "ab"),
        ("thanks \ud83d", "thanks �"),
        ("\udfff tail", "� tail"),
        ("café 😀 \\u0000", "café 😀 \\u0000"),
        (
            {"k\x00": ["x\ud800", {"n": 1, "f": 1.5, "b": True, "z": None}]},
            {"k": ["x�", {"n": 1, "f": 1.5, "b": True, "z": None}]},
        ),
        (("a\x00", "b"), ["a", "b"]),
    ],
)
def test_storable_jsonb_strings_cleans_a_copy(value, stored):
    from simulate.services.hosted_harness_validation import (
        storable_jsonb_strings,
        validate_jsonb_strings,
    )

    original = copy.deepcopy(value)
    cleaned = storable_jsonb_strings(value)
    assert cleaned == stored
    validate_jsonb_strings(cleaned, field="cleaned")
    # The input, which a caller may have verified by digest, is never changed.
    assert value == original


def test_storable_jsonb_strings_handles_deep_nesting():
    from simulate.services.hosted_harness_validation import storable_jsonb_strings

    value: object = "x\x00"
    for _ in range(5000):
        value = [value]
    cleaned = storable_jsonb_strings(value)
    for _ in range(5000):
        assert isinstance(cleaned, list)
        cleaned = cleaned[0]
    assert cleaned == "x"


@pytest.mark.parametrize("kind", ["transcript", "tool_trace"])
def test_receipt_rejects_non_utf8_artifact_without_writes(receipt_channel, kind):
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    before = _call_state(call)
    objects = {}
    invalid_content = b"private-artifact-\xff"
    digest = _upload(capability, objects, invalid_content, kind)
    if kind == "transcript":
        body["call"]["transcript_artifact"] = f"sha256:{digest}"
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 400, response.content
    assert response.json()["error"] == "invalid_jsonb_string"
    assert response.json()["retryable"] is False
    assert b"private-artifact" not in response.content
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    assert _call_state(call) == before


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"])
def test_receipt_keeps_unicode_separator_inside_tool_trace_line(
    receipt_channel, separator
):
    job, capability, body = receipt_channel
    objects = {}
    text = f"before{separator}after"
    trace = json.dumps({"name": "lookup", "result": text}, ensure_ascii=False).encode()
    assert separator.encode() in trace
    _upload(capability, objects, trace, "tool_trace")
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 200, response.content
    call = job.scenario_registrations.get().call_execution
    call.refresh_from_db()
    assert call.provider_call_data["livekit"]["tool_calls"] == [
        {"name": "lookup", "result": text}
    ]


def test_receipt_accepts_crlf_tool_trace_and_skips_blank_lines(receipt_channel):
    job, capability, body = receipt_channel
    objects = {}
    lines = [
        json.dumps({"name": "first"}),
        "",
        "   ",
        json.dumps({"name": "second"}),
        "",
    ]
    _upload(capability, objects, "\r\n".join(lines).encode(), "tool_trace")
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 200, response.content
    call = job.scenario_registrations.get().call_execution
    call.refresh_from_db()
    assert call.provider_call_data["livekit"]["tool_calls"] == [
        {"name": "first"},
        {"name": "second"},
    ]


@pytest.mark.parametrize("number", [float("inf"), float("-inf"), float("nan")])
@pytest.mark.parametrize("kind", ["transcript", "tool_trace"])
def test_receipt_rejects_nonfinite_artifact_timing_without_writes(
    receipt_channel, number, kind
):
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    before = _call_state(call)
    objects = {}
    if kind == "transcript":
        content = json.dumps(
            {"messages": [{"role": "user", "content": "hello", "at": number}]}
        ).encode()
        digest = _upload(capability, objects, content, kind)
        body["call"]["transcript_artifact"] = f"sha256:{digest}"
    else:
        content = json.dumps({"name": "lookup", "at": number}).encode()
        _upload(capability, objects, content, kind)
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 400, response.content
    assert response.json()["error"] == "invalid_jsonb_number"
    assert response.json()["retryable"] is False
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    assert _call_state(call) == before


@pytest.mark.parametrize("kind", ["transcript", "tool_trace"])
def test_receipt_rejects_overflowing_number_literal_without_writes(
    receipt_channel, kind
):
    # json parses 1e999 to float("inf") without the Infinity constant.
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    before = _call_state(call)
    objects = {}
    if kind == "transcript":
        content = b'{"messages": [{"role": "user", "content": "hello", "at": 1e999}]}'
        digest = _upload(capability, objects, content, kind)
        body["call"]["transcript_artifact"] = f"sha256:{digest}"
    else:
        _upload(capability, objects, b'{"name": "lookup", "at": 1e999}', kind)
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 400, response.content
    assert response.json()["error"] == "invalid_jsonb_number"
    assert response.json()["retryable"] is False
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    assert _call_state(call) == before


HUGE_TIMINGS = [1e306, 10**310]


@pytest.mark.parametrize("value", HUGE_TIMINGS)
def test_text_transcript_refuses_out_of_range_timing(receipt_channel, value):
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    before = _call_state(call)
    objects = {}
    content = json.dumps(
        {"messages": [{"role": "user", "content": "hello", "at": value}]}
    ).encode()
    digest = _upload(capability, objects, content, "transcript")
    body["call"]["transcript_artifact"] = f"sha256:{digest}"
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 400, response.content
    assert response.json()["error"] == "invalid_jsonb_number"
    assert response.json()["retryable"] is False
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    assert _call_state(call) == before


@pytest.mark.parametrize("value", HUGE_TIMINGS)
def test_tool_trace_with_a_timed_transcript_refuses_out_of_range_timing(
    receipt_channel, value
):
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    before = _call_state(call)
    objects = {}
    transcript = json.dumps(
        {"messages": [{"role": "user", "content": "hello", "at": 1_700_000_000}]}
    ).encode()
    digest = _upload(capability, objects, transcript, "transcript")
    body["call"]["transcript_artifact"] = f"sha256:{digest}"
    _upload(
        capability,
        objects,
        json.dumps({"name": "lookup", "at": value}).encode(),
        "tool_trace",
    )
    response = _post_receipt(capability, objects, body, via_api=True)
    assert response.status_code == 400, response.content
    assert response.json()["error"] == "invalid_jsonb_number"
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    assert _call_state(call) == before


@pytest.mark.parametrize(
    "document",
    [
        {"messages": [{"role": "user", "content": "hi", "started_speaking_at": 1e306}]},
        {
            "messages": [
                {"role": "user", "content": "hi", "started_speaking_at": 10**310}
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": "hi",
                    "started_speaking_at": 1_700_000_000,
                    "stopped_speaking_at": 1e306,
                }
            ]
        },
        {
            "recording_offset_ms": 10**310,
            "messages": [
                {"role": "user", "content": "hi", "started_speaking_at": 1_700_000_000}
            ],
        },
    ],
)
def test_voice_transcript_refuses_out_of_range_timing_before_replacing_rows(
    receipt_channel, document
):
    job, _, _ = receipt_channel
    call = job.scenario_registrations.get().call_execution
    call.simulation_call_type = CallExecution.SimulationCallType.VOICE
    call.save(update_fields=["simulation_call_type"])
    CallTranscript.objects.create(
        call_execution=call, speaker_role="user", content="earlier transcript"
    )
    response = MagicMock()
    response.read.return_value = json.dumps(document).encode()
    storage = MagicMock()
    storage.get_object.return_value = response
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        pytest.raises(HostedHarnessError) as error,
    ):
        _ingest_hosted_transcript(call, SimpleNamespace(object_key="transcript.json"))
    assert error.value.status_code == 400
    assert error.value.code == "invalid_jsonb_number"
    assert list(call.transcripts.values_list("content", flat=True)) == [
        "earlier transcript"
    ]


def test_voice_transcript_keeps_plausible_timing(receipt_channel):
    job, _, _ = receipt_channel
    call = job.scenario_registrations.get().call_execution
    call.simulation_call_type = CallExecution.SimulationCallType.VOICE
    call.save(update_fields=["simulation_call_type"])
    document = {
        "recording_offset_ms": 1500,
        "messages": [
            {
                "role": "user",
                "content": "hi",
                "started_speaking_at": 1_700_000_000,
                "stopped_speaking_at": 1_700_000_002.25,
            }
        ],
    }
    response = MagicMock()
    response.read.return_value = json.dumps(document).encode()
    storage = MagicMock()
    storage.get_object.return_value = response
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        _ingest_hosted_transcript(call, SimpleNamespace(object_key="transcript.json"))
    row = call.transcripts.get()
    assert (row.start_time_ms, row.end_time_ms) == (1500, 3750)


@pytest.fixture
def artifact_integer_digit_limit():
    # Exercise the production default even when the test runner overrides it.
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        yield 4300
    finally:
        sys.set_int_max_str_digits(previous)


def _artifact_with_integer(kind, token):
    # Assemble raw JSON so the oversized literal reaches the artifact parser,
    # rather than raising in this test's own int() or json.dumps() call.
    tool_call = b'{"name": "lookup", "result": {"count": ' + token + b"}}"
    if kind == "transcript":
        return (
            b'{"messages": [{"role": "user", "content": "hello"}, '
            b'{"role": "assistant", "content": "hi", "tool_calls": ['
            + tool_call
            + b"]}]}"
        )
    return b'{"name": "first"}\n' + tool_call + b"\n"


@pytest.mark.parametrize("kind", ["transcript", "tool_trace"])
@pytest.mark.parametrize("sign", [b"", b"-"], ids=["positive", "negative"])
def test_receipt_rejects_artifact_integer_digit_limit_without_writes(
    receipt_channel, artifact_integer_digit_limit, kind, sign
):
    job, capability, body = receipt_channel
    call = job.scenario_registrations.get().call_execution
    earlier = CallTranscript.objects.create(
        call_execution=call, speaker_role="user", content="earlier transcript"
    )
    before = _call_state(call)
    objects = {}
    token = sign + b"9" * (artifact_integer_digit_limit + 1)
    content = _artifact_with_integer(kind, token)
    digest = _upload(capability, objects, content, kind)
    if kind == "tool_trace":
        # Transcript replacement happens before the trace is parsed and must roll back.
        digest = _upload(capability, objects, _transcript("Hello", "Hi"), "transcript")
    body["call"]["transcript_artifact"] = f"sha256:{digest}"

    response = _post_receipt(capability, objects, body, via_api=True)

    assert response.status_code == 400, response.content
    assert response.json() == {
        "error": "invalid_jsonb_number",
        "message": (
            f"{'transcript' if kind == 'transcript' else 'tool trace'} artifact "
            "contains an integer exceeding the digit limit"
        ),
        "retryable": False,
    }
    assert b"9" * 32 not in response.content
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    assert _call_state(call) == before
    earlier.refresh_from_db()
    assert earlier.content == "earlier transcript"


@pytest.mark.parametrize("kind", ["transcript", "tool_trace"])
@pytest.mark.parametrize(
    "token",
    [b"0", b"42", b"-42", b"9" * 4300, b"-" + b"9" * 4300],
    ids=["zero", "positive", "negative", "positive-boundary", "negative-boundary"],
)
def test_receipt_accepts_artifact_integers_within_digit_limit(
    receipt_channel, artifact_integer_digit_limit, kind, token
):
    job, capability, body = receipt_channel
    objects = {}
    digest = _upload(capability, objects, _artifact_with_integer(kind, token), kind)
    if kind == "transcript":
        body["call"]["transcript_artifact"] = f"sha256:{digest}"

    response = _post_receipt(capability, objects, body, via_api=True)

    assert response.status_code == 200, response.content
    assert response.json() == {"accepted": True, "duplicate": False}
    assert HostedHarnessReceipt.no_workspace_objects.filter(job=job).count() == 1
    call = job.scenario_registrations.get().call_execution
    if kind == "transcript":
        reply = ChatMessageModel.objects.get(call_execution=call, role="assistant")
        tool_calls = reply.content[0]["tool_calls"]
    else:
        call.refresh_from_db()
        tool_calls = call.provider_call_data["livekit"]["tool_calls"]
        assert tool_calls[0] == {"name": "first"}
    assert tool_calls[-1] == {"name": "lookup", "result": {"count": int(token)}}


@pytest.mark.parametrize("kind", ["transcript", "tool_trace"])
def test_receipt_keeps_artifact_syntax_error_behavior(receipt_channel, kind):
    job, capability, body = receipt_channel
    objects = {}
    if kind == "transcript":
        content = b"customer: Hello\nagent: Hi"
    else:
        content = (
            b'{"name": "first", "result": 42}\n'
            b'{"name": "malformed", "result": 01}\n'
            b'{"name": "second", "result": -42}\n'
        )
    digest = _upload(capability, objects, content, kind)
    if kind == "transcript":
        body["call"]["transcript_artifact"] = f"sha256:{digest}"

    response = _post_receipt(capability, objects, body, via_api=True)

    assert response.status_code == 200, response.content
    call = job.scenario_registrations.get().call_execution
    if kind == "transcript":
        user = ChatMessageModel.objects.get(call_execution=call, role="user")
        reply = ChatMessageModel.objects.get(call_execution=call, role="assistant")
        assert user.messages == ["Hello"]
        assert reply.messages == ["Hi"]
    else:
        call.refresh_from_db()
        assert call.provider_call_data["livekit"]["tool_calls"] == [
            {"name": "first", "result": 42},
            {"name": "second", "result": -42},
        ]
