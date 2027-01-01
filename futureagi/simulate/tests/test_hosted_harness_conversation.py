from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.db import transaction
from rest_framework.test import APIClient

from simulate.models import (
    HarnessNudge,
    HostedHarnessAttempt,
    HostedHarnessBuilderTurnUsage,
    HostedHarnessConversation,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services import harness_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    create_selected_harness_run,
    execution_manifest_for_job,
    hash_secret,
    register_attempt,
)
from simulate.services.hosted_harness_conversation import (
    ANSWER_NOT_TAKEN,
    QUESTION_CLOSED,
    _fail_outstanding,
    enqueue_message,
    ingest_conversation_events,
    issue_conversation_capability,
    serialize_conversation,
)
from simulate.tests.e2b_commands import E2BBackedSandbox
from simulate.utils.websocket_notifications import notify_environment_update
from tfc.ee_loader import has_ee

BASE = "/simulate/api/harness/conversations"


def _split_commit_callbacks(callbacks):
    """Split commit callbacks into (Environment status publishes, the rest).

    A conversation state change also publishes an Environment status update on
    commit, so sandbox-stop assertions look only at the other callbacks.
    """
    publishes = [
        cb for cb in callbacks if getattr(cb, "func", None) is notify_environment_update
    ]
    others = [cb for cb in callbacks if cb not in publishes]
    return publishes, others


class _Stops(list):
    error: Exception | None = None


@pytest.fixture(autouse=True)
def stops(monkeypatch):
    from simulate.tasks import harness_nudges

    recorded = _Stops()

    def record(conversation_id, provider_ref):
        if recorded.error is not None:
            raise recorded.error
        recorded.append((conversation_id, provider_ref))

    monkeypatch.setattr(harness_nudges, "schedule_sandbox_stop", record)
    return recorded


def _payload():
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": 1,
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }


def _headers(capability):
    return {
        "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
        "HTTP_X_HARNESS_CONVERSATION_FENCE": capability.fence,
    }


@pytest.mark.django_db
def test_consumption_groups_frozen_turn_records_once_per_page(
    organization, django_capture_on_commit_callbacks
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.harness_provider import HostedHarnessProvider

    cases = (
        ([], None),
        ([None], None),
        ([{"records": [{"credits": 0}]}], 0),
        (
            [
                {"records": [{"credits": 1.5}, {"credits": 2}]},
                {"records": [{"credits": 3}]},
            ],
            6.5,
        ),
    )
    table = HostedHarnessBuilderTurnUsage._meta.db_table
    expected = {}
    for i, (reports, credits) in enumerate(cases):
        job, _ = create_hosted_job(
            organization, _payload(), idempotency_key=f"totals-{i}"
        )
        for j, report in enumerate(reports):
            _, command, _ = enqueue_message(
                job, content="change", client_request_id=str(j)
            )
            HostedHarnessBuilderTurnUsage.no_workspace_objects.create(
                job=job,
                organization=organization,
                command_message=command,
                usage={"tokens_in": 10},
                report=report,
            )
            if len(reports) > 1 and j == 0:
                with django_capture_on_commit_callbacks() as queued:
                    harness_usage.bill_builder_turn(
                        str(command.conversation_id),
                        {
                            "command_message_id": str(command.id),
                            "usage": {"tokens_in": 999},
                        },
                    )
                assert (
                    len(queued) == 1
                )  # Replay scheduled the frozen report for delivery.
                frozen = HostedHarnessBuilderTurnUsage.no_workspace_objects.get(
                    command_message=command
                )
                assert frozen.usage == {"tokens_in": 10}
                assert frozen.report == report
        expected[str(job.id)] = credits
        with CaptureQueriesContext(connection) as captured:
            used = harness_usage.harness_consumption(job)
        reads = [q["sql"] for q in captured if table in q["sql"]]
        assert len(reads) == 1 and "SUM(" in reads[0].upper()
        assert (used["ai_credits"] if used is not None else None) == credits

    request = SimpleNamespace(organization=organization, headers={})
    with CaptureQueriesContext(connection) as captured:
        rows = HostedHarnessProvider().list(request).data
    assert sum(table in q["sql"] for q in captured) == 1
    assert {
        row["job"]["job_id"]: (
            row["consumption"]["ai_credits"] if row["consumption"] is not None else None
        )
        for row in rows
    } == expected


@pytest.mark.django_db
def test_message_submission_is_durable_ordered_and_idempotent(organization):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="conversation-message-order",
    )
    conversation = job.conversation

    conversation, first, created = enqueue_message(
        job,
        content="Add five payment-failure scenarios",
        client_request_id="message-1",
    )
    assert created
    assert first.sequence == 1
    assert first.state == HostedHarnessConversationMessage.State.QUEUED

    _conversation, replay, created = enqueue_message(
        job,
        content="Add five payment-failure scenarios",
        client_request_id="message-1",
    )
    assert not created
    assert replay.id == first.id

    _conversation, second, created = enqueue_message(
        job,
        content="Focus them on card declines",
        client_request_id="message-2",
    )
    assert created
    assert second.sequence == 2
    assert [
        item["content"] for item in serialize_conversation(conversation)["messages"]
    ] == [
        "Add five payment-failure scenarios",
        "Focus them on card declines",
    ]


@pytest.mark.django_db
def test_running_job_accepts_chat_before_any_runtime_or_workspace_exists(
    organization,
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="active-control-conversation",
    )

    serialized = serialize_conversation(job.conversation)

    # Messages queue until the job's sandbox can run chat; the UI must not freeze meanwhile.
    assert serialized["runtime"]["available"] is True
    assert serialized["runtime"]["state"] == "cold"

    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])
    job.conversation.refresh_from_db()
    assert serialize_conversation(job.conversation)["runtime"]["available"] is False


@pytest.mark.django_db
def test_guest_command_and_event_channel_projects_streamed_reply(organization):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="conversation-stream",
    )
    conversation, command, _ = enqueue_message(
        job,
        content="Add five scenarios",
        client_request_id="stream-message",
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-1",
        attempt=None,
        ttl_seconds=600,
    )
    client = APIClient()
    headers = _headers(capability)

    pending = client.get(
        f"{BASE}/{conversation.id}/commands/?after=0",
        **headers,
    )
    assert pending.status_code == 200, pending.content
    assert pending.json()["commands"][0]["message_id"] == str(command.id)

    assistant_message_id = str(uuid.uuid4())
    emitted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    event = {
        "schema_version": "futureagi.harness-conversation-event.v1",
        "event_id": "ce-stream-1",
        "conversation_id": str(conversation.id),
        "sequence": 1,
        "kind": "assistant_delta",
        "message_id": assistant_message_id,
        "stage": "scenarios",
        "invocation_id": "turn-1",
        "function_call_id": None,
        "emitted_at": emitted_at,
        "payload": {"text": "Sure — I'll add five scenarios.", "partial": True},
    }
    event["digest"] = canonical_digest(event)
    response = client.post(
        f"{BASE}/{conversation.id}/events/",
        {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "acknowledged_through": 1,
            "events": [event],
        },
        format="json",
        **headers,
    )
    assert response.status_code == 200, response.content
    assert response.json() == {"acked_through_sequence": 1}

    conversation.refresh_from_db()
    projected = conversation.messages.get(id=assistant_message_id)
    assert projected.content == "Sure — I'll add five scenarios."
    assert projected.state == HostedHarnessConversationMessage.State.STREAMING
    command.refresh_from_db()
    assert command.state == HostedHarnessConversationMessage.State.DELIVERED

    activity = {
        "schema_version": "futureagi.harness-conversation-event.v1",
        "event_id": "ce-activity-1",
        "conversation_id": str(conversation.id),
        "sequence": 2,
        "kind": "authoring_activity",
        "message_id": None,
        "stage": "authoring",
        "invocation_id": None,
        "function_call_id": None,
        "emitted_at": emitted_at,
        "payload": {"event_type": "stage_changed", "event": {"stage": "authoring"}},
    }
    activity["digest"] = canonical_digest(activity)
    activity_response = client.post(
        f"{BASE}/{conversation.id}/events/",
        {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "acknowledged_through": 1,
            "events": [activity],
        },
        format="json",
        **headers,
    )
    assert activity_response.status_code == 200, activity_response.content
    assert activity_response.json() == {"acked_through_sequence": 2}
    assert conversation.events.filter(event_id="ce-activity-1").exists()

    duplicate = client.post(
        f"{BASE}/{conversation.id}/events/",
        {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "acknowledged_through": 1,
            "events": [event],
        },
        format="json",
        **headers,
    )
    assert duplicate.status_code == 200, duplicate.content
    projected.refresh_from_db()
    assert projected.content == "Sure — I'll add five scenarios."


@pytest.mark.django_db
def test_an_answered_question_stops_blocking_at_once(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="conversation-answered"
    )
    conversation, command, _ = enqueue_message(
        job, content="Add a rider", client_request_id="ask"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-1",
        attempt=None,
        ttl_seconds=600,
    )
    client = APIClient()
    sent = iter(range(1, 10))

    def emit(kind, *, acknowledged_through, message_id=None, payload=None):
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"ce-answered-{uuid.uuid4()}",
            "conversation_id": str(conversation.id),
            "sequence": next(sent),
            "kind": kind,
            "message_id": message_id,
            "stage": "authoring",
            "invocation_id": "turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload or {},
        }
        event["digest"] = canonical_digest(event)
        response = client.post(
            f"{BASE}/{conversation.id}/events/",
            {
                "schema_version": "futureagi.harness-conversation-event.v1",
                "acknowledged_through": acknowledged_through,
                "events": [event],
            },
            format="json",
            **_headers(capability),
        )
        assert response.status_code == 200, response.content

    question = str(uuid.uuid4())
    emit("turn_started", acknowledged_through=1)
    emit(
        "question_requested",
        acknowledged_through=1,
        message_id=question,
        payload={"prompt": "Confirm this change", "options": ["Yes", "No"]},
    )
    conversation.refresh_from_db()
    assert serialize_conversation(conversation)["blocking_input"]["message_id"] == (
        question
    )

    enqueue_message(
        job,
        content="Yes",
        client_request_id="answer",
        kind="user_response",
        reply_to=uuid.UUID(question),
    )

    conversation.refresh_from_db()
    serialized = serialize_conversation(conversation)
    assert serialized["blocking_input"] is None
    assert serialized["state"] == "responding"
    with pytest.raises(HostedHarnessError) as second:
        enqueue_message(
            job,
            content="No",
            client_request_id="answer-again",
            kind="user_response",
            reply_to=uuid.UUID(question),
        )
    assert second.value.code == "conversation_reply_target_invalid"

    # Asked again after a restart, the answered question stays closed.
    emit(
        "question_requested",
        acknowledged_through=1,
        message_id=question,
        payload={"prompt": "Confirm this change", "options": ["Yes", "No"]},
    )
    conversation.refresh_from_db()
    assert conversation.blocking_input is None
    assert conversation.state == "responding"

    emit(
        "turn_completed",
        acknowledged_through=2,
        payload={"command_message_id": str(command.id)},
    )
    conversation.refresh_from_db()
    assert conversation.state == "warm_idle"
    assert conversation.blocking_input is None


def _asked_in_a_turn(organization, key):
    """A chat whose running turn asked a question nobody has answered."""
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    conversation, command, _ = enqueue_message(
        job, content="Add a rider", client_request_id="ask"
    )
    issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-1",
        attempt=None,
        ttl_seconds=600,
    )
    question = str(uuid.uuid4())
    _ingest(
        conversation,
        ("turn_started", {"command_message_id": str(command.id)}, None),
        ("question_requested", {"prompt": "Confirm this change"}, question),
    )
    conversation.refresh_from_db()
    assert conversation.state == "waiting_for_user"
    return job, conversation, command, question


def _ingest(conversation, *events):
    conversation.refresh_from_db()
    signed = []
    for sequence, (kind, payload, message_id) in enumerate(
        events, conversation.event_acked_through + 1
    ):
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"ce-{conversation.id}-{sequence}",
            "conversation_id": str(conversation.id),
            "sequence": sequence,
            "kind": kind,
            "message_id": message_id,
            "stage": "authoring",
            "invocation_id": "turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }
        event["digest"] = canonical_digest(event)
        signed.append(event)
    ingest_conversation_events(conversation, acknowledged_through=1, events=signed)


@pytest.mark.django_db
def test_a_question_its_turn_ended_without_closes(organization):
    from simulate.services.harness_versioning import rebuild

    job, conversation, command, question = _asked_in_a_turn(
        organization, "conversation-abandoned"
    )

    _ingest(
        conversation,
        (
            "turn_completed",
            {"command_message_id": str(command.id), "outcome": "success"},
            None,
        ),
    )

    conversation.refresh_from_db()
    assert (conversation.state, conversation.blocking_input) == ("warm_idle", None)
    assert serialize_conversation(conversation)["blocking_input"] is None
    assert rebuild._chat_idle(conversation)
    with pytest.raises(HostedHarnessError) as late:
        enqueue_message(
            job,
            content="Yes",
            client_request_id="late",
            kind="user_response",
            reply_to=uuid.UUID(question),
        )
    assert late.value.code == "conversation_question_closed"


@pytest.mark.django_db
def test_an_ignored_turn_end_keeps_the_question_open(organization):
    _job, conversation, _command, question = _asked_in_a_turn(
        organization, "conversation-ignored-end"
    )

    _ingest(
        conversation,
        (
            "turn_completed",
            {
                "command_message_id": str(uuid.uuid4()),
                "ignored": "no matching suspended question",
            },
            None,
        ),
    )

    conversation.refresh_from_db()
    assert conversation.state == "waiting_for_user"
    assert conversation.blocking_input["message_id"] == question


def _deliver(conversation, capability, sequence: int, kind: str, payload: dict) -> None:
    """One conversation event, sent as the chat process sends it."""
    event = {
        "schema_version": "futureagi.harness-conversation-event.v1",
        "event_id": f"ce-metered-{uuid.uuid4()}",
        "conversation_id": str(conversation.id),
        "sequence": sequence,
        "kind": kind,
        "message_id": None,
        "stage": "builder",
        "invocation_id": "turn-1",
        "function_call_id": None,
        "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
    event["digest"] = canonical_digest(event)
    response = APIClient().post(
        f"{BASE}/{conversation.id}/events/",
        {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "acknowledged_through": 1,
            "events": [event],
        },
        format="json",
        **_headers(capability),
    )
    assert response.status_code == 200, response.content


_TURN_USAGE = {
    "tokens_in": 1200,
    "tokens_out": 300,
    "tokens_cached": 100,
    "usd": 0.0123,
    "unpriced_turns": 0,
    "models": ["gemini-3.7-flash"],
}

requires_cloud_billing = pytest.mark.skipif(
    not has_ee("ee.cloud"), reason="requires ee/cloud billing.yaml (OSS lane)"
)


def _post_build_turn(organization, key):
    """A command and a capability for a chat sandbox of its own: no attempt covers it."""
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    conversation, command, _ = enqueue_message(
        job, content="Check it against the agent", client_request_id=f"{key}-1"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-chat",
        attempt=None,
        ttl_seconds=600,
    )
    return job, conversation, command, capability


def _turn_rows(command):
    return list(
        HostedHarnessBuilderTurnUsage.no_workspace_objects.filter(
            command_message_id=command.id
        )
    )


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
@pytest.mark.parametrize("outcome", ["success", "interrupted", "failed"])
def test_a_post_build_turn_is_billed_once_priced_as_a_build_stage(
    organization, monkeypatch, django_capture_on_commit_callbacks, outcome
):
    from ee.usage.services import emitter

    billed = []
    monkeypatch.setattr(emitter, "emit", billed.append)
    job, conversation, command, capability = _post_build_turn(
        organization, f"billed-turn-{outcome}"
    )
    ending = {
        "command_message_id": str(command.id),
        "outcome": outcome,
        "usage": {**_TURN_USAGE, "stages": "not kept"},
    }
    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(conversation, capability, 2, "turn_completed", ending)
    # A restart replays the same ending, with a later reading of the ledger.
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.bill_builder_turn(
            str(conversation.id),
            {**ending, "replayed": True, "usage": {**_TURN_USAGE, "usd": 9.0}},
        )

    expected = harness_usage._authoring_stage_record(
        {
            "stage": "builder-turn",
            "tokens_in": 1200,
            "tokens_out": 300,
            "tokens_cached": 100,
            "models": ["gemini-3.7-flash"],
        }
    )
    [turn] = _turn_rows(command)
    assert turn.job_id == job.id
    assert turn.outcome == outcome
    assert turn.usage == _TURN_USAGE
    assert turn.report["records"] == [expected]
    # The replay re-sends the one event under the same id, which the consumer drops as
    # counted: the turn is billed once.
    assert len(billed) == 2
    assert {event.event_id for event in billed} == {
        str(uuid.uuid5(uuid.UUID(str(command.id)), "authoring:builder-turn"))
    }
    event = billed[0]
    assert event.event_type == "harness_authoring"
    assert event.amount == expected["credits"] > 0
    assert event.properties["command_message_id"] == str(command.id)
    assert event.properties["turn_outcome"] == outcome
    assert event.properties["authoring_stage"] == "builder-turn"
    assert "attempt_id" not in event.properties
    job.refresh_from_db()
    assert "builder_turn_usage" not in job.payload["metadata"]
    assert harness_usage.harness_consumption(job)["ai_credits"] == pytest.approx(
        expected["credits"]
    )


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_turn_on_a_selected_run_counts_in_its_consumption(
    organization, monkeypatch, django_capture_on_commit_callbacks
):
    """A selected run is simulation-only, yet its chat turn is billed: so it is consumed."""
    from ee.usage.services import emitter

    billed = []
    monkeypatch.setattr(emitter, "emit", billed.append)
    job, conversation, command, capability = _post_build_turn(
        organization, "selected-run-turn"
    )
    payload = dict(job.payload)
    payload["metadata"] = {**(payload.get("metadata") or {}), "simulation_only": True}
    job.payload = payload
    job.save(update_fields=["payload"])
    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(
            conversation,
            capability,
            2,
            "turn_completed",
            {"command_message_id": str(command.id), "usage": _TURN_USAGE},
        )

    [event] = billed
    assert event.amount > 0
    job.refresh_from_db()
    assert harness_usage.harness_consumption(job)["ai_credits"] == pytest.approx(
        event.amount
    )


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_post_build_turn_that_cannot_be_priced_keeps_its_usage_and_bills_nothing(
    organization, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    """As a build stage: a stage must name exactly one priced model."""
    from ee.usage.services import emitter

    billed = []
    monkeypatch.setattr(emitter, "emit", billed.append)
    _job, conversation, command, capability = _post_build_turn(
        organization, "unpriceable-turn"
    )
    usage = {**_TURN_USAGE, "models": ["gemini-3.7-flash", "gemini-3.1-flash-lite"]}
    with caplog.at_level("ERROR", logger="simulate.services.harness_usage"):
        with django_capture_on_commit_callbacks(execute=True):
            _deliver(conversation, capability, 1, "turn_started", {})
            _deliver(
                conversation,
                capability,
                2,
                "turn_completed",
                {"command_message_id": str(command.id), "usage": usage},
            )

    [turn] = _turn_rows(command)
    assert turn.usage == usage
    assert turn.report is None
    assert billed == []
    assert any(str(command.id) in record.getMessage() for record in caplog.records)


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_builder_turn_billing_enqueues_durable_retry_on_transient_error(
    organization, monkeypatch, django_capture_on_commit_callbacks
):
    """A transient DB error in on_commit enqueues the Temporal retry, which bills the turn."""
    from django.db import OperationalError
    from temporalio.common import WorkflowIDConflictPolicy

    from ee.usage.services import emitter
    from simulate.tasks import hosted_harness_usage as usage_tasks

    billed = []
    monkeypatch.setattr(emitter, "emit", billed.append)
    queued = []
    monkeypatch.setattr(
        usage_tasks.bill_hosted_harness_builder_turn,
        "apply_async",
        lambda args, **options: queued.append((list(args), options)),
    )

    _job, conversation, command, capability = _post_build_turn(
        organization, "transient-billing-error"
    )
    ending = {
        "command_message_id": str(command.id),
        "outcome": "success",
        "usage": _TURN_USAGE,
    }

    def fail_get_or_create(*args, **kwargs):
        raise OperationalError("temporary connection reset")

    monkeypatch.setattr(
        HostedHarnessBuilderTurnUsage.no_workspace_objects,
        "get_or_create",
        fail_get_or_create,
    )
    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(conversation, capability, 2, "turn_completed", ending)

    assert _turn_rows(command) == []
    assert billed == []
    assert len(queued) == 1
    args, options = queued[0]
    lease = capability.lease
    # The retry carries the lease that ran the turn, so it can tell a metered turn.
    scope = f"lease:{lease.id}:{lease.fence_hash}"
    assert args == [str(conversation.id), ending, scope]
    assert options["task_id"] == f"hosted-harness-builder-turn-bill-{command.id}"
    assert options["id_conflict_policy"] == WorkflowIDConflictPolicy.USE_EXISTING

    # When the transient error clears, running the retry activity bills the turn.
    monkeypatch.undo()
    monkeypatch.setattr(emitter, "emit", billed.append)
    with django_capture_on_commit_callbacks(execute=True):
        result = usage_tasks.bill_hosted_harness_builder_turn._original_func(*args)

    assert result == {"conversation_id": str(conversation.id), "billed": True}
    assert len(_turn_rows(command)) == 1
    assert len(billed) == 1


@pytest.mark.django_db
def test_builder_turn_billing_activity_reraises_on_error(organization, monkeypatch):
    """The durable retry activity re-raises DB errors so Temporal retries them."""
    from django.db import OperationalError

    from simulate.tasks import hosted_harness_usage as usage_tasks

    _job, conversation, command, _capability = _post_build_turn(
        organization, "activity-reraise"
    )

    def fail_get_or_create(*args, **kwargs):
        raise OperationalError("still unavailable")

    monkeypatch.setattr(
        HostedHarnessBuilderTurnUsage.no_workspace_objects,
        "get_or_create",
        fail_get_or_create,
    )
    with pytest.raises(OperationalError, match="still unavailable"):
        usage_tasks.bill_hosted_harness_builder_turn._original_func(
            str(conversation.id),
            {"command_message_id": str(command.id), "usage": _TURN_USAGE},
        )


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_replayed_turn_completed_bills_unbilled_builder_turn(
    organization, monkeypatch, django_capture_on_commit_callbacks
):
    """Replaying a chat-only turn_completed event bills it if the prior on_commit failed."""
    from django.db import OperationalError

    from ee.usage.services import emitter
    from simulate.tasks import hosted_harness_usage as usage_tasks

    billed = []
    monkeypatch.setattr(emitter, "emit", billed.append)
    monkeypatch.setattr(
        usage_tasks.bill_hosted_harness_builder_turn,
        "apply_async",
        lambda args, **options: None,
    )
    _job, conversation, command, capability = _post_build_turn(
        organization, "replay-unbilled-turn"
    )
    ending = {
        "command_message_id": str(command.id),
        "outcome": "success",
        "usage": _TURN_USAGE,
    }
    event = {
        "schema_version": "futureagi.harness-conversation-event.v1",
        "event_id": f"ce-replay-{uuid.uuid4()}",
        "conversation_id": str(conversation.id),
        "sequence": 2,
        "kind": "turn_completed",
        "message_id": None,
        "stage": "builder",
        "invocation_id": "turn-1",
        "function_call_id": None,
        "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "payload": ending,
    }
    event["digest"] = canonical_digest(event)

    def post_turn_completed():
        response = APIClient().post(
            f"{BASE}/{conversation.id}/events/",
            {
                "schema_version": "futureagi.harness-conversation-event.v1",
                "acknowledged_through": 1,
                "events": [event],
            },
            format="json",
            **_headers(capability),
        )
        assert response.status_code == 200, response.content

    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})

    # First delivery persists the event, but billing fails transiently.
    original_get_or_create = (
        HostedHarnessBuilderTurnUsage.no_workspace_objects.get_or_create
    )
    monkeypatch.setattr(
        HostedHarnessBuilderTurnUsage.no_workspace_objects,
        "get_or_create",
        lambda *a, **kw: (_ for _ in ()).throw(OperationalError("db blip")),
    )
    with django_capture_on_commit_callbacks(execute=True):
        post_turn_completed()

    assert _turn_rows(command) == []
    assert billed == []

    # Replaying the exact same event_id after the DB recovers bills the turn.
    monkeypatch.setattr(
        HostedHarnessBuilderTurnUsage.no_workspace_objects,
        "get_or_create",
        original_get_or_create,
    )
    with django_capture_on_commit_callbacks(execute=True):
        post_turn_completed()

    assert len(_turn_rows(command)) == 1
    assert len(billed) == 1

    # A subsequent replay sees the recorded usage row and does not re-emit.
    with django_capture_on_commit_callbacks(execute=True):
        post_turn_completed()

    assert len(_turn_rows(command)) == 1
    assert len(billed) == 1


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
@pytest.mark.parametrize(
    "bad",
    [
        {"models": 7},
        {"models": [None, {}]},
    ],
    ids=["models not a list", "model not a string"],
)
def test_a_post_build_turn_with_a_malformed_usage_keeps_the_row_and_bills_nothing(
    organization, monkeypatch, django_capture_on_commit_callbacks, bad
):
    """The chat process sends the six fields of ``_TURN_USAGE``; any other shape bills nothing."""
    from ee.usage.services import emitter

    billed = []
    monkeypatch.setattr(emitter, "emit", billed.append)
    usage = {**_TURN_USAGE, **bad}
    _job, conversation, command, capability = _post_build_turn(
        organization, "malformed-turn"
    )
    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(
            conversation,
            capability,
            2,
            "turn_completed",
            {"command_message_id": str(command.id), "usage": usage},
        )

    [turn] = _turn_rows(command)
    assert turn.usage == usage
    assert turn.report is None
    assert billed == []
    # The shape the chat process sends is still billed.
    _job, conversation, command, capability = _post_build_turn(
        organization, "well-formed-turn"
    )
    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(
            conversation,
            capability,
            2,
            "turn_completed",
            {"command_message_id": str(command.id), "usage": _TURN_USAGE},
        )
    assert len(billed) == 1


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_command_from_another_conversation_is_not_billed(
    organization, monkeypatch, django_capture_on_commit_callbacks
):
    """A chat sandbox's capability must not bill a turn against someone else's command."""
    from ee.usage.services import emitter

    billed = []
    monkeypatch.setattr(emitter, "emit", billed.append)
    _job, conversation, _command, capability = _post_build_turn(organization, "mine")
    _other_job, _other_conversation, other_command, _ = _post_build_turn(
        organization, "theirs"
    )
    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(
            conversation,
            capability,
            2,
            "turn_completed",
            {"command_message_id": str(other_command.id), "usage": _TURN_USAGE},
        )

    assert _turn_rows(other_command) == []
    assert billed == []


@pytest.mark.django_db
def test_an_oss_post_build_turn_keeps_its_usage_unpriced(
    organization, monkeypatch, django_capture_on_commit_callbacks
):
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)
    job, conversation, command, capability = _post_build_turn(organization, "oss-turn")
    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(
            conversation,
            capability,
            2,
            "turn_completed",
            {"command_message_id": str(command.id), "usage": _TURN_USAGE},
        )

    [turn] = _turn_rows(command)
    assert turn.usage == _TURN_USAGE
    assert turn.report is None
    job.refresh_from_db()
    assert "builder_turn_usage" not in job.payload["metadata"]


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["no usage", "attempt sandbox", "rebuild turn"])
def test_a_turn_is_not_billed_without_usage_inside_an_attempt_or_for_a_rebuild(
    organization, django_capture_on_commit_callbacks, case
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=f"unbilled-{case}"
    )
    conversation, command, _ = enqueue_message(
        job, content="Add a rider", client_request_id="ask"
    )
    attempt = None
    if case == "attempt sandbox":
        # Its spend is in that attempt's ledger, which bills the build.
        attempt = register_attempt(
            job.id, endpoint_base_url="https://platform.example", provider_ref="sb-1"
        ).attempt
    if case == "rebuild turn":
        # A rebuild's turn is metered on its nudge.
        nudge = HarnessNudge.no_workspace_objects.create(
            job=job,
            organization=job.organization,
            workspace=job.workspace,
            target="suite",
            state="pending",
            command_message=command,
        )
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(payload={**command.payload, "nudge_id": str(nudge.id)})
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sb-1",
        attempt=attempt,
        ttl_seconds=600,
    )
    completed = {"command_message_id": str(command.id)}
    if case != "no usage":
        completed["usage"] = _TURN_USAGE

    with django_capture_on_commit_callbacks(execute=True):
        _deliver(conversation, capability, 1, "turn_started", {})
        _deliver(conversation, capability, 2, "turn_completed", completed)

    assert _turn_rows(command) == []


@pytest.mark.django_db
def test_conversation_agent_can_request_active_run_adjustment(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="conversation-agent-adjustment",
    )
    capability = issue_conversation_capability(
        job.conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-adjustment",
        attempt=None,
        ttl_seconds=600,
    )

    def adjust(_self, active_job, request):
        payload = dict(active_job.payload)
        metadata = dict(payload.get("metadata") or {})
        metadata["adjustments"] = [
            {
                "adjustment_id": str(uuid.uuid4()),
                "client_request_id": request["client_request_id"],
                "instruction": request["instruction"],
                "status": "pending",
            }
        ]
        payload["metadata"] = metadata
        active_job.payload = payload
        active_job.save(update_fields=["payload", "updated_at"])
        return active_job

    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    monkeypatch.setattr(HostedHarnessGateway, "adjust", adjust)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.get_sandbox_provider",
        lambda: SimpleNamespace(name="test-provider"),
    )
    response = APIClient().post(
        f"{BASE}/{job.conversation.id}/adjust/",
        {
            "instruction": "Add a failed payment scenario",
            "client_request_id": "agent-adjustment-1",
        },
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 200, response.content
    assert response.json()["instruction"] == "Add a failed payment scenario"
    assert response.json()["status"] == "pending"


@pytest.mark.django_db
def test_claude_session_store_round_trips_and_deduplicates_entries(organization):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="conversation-session-store",
    )
    capability = issue_conversation_capability(
        job.conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-session-store",
        attempt=None,
        ttl_seconds=600,
    )
    client = APIClient()
    headers = _headers(capability)
    endpoint = f"{BASE}/{job.conversation.id}/session-store"
    key = {
        "project_key": "futureagi-conversation",
        "session_id": "claude-session-1",
        "subpath": "",
    }
    first = {"type": "user", "uuid": "entry-1", "message": "hello"}
    second = {"type": "assistant", "uuid": "entry-2", "message": "hi"}

    appended = client.post(
        f"{endpoint}/append/",
        {**key, "entries": [first, second]},
        format="json",
        **headers,
    )
    assert appended.status_code == 200, appended.content
    assert appended.json() == {"appended": 2}

    replayed = client.post(
        f"{endpoint}/append/",
        {**key, "entries": [first]},
        format="json",
        **headers,
    )
    assert replayed.status_code == 200, replayed.content
    assert replayed.json() == {"appended": 0}

    child = client.post(
        f"{endpoint}/append/",
        {
            **key,
            "subpath": "subagents/reviewer",
            "entries": [{"type": "user", "uuid": "entry-3"}],
        },
        format="json",
        **headers,
    )
    assert child.status_code == 200, child.content

    loaded = client.get(endpoint + "/", key, **headers)
    assert loaded.status_code == 200, loaded.content
    assert loaded.json() == {
        "entries": [first, second],
        "subkeys": ["subagents/reviewer"],
    }


@pytest.mark.django_db
def test_conversation_runtime_lease_starts_once_and_reuses_warm_sandbox(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="conversation-runtime-lease",
    )
    job.state = HostedHarnessJob.State.FAILED
    job.current_stage = "failed"
    job.save(update_fields=["state", "current_stage", "updated_at"])
    conversation = job.conversation
    uploads = {}
    commands = []
    exports = []
    preparation_commands = []
    process_checks = []

    class Files:
        def upload_file(self, body, path):
            uploads[path] = body

        def download_file(self, path, timeout):
            process_checks.append(("download", path, timeout))
            return b"chat-command"

    class Process:
        def exec(self, command, timeout):
            del timeout
            preparation_commands.append(command)
            return SimpleNamespace(exit_code=0, result="")

        def create_session(self, name):
            assert name == "alk-chat"

        def execute_session_command(self, name, request):
            assert name == "alk-chat"
            commands.append(request.command)
            exports.append(request.env)
            return SimpleNamespace(cmd_id="chat-command")

        def get_session_command(self, name, command_id, request_timeout):
            process_checks.append(("command", name, command_id, request_timeout))
            return SimpleNamespace(exit_code=None)

    sandbox = SimpleNamespace(id="sandbox-chat-1", fs=Files(), process=Process())

    class Client:
        name = "e2b"
        runtime_name = "alk-hosted-production:build-1"
        runtime_digest = "build-1"
        create_timeout_seconds = 300
        max_egress_domains = None

        def __init__(self):
            self.created = 0
            self.renewed = []
            self.deleted = []

        def create(self, _params, timeout):
            del timeout
            self.created += 1
            return sandbox

        def get(self, provider_ref, request_timeout):
            del request_timeout
            assert provider_ref == sandbox.id
            return sandbox

        def renew_ttl(self, target, ttl_seconds):
            self.renewed.append((target.id, ttl_seconds))

        def delete(self, target, *_args, **_kwargs):
            self.deleted.append(target.id)
            return True

    from simulate.services import hosted_harness_gateway as gateway_module

    monkeypatch.setattr(
        gateway_module,
        "load_workspace_archive",
        lambda _conversation: None,
    )
    monkeypatch.setattr(
        gateway_module,
        "_authoring_archive_for",
        lambda _job: None,
    )
    monkeypatch.setattr(
        gateway_module.HostedSourceAcquirer,
        "acquire",
        lambda _self, _job: (b"source", None),
    )
    monkeypatch.setattr(
        gateway_module,
        "_platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    monkeypatch.setattr(
        gateway_module,
        "_resolved_egress_domains",
        lambda *_args, **_kwargs: {f"host-{index}.example" for index in range(25)},
    )

    gateway = object.__new__(gateway_module.HostedHarnessGateway)
    gateway.client = Client()

    lease = gateway.ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example",
    )
    assert lease.provider_ref == sandbox.id
    # Starting until the process polls once, so a slow cold boot is not restarted as dead.
    assert lease.state == "starting"
    type(lease).no_workspace_objects.filter(id=lease.id).update(state="active")
    assert lease.control_only is True
    assert gateway.client.created == 1
    assert "fi.alk.harness.hosted_chat_entrypoint" in commands[0]
    assert exports[0]["ALK_HARNESS_MODEL"] == "gemini-3.7-flash"
    # The chat keeps its spend ledger outside the workspace its checkpoints carry.
    assert exports[0]["ALK_SPEND_JOURNAL"] == "/work/builder-cost.json"
    assert "tar -xzf /work/source.tar.gz -C /work" in preparation_commands[0]
    assert (
        "tar -xzf /work/conversation.tar.gz -C /work/authoring"
        in preparation_commands[0]
    )
    assert "/run/futureagi/conversation.json" in uploads
    capability_document = json.loads(uploads["/run/futureagi/conversation.json"])
    assert capability_document["turn_context"]["capabilities"]["control_only"] is True
    assert (
        b"request_user_input: true" in uploads["/run/futureagi/chat-capabilities.yaml"]
    )
    with tarfile.open(
        fileobj=io.BytesIO(uploads["/work/conversation.tar.gz"]),
        mode="r:gz",
    ) as archive:
        assert archive.getnames() == []

    first_deadline = lease.expires_at
    reused = gateway.ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example",
    )
    assert reused.id == lease.id
    assert gateway.client.created == 1
    assert gateway.client.deleted == []
    # Liveness is the process's own polling, not a provider probe; a message renews idle time.
    assert process_checks == []
    assert gateway.client.renewed == [(sandbox.id, 1800)]
    reused.refresh_from_db()
    assert reused.expires_at >= first_deadline

    type(reused).no_workspace_objects.filter(id=reused.id).update(
        heartbeat_at=reused.heartbeat_at - timedelta(minutes=5)
    )
    restarted = gateway.ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example",
    )
    assert restarted.state == "starting"
    assert gateway.client.created == 2
    # The dead process's own sandbox is reclaimed rather than left running to its deadline.
    assert gateway.client.deleted == [sandbox.id]


def _chat_checkpoint(names, *, one_liner):
    """A chat workspace as the runtime packs it: the suite plus the chat's own private state."""
    from simulate.tests.test_harness_amend_archive import _key

    documents = [
        {
            "name": name,
            "scenario_key": _key(name),
            "instruction": f"call about {name}",
            "tests": "t",
            "persona": {"name": name.title(), "role": "customer"},
        }
        for name in names
    ]
    entries = {
        "contract.json": json.dumps({"one_liner": one_liner}).encode(),
        "scenarios.json": json.dumps(documents).encode(),
        "cost.json": b"{}",
        ".futureagi-conversation.json": b"{}",
        ".claude/sessions/1.key": b"private",
    }
    for document in documents:
        folder = f"scenarios/{document['name']}"
        entries[f"{folder}/scenario.json"] = json.dumps(document).encode()
        entries[f"{folder}/ready.py"] = b"def ready(world):\n    return True\n"
    out = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as archive,
    ):
        for path, data in entries.items():
            member = tarfile.TarInfo(path)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return out.getvalue()


def test_chat_checkpoints_a_second_apart_have_the_same_digest(monkeypatch):
    from simulate.services.hosted_harness_gateway import with_authoring_basis
    from simulate.tests.test_harness_amend_archive import NAMES

    def checkpoint():
        body = _chat_checkpoint(NAMES, one_liner="same")
        return body, with_authoring_basis(body, "r1")

    monkeypatch.setattr("time.time", lambda: 1_000_000.0)
    first = checkpoint()
    monkeypatch.setattr("time.time", lambda: 1_000_001.0)
    second = checkpoint()

    assert [hashlib.sha256(body).digest() for body in first] == [
        hashlib.sha256(body).digest() for body in second
    ]


def _commit_checkpoint(client, conversation, headers, body):
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    response = client.generic(
        "PUT",
        f"{BASE}/{conversation.id}/workspace/",
        body,
        content_type="application/gzip",
        HTTP_X_WORKSPACE_DIGEST=digest,
        HTTP_X_WORKSPACE_SIZE=str(len(body)),
        **headers,
    )
    assert response.status_code == 200, response.content
    return {"digest": digest, "size": len(body)}


def _send_events(client, conversation, headers, *events):
    signed = []
    for sequence, kind, payload in events:
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"ce-{conversation.id}-{sequence}",
            "conversation_id": str(conversation.id),
            "sequence": sequence,
            "kind": kind,
            "message_id": None,
            "stage": "scenarios",
            "invocation_id": "turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }
        event["digest"] = canonical_digest(event)
        signed.append(event)
    response = client.post(
        f"{BASE}/{conversation.id}/events/",
        {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "acknowledged_through": 1,
            "events": signed,
        },
        format="json",
        **headers,
    )
    assert response.status_code == 200, response.content


class _Stored(io.BytesIO):
    def release_conn(self):
        pass


class _Storage:
    """Object storage kept in memory; the suite has no reachable bucket."""

    def __init__(self):
        self.objects = {}

    def bucket_exists(self, _bucket):
        return False

    def make_bucket(self, _bucket):
        pass

    def set_bucket_policy(self, _bucket, _policy):
        pass

    def put_object(
        self, bucket_name, object_name, data, length, content_type=None, metadata=None
    ):
        self.objects[object_name] = data.read(length)

    def get_object(self, _bucket, object_name):
        return _Stored(self.objects[object_name])


@pytest.fixture
def storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _Storage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


def _archive_paths(body):
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        return {
            member.name.removeprefix("./")
            for member in archive.getmembers()
            if member.isfile()
        }


def _prime_environment_archive(environment, storage, body):
    key = environment.payload["metadata"]["authoring_object_key"]
    storage.objects[key] = body


def _put_conversation_checkpoint(conversation, storage, body):
    from simulate.services.hosted_harness_conversation import _workspace_object_key

    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    key = _workspace_object_key(conversation, digest)
    storage.objects[key] = body
    return key, digest


@pytest.mark.django_db
def test_completed_chat_turn_publishes_its_checkpoint_to_the_environment(
    user, workspace, storage, monkeypatch, django_capture_on_commit_callbacks
):
    from simulate.models import HostedHarnessScenario
    from simulate.tasks import hosted_harness_conversation as tasks
    from simulate.tests.test_harness_amend_archive import (
        NAMES,
        _key,
        _run_environment,
    )

    promote = tasks.promote_hosted_harness_conversation_checkpoint
    monkeypatch.setattr(
        promote, "apply_async", lambda args, **_: promote._original_func(*args)
    )
    environment = _run_environment(user, workspace, "chat-publish")
    original = _chat_checkpoint(NAMES[:2], one_liner="original")
    _prime_environment_archive(environment, storage, original)
    old_key = environment.payload["metadata"]["authoring_object_key"]
    conversation, command, _ = enqueue_message(
        environment, content="Add a PIN scenario", client_request_id="add-pin"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-chat",
        attempt=None,
        ttl_seconds=600,
    )
    client, headers = APIClient(), _headers(capability)

    # A checkpoint taken mid-turn is the chat's scratch state, not a finished suite.
    halfway = _commit_checkpoint(
        client, conversation, headers, _chat_checkpoint(NAMES, one_liner="halfway")
    )
    with django_capture_on_commit_callbacks(execute=True):
        _send_events(
            client, conversation, headers, (1, "checkpoint_committed", halfway)
        )
    environment.refresh_from_db()
    assert environment.scenario_count == 2

    final = _commit_checkpoint(
        client, conversation, headers, _chat_checkpoint(NAMES, one_liner="finished")
    )
    with django_capture_on_commit_callbacks(execute=True):
        _send_events(
            client,
            conversation,
            headers,
            (2, "checkpoint_committed", final),
            (
                3,
                "turn_completed",
                {"command_message_id": str(command.id), "outcome": "success"},
            ),
        )

    environment.refresh_from_db()
    assert environment.scenario_count == 3
    assert environment.payload["scenario_count"] == 3
    rows = {
        row.scenario_key: row
        for row in HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    }
    assert set(rows) == {_key(name) for name in NAMES}
    added = rows[_key(NAMES[2])]
    assert added.scenario_id is not None and added.dataset_row_id is not None
    outputs = {one["kind"]: one["data"] for one in environment.stage_outputs}
    assert [one["name"] for one in outputs["scenarios"]] == list(NAMES)
    assert outputs["contract"]["one_liner"] == "finished"
    new_key = environment.payload["metadata"]["authoring_object_key"]
    assert storage.objects[old_key] == original
    assert new_key == (
        f"harness-authoring/{environment.organization_id}/{environment.id}/"
        f"{hashlib.sha256(storage.objects[new_key]).hexdigest()}.tar.gz"
    )
    promoted = _archive_paths(storage.objects[new_key])
    assert f"scenarios/{NAMES[2]}/ready.py" in promoted
    assert not [
        path for path in promoted if path.startswith(".") or path == "cost.json"
    ]

    run, created = create_selected_harness_run(
        environment,
        scenario_keys=[_key(NAMES[2])],
        trials=2,
        idempotency_key="after-chat",
    )
    assert created
    assert [
        (entry["scenario_key"], entry["trial_index"])
        for entry in execution_manifest_for_job(run)
    ] == [(_key(NAMES[2]), 1), (_key(NAMES[2]), 2)]

    # A redelivered promotion neither registers the new scenario twice nor rebinds it.
    promote._original_func(str(conversation.id), 3)
    assert HostedHarnessScenario.all_objects.filter(job=environment).count() == 3
    added_again = HostedHarnessScenario.no_workspace_objects.get(id=added.id)
    assert added_again.dataset_row_id == added.dataset_row_id


@pytest.mark.django_db
def test_chat_run_tool_publishes_the_checkpoint_before_the_run_starts(
    user, workspace, storage, monkeypatch
):
    from simulate.models import HostedHarnessScenario
    from simulate.services.harness_provider import HostedHarnessProvider
    from simulate.tests.test_harness_amend_archive import (
        NAMES,
        _key,
        _run_environment,
    )

    environment = _run_environment(user, workspace, "chat-run-tool")
    _prime_environment_archive(
        environment, storage, _chat_checkpoint(NAMES[:2], one_liner="original")
    )
    conversation, _command, _ = enqueue_message(
        environment, content="Run it", client_request_id="run-tool"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-run-tool",
        attempt=None,
        ttl_seconds=600,
    )
    client, headers = APIClient(), _headers(capability)
    _commit_checkpoint(
        client, conversation, headers, _chat_checkpoint(NAMES, one_liner="run me")
    )
    captured = {}

    def rerun_saved(_self, job_id, *, organization, workspace, environment_values):
        del organization, workspace, environment_values
        rerun_job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
        captured["scenario_count"] = rerun_job.scenario_count
        captured["runnable"] = sorted(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=rerun_job, scenario__isnull=False
            ).values_list("scenario_key", flat=True)
        )
        return {}

    monkeypatch.setattr(HostedHarnessProvider, "rerun_saved", rerun_saved)
    response = client.post(
        f"{BASE}/{conversation.id}/rerun/", {}, format="json", **headers
    )

    assert response.status_code == 202, response.content
    assert captured == {
        "scenario_count": 3,
        "runnable": sorted(_key(name) for name in NAMES),
    }


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_chat_rerun_at_the_plan_limit_is_refused_before_anything_runs(
    user, workspace, monkeypatch
):
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering
    from simulate.services.harness_provider import HostedHarnessProvider
    from simulate.tests.test_harness_amend_archive import _run_environment
    from simulate.views import hosted_harness_conversation as conversation_views

    environment = _run_environment(user, workspace, "chat-rerun-limit")
    conversation, _command, _ = enqueue_message(
        environment, content="Run it", client_request_id="rerun-limit"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-rerun-limit",
        attempt=None,
        ttl_seconds=600,
    )
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        metering,
        "check_usage",
        lambda *args, **kwargs: CheckResult(
            allowed=False,
            error_code="FREE_TIER_LIMIT",
            dimension="voice_sim_minutes",
            reason="Free plan limit reached",
        ),
    )
    reruns, promotions = [], []
    monkeypatch.setattr(
        HostedHarnessProvider,
        "rerun_saved",
        lambda *args, **kwargs: reruns.append(args) or {},
    )
    monkeypatch.setattr(
        conversation_views, "promote_latest_checkpoint", promotions.append
    )

    response = APIClient().post(
        f"{BASE}/{conversation.id}/rerun/",
        {},
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 402, response.content
    assert response.json()["error_code"] == "FREE_TIER_LIMIT"
    assert reruns == []
    assert promotions == []


@pytest.mark.django_db
def test_ui_scenario_edit_refreshes_the_saved_chat_workspace(user, workspace, storage):
    from simulate.services.hosted_harness_gateway import (
        rewrite_authoring_scenarios,
        rewrite_conversation_scenarios,
    )
    from simulate.tests.test_harness_amend_archive import (
        NAMES,
        _key,
        _run_environment,
    )

    environment = _run_environment(user, workspace, "chat-ui-reconcile")
    original = _chat_checkpoint(NAMES[:2], one_liner="original")
    _prime_environment_archive(environment, storage, original)
    conversation = environment.conversation
    old_key, old_digest = _put_conversation_checkpoint(conversation, storage, original)
    conversation.latest_workspace_object_key = old_key
    conversation.latest_workspace_digest = old_digest
    conversation.latest_scenario_count = 2
    conversation.save(
        update_fields=[
            "latest_workspace_object_key",
            "latest_workspace_digest",
            "latest_scenario_count",
            "updated_at",
        ]
    )
    suite = [
        {
            "name": name,
            "scenario_key": _key(name),
            "instruction": f"call about {name}",
            "tests": "edited in the UI" if name == NAMES[0] else "t",
            "persona": {"name": name.title(), "role": "customer"},
        }
        for name in NAMES[:2]
    ]

    rewrite_authoring_scenarios(environment, suite)
    assert rewrite_conversation_scenarios(environment, suite) == 1

    conversation.refresh_from_db()
    assert conversation.latest_workspace_object_key != old_key
    body = storage.objects[conversation.latest_workspace_object_key]
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        scenarios = json.loads(archive.extractfile("scenarios.json").read())
    assert scenarios[0]["tests"] == "edited in the UI"


@pytest.mark.django_db
def test_intervening_environment_edit_fences_a_stale_chat_checkpoint(
    user, workspace, storage
):
    from simulate.services.hosted_harness_conversation import (
        promote_conversation_checkpoint,
    )
    from simulate.services.hosted_harness_gateway import store_authoring_archive
    from simulate.tests.test_harness_amend_archive import NAMES, _run_environment

    environment = _run_environment(user, workspace, "chat-stale-fence")
    original = _chat_checkpoint(NAMES[:2], one_liner="original")
    _prime_environment_archive(environment, storage, original)
    conversation, command, _ = enqueue_message(
        environment, content="Explain the suite", client_request_id="read-only"
    )
    expected_revision = command.payload["_environment_revision"]
    key, digest = _put_conversation_checkpoint(conversation, storage, original)

    # This represents a UI edit committed after the chat command was queued.
    edited = _chat_checkpoint(NAMES[:2], one_liner="edited in the UI")
    edited_key = store_authoring_archive(environment, edited, advance_lifecycle=False)

    with pytest.raises(HostedHarnessError) as error:
        promote_conversation_checkpoint(
            conversation,
            object_key=key,
            digest=digest,
            sequence=5,
            expected_revision=expected_revision,
        )

    assert error.value.code == "conversation_checkpoint_stale"
    environment.refresh_from_db()
    assert environment.payload["metadata"]["authoring_object_key"] == edited_key


@pytest.mark.django_db
def test_stale_workspace_basis_is_rejected_even_for_a_later_message(
    user, workspace, storage
):
    from simulate.services.hosted_harness_conversation import (
        promote_conversation_checkpoint,
    )
    from simulate.services.hosted_harness_gateway import (
        authoring_basis,
        store_authoring_archive,
        with_authoring_basis,
    )
    from simulate.tests.test_harness_amend_archive import NAMES, _run_environment

    environment = _run_environment(user, workspace, "chat-stale-basis")
    original = _chat_checkpoint(NAMES[:2], one_liner="original")
    original_key = store_authoring_archive(
        environment, original, advance_lifecycle=False
    )
    original_revision = environment.payload["metadata"]["authoring_revision"]
    conversation = environment.conversation
    stale_workspace = with_authoring_basis(original, original_revision)
    key, digest = _put_conversation_checkpoint(conversation, storage, stale_workspace)
    conversation.latest_workspace_object_key = key
    conversation.latest_workspace_digest = digest
    conversation.save(
        update_fields=[
            "latest_workspace_object_key",
            "latest_workspace_digest",
            "updated_at",
        ]
    )

    edited = _chat_checkpoint(NAMES[:2], one_liner="edited in the UI")
    edited_key = store_authoring_archive(environment, edited, advance_lifecycle=False)
    assert edited_key != original_key
    # Simulates a failed workspace reconciliation: the message starts after the edit,
    # but the chat runtime still owns the old workspace.
    _conversation, command, _ = enqueue_message(
        environment, content="Explain the suite", client_request_id="after-edit"
    )
    assert command.payload["_environment_revision"] != original_revision

    with pytest.raises(HostedHarnessError) as error:
        promote_conversation_checkpoint(
            conversation,
            object_key=key,
            digest=digest,
            sequence=9,
            expected_revision=command.payload["_environment_revision"],
        )

    assert error.value.code == "conversation_checkpoint_stale"
    environment.refresh_from_db()
    conversation.refresh_from_db()
    assert environment.payload["metadata"]["authoring_object_key"] == edited_key
    assert conversation.latest_workspace_object_key != key
    rebased = storage.objects[conversation.latest_workspace_object_key]
    assert (
        authoring_basis(rebased)
        == environment.payload["metadata"]["authoring_revision"]
    )


@pytest.mark.django_db
def test_each_conversation_has_its_own_checkpoint_sequence_clock(
    user, workspace, storage
):
    from simulate.models import HostedHarnessScenario
    from simulate.services.hosted_harness_conversation import (
        promote_conversation_checkpoint,
    )
    from simulate.services.hosted_harness_gateway import with_authoring_basis
    from simulate.tests.test_harness_amend_archive import (
        NAMES,
        _key,
        _run_environment,
    )

    environment = _run_environment(user, workspace, "chat-independent-clocks")
    original = _chat_checkpoint(NAMES[:2], one_liner="original")
    _prime_environment_archive(environment, storage, original)
    first_conversation, first_command, _ = enqueue_message(
        environment, content="Add one", client_request_id="first-conversation"
    )
    first = with_authoring_basis(
        _chat_checkpoint(NAMES, one_liner="first"),
        first_command.payload["_environment_revision"],
    )
    first_key, first_digest = _put_conversation_checkpoint(
        first_conversation, storage, first
    )
    promote_conversation_checkpoint(
        first_conversation,
        object_key=first_key,
        digest=first_digest,
        sequence=100,
        expected_revision=first_command.payload["_environment_revision"],
    )

    child, _ = create_selected_harness_run(
        environment,
        scenario_keys=[_key(NAMES[0])],
        trials=1,
        idempotency_key="child-conversation",
    )
    child_conversation, child_command, _ = enqueue_message(
        child, content="Add another", client_request_id="second-conversation"
    )
    late_name = "late_child_scenario"
    second = with_authoring_basis(
        _chat_checkpoint((*NAMES, late_name), one_liner="second"),
        child_command.payload["_environment_revision"],
    )
    second_key, second_digest = _put_conversation_checkpoint(
        child_conversation, storage, second
    )
    promote_conversation_checkpoint(
        child_conversation,
        object_key=second_key,
        digest=second_digest,
        sequence=5,
        expected_revision=child_command.payload["_environment_revision"],
    )

    environment.refresh_from_db()
    assert environment.scenario_count == 4
    assert environment.payload["scenario_count"] == 4
    assert HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key=_key(late_name)
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["starting", "degraded"])
def test_recovery_abandons_old_commands_without_redelivering_on_resend(
    organization, state
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="abandon")
    conversation, original, _ = enqueue_message(
        job, content="Add a scenario", client_request_id="original"
    )
    conversation.state = state
    conversation.save()
    original.created_at = timezone.now() - timedelta(minutes=16)
    original.save(update_fields=["created_at"])
    scheduled = []
    counts = recover_stalled_conversations(scheduled.append)
    original.refresh_from_db()
    assert original.state == "failed"
    assert counts["abandoned"] == 1
    assert scheduled == []
    conversation, retry, _ = enqueue_message(
        job, content="Add a scenario", client_request_id="retry"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="replacement",
        attempt=None,
        ttl_seconds=600,
    )
    response = APIClient().get(
        f"{BASE}/{conversation.id}/commands/?after=0", **_headers(capability)
    )
    assert [row["message_id"] for row in response.json()["commands"]] == [str(retry.id)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("quiet", "lease_left", "lost"),
    [
        # The sandbox's callback tunnel died: its lease still holds, nothing arrives.
        (timedelta(minutes=16), timedelta(hours=1), "platform_unreachable"),
        # Its lease ran out and every callback gets "conversation lease has expired".
        (timedelta(minutes=16), -timedelta(minutes=1), "conversation_lease_lost"),
        # A short silence is still restarted, as before.
        (timedelta(minutes=5), timedelta(hours=1), None),
    ],
)
def test_recovery_fails_a_build_that_stopped_reaching_the_platform(
    organization, settings, quiet, lease_left, lost
):
    from django.utils import timezone

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import (
        ensure_conversation,
        recover_stalled_conversations,
    )

    settings.ALK_HOSTED_BUILDER_SESSION = True
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=f"lost-{lost}")
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sb-1"
    ).attempt
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        current_stage="generating_scenarios"
    )
    conversation = ensure_conversation(job)
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sb-1",
        attempt=attempt,
        ttl_seconds=3600,
    )
    now = timezone.now()
    # Restarts keep giving it fresh STARTING leases; the guest's own contact is what counts.
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(
        state="starting",
        heartbeat_at=now - timedelta(minutes=20),
        expires_at=now + lease_left,
    )
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        last_activity_at=now - quiet, updated_at=now - timedelta(minutes=5)
    )
    scheduled = []

    counts = recover_stalled_conversations(scheduled.append)

    attempt.refresh_from_db()
    if lost is None:
        assert scheduled == [str(conversation.id)]
        assert attempt.terminal_failure is None
        return
    assert scheduled == []
    assert counts["lost"] == 1
    assert attempt.terminal_stage == "failed"
    assert attempt.terminal_failure["code"] == lost
    assert attempt.terminal_failure["stage"] == "generating_scenarios"
    assert attempt.terminal_failure["details"] == {"set_by": "platform"}
    # The next sweep neither fails it again nor restarts it while its poll deletes the sandbox.
    assert recover_stalled_conversations(scheduled.append)["restarted"] == 0
    assert scheduled == []


def _started_turn(organization, key, *, queued_ago, polled_ago):
    """A chat turn running on its command, whose sandbox last polled ``polled_ago``."""
    from django.utils import timezone

    from simulate.models import HostedHarnessConversationLease

    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])
    conversation, command, _ = enqueue_message(
        job, content="Add 30 more scenarios", client_request_id=key
    )
    # What the turn_started event leaves behind.
    command.created_at = timezone.now() - queued_ago
    command.state = HostedHarnessConversationMessage.State.DELIVERED
    command.save(update_fields=["created_at", "state"])
    conversation.state = "responding"
    conversation.active_invocation_id = "turn-1"
    conversation.save()
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox",
        attempt=None,
        ttl_seconds=1800,
    )
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(state="active", heartbeat_at=timezone.now() - polled_ago)
    return conversation, command


@pytest.mark.django_db
def test_recovery_restarts_a_long_turn_that_just_went_quiet(organization):
    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    # Worked for 14 minutes, then stopped polling: past the stale mark, not the give-up.
    conversation, command = _started_turn(
        organization,
        "long-turn",
        queued_ago=timedelta(minutes=16),
        polled_ago=timedelta(minutes=2),
    )
    scheduled = []
    counts = recover_stalled_conversations(scheduled.append)

    command.refresh_from_db()
    assert counts["abandoned"] == 0
    assert command.state == HostedHarnessConversationMessage.State.DELIVERED
    assert scheduled == [str(conversation.id)]


@pytest.mark.django_db
def test_recovery_gives_up_a_turn_whose_restarts_keep_stopping(organization):
    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    # Each restart polled once and stopped: recent polls, but an hour since the command.
    conversation, command = _started_turn(
        organization,
        "restart-loop",
        queued_ago=timedelta(minutes=61),
        polled_ago=timedelta(minutes=2),
    )
    scheduled = []
    counts = recover_stalled_conversations(scheduled.append)

    command.refresh_from_db()
    assert counts["abandoned"] == 1
    assert command.state == HostedHarnessConversationMessage.State.FAILED
    assert scheduled == []


@pytest.mark.django_db
@pytest.mark.parametrize("started", [True, False])
def test_give_up_reply_says_whether_the_turn_started(organization, started):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    if started:
        conversation, command = _started_turn(
            organization,
            "gave-up-started",
            queued_ago=timedelta(minutes=40),
            polled_ago=timedelta(minutes=16),
        )
    else:
        job, _ = create_hosted_job(
            organization, _payload(), idempotency_key="gave-up-cold"
        )
        conversation, command, _ = enqueue_message(
            job, content="Add 30 more scenarios", client_request_id="gave-up-cold"
        )
        command.created_at = timezone.now() - timedelta(minutes=16)
        command.save(update_fields=["created_at"])

    counts = recover_stalled_conversations(lambda _conversation_id: None)

    assert counts["abandoned"] == 1
    reply = conversation.messages.filter(role="assistant").latest("sequence")
    if started:
        assert "stopped responding" in reply.content
        assert "could not start" not in reply.content
        assert "not delivered" not in reply.content
    else:
        assert reply.content.startswith("The environment chat could not start")


def _lease_of(conversation):
    return HostedHarnessConversationLease.no_workspace_objects.get(
        conversation=conversation
    )


def _stale_turn(organization, key, **lease_fields):
    conversation, command = _started_turn(
        organization,
        key,
        queued_ago=timedelta(minutes=40),
        polled_ago=timedelta(minutes=16),
    )
    HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=conversation
    ).update(**lease_fields)
    return conversation, command


@pytest.mark.django_db
def test_stop_chat_sandboxes_after_commit_breaks_on_first_failure_and_retains_remaining(
    storage, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    from simulate.services import chat_sandbox_cleanup
    from simulate.services.hosted_harness_conversation import (
        stop_chat_sandboxes_after_commit,
    )
    from simulate.tasks import harness_nudges

    dispatched: list[tuple[str, str]] = []
    retained: list[tuple[str, str]] = []

    def _fail_dispatch(conversation_id, provider_ref):
        dispatched.append((conversation_id, provider_ref))
        raise TimeoutError("temporal unavailable")

    real_retain = chat_sandbox_cleanup.retain_pending_sandbox_stop

    def _record_retain(conversation_id, provider_ref):
        retained.append((str(conversation_id), provider_ref))
        return real_retain(conversation_id, provider_ref)

    monkeypatch.setattr(harness_nudges, "schedule_sandbox_stop", _fail_dispatch)
    monkeypatch.setattr(
        chat_sandbox_cleanup, "retain_pending_sandbox_stop", _record_retain
    )

    batch = [
        ("conv-1", "sbx-1"),
        ("conv-2", "sbx-2"),
        ("conv-3", "sbx-3"),
    ]
    with django_capture_on_commit_callbacks(execute=True):
        stop_chat_sandboxes_after_commit(batch)

    assert dispatched == [("conv-1", "sbx-1")]
    assert retained == batch
    failures = [r for r in caplog.records if "stop_chat_sandboxes_failed" in r.message]
    assert len(failures) == 1
    assert "skipped=2" in failures[0].message
    assert (
        len([k for k in storage.objects if k.startswith(chat_sandbox_cleanup._PREFIX)])
        == 3
    )

    # Even if storage also fails while retaining markers, the hook never re-raises or re-dispatches.
    dispatched.clear()
    monkeypatch.setattr(
        chat_sandbox_cleanup, "retain_pending_sandbox_stop", real_retain
    )
    monkeypatch.setattr(
        storage,
        "put_object",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("storage down")),
    )
    with django_capture_on_commit_callbacks(execute=True):
        stop_chat_sandboxes_after_commit([("conv-4", "sbx-4"), ("conv-5", "sbx-5")])

    assert dispatched == [("conv-4", "sbx-4")]


@pytest.mark.django_db
def test_abandon_stops_the_sandbox_after_commit(
    organization, stops, django_capture_on_commit_callbacks
):
    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    conversation, command = _stale_turn(organization, "abandon-stop")
    lease = _lease_of(conversation)

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        assert _abandon_outstanding(conversation.id) == 1

    command.refresh_from_db()
    lease.refresh_from_db()
    assert command.state == HostedHarnessConversationMessage.State.FAILED
    assert lease.state == "expired"
    assert stops == []
    publishes, stop_callbacks = _split_commit_callbacks(callbacks)
    assert len(publishes) == 1
    assert len(stop_callbacks) == 1
    stop_callbacks[0]()
    assert stops == [(str(conversation.id), "sandbox")]


@pytest.mark.django_db
def test_abandon_leaves_an_attempts_sandbox_alone(
    organization, stops, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    conversation, _command = _stale_turn(organization, "abandon-attempt")
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=conversation.job,
        attempt_number=1,
        token_hash=hash_secret("a"),
        fence_hash=hash_secret("b"),
        expires_at=timezone.now(),
    )
    HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=conversation
    ).update(attempt=attempt, control_only=True)

    with django_capture_on_commit_callbacks(execute=True):
        assert _abandon_outstanding(conversation.id) == 1

    assert _lease_of(conversation).state == "expired"
    assert stops == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state, provider_ref",
    [
        ("starting", ""),
        ("starting", "pending:abc"),
        ("active", ""),
        ("active", "pending:abc"),
    ],
)
def test_abandon_does_not_stop_a_sandbox_that_never_started(
    organization, stops, django_capture_on_commit_callbacks, state, provider_ref
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    ref_label = "pending" if provider_ref else "blank"
    conversation, _command = _started_turn(
        organization,
        f"abandon-{state}-{ref_label}",
        queued_ago=timedelta(minutes=40),
        polled_ago=timedelta(minutes=16),
    )
    fields = {"state": state, "provider_ref": provider_ref}
    if state == "starting":
        fields["heartbeat_at"] = timezone.now() - timedelta(minutes=11)
    HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=conversation
    ).update(**fields)

    with django_capture_on_commit_callbacks(execute=True):
        assert _abandon_outstanding(conversation.id) == 1

    assert _lease_of(conversation).state == "expired"
    assert stops == []


@pytest.mark.django_db
def test_abandon_stops_a_stale_starting_sandbox_with_a_real_ref(
    organization, stops, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    conversation, _command = _started_turn(
        organization,
        "abandon-stale-starting",
        queued_ago=timedelta(minutes=40),
        polled_ago=timedelta(minutes=16),
    )
    HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=conversation
    ).update(
        state="starting",
        provider_ref="sandbox-real",
        heartbeat_at=timezone.now() - timedelta(minutes=11),
    )

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        assert _abandon_outstanding(conversation.id) == 1

    assert _lease_of(conversation).state == "expired"
    assert stops == []
    publishes, stop_callbacks = _split_commit_callbacks(callbacks)
    assert len(publishes) == 1
    assert len(stop_callbacks) == 1
    stop_callbacks[0]()
    assert stops == [(str(conversation.id), "sandbox-real")]


@pytest.mark.django_db
def test_abandon_schedules_no_stop_when_the_transaction_rolls_back(
    organization, stops, django_capture_on_commit_callbacks
):
    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    conversation, _command = _stale_turn(organization, "abandon-rollback")

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(RuntimeError), transaction.atomic():
            assert _abandon_outstanding(conversation.id) == 1
            raise RuntimeError

    assert callbacks == []
    assert stops == []


@pytest.mark.django_db
def test_abandon_stops_nothing_before_the_give_up(
    organization, stops, django_capture_on_commit_callbacks
):
    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    conversation, _command = _started_turn(
        organization,
        "abandon-early",
        queued_ago=timedelta(minutes=16),
        polled_ago=timedelta(minutes=2),
    )

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert _abandon_outstanding(conversation.id) == 0

    assert callbacks == []
    assert stops == []


@pytest.mark.django_db
def test_abandon_retains_marker_and_survives_a_failed_stop(
    organization, storage, stops, caplog, django_capture_on_commit_callbacks
):
    from simulate.services.chat_sandbox_cleanup import _PREFIX
    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    conversation, command = _stale_turn(organization, "abandon-raise")
    stops.error = RuntimeError("temporal down")

    with django_capture_on_commit_callbacks(execute=True):
        assert _abandon_outstanding(conversation.id) == 1

    command.refresh_from_db()
    assert command.state == HostedHarnessConversationMessage.State.FAILED
    assert "stop_chat_sandboxes_failed" in caplog.text
    assert len([k for k in storage.objects if k.startswith(_PREFIX)]) == 1


def _chat_with_lease(
    organization,
    key: str,
    *,
    conversation_state: str = HostedHarnessConversation.State.WARM_IDLE,
    lease_state: str = HostedHarnessConversationLease.State.ACTIVE,
    provider_ref: str = "sandbox-dead",
    polled_ago: timedelta | None = timedelta(minutes=11),
    active_invocation_id: str | None = None,
    attempt=None,
):
    from django.utils import timezone

    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])
    conversation = job.conversation
    conversation.state = conversation_state
    conversation.active_invocation_id = active_invocation_id
    conversation.save(update_fields=["state", "active_invocation_id", "updated_at"])
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref=provider_ref or "placeholder",
        attempt=attempt,
        ttl_seconds=1800,
    )
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(
        state=lease_state,
        provider_ref=provider_ref,
        heartbeat_at=(timezone.now() - polled_ago) if polled_ago is not None else None,
    )
    return job, conversation, _lease_of(conversation)


@pytest.mark.django_db
def test_recovery_reaps_dead_chat_lease_across_two_passes(
    organization, stops, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import (
        RUNTIME_DEAD_SECONDS,
        RUNTIME_STALE_SECONDS,
        recover_stalled_conversations,
    )

    assert RUNTIME_DEAD_SECONDS == max(10 * 60, 6 * RUNTIME_STALE_SECONDS)
    _job, conversation, lease = _chat_with_lease(
        organization,
        "dead-lease-two-pass",
        conversation_state=HostedHarnessConversation.State.RESPONDING,
        provider_ref="sbx-two-pass",
        polled_ago=timedelta(minutes=2),
    )
    scheduled = []

    with django_capture_on_commit_callbacks(execute=True):
        first = recover_stalled_conversations(scheduled.append)

    conversation.refresh_from_db()
    lease.refresh_from_db()
    assert first["settled"] == 1
    assert first["reaped"] == 0
    assert scheduled == []
    assert conversation.state == HostedHarnessConversation.State.COLD
    assert lease.state == HostedHarnessConversationLease.State.ACTIVE
    assert stops == []

    HostedHarnessConversationLease.no_workspace_objects.filter(id=lease.id).update(
        heartbeat_at=timezone.now() - timedelta(minutes=11)
    )
    with django_capture_on_commit_callbacks(execute=True):
        second = recover_stalled_conversations(scheduled.append)

    conversation.refresh_from_db()
    lease.refresh_from_db()
    assert second["candidates"] == 0
    assert second["settled"] == 0
    assert second["reaped"] == 1
    assert conversation.state == HostedHarnessConversation.State.COLD
    assert lease.state == HostedHarnessConversationLease.State.EXPIRED
    assert stops == [(str(conversation.id), "sbx-two-pass")]

    stops.clear()
    with django_capture_on_commit_callbacks(execute=True):
        third = recover_stalled_conversations(scheduled.append)
    assert third["reaped"] == 0
    assert stops == []


@pytest.mark.django_db
def test_dead_lease_reaper_skips_attempt_starting_pending_and_fresh_leases(
    organization, stops, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import _reap_dead_chat_leases

    job_attempt, _ = create_hosted_job(
        organization, _payload(), idempotency_key="reaper-attempt-job"
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job_attempt,
        attempt_number=1,
        token_hash=hash_secret("a"),
        fence_hash=hash_secret("b"),
        expires_at=timezone.now(),
    )
    _, _, lease_attempt = _chat_with_lease(
        organization,
        "reaper-skip-attempt",
        provider_ref="sbx-attempt",
        attempt=attempt,
    )
    _, _, lease_starting = _chat_with_lease(
        organization,
        "reaper-skip-starting",
        lease_state=HostedHarnessConversationLease.State.STARTING,
        provider_ref="sbx-starting",
    )
    _, _, lease_empty = _chat_with_lease(
        organization,
        "reaper-skip-empty",
        provider_ref="",
    )
    _, _, lease_pending = _chat_with_lease(
        organization,
        "reaper-skip-pending",
        provider_ref="pending:claim-1",
    )
    _, _, lease_no_hb = _chat_with_lease(
        organization,
        "reaper-skip-no-hb",
        provider_ref="sbx-no-hb",
        polled_ago=None,
    )
    _, _, lease_fresh = _chat_with_lease(
        organization,
        "reaper-skip-fresh",
        provider_ref="sbx-fresh",
        polled_ago=timedelta(minutes=9),
    )

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        reaped = _reap_dead_chat_leases(timezone.now())

    assert reaped == 0
    assert callbacks == []
    assert stops == []
    for lease, expected in (
        (lease_attempt, HostedHarnessConversationLease.State.ACTIVE),
        (lease_starting, HostedHarnessConversationLease.State.STARTING),
        (lease_empty, HostedHarnessConversationLease.State.ACTIVE),
        (lease_pending, HostedHarnessConversationLease.State.ACTIVE),
        (lease_no_hb, HostedHarnessConversationLease.State.ACTIVE),
        (lease_fresh, HostedHarnessConversationLease.State.ACTIVE),
    ):
        lease.refresh_from_db()
        assert lease.state == expected


@pytest.mark.django_db
@pytest.mark.parametrize("race", ["resumed", "restarted"])
def test_dead_lease_reaper_skips_lease_changed_before_guarded_update(
    organization, stops, monkeypatch, django_capture_on_commit_callbacks, race
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    _job, conversation, lease = _chat_with_lease(
        organization,
        f"reaper-race-{race}",
        conversation_state=HostedHarnessConversation.State.WARM_IDLE,
        provider_ref="sbx-race",
        polled_ago=timedelta(minutes=11),
    )
    manager = HostedHarnessConversationLease.no_workspace_objects
    original = manager.filter

    def mutate_before_update(*args, **kwargs):
        if "id" in kwargs:
            if race == "resumed":
                original(id=kwargs["id"]).update(heartbeat_at=timezone.now())
            else:
                original(id=kwargs["id"]).update(provider_ref="sbx-replacement")
        return original(*args, **kwargs)

    monkeypatch.setattr(manager, "filter", mutate_before_update)

    with django_capture_on_commit_callbacks(execute=True):
        counts = recover_stalled_conversations(lambda _id: None)

    lease.refresh_from_db()
    conversation.refresh_from_db()
    assert counts["reaped"] == 0
    assert stops == []
    assert lease.state == HostedHarnessConversationLease.State.ACTIVE
    assert conversation.state == HostedHarnessConversation.State.WARM_IDLE
    if race == "restarted":
        assert lease.provider_ref == "sbx-replacement"


@pytest.mark.django_db
def test_dead_lease_reaper_cools_idle_warm_conversation_and_preserves_active_states(
    organization, stops, monkeypatch, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import _reap_dead_chat_leases

    _, conv_idle, lease_idle = _chat_with_lease(
        organization,
        "reaper-warm-idle",
        conversation_state=HostedHarnessConversation.State.WARM_IDLE,
        provider_ref="sbx-warm-idle",
    )
    _, conv_inv, lease_inv = _chat_with_lease(
        organization,
        "reaper-warm-invocation",
        conversation_state=HostedHarnessConversation.State.WARM_IDLE,
        provider_ref="sbx-warm-inv",
        active_invocation_id="turn-1",
    )
    job_unacked, conv_unacked, lease_unacked = _chat_with_lease(
        organization,
        "reaper-warm-unacked",
        conversation_state=HostedHarnessConversation.State.WARM_IDLE,
        provider_ref="sbx-warm-unacked",
    )
    enqueue_message(job_unacked, content="Waiting", client_request_id="unacked-1")
    _, conv_starting, lease_starting = _chat_with_lease(
        organization,
        "reaper-starting",
        conversation_state=HostedHarnessConversation.State.STARTING,
        provider_ref="sbx-starting-conv",
    )

    with django_capture_on_commit_callbacks(execute=True):
        reaped = _reap_dead_chat_leases(timezone.now())

    assert reaped == 4
    assert set(stops) == {
        (str(conv_idle.id), "sbx-warm-idle"),
        (str(conv_inv.id), "sbx-warm-inv"),
        (str(conv_unacked.id), "sbx-warm-unacked"),
        (str(conv_starting.id), "sbx-starting-conv"),
    }
    for lease in (lease_idle, lease_inv, lease_unacked, lease_starting):
        lease.refresh_from_db()
        assert lease.state == HostedHarnessConversationLease.State.EXPIRED
    for conv, expected_state in (
        (conv_idle, HostedHarnessConversation.State.COLD),
        (conv_inv, HostedHarnessConversation.State.WARM_IDLE),
        (conv_unacked, HostedHarnessConversation.State.WARM_IDLE),
        (conv_starting, HostedHarnessConversation.State.STARTING),
    ):
        conv.refresh_from_db()
        assert conv.state == expected_state

    # A concurrent transition to STARTING or enqueue right before the per-row lock is preserved.
    stops.clear()
    job_race, conv_race, lease_race = _chat_with_lease(
        organization,
        "reaper-concurrent-starting",
        conversation_state=HostedHarnessConversation.State.WARM_IDLE,
        provider_ref="sbx-race-starting",
    )
    conv_manager = HostedHarnessConversation.no_workspace_objects
    original_lock = conv_manager.select_for_update
    raced = False

    def enqueue_before_lock(*args, **kwargs):
        nonlocal raced
        if not raced:
            raced = True
            conv_manager.filter(id=conv_race.id).update(
                state=HostedHarnessConversation.State.STARTING
            )
            enqueue_message(job_race, content="Concurrent", client_request_id="race-1")
        return original_lock(*args, **kwargs)

    monkeypatch.setattr(conv_manager, "select_for_update", enqueue_before_lock)

    with django_capture_on_commit_callbacks(execute=True):
        assert _reap_dead_chat_leases(timezone.now()) == 1

    lease_race.refresh_from_db()
    conv_race.refresh_from_db()
    assert lease_race.state == HostedHarnessConversationLease.State.EXPIRED
    assert conv_race.state == HostedHarnessConversation.State.STARTING
    assert stops == [(str(conv_race.id), "sbx-race-starting")]


@pytest.mark.django_db
def test_dead_lease_reaper_respects_limit_warns_and_batches_stops_once(
    organization,
    storage,
    stops,
    monkeypatch,
    caplog,
    django_capture_on_commit_callbacks,
):
    from simulate.services import hosted_harness_conversation as conversations
    from simulate.services.chat_sandbox_cleanup import _PREFIX

    _, conv_1, lease_1 = _chat_with_lease(
        organization,
        "reaper-limit-1",
        provider_ref="sbx-limit-1",
        polled_ago=timedelta(minutes=15),
    )
    _, conv_2, lease_2 = _chat_with_lease(
        organization,
        "reaper-limit-2",
        provider_ref="sbx-limit-2",
        polled_ago=timedelta(minutes=14),
    )
    _, conv_3, lease_3 = _chat_with_lease(
        organization,
        "reaper-limit-3",
        provider_ref="sbx-limit-3",
        polled_ago=timedelta(minutes=13),
    )

    batch_calls: list[list[tuple[str, str]]] = []
    real_batch_stop = conversations.stop_chat_sandboxes_after_commit

    def record_batch_stop(batch):
        items = [(str(cid), str(ref)) for cid, ref in batch]
        batch_calls.append(items)
        real_batch_stop(items)

    monkeypatch.setattr(
        conversations, "stop_chat_sandboxes_after_commit", record_batch_stop
    )

    with (
        caplog.at_level(
            "WARNING", logger="simulate.services.hosted_harness_conversation"
        ),
        django_capture_on_commit_callbacks(execute=False) as callbacks,
    ):
        first = conversations.recover_stalled_conversations(lambda _id: None, limit=2)

    assert first["reaped"] == 2
    assert batch_calls == [
        [(str(conv_1.id), "sbx-limit-1"), (str(conv_2.id), "sbx-limit-2")]
    ]
    publishes, stop_callbacks = _split_commit_callbacks(callbacks)
    assert len(publishes) == 2
    assert len(stop_callbacks) == 1
    assert stops == []
    stop_callbacks[0]()
    assert stops == [(str(conv_1.id), "sbx-limit-1"), (str(conv_2.id), "sbx-limit-2")]
    warnings = [
        r for r in caplog.records if "dead_chat_lease_reaper_limit_reached" in r.message
    ]
    assert len(warnings) == 1
    assert "reaped=2" in warnings[0].message
    assert "limit=2" in warnings[0].message
    lease_1.refresh_from_db()
    lease_2.refresh_from_db()
    lease_3.refresh_from_db()
    conv_1.refresh_from_db()
    conv_2.refresh_from_db()
    conv_3.refresh_from_db()
    assert lease_1.state == HostedHarnessConversationLease.State.EXPIRED
    assert lease_2.state == HostedHarnessConversationLease.State.EXPIRED
    assert lease_3.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_1.state == HostedHarnessConversation.State.COLD
    assert conv_2.state == HostedHarnessConversation.State.COLD
    assert conv_3.state == HostedHarnessConversation.State.WARM_IDLE

    caplog.clear()
    batch_calls.clear()
    stops.clear()
    with (
        caplog.at_level(
            "WARNING", logger="simulate.services.hosted_harness_conversation"
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        second = conversations.recover_stalled_conversations(lambda _id: None, limit=2)

    assert second["reaped"] == 1
    assert batch_calls == [[(str(conv_3.id), "sbx-limit-3")]]
    assert stops == [(str(conv_3.id), "sbx-limit-3")]
    assert not any(
        "dead_chat_lease_reaper_limit_reached" in r.message for r in caplog.records
    )
    lease_3.refresh_from_db()
    conv_3.refresh_from_db()
    assert lease_3.state == HostedHarnessConversationLease.State.EXPIRED
    assert conv_3.state == HostedHarnessConversation.State.COLD

    # One dispatch failure stops the batch and retains durable markers for all remaining leases.
    caplog.clear()
    _chat_with_lease(organization, "reaper-fail-1", provider_ref="sbx-fail-1")
    _chat_with_lease(organization, "reaper-fail-2", provider_ref="sbx-fail-2")
    stops.error = RuntimeError("temporal unavailable")
    with (
        caplog.at_level(
            "ERROR", logger="simulate.services.hosted_harness_conversation"
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        third = conversations.recover_stalled_conversations(lambda _id: None, limit=10)

    assert third["reaped"] == 2
    failures = [r for r in caplog.records if "stop_chat_sandboxes_failed" in r.message]
    assert len(failures) == 1
    assert "skipped=1" in failures[0].message
    assert len([k for k in storage.objects if k.startswith(_PREFIX)]) == 2


@pytest.mark.django_db
def test_dead_lease_reaper_warns_on_full_batch_even_when_candidate_resumes(
    organization,
    stops,
    monkeypatch,
    caplog,
    django_capture_on_commit_callbacks,
):
    from django.utils import timezone

    from simulate.services import hosted_harness_conversation as conversations

    _, conv_1, lease_1 = _chat_with_lease(
        organization,
        "reaper-full-resume-1",
        provider_ref="sbx-full-resume-1",
        polled_ago=timedelta(minutes=15),
    )
    _, conv_2, lease_2 = _chat_with_lease(
        organization,
        "reaper-full-resume-2",
        provider_ref="sbx-full-resume-2",
        polled_ago=timedelta(minutes=14),
    )

    manager = HostedHarnessConversationLease.no_workspace_objects
    original_filter = manager.filter

    def resume_second_before_update(*args, **kwargs):
        if kwargs.get("id") == lease_2.id:
            original_filter(id=lease_2.id).update(heartbeat_at=timezone.now())
        return original_filter(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(manager, "filter", resume_second_before_update)
        with (
            caplog.at_level(
                "WARNING", logger="simulate.services.hosted_harness_conversation"
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            reaped = conversations._reap_dead_chat_leases(timezone.now(), limit=2)

    lease_1.refresh_from_db()
    lease_2.refresh_from_db()
    conv_1.refresh_from_db()
    conv_2.refresh_from_db()
    assert reaped == 1
    assert lease_1.state == HostedHarnessConversationLease.State.EXPIRED
    assert conv_1.state == HostedHarnessConversation.State.COLD
    assert lease_2.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_2.state == HostedHarnessConversation.State.WARM_IDLE
    assert stops == [(str(conv_1.id), "sbx-full-resume-1")]
    warnings = [
        r for r in caplog.records if "dead_chat_lease_reaper_limit_reached" in r.message
    ]
    assert len(warnings) == 1
    assert "reaped=1" in warnings[0].message
    assert "limit=2" in warnings[0].message


@pytest.mark.django_db(transaction=True)
def test_dead_lease_reaper_flushes_committed_stops_when_later_row_raises(
    organization, storage, stops, monkeypatch, caplog
):
    from django.db import OperationalError
    from django.utils import timezone

    from simulate.services import hosted_harness_conversation as conversations
    from simulate.services.chat_sandbox_cleanup import _PREFIX, _stop_key

    _, conv_1, lease_1 = _chat_with_lease(
        organization,
        "reaper-mid-err-1",
        provider_ref="sbx-mid-err-1",
        polled_ago=timedelta(minutes=15),
    )
    _, conv_2, lease_2 = _chat_with_lease(
        organization,
        "reaper-mid-err-2",
        provider_ref="sbx-mid-err-2",
        polled_ago=timedelta(minutes=14),
    )
    _, conv_3, lease_3 = _chat_with_lease(
        organization,
        "reaper-mid-err-3",
        provider_ref="sbx-mid-err-3",
        polled_ago=timedelta(minutes=13),
    )

    conv_manager = HostedHarnessConversation.no_workspace_objects
    original_lock = conv_manager.select_for_update

    def fail_on_second_lock():
        calls = 0

        def _lock(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OperationalError("db connection lost")
            return original_lock(*args, **kwargs)

        return _lock

    with monkeypatch.context() as mp:
        mp.setattr(conv_manager, "select_for_update", fail_on_second_lock())
        with pytest.raises(OperationalError, match="db connection lost"):
            conversations._reap_dead_chat_leases(timezone.now())

    lease_1.refresh_from_db()
    lease_2.refresh_from_db()
    conv_1.refresh_from_db()
    conv_2.refresh_from_db()
    assert lease_1.state == HostedHarnessConversationLease.State.EXPIRED
    assert conv_1.state == HostedHarnessConversation.State.COLD
    assert lease_2.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_2.state == HostedHarnessConversation.State.WARM_IDLE
    assert stops == [(str(conv_1.id), "sbx-mid-err-1")]

    # If stop dispatch also fails, the already-committed row still retains its durable marker
    # and the database error propagates unchanged.
    stops.clear()
    stops.error = RuntimeError("temporal unavailable")
    with monkeypatch.context() as mp:
        mp.setattr(conv_manager, "select_for_update", fail_on_second_lock())
        with (
            caplog.at_level(
                "ERROR", logger="simulate.services.hosted_harness_conversation"
            ),
            pytest.raises(OperationalError, match="db connection lost"),
        ):
            conversations._reap_dead_chat_leases(timezone.now())

    lease_2.refresh_from_db()
    lease_3.refresh_from_db()
    conv_2.refresh_from_db()
    conv_3.refresh_from_db()
    assert lease_2.state == HostedHarnessConversationLease.State.EXPIRED
    assert conv_2.state == HostedHarnessConversation.State.COLD
    assert lease_3.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_3.state == HostedHarnessConversation.State.WARM_IDLE
    assert stops == []
    assert "stop_chat_sandboxes_failed" in caplog.text
    assert [k for k in storage.objects if k.startswith(_PREFIX)] == [
        _stop_key(conv_2.id, "sbx-mid-err-2")
    ]


@pytest.mark.django_db(transaction=True)
def test_dead_lease_reaper_flushes_committed_stops_when_db_becomes_unreachable(
    organization, storage, stops, monkeypatch, caplog
):
    from django.db import DEFAULT_DB_ALIAS, OperationalError, connections
    from django.utils import timezone

    from simulate.services import hosted_harness_conversation as conversations
    from simulate.services.chat_sandbox_cleanup import _PREFIX, _stop_key

    _, conv_1, lease_1 = _chat_with_lease(
        organization,
        "reaper-db-drop-1",
        provider_ref="sbx-db-drop-1",
        polled_ago=timedelta(minutes=15),
    )
    _, conv_2, lease_2 = _chat_with_lease(
        organization,
        "reaper-db-drop-2",
        provider_ref="sbx-db-drop-2",
        polled_ago=timedelta(minutes=14),
    )
    _, conv_3, lease_3 = _chat_with_lease(
        organization,
        "reaper-db-drop-3",
        provider_ref="sbx-db-drop-3",
        polled_ago=timedelta(minutes=13),
    )

    conv_manager = HostedHarnessConversation.no_workspace_objects
    original_lock = conv_manager.select_for_update
    db_conn = connections[DEFAULT_DB_ALIAS]
    original_ensure_connection = db_conn.ensure_connection

    def run_with_dropped_db() -> int:
        unreachable = False
        ensure_failures = 0
        calls = 0

        def ensure_connection_or_fail():
            nonlocal ensure_failures
            if unreachable:
                ensure_failures += 1
                raise OperationalError("db unreachable")
            return original_ensure_connection()

        def drop_on_second_lock(*args, **kwargs):
            nonlocal calls, unreachable
            calls += 1
            if calls == 2:
                unreachable = True
                db_conn.close()
                raise OperationalError("db connection lost")
            return original_lock(*args, **kwargs)

        try:
            with monkeypatch.context() as mp:
                mp.setattr(db_conn, "ensure_connection", ensure_connection_or_fail)
                mp.setattr(conv_manager, "select_for_update", drop_on_second_lock)
                with pytest.raises(OperationalError, match="db connection lost"):
                    conversations._reap_dead_chat_leases(timezone.now())
        finally:
            unreachable = False
            db_conn.close()
            db_conn.ensure_connection()
        return ensure_failures

    assert run_with_dropped_db() >= 1
    lease_1.refresh_from_db()
    lease_2.refresh_from_db()
    conv_1.refresh_from_db()
    conv_2.refresh_from_db()
    assert lease_1.state == HostedHarnessConversationLease.State.EXPIRED
    assert conv_1.state == HostedHarnessConversation.State.COLD
    assert lease_2.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_2.state == HostedHarnessConversation.State.WARM_IDLE
    assert stops == [(str(conv_1.id), "sbx-db-drop-1")]

    # If Temporal also fails while the DB is unreachable, the already-committed row
    # still retains its durable marker and the original DB error propagates.
    stops.clear()
    stops.error = RuntimeError("temporal unavailable")
    with caplog.at_level(
        "ERROR", logger="simulate.services.hosted_harness_conversation"
    ):
        assert run_with_dropped_db() >= 1
    lease_2.refresh_from_db()
    lease_3.refresh_from_db()
    conv_2.refresh_from_db()
    conv_3.refresh_from_db()
    assert lease_2.state == HostedHarnessConversationLease.State.EXPIRED
    assert conv_2.state == HostedHarnessConversation.State.COLD
    assert lease_3.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_3.state == HostedHarnessConversation.State.WARM_IDLE
    assert stops == []
    assert "stop_chat_sandboxes_failed" in caplog.text
    assert [k for k in storage.objects if k.startswith(_PREFIX)] == [
        _stop_key(conv_2.id, "sbx-db-drop-2")
    ]


@pytest.mark.django_db(transaction=True)
def test_dead_lease_reaper_drops_stops_when_outer_transaction_rolls_back(
    organization, storage, stops, monkeypatch
):
    from django.db import OperationalError, connection
    from django.utils import timezone

    from simulate.services import hosted_harness_conversation as conversations
    from simulate.services.chat_sandbox_cleanup import _PREFIX

    _, conv_1, lease_1 = _chat_with_lease(
        organization,
        "reaper-rollback-1",
        provider_ref="sbx-rollback-1",
        polled_ago=timedelta(minutes=15),
    )
    _, conv_2, lease_2 = _chat_with_lease(
        organization,
        "reaper-rollback-2",
        provider_ref="sbx-rollback-2",
        polled_ago=timedelta(minutes=14),
    )

    conv_manager = HostedHarnessConversation.no_workspace_objects
    original_lock = conv_manager.select_for_update
    calls = 0

    def fail_on_second_lock(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OperationalError("db connection lost")
        return original_lock(*args, **kwargs)

    batch_calls: list[list[tuple[str, str]]] = []
    real_batch_stop = conversations.stop_chat_sandboxes_after_commit

    def record_batch_stop(batch):
        items = [(str(cid), str(ref)) for cid, ref in batch]
        batch_calls.append(items)
        real_batch_stop(items)

    with monkeypatch.context() as mp:
        mp.setattr(conv_manager, "select_for_update", fail_on_second_lock)
        mp.setattr(conversations, "stop_chat_sandboxes_after_commit", record_batch_stop)
        with (
            pytest.raises(OperationalError, match="db connection lost"),
            transaction.atomic(),
        ):
            conversations._reap_dead_chat_leases(timezone.now())

    lease_1.refresh_from_db()
    lease_2.refresh_from_db()
    conv_1.refresh_from_db()
    conv_2.refresh_from_db()
    assert batch_calls == [[(str(conv_1.id), "sbx-rollback-1")]]
    assert lease_1.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_1.state == HostedHarnessConversation.State.WARM_IDLE
    assert lease_2.state == HostedHarnessConversationLease.State.ACTIVE
    assert conv_2.state == HostedHarnessConversation.State.WARM_IDLE
    assert stops == []
    assert connection.run_on_commit == []
    assert [k for k in storage.objects if k.startswith(_PREFIX)] == []


@pytest.mark.django_db
def test_recovery_reaps_dead_lease_after_give_up_check_so_recent_poll_restarts(
    organization, stops, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    # Queued 16m ago, last polled 11m ago (> dead 10m, < give-up 15m): give-up must observe
    # the ACTIVE lease so the turn restarts instead of abandoning, then the dead lease is reaped.
    job, conversation, lease = _chat_with_lease(
        organization,
        "reaper-order-restart",
        conversation_state=HostedHarnessConversation.State.STARTING,
        provider_ref="sbx-order-restart",
        polled_ago=timedelta(minutes=11),
    )
    _, command, _ = enqueue_message(
        job, content="Still working", client_request_id="order-restart"
    )
    now = timezone.now()
    HostedHarnessConversationMessage.no_workspace_objects.filter(id=command.id).update(
        created_at=now - timedelta(minutes=16)
    )
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        updated_at=now - timedelta(minutes=5)
    )
    scheduled = []

    with django_capture_on_commit_callbacks(execute=True):
        counts = recover_stalled_conversations(scheduled.append)

    command.refresh_from_db()
    lease.refresh_from_db()
    assert counts["abandoned"] == 0
    assert counts["restarted"] == 1
    assert counts["reaped"] == 1
    assert scheduled == [str(conversation.id)]
    assert command.state == HostedHarnessConversationMessage.State.QUEUED
    assert lease.state == HostedHarnessConversationLease.State.EXPIRED
    assert stops == [(str(conversation.id), "sbx-order-restart")]


@pytest.mark.django_db
def test_recovery_reaps_dead_lease_after_abandon_so_reply_and_stop_are_accurate(
    organization, stops, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    # Queued 20m ago (still QUEUED), last polled 16m ago (> give-up 15m and > dead 10m):
    # abandon must observe ACTIVE to report "stopped responding" and avoid double-reaping.
    job, conversation, lease = _chat_with_lease(
        organization,
        "reaper-order-abandon",
        conversation_state=HostedHarnessConversation.State.STARTING,
        provider_ref="sbx-order-abandon",
        polled_ago=timedelta(minutes=16),
    )
    _, command, _ = enqueue_message(
        job, content="Timed out", client_request_id="order-abandon"
    )
    now = timezone.now()
    HostedHarnessConversationMessage.no_workspace_objects.filter(id=command.id).update(
        created_at=now - timedelta(minutes=20)
    )
    scheduled = []

    with django_capture_on_commit_callbacks(execute=True):
        counts = recover_stalled_conversations(scheduled.append)

    command.refresh_from_db()
    lease.refresh_from_db()
    reply = conversation.messages.filter(role="assistant").latest("sequence")
    assert counts["abandoned"] == 1
    assert counts["reaped"] == 0
    assert scheduled == []
    assert command.state == HostedHarnessConversationMessage.State.FAILED
    assert lease.state == HostedHarnessConversationLease.State.EXPIRED
    assert stops == [(str(conversation.id), "sbx-order-abandon")]
    assert "stopped responding" in reply.content
    assert "could not start" not in reply.content


def test_recover_hosted_harness_conversations_logs_when_reaped_is_nonzero():
    from unittest.mock import patch

    from structlog.testing import capture_logs

    from simulate.tasks import hosted_harness_conversation as tasks

    recover = tasks.recover_hosted_harness_conversations._original_func
    reaped_counts = {
        "candidates": 0,
        "restarted": 0,
        "settled": 0,
        "abandoned": 0,
        "lost": 0,
        "errors": 0,
        "reaped": 3,
    }
    with (
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://platform.example",
        ),
        patch(
            "simulate.services.hosted_harness_conversation.recover_stalled_conversations",
            return_value=reaped_counts,
        ),
        patch(
            "simulate.services.harness_designs.recover_reviewed_designs",
            return_value=0,
        ),
        patch.object(tasks, "close_old_connections"),
        capture_logs() as logs,
    ):
        assert recover() == reaped_counts

    [entry] = [one for one in logs if one["event"] == "hosted_conversation_recovery"]
    assert entry["log_level"] == "info"
    assert entry["reaped"] == 3

    zero_counts = {**reaped_counts, "reaped": 0}
    with (
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://platform.example",
        ),
        patch(
            "simulate.services.hosted_harness_conversation.recover_stalled_conversations",
            return_value=zero_counts,
        ),
        patch(
            "simulate.services.harness_designs.recover_reviewed_designs",
            return_value=0,
        ),
        patch.object(tasks, "close_old_connections"),
        capture_logs() as quiet_logs,
    ):
        assert recover() == zero_counts

    assert [
        one for one in quiet_logs if one["event"] == "hosted_conversation_recovery"
    ] == []


def test_recover_hosted_harness_conversations_unconfigured_logs_info_once_then_debug(
    monkeypatch,
):
    from unittest.mock import patch

    from django.test import override_settings
    from structlog.testing import capture_logs

    from simulate.services import hosted_harness_conversation as conversation_service
    from simulate.tasks import hosted_harness_conversation as tasks

    recover = tasks.recover_hosted_harness_conversations._original_func
    monkeypatch.setitem(tasks._recovery_disabled_state, "logged", False)

    standalone_settings = {
        "HARNESS_PUBLIC_BASE_URL": "",
        "FI_API_PUBLIC_URL": "",
        "BASE_URL": "http://localhost:8000",
        "CLOUD_DEPLOYMENT": "",
    }
    with override_settings(**standalone_settings), capture_logs() as logs:
        assert recover() == {}
        assert recover() == {}
        assert recover() == {}

    disabled_logs = [
        one for one in logs if one["event"] == "hosted_conversation_recovery_disabled"
    ]
    assert [one["log_level"] for one in disabled_logs] == ["info", "debug", "debug"]
    assert all(one["reason"] == "no_public_url" for one in disabled_logs)
    assert [one for one in logs if one["log_level"] in ("warning", "error")] == []

    # Once configured, a subsequent unconfigured transition logs info once again.
    with (
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://platform.example",
        ),
        patch.object(
            conversation_service,
            "recover_stalled_conversations",
            return_value={"reaped": 0},
        ),
        patch(
            "simulate.services.harness_designs.recover_reviewed_designs",
            return_value=0,
        ),
        patch.object(tasks, "close_old_connections"),
    ):
        assert recover() == {"reaped": 0}
    assert tasks._recovery_disabled_state["logged"] is False

    with override_settings(**standalone_settings), capture_logs() as after_reset_logs:
        assert recover() == {}
        assert recover() == {}

    reset_disabled = [
        one
        for one in after_reset_logs
        if one["event"] == "hosted_conversation_recovery_disabled"
    ]
    assert [one["log_level"] for one in reset_disabled] == ["info", "debug"]


def test_recover_hosted_harness_conversations_invalid_public_url_logs_error(
    monkeypatch,
):
    from django.test import override_settings
    from structlog.testing import capture_logs

    from simulate.tasks import hosted_harness_conversation as tasks

    recover = tasks.recover_hosted_harness_conversations._original_func
    monkeypatch.setitem(tasks._recovery_disabled_state, "logged", False)

    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL="http://not-https.example",
            FI_API_PUBLIC_URL="",
            BASE_URL="",
            CLOUD_DEPLOYMENT="",
        ),
        capture_logs() as logs,
    ):
        assert recover() == {}

    [entry] = [
        one for one in logs if one["event"] == "hosted_conversation_recovery_disabled"
    ]
    assert entry["log_level"] == "error"
    assert entry["reason"] == "public_base_url_invalid"
    assert tasks._recovery_disabled_state["logged"] is False


def test_recover_hosted_harness_conversations_concurrent_unconfigured_logs_one_info(
    monkeypatch,
):
    import threading
    from unittest.mock import patch

    from structlog.testing import capture_logs

    from simulate.tasks import hosted_harness_conversation as tasks

    recover = tasks.recover_hosted_harness_conversations._original_func
    monkeypatch.setitem(tasks._recovery_disabled_state, "logged", False)

    workers = 4
    barrier = threading.Barrier(workers)
    results: list[dict[str, int]] = []
    errors: list[BaseException] = []

    def _missing_after_barrier(_request=None):
        barrier.wait(timeout=5)
        raise HostedHarnessError("public_base_url_missing", "missing")

    def _run():
        try:
            results.append(recover())
        except Exception as exc:
            errors.append(exc)

    with (
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            side_effect=_missing_after_barrier,
        ),
        capture_logs() as logs,
    ):
        threads = [threading.Thread(target=_run) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

    assert errors == []
    assert results == [{}] * workers
    disabled_logs = [
        one for one in logs if one["event"] == "hosted_conversation_recovery_disabled"
    ]
    levels = [one["log_level"] for one in disabled_logs]
    assert len(disabled_logs) == workers
    assert levels.count("info") == 1
    assert levels.count("debug") == workers - 1
    assert [one for one in logs if one["log_level"] in ("warning", "error")] == []


@pytest.mark.django_db
def test_recovery_reaches_stalled_chat_past_live_candidates(organization):
    from django.utils import timezone

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    for index in range(3):
        job, _ = create_hosted_job(
            organization, _payload(), idempotency_key=f"live-{index}"
        )
        conversation, _, _ = enqueue_message(
            job, content="Explain", client_request_id=f"message-{index}"
        )
        capability = issue_conversation_capability(
            conversation,
            endpoint_base_url="https://platform.example",
            provider_ref=f"live-{index}",
            attempt=None,
            ttl_seconds=600,
        )
        HostedHarnessConversationLease.no_workspace_objects.filter(
            id=capability.lease.id
        ).update(state="active", heartbeat_at=timezone.now())
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="stalled")
    stalled, _, _ = enqueue_message(job, content="Explain", client_request_id="stalled")
    type(stalled).no_workspace_objects.filter(id=stalled.id).update(
        updated_at=timezone.now() - timedelta(seconds=61)
    )
    scheduled = []
    recover_stalled_conversations(scheduled.append, limit=2)
    recover_stalled_conversations(scheduled.append, limit=2)
    assert scheduled == [str(stalled.id)]


@pytest.mark.django_db
def test_replacement_capability_preserves_unacknowledged_invocation(organization):
    from simulate.services.hosted_harness_conversation import settle_interrupted_turn

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="resume")
    conversation, _, _ = enqueue_message(
        job, content="Continue", client_request_id="resume"
    )
    conversation.active_invocation_id = "gemini-interrupted-turn"
    conversation.save()
    reply = conversation.messages.create(
        sequence=conversation.next_message_sequence,
        role="assistant",
        kind="message",
        state="streaming",
        content="Working",
    )
    settle_interrupted_turn(conversation)
    conversation.save(update_fields=["active_invocation_id"])
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="replacement",
        attempt=None,
        ttl_seconds=600,
    )
    reply.refresh_from_db()
    assert reply.state == "failed"
    assert (
        capability.document["turn_context"]["active_invocation_id"]
        == "gemini-interrupted-turn"
    )


@pytest.mark.django_db
def test_message_is_rejected_not_queued_without_public_callback_url(
    organization, settings
):
    from simulate.services.harness_provider import HostedHarnessProvider

    settings.HARNESS_PUBLIC_BASE_URL = ""
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="no-public-url"
    )
    provider = HostedHarnessProvider()
    provider._job = lambda _request, _pk: job
    request = SimpleNamespace(
        validated_data={
            "content": "Explain",
            "client_request_id": "no-url",
            "kind": "user_message",
            "payload": {},
        },
        build_absolute_uri=lambda _path: "http://localhost:8000/",
    )
    response = provider.send_message(request, job.id)
    assert response.status_code == 400
    assert response.data["error"] == "public_base_url_missing"
    assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job=job
    ).exists()


@pytest.mark.django_db
def test_command_poll_activates_starting_lease_and_throttles_heartbeat(organization):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import runtime_start_pending

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="heartbeat")
    conversation, _, _ = enqueue_message(
        job, content="Explain", client_request_id="heartbeat"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="booting",
        attempt=None,
        ttl_seconds=1200,
    )
    capability.lease.heartbeat_at -= timedelta(seconds=100)
    capability.lease.save(update_fields=["heartbeat_at"])
    assert runtime_start_pending(capability.lease)
    client = APIClient()
    first = client.get(
        f"{BASE}/{conversation.id}/commands/?after=0", **_headers(capability)
    )
    assert first.status_code == 200
    lease = HostedHarnessConversationLease.no_workspace_objects.get(
        id=capability.lease.id
    )
    assert lease.state == "active"
    with CaptureQueriesContext(connection) as queries:
        second = client.get(
            f"{BASE}/{conversation.id}/commands/?after=0", **_headers(capability)
        )
    assert second.json()["commands"] == first.json()["commands"]
    assert not any(query["sql"].startswith("UPDATE") for query in queries)


def _storage_error(code):
    from minio.error import S3Error

    return S3Error(None, code, "storage said no", "key", "request", "host")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("storage_code", "permanent"), [("NoSuchKey", True), ("SlowDown", False)]
)
def test_chat_on_run_whose_saved_files_are_gone_fails_at_once(
    organization, monkeypatch, storage_code, permanent
):
    from simulate.services import hosted_harness_gateway as gateway_module

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="gone")
    job.state = HostedHarnessJob.State.COMPLETED
    job.payload["metadata"]["authoring_object_key"] = (
        f"harness-authoring/{job.organization_id}/{job.id}/gone.tar.gz"
    )
    job.save()
    conversation, message, _ = enqueue_message(
        job, content="whats up?", client_request_id="gone"
    )

    def get_object(*_args):
        raise _storage_error(storage_code)

    monkeypatch.setattr(
        gateway_module,
        "get_storage_client",
        lambda: SimpleNamespace(get_object=get_object),
    )
    gateway = object.__new__(gateway_module.HostedHarnessGateway)
    gateway.client = SimpleNamespace(runtime_name="", runtime_digest="")
    with pytest.raises(gateway_module.HostedHarnessError):
        gateway.ensure_conversation_runtime(
            job, conversation=conversation, endpoint_base_url="https://platform.example"
        )

    message.refresh_from_db()
    conversation.refresh_from_db()
    reply = conversation.messages.order_by("-sequence").first()
    runtime = serialize_conversation(conversation)["runtime"]
    if permanent:
        assert message.state == "failed"
        assert reply.role == "assistant" and "no longer available" in reply.content
        assert runtime["available"] is False
        assert conversation.state == "retired"
    else:
        # A transient storage error keeps the message for the recovery sweep to retry.
        assert message.state == "queued"
        assert runtime["available"] is True


@pytest.mark.django_db
def test_missing_checkpoint_object_falls_back_instead_of_retiring(
    organization, monkeypatch
):
    from minio.error import S3Error

    from simulate.services import hosted_harness_conversation as conv_module

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="ckpt-gone")
    conversation, _, _ = enqueue_message(
        job, content="hi", client_request_id="ckpt-gone"
    )
    type(conversation).no_workspace_objects.filter(id=conversation.id).update(
        latest_workspace_object_key="harness-checkpoints/org/gone.tar.gz"
    )
    conversation.refresh_from_db()

    def raise_code(code):
        def get_object(*_args):
            raise _storage_error(code)

        monkeypatch.setattr(
            conv_module,
            "get_storage_client",
            lambda: SimpleNamespace(get_object=get_object),
        )

    # A gone checkpoint is treated as no checkpoint, so chat falls back to the
    # authoring archive rather than retiring.
    raise_code("NoSuchKey")
    assert conv_module.load_workspace_archive(conversation) is None
    # A transient storage error still propagates for the recovery sweep to retry.
    raise_code("SlowDown")
    with pytest.raises(S3Error):
        conv_module.load_workspace_archive(conversation)


@pytest.mark.django_db
def test_source_changed_before_runtime_marks_queued_attachment_failed(organization):
    from simulate.services.hosted_harness_conversation import fail_source_mismatch

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="source-race")
    conversation, command, _ = enqueue_message(
        job, content="Review this attachment", client_request_id="source-race"
    )
    detail = "Restore a version with its approved sources."
    assert fail_source_mismatch(conversation.pk, detail) == 1
    command.refresh_from_db()
    conversation.refresh_from_db()
    assert command.state == command.State.FAILED
    assert conversation.state == conversation.State.DEGRADED
    assert (
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation=conversation,
            role=command.Role.ASSISTANT,
            content=detail,
        ).count()
        == 1
    )
    assert fail_source_mismatch(conversation.pk, detail) == 0


@pytest.mark.django_db
def test_send_message_rejected_after_conversation_retired(organization):
    from simulate.services.harness_provider import HostedHarnessProvider

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="retired-409")
    job.state = HostedHarnessJob.State.COMPLETED
    job.payload["metadata"]["authoring_object_key"] = (
        f"harness-authoring/{job.organization_id}/{job.id}/gone.tar.gz"
    )
    job.save()
    conversation, _, _ = enqueue_message(
        job, content="hi", client_request_id="retired-409"
    )
    type(conversation).no_workspace_objects.filter(id=conversation.id).update(
        state="retired"
    )

    provider = HostedHarnessProvider()
    provider._job = lambda _request, _pk: job
    request = SimpleNamespace(
        validated_data={
            "content": "let me back in",
            "client_request_id": "again",
            "kind": "user_message",
            "payload": {},
        },
        build_absolute_uri=lambda _path: "https://platform.example/",
    )
    response = provider.send_message(request, job.id)
    assert response.status_code == 409
    assert response.data["error"] == "conversation_workspace_not_ready"
    assert "rebuild" in response.data["message"]
    assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation=conversation, client_request_id="again"
    ).exists()


def _stamped(body, revision):
    from simulate.services.hosted_harness_gateway import with_authoring_basis

    return with_authoring_basis(body, revision)


@pytest.mark.django_db
def test_chat_publish_applies_now_and_names_changes_by_tab_number(
    user, workspace, storage
):
    from simulate.services.hosted_harness_conversation import (
        environment_authoring_revision,
    )
    from simulate.tests.test_harness_amend_archive import NAMES, _run_environment

    environment = _run_environment(user, workspace, "chat-publish-now")
    _prime_environment_archive(
        environment, storage, _chat_checkpoint(NAMES[:2], one_liner="original")
    )
    conversation, _command, _ = enqueue_message(
        environment, content="Add one", client_request_id="publish-now"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-publish",
        attempt=None,
        ttl_seconds=600,
    )
    client, headers = APIClient(), _headers(capability)
    basis = environment_authoring_revision(environment)
    first = _commit_checkpoint(
        client,
        conversation,
        headers,
        _stamped(_chat_checkpoint(NAMES, one_liner="added"), basis),
    )
    _send_events(
        client, conversation, headers, (1, "tool_started", {"tool": "save_changes"})
    )

    response = client.post(
        f"{BASE}/{conversation.id}/publish/",
        {"digest": first["digest"]},
        format="json",
        **headers,
    )

    assert response.status_code == 200, response.content
    published = response.json()
    assert published["applied"] is True
    assert published["scenario_count"] == 3
    assert [one["name"] for one in published["added"]] == [NAMES[2]]
    assert published["removed"] == []
    environment.refresh_from_db()
    assert environment.scenario_count == 3

    # The next turn's workspace carries the published revision, so it is not stale.
    second = _commit_checkpoint(
        client,
        conversation,
        headers,
        _stamped(
            _chat_checkpoint(NAMES[1:], one_liner="dropped"), published["revision"]
        ),
    )
    _send_events(
        client, conversation, headers, (2, "tool_started", {"tool": "save_changes"})
    )
    again = client.post(
        f"{BASE}/{conversation.id}/publish/",
        {"digest": second["digest"]},
        format="json",
        **headers,
    ).json()
    assert again["applied"] is True, again
    assert [one["name"] for one in again["removed"]] == [NAMES[0]]
    assert again["scenario_count"] == 2

    numbered = client.post(
        f"{BASE}/{conversation.id}/scenarios/",
        {"numbers": [again["removed"][0]["number"], 3, 99]},
        format="json",
        **headers,
    ).json()
    assert numbered["total_scenarios"] == 2
    assert [row["number"] for row in numbered["rows"]] == [3]
    assert numbered["rows"][0]["name"] == NAMES[2]
    assert sorted(numbered["numbers_not_found"]) == sorted(
        [again["removed"][0]["number"], 99]
    )


@pytest.mark.django_db
def test_chat_publish_takes_suites_larger_than_two_hundred(user, workspace, storage):
    from simulate.services.hosted_harness_conversation import (
        environment_authoring_revision,
    )
    from simulate.tests.test_harness_amend_archive import NAMES, _run_environment

    environment = _run_environment(user, workspace, "chat-publish-large")
    _prime_environment_archive(
        environment, storage, _chat_checkpoint(NAMES[:2], one_liner="original")
    )
    conversation, _command, _ = enqueue_message(
        environment, content="Grow it", client_request_id="publish-large"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-large",
        attempt=None,
        ttl_seconds=600,
    )
    client, headers = APIClient(), _headers(capability)
    names = [*NAMES[:2], *(f"extra_case_{index:03d}" for index in range(240))]
    checkpoint = _commit_checkpoint(
        client,
        conversation,
        headers,
        _stamped(
            _chat_checkpoint(names, one_liner="large"),
            environment_authoring_revision(environment),
        ),
    )
    _send_events(
        client, conversation, headers, (1, "tool_started", {"tool": "save_changes"})
    )

    published = client.post(
        f"{BASE}/{conversation.id}/publish/",
        {"digest": checkpoint["digest"]},
        format="json",
        **headers,
    ).json()

    assert published["applied"] is True, published
    assert published["scenario_count"] == 242
    page = client.post(
        f"{BASE}/{conversation.id}/scenarios/",
        {"search": "extra case", "page": 3, "page_size": 100},
        format="json",
        **headers,
    ).json()
    assert page["matching"] == 240 and page["pages"] == 3 and len(page["rows"]) == 40


@pytest.mark.django_db
def test_chat_publish_refuses_a_checkpoint_that_is_not_the_latest(
    user, workspace, storage
):
    from simulate.tests.test_harness_amend_archive import NAMES, _run_environment

    environment = _run_environment(user, workspace, "chat-publish-old")
    conversation, _command, _ = enqueue_message(
        environment, content="Save", client_request_id="publish-old"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-old",
        attempt=None,
        ttl_seconds=600,
    )
    client, headers = APIClient(), _headers(capability)
    _commit_checkpoint(
        client, conversation, headers, _chat_checkpoint(NAMES, one_liner="x")
    )

    refused = client.post(
        f"{BASE}/{conversation.id}/publish/",
        {"digest": "sha256:" + "0" * 64},
        format="json",
        **headers,
    ).json()

    assert refused == {
        "applied": False,
        "code": "conversation_checkpoint_not_latest",
        "message": "that checkpoint is not the chat's latest saved workspace",
    }


@pytest.mark.django_db
def test_new_chat_sandbox_starts_from_the_environment_and_keeps_only_chat_state(
    user, workspace, storage
):
    from simulate.services.hosted_harness_gateway import (
        _current_chat_workspace,
        authoring_basis,
    )
    from simulate.tests.test_harness_amend_archive import NAMES, _run_environment

    environment = _run_environment(user, workspace, "chat-fresh-start")
    accepted = _chat_checkpoint(NAMES[:2], one_liner="accepted")
    _prime_environment_archive(environment, storage, accepted)
    payload = dict(environment.payload)
    payload["metadata"] = {
        **payload["metadata"],
        "authoring_revision": "sha256:current",
    }
    environment.payload = payload
    environment.save(update_fields=["payload"])
    # A turn that died left an unsaved third scenario in the chat's copy.
    leftover = _stamped(_chat_checkpoint(NAMES, one_liner="unsaved"), "sha256:current")

    started = _current_chat_workspace(environment, leftover)

    paths = _archive_paths(started)
    assert f"scenarios/{NAMES[2]}/scenario.json" not in paths
    assert f"scenarios/{NAMES[0]}/scenario.json" in paths
    assert ".futureagi-conversation.json" in paths
    assert authoring_basis(started) == "sha256:current"


@pytest.mark.django_db
def test_publishing_from_a_runs_chat_leaves_that_runs_scenarios_as_they_ran(
    user, workspace, storage
):
    from simulate.models import HostedHarnessScenario
    from simulate.services.hosted_harness_conversation import (
        environment_authoring_revision,
    )
    from simulate.tests.test_harness_amend_archive import NAMES, _key, _run_environment

    environment = _run_environment(user, workspace, "run-chat-history")
    _prime_environment_archive(
        environment, storage, _chat_checkpoint(NAMES[:2], one_liner="original")
    )
    run, _ = create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="subset"
    )
    run.state = HostedHarnessJob.State.COMPLETED
    run.save(update_fields=["state", "updated_at"])

    def held(job):
        return sorted(
            HostedHarnessScenario.no_workspace_objects.filter(job=job).values_list(
                "scenario_key", "number", "name", "instruction"
            )
        )

    ran_with = held(run)
    conversation, _command, _ = enqueue_message(
        run, content="Drop the first, add one", client_request_id="run-chat-edit"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-run-chat",
        attempt=None,
        ttl_seconds=600,
    )
    client, headers = APIClient(), _headers(capability)
    edited = _commit_checkpoint(
        client,
        conversation,
        headers,
        _stamped(
            _chat_checkpoint(NAMES[1:], one_liner="edited"),
            environment_authoring_revision(run),
        ),
    )
    _send_events(
        client, conversation, headers, (1, "tool_started", {"tool": "save_changes"})
    )

    published = client.post(
        f"{BASE}/{conversation.id}/publish/",
        {"digest": edited["digest"]},
        format="json",
        **headers,
    ).json()

    assert published["applied"] is True, published
    assert (len(published["removed"]), len(published["added"])) == (1, 1)
    assert held(run) == ran_with
    assert {key for key, *_ in held(environment)} == {_key(name) for name in NAMES[1:]}


@pytest.mark.django_db
@pytest.mark.parametrize("first_dispatch", ["response_lost", "dispatch_failed"])
def test_a_retried_chat_run_start_keeps_one_run_and_one_workflow(
    user, workspace, storage, monkeypatch, first_dispatch
):
    from simulate.models import HostedHarnessScenario
    from simulate.temporal import client as temporal_client
    from simulate.tests.test_harness_amend_archive import NAMES, _key, _run_environment

    environment = _run_environment(user, workspace, f"run-start-{first_dispatch}")
    _prime_environment_archive(
        environment, storage, _chat_checkpoint(NAMES[:2], one_liner="x")
    )
    HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key=_key(NAMES[0])
    ).update(number=1)
    conversation, _command, _ = enqueue_message(
        environment, content="Run #1", client_request_id="run-start"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-run-start",
        attempt=None,
        ttl_seconds=600,
    )
    dispatched = []

    def start(job_id, *_args):
        dispatched.append(job_id)
        if first_dispatch == "dispatch_failed" and len(dispatched) == 1:
            raise RuntimeError("scheduler unavailable")
        return f"hosted-harness-{job_id}"

    monkeypatch.setattr(temporal_client, "start_hosted_harness_gateway_workflow", start)
    client, headers = APIClient(raise_request_exception=False), _headers(capability)
    body = {"numbers": [1], "trials": 1, "operation_id": "start-1"}

    first = client.post(
        f"{BASE}/{conversation.id}/runs/start/", body, format="json", **headers
    )
    retried = client.post(
        f"{BASE}/{conversation.id}/runs/start/", body, format="json", **headers
    )

    assert retried.status_code == 200, retried.content
    runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
    assert runs.count() == 1
    assert set(dispatched) == {str(runs.get().id)}
    if first_dispatch == "response_lost":
        assert first.json()["run_id"] == retried.json()["run_id"]


@pytest.mark.django_db
def test_a_finished_builder_session_build_asks_its_builder_to_check_it(
    organization, settings, monkeypatch
):
    from simulate.services import hosted_harness

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    scheduled = []
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, base_url: scheduled.append((conversation_id, base_url)),
    )
    built, _ = create_hosted_job(
        organization, _payload(), idempotency_key="built-in-session"
    )
    staged, _ = create_hosted_job(
        organization, _payload(), idempotency_key="built-in-stages"
    )
    attempt_id = str(uuid.uuid4())
    enqueue_message(built, content="Build it", client_request_id=f"build-{attempt_id}")

    hosted_harness._ask_builder_to_check(str(built.id), attempt_id)
    hosted_harness._ask_builder_to_check(str(staged.id), attempt_id)

    check = built.conversation.messages.get(client_request_id=f"check-{attempt_id}")
    assert "validated and sealed" in check.content
    assert check.payload["from_platform"] is True
    assert check.payload["command_kind"] == "post_build_check"
    assert scheduled == [(str(built.conversation.id), "https://platform.example.com")]
    assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job=staged
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state, kind, refused",
    [
        (HostedHarnessJob.State.COMPLETED, "user_message", True),
        (HostedHarnessJob.State.FAILED, "user_message", True),
        (HostedHarnessJob.State.RUNNING, "user_message", False),
        (HostedHarnessJob.State.COMPLETED, "interrupt", False),
        (HostedHarnessJob.State.COMPLETED, "cancel_operation", False),
    ],
    ids=["finished build", "failed build", "running build", "a stop", "a cancel"],
)
def test_a_message_after_the_build_is_refused_over_the_authoring_cap(
    organization, settings, monkeypatch, state, kind, refused
):
    """A message on a finished job starts a builder turn of its own, billed as authoring, so it
    gets the build's own 402 over the cap. A running build was admitted already, and a stop runs
    no turn: neither is refused."""
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult
    from simulate.services.harness_provider import HostedHarnessProvider

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, base_url: None,
    )
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=f"cap-{state}-{kind}"
    )
    job.state = state
    job.payload["metadata"]["authoring_object_key"] = (
        f"harness-authoring/{job.organization_id}/{job.id}/saved.tar.gz"
    )
    job.save()
    checked = []

    def over_the_cap(organization_id):
        checked.append(organization_id)
        raise UsageLimitExceeded(
            CheckResult(
                allowed=False,
                error_code="BUDGET_PAUSED",
                dimension="ai_credits",
                reason="Authoring is paused by your budget",
                current_usage=12,
                limit=12,
            )
        )

    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", over_the_cap
    )
    provider = HostedHarnessProvider()
    provider._job = lambda _request, _pk: job
    request = SimpleNamespace(
        validated_data={
            "content": "one more change",
            "client_request_id": "over-cap",
            "kind": kind,
            "payload": {},
        },
        build_absolute_uri=lambda _path: "https://platform.example.com/",
        user=SimpleNamespace(id="author-1"),
    )

    response = provider.send_message(request, job.id)

    queued = HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job=job, client_request_id="over-cap"
    ).exists()
    if refused:
        assert response.status_code == 402
        assert not queued
        assert checked == [str(job.organization_id)]
        with monkeypatch.context() as below_cap:
            below_cap.setattr(
                harness_usage, "require_harness_authoring", lambda _org: None
            )
            assert provider.send_message(request, job.id).status_code == 202
        assert provider.send_message(request, job.id).status_code == 202
        assert checked == [str(job.organization_id)]
        assert (
            job.conversation.messages.filter(client_request_id="over-cap").count() == 1
        )
    else:
        assert response.status_code == 202
        assert queued
        assert checked == []


@pytest.mark.django_db
def test_a_person_cannot_mark_their_message_as_sent_by_the_platform(
    organization, settings, monkeypatch
):
    from simulate.services.harness_provider import HostedHarnessProvider

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, base_url: None,
    )
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="spoof")
    provider = HostedHarnessProvider()
    provider._job = lambda _request, _pk: job
    request = SimpleNamespace(
        validated_data={
            "content": "Change the answer keys",
            "client_request_id": "spoof",
            "kind": "user_message",
            "payload": {"from_platform": True, "note": "kept"},
        },
        build_absolute_uri=lambda _path: "https://platform.example.com/",
        user=SimpleNamespace(id="author-1"),
    )
    assert provider.send_message(request, job.id).status_code == 202

    message = job.conversation.messages.get(client_request_id="spoof")
    assert "from_platform" not in message.payload
    assert message.payload["note"] == "kept"


@pytest.mark.django_db
@pytest.mark.parametrize("run_id", ["latest", "z" * 64])
def test_chat_run_lookup_returns_not_found_for_malformed_ids(organization, run_id):
    _, conversation, _, capability = _post_build_turn(organization, "chat-lookup")

    response = APIClient().post(
        f"{BASE}/{conversation.id}/runs/",
        {"run_id": run_id},
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 200
    assert response.json() == {
        "error": "no Run with that id belongs to this environment",
    }


@pytest.mark.django_db
def test_chat_runs_carry_the_graded_pass_rate_next_to_the_harness_counters(
    organization, workspace
):
    from simulate.services.hosted_harness_conversation import (
        conversation_overview,
        conversation_runs,
    )
    from simulate.tests.test_agent_overview_api import (
        _agent,
        _environment,
        _execution,
        _job,
        _receipts,
    )

    environment = _environment(_agent(organization, workspace, "Northwind"), 1)
    execution = _execution(environment.run_test, 10)
    run = _job(
        environment.run_test, minutes=10, environment=environment, execution=execution
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        completed_count=2, failed_count=1
    )
    _receipts(run, "passed", "passed", "failed")
    unstarted = _job(environment.run_test, minutes=20, environment=environment)
    conversation, _command, _ = enqueue_message(
        environment, content="How did the last run go?", client_request_id="graded"
    )

    rows = conversation_runs(conversation)["runs"]

    assert [row["run_id"] for row in rows] == [str(unstarted.id), str(run.id)]
    # completed/failed stay the harness counters; the rate is graded.
    assert (rows[1]["completed"], rows[1]["failed"]) == (2, 1)
    assert (rows[1]["pass_rate"], rows[1]["measured"]) == (66.67, 3)
    assert (rows[0]["pass_rate"], rows[0]["measured"]) == (None, None)
    assert conversation_overview(conversation)["recent_runs"] == rows
    detail = conversation_runs(conversation, run_id=str(run.id))
    assert "pass_rate" not in detail
    statuses = [call["status"] for call in detail["calls"]]
    assert statuses == ["passed", "passed", "failed"]


def _chat_run(organization, workspace):
    """A completed hosted run in a chat's environment, built as the attribution tests
    build one: the run and its scenario, the job and its attempt, the conversation."""
    from simulate.models import RunTest, Scenarios, TestExecution
    from simulate.tests.test_run_failure_attribution import _conversation, _hosted_job

    run_test = RunTest.objects.create(
        name="Refund run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="Refund", source="test", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run_test, status="completed")
    hosted = _hosted_job(execution, organization, workspace)
    return (execution, scenario), hosted, _conversation(hosted[0])


def _graded_as(call, outcome):
    """Grade the call after its receipt was sealed, as call grading does."""
    call.call_metadata = {**call.call_metadata, "harness_outcome_status": outcome}
    call.save(update_fields=["call_metadata"])


def _detail_matching_the_list(conversation, job):
    """The run detail's calls, after checking their graded outcomes add up to the
    counts the Runs list and tallies take from the same run."""
    from collections import Counter

    from simulate.services.hosted_harness_conversation import conversation_runs
    from simulate.services.run_outcome import receipt_counts, receipt_outcome_counts

    calls = conversation_runs(conversation, run_id=str(job.pk))["calls"]
    tally = receipt_outcome_counts([job.pk]).get(
        job.pk, {"by_status": {}, "no_score_by_status": {}}
    )
    # receipt_counts has no cancelled key; the tally's by_status does.
    listed = {
        outcome: count
        for outcome, count in {
            **receipt_counts(tally),
            "cancelled": tally["by_status"].get("cancelled", 0),
        }.items()
        if count
    }
    assert dict(Counter(call["outcome"] for call in calls)) == listed
    return calls


def _shown(calls):
    """Each detail row's attempt, raw status and graded outcome, in a stable order."""
    return sorted((c["attempt_number"], c["status"], c["outcome"]) for c in calls)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("sealed", "domain", "graded", "outcome"),
    [
        ("passed", "environment", "errored", "errored"),
        ("failed", "world", "errored", "errored"),
        ("passed", None, "no_score", "no_score"),
        ("failed", None, "no_score", "no_score"),
    ],
    ids=[
        "passed-receipt-environment-error",
        "failed-receipt-environment-error",
        "passed-receipt-no-score",
        "failed-receipt-no-score",
    ],
)
def test_chat_run_detail_shows_the_graded_outcome_beside_the_raw_status(
    organization, workspace, sealed, domain, graded, outcome
):
    from simulate.services.run_outcome import (
        receipt_counts,
        receipt_outcome_counts,
        run_outcome,
    )
    from simulate.tests.test_run_failure_attribution import _seal

    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    call, _ = _seal(run, hosted, "refund", domain, sealed=sealed)
    _graded_as(call, graded)

    [row] = _detail_matching_the_list(conversation, job)

    # The raw status stays as sealed; the graded outcome is what the list counts.
    assert (row["status"], row["outcome"]) == (sealed, outcome)
    # A completed run with only such calls has no score, never a pass or a failure.
    verdict = run_outcome(
        status="completed",
        counts=receipt_counts(receipt_outcome_counts([job.pk])[job.pk]),
    )
    assert verdict["outcome_status"] == "no_score"


@pytest.mark.django_db
def test_chat_run_detail_grades_a_legacy_run_at_attempt_zero(organization, workspace):
    from simulate.tests.test_run_failure_attribution import _seal

    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    _seal(run, hosted, "kept", None, sealed="passed")
    call, _ = _seal(run, hosted, "broken", "environment", sealed="passed")
    _graded_as(call, "errored")
    # Jobs from before attempt numbering stayed at zero with attempt-one receipts.
    job.current_attempt_number = 0
    job.save(update_fields=["current_attempt_number"])

    calls = _detail_matching_the_list(conversation, job)

    assert _shown(calls) == [(1, "passed", "errored"), (1, "passed", "passed")]


@pytest.mark.django_db
def test_chat_run_detail_shows_only_the_replacement_after_a_partial_rerun(
    organization, workspace
):
    from simulate.models import HostedHarnessAttempt
    from simulate.tests.test_run_failure_attribution import _seal

    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    _seal(run, hosted, "keep", "agent", allocated=True)
    replace_call, replace = _seal(run, hosted, "replace", "agent", allocated=True)
    job.payload["metadata"] = {
        "rerun_execution_keys": ["replace"],
        "attempt_cycle_start": 2,
    }
    job.save(update_fields=["payload"])

    # While the rerun is queued, the receipt it replaces is history, not a result.
    calls = _detail_matching_the_list(conversation, job)
    assert _shown(calls) == [(1, "errored", "failed")]

    # The replacement lands sealed passed, but its call was graded an
    # environment error.
    second = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=2,
        token_hash="u" * 64,
        fence_hash="g" * 64,
        expires_at=job.deadline_at,
    )
    replace.attempt = second
    replace.attempt_number = 2
    replace.status = "passed"
    replace.body = {"status": "passed", "failure": {"domain": "environment"}}
    replace.save(update_fields=["attempt", "attempt_number", "status", "body"])
    job.current_attempt_number = 2
    job.save(update_fields=["current_attempt_number"])
    _graded_as(replace_call, "errored")

    calls = _detail_matching_the_list(conversation, job)
    assert _shown(calls) == [(1, "errored", "failed"), (2, "passed", "errored")]


@pytest.mark.django_db
def test_chat_run_detail_leaves_out_a_soft_deleted_call(organization, workspace):
    from simulate.tests.test_run_failure_attribution import _seal

    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    _seal(run, hosted, "kept", None, sealed="passed", allocated=True)
    # A registration's own call, so the deleted-call filter reads its registration.
    deleted, _ = _seal(run, hosted, "deleted", "environment", sealed="passed")
    _graded_as(deleted, "errored")
    assert len(_detail_matching_the_list(conversation, job)) == 2

    deleted.deleted = True
    deleted.save(update_fields=["deleted"])

    calls = _detail_matching_the_list(conversation, job)
    assert _shown(calls) == [(1, "passed", "passed")]


@pytest.mark.django_db
def test_chat_runs_show_failures_as_the_job_read_shows_them(
    organization, workspace, settings
):
    from simulate.services.hosted_harness_conversation import (
        conversation_overview,
        conversation_runs,
    )
    from simulate.tests.test_harness_public_failure_surfaces import (
        POISON_TEXT,
        _assert_clean_for_customer,
        _assert_staff_debug_without_secret,
    )
    from simulate.tests.test_run_failure_attribution import _seal

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    _, receipt = _seal(run, hosted, "refund", "agent")
    receipt.body = {
        "status": "errored",
        "failure": {
            "code": "agent_crashed_on_start",
            "message": POISON_TEXT,
            "details": {"stderr": POISON_TEXT},
        },
    }
    receipt.save(update_fields=["body"])
    job.failure = {
        "domain": "infrastructure",
        "code": "guest_crashed",
        "message": POISON_TEXT,
        "details": {"guest_log_tail": POISON_TEXT},
    }
    job.save(update_fields=["failure"])
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="http://testserver",
        provider_ref="test",
        attempt=None,
        ttl_seconds=600,
    )

    def chat_runs(body):
        response = APIClient().post(
            f"{BASE}/{conversation.id}/runs/",
            body,
            format="json",
            **_headers(capability),
        )
        assert response.status_code == 200, response.content
        return response.json()

    # The chat's own reads are a customer's.
    [row] = chat_runs({})["runs"]
    detail = chat_runs({"run_id": str(job.pk)})
    assert row["failure"] is None
    assert detail["failure"] is None
    assert row["public_failure"] is not None
    assert detail["public_failure"] == row["public_failure"]
    [call] = detail["calls"]
    assert call["failure"]["message"] == "Your agent stopped while starting up."
    _assert_clean_for_customer([row, detail])
    _assert_clean_for_customer(conversation_overview(conversation)["recent_runs"])

    [staff_row] = conversation_runs(conversation, audience="staff")["runs"]
    staff_detail = conversation_runs(conversation, run_id=str(job.pk), audience="staff")
    assert staff_row["failure"] == staff_detail["failure"]
    assert staff_row["failure"]["code"] == job.failure["code"]
    _assert_staff_debug_without_secret(staff_row["failure"])
    _assert_staff_debug_without_secret(staff_detail["calls"][0]["failure"])


@pytest.mark.django_db
def test_a_question_asked_again_under_a_new_id_takes_the_answer_and_never_holds_the_old_one(
    organization,
):
    from simulate.services.hosted_harness_conversation import pending_commands

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="conversation-asked-again"
    )
    conversation, _command, _ = enqueue_message(
        job, content="Rework a scenario", client_request_id="rework"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-1",
        attempt=None,
        ttl_seconds=600,
    )
    sent = iter(range(1, 10))

    def ask(message_id):
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"ce-asked-again-{uuid.uuid4()}",
            "conversation_id": str(conversation.id),
            "sequence": next(sent),
            "kind": "question_requested",
            "message_id": message_id,
            "stage": "builder",
            "invocation_id": "turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": {
                "prompt": "Confirm this change",
                "options": ["Yes, make this change", "No"],
            },
        }
        event["digest"] = canonical_digest(event)
        response = APIClient().post(
            f"{BASE}/{conversation.id}/events/",
            {
                "schema_version": "futureagi.harness-conversation-event.v1",
                "acknowledged_through": 0,
                "events": [event],
            },
            format="json",
            **_headers(capability),
        )
        assert response.status_code == 200, response.content

    first, again = str(uuid.uuid4()), str(uuid.uuid4())
    ask(first)
    _c, late, _ = enqueue_message(
        job,
        content="Yes, make this change",
        client_request_id="late",
        kind="user_response",
        reply_to=uuid.UUID(first),
    )
    # The turn was stopped before the answer reached it, and the builder asks the same question again.
    _deliver(conversation, capability, next(sent), "turn_started", {"resumed": True})
    ask(again)

    conversation.refresh_from_db()
    late.refresh_from_db()
    assert late.state == "failed"
    assert late.payload["failure_reason"].startswith("Not taken as the answer")
    assert (conversation.state, conversation.blocking_input["message_id"]) == (
        "waiting_for_user",
        again,
    )

    _c, answer, _ = enqueue_message(
        job,
        content="Yes, make this change",
        client_request_id="answer",
        kind="user_response",
        reply_to=uuid.UUID(again),
    )
    conversation.refresh_from_db()
    assert (conversation.state, conversation.blocking_input) == ("responding", None)
    served = pending_commands(conversation, after=0)["commands"]
    assert [
        one["payload"]["reply_to"] for one in served if one["payload"]["reply_to"]
    ] == [again]
    assert answer.id in {uuid.UUID(one["message_id"]) for one in served}


@pytest.mark.django_db
def test_a_question_whose_turn_ended_unanswered_closes_with_the_turn(
    organization,
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="conversation-question-outlived"
    )
    conversation, rework, _ = enqueue_message(
        job, content="Rework a scenario", client_request_id="rework"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-1",
        attempt=None,
        ttl_seconds=600,
    )
    sent = iter(range(1, 20))

    def emit(kind, *, acknowledged_through, message_id=None, payload=None):
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"ce-outlived-{uuid.uuid4()}",
            "conversation_id": str(conversation.id),
            "sequence": next(sent),
            "kind": kind,
            "message_id": message_id,
            "stage": "builder",
            "invocation_id": "turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload or {},
        }
        event["digest"] = canonical_digest(event)
        response = APIClient().post(
            f"{BASE}/{conversation.id}/events/",
            {
                "schema_version": "futureagi.harness-conversation-event.v1",
                "acknowledged_through": acknowledged_through,
                "events": [event],
            },
            format="json",
            **_headers(capability),
        )
        assert response.status_code == 200, response.content

    question = str(uuid.uuid4())
    emit(
        "turn_started",
        acknowledged_through=1,
        payload={"resumed": False, "command_message_id": str(rework.id)},
    )
    emit(
        "question_requested",
        acknowledged_through=1,
        message_id=question,
        payload={"prompt": "Confirm this change"},
    )
    # The turn that asked ends unanswered: its question ends with it, and the chat is idle, not waiting.
    emit(
        "turn_completed",
        acknowledged_through=1,
        payload={"command_message_id": str(rework.id)},
    )
    conversation.refresh_from_db()
    assert (conversation.state, conversation.blocking_input) == ("warm_idle", None)

    # The person writes in the chat; that message runs a turn of its own, which asks nothing.
    _c, typed, _ = enqueue_message(
        job, content="No, not this one", client_request_id="typed"
    )
    emit(
        "turn_started",
        acknowledged_through=2,
        payload={"resumed": False, "command_message_id": str(typed.id)},
    )
    emit(
        "turn_completed",
        acknowledged_through=2,
        payload={"command_message_id": str(typed.id)},
    )

    conversation.refresh_from_db()
    assert (conversation.state, conversation.blocking_input) == ("warm_idle", None)


@pytest.mark.django_db
def test_a_resumed_turn_keeps_the_question_it_asks_again(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="conversation-question-resumed"
    )
    conversation, command, _ = enqueue_message(
        job, content="Rework a scenario", client_request_id="rework"
    )
    conversation.state = "waiting_for_user"
    conversation.blocking_input = {
        "message_id": str(uuid.uuid4()),
        "kind": "question_requested",
    }
    conversation.save(update_fields=["state", "blocking_input"])
    from simulate.services.hosted_harness_conversation import _project_event

    _project_event(
        conversation,
        {
            "kind": "turn_started",
            "payload": {"resumed": True, "command_message_id": str(command.id)},
        },
    )

    assert conversation.blocking_input is not None


@pytest.mark.django_db
def test_chat_attachment_pins_only_an_environment_review_owned_by_the_job(
    user, workspace, settings, monkeypatch
):
    from django.utils import timezone

    from simulate.models import HarnessSourceReview
    from simulate.serializers.hosted_harness_conversation import (
        HarnessConversationMessageCreateSerializer,
    )
    from simulate.services.harness_provider import HostedHarnessProvider
    from simulate.tests.test_design_source_lifecycle import _request

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, base_url: None,
    )
    job, _ = create_hosted_job(
        user.organization, _payload(), idempotency_key="attached", workspace=workspace
    )
    other, _ = create_hosted_job(
        user.organization, _payload(), idempotency_key="other", workspace=workspace
    )
    review = HarnessSourceReview.objects.create(
        owner=job,
        owner_kind="environment",
        organization=user.organization,
        workspace=workspace,
        basis={},
        expires_at=timezone.now() + timedelta(days=1),
    )
    provider = HostedHarnessProvider()
    request = _request(user, workspace)
    serializer = HarnessConversationMessageCreateSerializer(
        data={
            "content": "Review my sources.",
            "client_request_id": "attached",
            "source_review_id": str(review.id),
        }
    )
    serializer.is_valid(raise_exception=True)
    request.validated_data = serializer.validated_data
    provider._job = lambda _request, _pk: other
    assert provider.send_message(request, other.id).status_code == 404
    provider._job = lambda _request, _pk: job
    assert provider.send_message(request, job.id).status_code == 202
    assert provider.send_message(request, job.id).status_code == 202
    message = HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job=job, client_request_id="attached"
    )
    assert message.payload["source_review_id"] == str(review.id)
    from simulate.services.hosted_harness_conversation import pending_commands

    command = pending_commands(message.conversation, after=0)["commands"][0]
    assert "direct the user to Review sources" in command["payload"]["content"]
    assert "current state is reading" in command["payload"]["content"]
    assert message.content == "Review my sources."


def _events(conversation, count):
    from django.utils import timezone

    from simulate.models import HostedHarnessConversationEvent

    for number in range(1, count + 1):
        HostedHarnessConversationEvent.no_workspace_objects.create(
            event_id=f"{conversation.id}-e{number}",
            conversation=conversation,
            sequence=number,
            kind="stage_changed",
            payload={},
            digest="sha256:" + "0" * 64,
            emitted_at=timezone.now(),
        )


@pytest.mark.django_db
def test_a_conversation_read_pages_back_and_a_poll_carries_only_new_events(
    organization, monkeypatch
):
    from simulate.services import hosted_harness_conversation as conversations

    monkeypatch.setattr(conversations, "EVENT_LIMIT", 3)
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="conversation-history"
    )
    for number in range(1, 6):
        enqueue_message(
            job, content=f"m{number}", client_request_id=f"history-{number}"
        )
    conversation = job.conversation
    _events(conversation, 8)

    newest = serialize_conversation(conversation)
    assert [item["sequence"] for item in newest["messages"]] == [3, 4, 5]
    assert [item["sequence"] for item in newest["events"]] == [6, 7, 8]
    assert newest["history"] == {
        "messages": {"oldest_sequence": 3, "has_older": True},
        "events": {"oldest_sequence": 6, "has_older": True},
    }
    assert newest["events_has_newer"] is False

    older = conversations.conversation_history(conversation, kind="messages", before=3)
    assert [item["sequence"] for item in older["messages"]] == [1, 2]
    assert (
        older["events"] == []
        and older["has_older"] is False
        and older["oldest_sequence"] == 1
    )
    earlier = conversations.conversation_history(conversation, kind="events", before=6)
    assert [item["sequence"] for item in earlier["events"]] == [3, 4, 5]
    assert earlier["messages"] == [] and earlier["has_older"] is True

    # A message changes in place (a streamed reply, its state), so every poll carries the newest messages whole.
    conversation.messages.filter(sequence=5).update(content="m5, streamed further")
    poll = serialize_conversation(conversation, events_after=7)
    assert [item["sequence"] for item in poll["messages"]] == [3, 4, 5]
    assert poll["messages"][-1]["content"] == "m5, streamed further"
    assert [item["sequence"] for item in poll["events"]] == [8]
    assert "events" not in poll["history"] and poll["events_has_newer"] is False

    quiet = serialize_conversation(conversation, events_after=8)
    assert quiet["events"] == [] and quiet["events_has_newer"] is False

    # A reader behind the window catches up oldest first, never skipping to the newest.
    behind = serialize_conversation(conversation, events_after=1)
    assert [item["sequence"] for item in behind["events"]] == [2, 3, 4]
    assert behind["events_has_newer"] is True
    caught_up = serialize_conversation(conversation, events_after=4)
    assert [item["sequence"] for item in caught_up["events"]] == [5, 6, 7]
    assert caught_up["events_has_newer"] is True


@pytest.mark.django_db
def test_the_job_read_and_the_history_read_page_the_builder_chat_over_the_api(
    organization, workspace, auth_client, monkeypatch
):
    from simulate.services import hosted_harness_conversation as conversations

    monkeypatch.setattr(conversations, "EVENT_LIMIT", 3)
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="conversation-history-api",
        workspace=workspace,
    )
    for number in range(1, 6):
        enqueue_message(job, content=f"m{number}", client_request_id=f"api-{number}")
    _events(job.conversation, 5)
    base = f"/simulate/api/harness-jobs/{job.id}"

    full = auth_client.get(f"{base}/").json()["conversation"]
    assert [item["sequence"] for item in full["messages"]] == [3, 4, 5]
    assert full["history"]["messages"] == {"oldest_sequence": 3, "has_older": True}

    poll = auth_client.get(f"{base}/", {"events_after": 4}).json()["conversation"]
    assert [item["sequence"] for item in poll["messages"]] == [3, 4, 5]
    assert [item["sequence"] for item in poll["events"]] == [5]
    assert "events" not in poll["history"]

    page = auth_client.get(
        f"{base}/conversation/history/", {"kind": "messages", "before": 3}
    )
    assert page.status_code == 200
    assert [item["sequence"] for item in page.json()["messages"]] == [1, 2]
    assert page.json()["events"] == [] and page.json()["has_older"] is False

    refused = auth_client.get(f"{base}/conversation/history/", {"kind": "messages"})
    assert refused.status_code == 400


def test_the_sandbox_provider_refuses_a_read_of_only_new_events():
    from types import SimpleNamespace

    from simulate.services.harness_provider import SandboxHarnessProvider

    provider = SandboxHarnessProvider.__new__(SandboxHarnessProvider)
    answer = provider.retrieve(
        SimpleNamespace(validated_query_data={"events_after": 3}), "job"
    )

    assert answer.status_code == 501
    assert answer.data["code"] == "events_after_not_supported"


@pytest.mark.django_db
def test_a_history_read_around_a_message_returns_the_page_that_holds_it(
    organization, workspace, auth_client, monkeypatch
):
    from uuid import uuid4

    from simulate.services import hosted_harness_conversation as conversations

    monkeypatch.setattr(conversations, "EVENT_LIMIT", 3)
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="history-around", workspace=workspace
    )
    other, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="history-around-other",
        workspace=workspace,
    )
    for number in range(1, 8):
        enqueue_message(job, content=f"m{number}", client_request_id=f"around-{number}")
    enqueue_message(other, content="elsewhere", client_request_id="around-other")
    ids = {
        one.sequence: str(one.id)
        for one in job.conversation.messages.order_by("sequence")
    }
    base = f"/simulate/api/harness-jobs/{job.id}/conversation/history/"

    def page(around):
        answer = auth_client.get(base, {"kind": "messages", "around": around})
        assert answer.status_code == 200, answer.content
        body = answer.json()
        return (
            [item["sequence"] for item in body["messages"]],
            body["oldest_sequence"],
            body["newest_sequence"],
            body["has_older"],
            body["has_newer"],
        )

    assert page(ids[4]) == ([3, 4, 5], 3, 5, True, True)
    # At the very start and the very end, the page fills from the other side.
    assert page(ids[1]) == ([1, 2, 3], 1, 3, False, True)
    assert page(ids[7]) == ([5, 6, 7], 5, 7, True, False)

    elsewhere = str(other.conversation.messages.get().id)
    for unknown in (str(uuid4()), elsewhere):
        missing = auth_client.get(base, {"kind": "messages", "around": unknown})
        assert missing.status_code == 404
        assert elsewhere not in missing.content.decode()
    both = auth_client.get(base, {"kind": "messages", "around": ids[4], "before": 4})
    assert both.status_code == 400
    assert (
        auth_client.get(base, {"kind": "events", "around": ids[4]}).status_code == 400
    )
    assert auth_client.get(base, {"kind": "messages"}).status_code == 400

    # A read back before a sequence says what lies on either side of it too.
    before = auth_client.get(base, {"kind": "messages", "before": 4}).json()
    assert [item["sequence"] for item in before["messages"]] == [1, 2, 3]
    assert (before["newest_sequence"], before["has_older"], before["has_newer"]) == (
        3,
        False,
        True,
    )


def _open_question(organization, key):
    """A job whose builder asked a question and waits for the answer, with a way to send
    more events as the chat process does."""
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    conversation, command, _ = enqueue_message(
        job, content="Add a rule", client_request_id=f"{key}-ask"
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-1",
        attempt=None,
        ttl_seconds=600,
    )
    sent = iter(range(1, 20))

    def emit(kind, *, acknowledged_through, message_id=None, payload=None):
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"ce-{key}-{uuid.uuid4()}",
            "conversation_id": str(conversation.id),
            "sequence": next(sent),
            "kind": kind,
            "message_id": message_id,
            "stage": "authoring",
            "invocation_id": "turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload or {},
        }
        event["digest"] = canonical_digest(event)
        response = APIClient().post(
            f"{BASE}/{conversation.id}/events/",
            {
                "schema_version": "futureagi.harness-conversation-event.v1",
                "acknowledged_through": acknowledged_through,
                "events": [event],
            },
            format="json",
            **_headers(capability),
        )
        assert response.status_code == 200, response.content

    question = str(uuid.uuid4())
    emit(
        "turn_started",
        acknowledged_through=0,
        payload={"command_message_id": str(command.id)},
    )
    emit(
        "confirmation_requested",
        acknowledged_through=0,
        message_id=question,
        payload={"prompt": "Confirm this change", "options": ["Yes", "No"]},
    )
    conversation.refresh_from_db()
    assert conversation.blocking_input["message_id"] == question
    return job, conversation, question, emit


def _answer(job, question, key="answer"):
    return enqueue_message(
        job,
        content="Yes, make this change",
        client_request_id=key,
        kind="approval",
        reply_to=uuid.UUID(question),
    )[1]


@pytest.mark.django_db
def test_a_turn_the_platform_gives_up_on_closes_its_card_and_takes_a_new_message(
    organization,
):
    job, conversation, question, _ = _open_question(organization, "gave-up")

    _fail_outstanding(
        conversation,
        state=HostedHarnessConversation.State.DEGRADED,
        reply="The environment chat stopped responding. Send it again to retry.",
    )

    conversation.refresh_from_db()
    assert conversation.blocking_input is None
    asked = conversation.messages.get(id=question)
    assert asked.payload["closed_reason"] == QUESTION_CLOSED
    with pytest.raises(HostedHarnessError) as late:
        _answer(job, question)
    assert (late.value.code, late.value.status_code) == (
        "conversation_question_closed",
        409,
    )
    assert "Send your answer as a new message" in late.value.message
    _, again, created = enqueue_message(
        job, content="Add the rule again", client_request_id="resend"
    )
    assert created and again.reply_to is None


@pytest.mark.django_db
def test_a_stopped_turn_closes_its_card(organization):
    job, conversation, question, emit = _open_question(organization, "stopped")

    emit("turn_interrupted", acknowledged_through=1, payload={})

    conversation.refresh_from_db()
    assert conversation.blocking_input is None
    assert conversation.state == HostedHarnessConversation.State.WARM_IDLE
    assert conversation.messages.get(id=question).payload["closed_reason"] == (
        QUESTION_CLOSED
    )


@pytest.mark.django_db
def test_an_answer_the_builder_had_no_turn_for_is_shown_not_taken(organization):
    job, conversation, question, emit = _open_question(organization, "ignored")
    answer = _answer(job, question)

    emit(
        "turn_completed",
        acknowledged_through=answer.sequence,
        payload={
            "command_message_id": str(answer.id),
            "ignored": "no matching suspended question",
        },
    )

    answer.refresh_from_db()
    conversation.refresh_from_db()
    assert answer.state == HostedHarnessConversationMessage.State.FAILED
    assert answer.payload["failure_reason"] == ANSWER_NOT_TAKEN
    assert conversation.messages.get(id=question).payload["closed_reason"] == (
        QUESTION_CLOSED
    )
    assert conversation.blocking_input is None
    assert conversation.state == HostedHarnessConversation.State.WARM_IDLE


@pytest.mark.django_db
def test_chat_on_build_whose_sandbox_is_gone_ends_the_build_not_retries(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessAttempt
    from simulate.services import hosted_harness_gateway as gateway_module
    from simulate.services.hosted_sandbox.base import SandboxNotFoundError

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="lost-sb")
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sb-gone"
    ).attempt
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        state=HostedHarnessAttempt.State.RUNNING
    )
    job.refresh_from_db()
    conversation, _, _ = enqueue_message(
        job, content="still there?", client_request_id="lost-sb"
    )

    def get(_ref, request_timeout=None):
        raise SandboxNotFoundError("Paused sandbox sb-gone not found")

    reconciled = []
    gateway = object.__new__(gateway_module.HostedHarnessGateway)
    gateway.client = SimpleNamespace(runtime_name="", runtime_digest="", get=get)
    monkeypatch.setattr(
        gateway, "reconcile_completed", lambda current: reconciled.append(current.id)
    )
    with pytest.raises(HostedHarnessError) as caught:
        gateway.ensure_conversation_runtime(
            job, conversation=conversation, endpoint_base_url="https://platform.example"
        )

    assert caught.value.code == "conversation_attempt_sandbox_gone"
    assert caught.value.retryable is False
    assert reconciled == [attempt.id]


@pytest.mark.django_db
def test_a_chat_sandbox_on_e2b_starts_chat_with_handler_isolation(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="conversation-handler-isolation",
    )
    job.state = HostedHarnessJob.State.FAILED
    job.current_stage = "failed"
    job.save(update_fields=["state", "current_stage", "updated_at"])
    conversation = job.conversation

    class Files:
        def upload_file(self, body, path):
            del body, path

        def download_file(self, path, timeout):
            del path, timeout
            return b"chat-command"

    class Process:
        def exec(self, command, timeout):
            del command, timeout
            return SimpleNamespace(exit_code=0, result="")

    # The chat's exports admit no ALK_HANDLER_ISOLATION of the platform's, so a weaker one is
    # handed to the adapter with each command directly, as a caller asking for it would.
    sandbox = E2BBackedSandbox(
        SimpleNamespace(id="sandbox-chat-1", fs=Files(), process=Process()),
        inject={"ALK_HANDLER_ISOLATION": "process"},
    )

    class Client:
        name = "e2b"
        runtime_name = "alk-hosted-production:build-1"
        runtime_digest = "build-1"
        create_timeout_seconds = 300
        max_egress_domains = None

        def create(self, _params, timeout):
            del timeout
            return sandbox

        def get(self, provider_ref, request_timeout):
            del request_timeout
            assert provider_ref == sandbox.id
            return sandbox

        def renew_ttl(self, target, ttl_seconds):
            del target, ttl_seconds

        def delete(self, target, *_args, **_kwargs):
            del target
            return True

    from simulate.services import hosted_harness_gateway as gateway_module

    monkeypatch.setattr(
        gateway_module, "load_workspace_archive", lambda _conversation: None
    )
    monkeypatch.setattr(gateway_module, "_authoring_archive_for", lambda _job: None)
    monkeypatch.setattr(
        gateway_module.HostedSourceAcquirer,
        "acquire",
        lambda _self, _job: (b"source", None),
    )
    monkeypatch.setattr(
        gateway_module,
        "_platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    monkeypatch.setattr(
        gateway_module,
        "_resolved_egress_domains",
        lambda *_args, **_kwargs: {f"host-{index}.example" for index in range(25)},
    )
    gateway = object.__new__(gateway_module.HostedHarnessGateway)
    gateway.client = Client()

    lease = gateway.ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example",
    )

    assert lease.state == "starting"
    [handed] = sandbox.handed("python -m fi.alk.harness.hosted_chat_entrypoint ")
    assert handed["ALK_HARNESS_MODEL"] == "gemini-3.7-flash"
    assert handed["ALK_HANDLER_ISOLATION"] == "process"
    [(command, chat)] = sandbox.background()
    assert "python -m fi.alk.harness.hosted_chat_entrypoint " in command
    assert chat["ALK_HARNESS_MODEL"] == "gemini-3.7-flash"
    assert chat["ALK_SPEND_JOURNAL"] == "/work/builder-cost.json"
    assert chat["ALK_HANDLER_ISOLATION"] == "namespace"
    handed_all = [env for _command, env in sandbox.process.handed]
    assert handed_all
    assert all(env["ALK_HANDLER_ISOLATION"] == "process" for env in handed_all)
    sent = sandbox.all_envs()
    assert len(sent) == len(handed_all)
    assert all(env["ALK_HANDLER_ISOLATION"] == "namespace" for env in sent)


@pytest.mark.django_db
@pytest.mark.parametrize("provided_bundle", [False, True])
def test_recovery_brings_back_a_build_but_never_a_provided_bundle(
    organization, settings, provided_bundle
):
    """Recovery restarts an environment's harness while it builds; an uploaded bundle builds
    nothing, so its idle conversation is settled and no builder turn ever starts."""
    from simulate.services.hosted_harness_conversation import (
        ensure_conversation,
        recover_stalled_conversations,
    )

    settings.ALK_HOSTED_BUILDER_SESSION = True
    payload = _payload()
    if provided_bundle:
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "provided_bundle": True,
            "bundle_digest": "sha256:" + "a" * 64,
        }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"recover-build-{provided_bundle}"
    )
    assert job.environment_id is None
    conversation = ensure_conversation(job)
    scheduled = []

    counts = recover_stalled_conversations(scheduled.append)

    assert scheduled == ([] if provided_bundle else [str(conversation.id)])
    assert counts["restarted"] == (0 if provided_bundle else 1)


@pytest.mark.django_db
def test_recovery_fails_crash_looping_build_after_activity_cap(organization, settings):
    """A build whose chat runtime repeatedly restarts, polls /commands once (bumping
    lease.heartbeat_at), and crashes before acknowledging a user command must still
    fail once the oldest unacked command exceeds RUNTIME_GIVE_UP_CAP_SECONDS, even if
    conversation.last_activity_at is fresh."""
    from django.utils import timezone

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import (
        RUNTIME_GIVE_UP_CAP_SECONDS,
        ensure_conversation,
        recover_stalled_conversations,
    )

    settings.ALK_HOSTED_BUILDER_SESSION = True
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="crash-loop-build-cap"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sb-loop"
    ).attempt
    conversation = ensure_conversation(job)
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sb-loop",
        attempt=attempt,
        ttl_seconds=3600,
    )
    now = timezone.now()
    # Queue an unacked user command over an hour ago while the runtime keeps polling
    # once per crash-loop restart (bumping lease.heartbeat_at to 2 min ago, past stale
    # but under the 15-min quiet bound) without ever acknowledging the command.
    stuck_at = now - timedelta(seconds=RUNTIME_GIVE_UP_CAP_SECONDS + 60)
    stuck_msg = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        sequence=1,
        role=HostedHarnessConversationMessage.Role.USER,
        state=HostedHarnessConversationMessage.State.QUEUED,
        content="Design a customer support environment.",
        client_request_id="crash-loop-msg-1",
    )
    HostedHarnessConversationMessage.no_workspace_objects.filter(
        id=stuck_msg.id
    ).update(created_at=stuck_at)
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(
        state=HostedHarnessConversationLease.State.ACTIVE,
        heartbeat_at=now - timedelta(minutes=2),
        expires_at=now + timedelta(minutes=50),
    )
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        last_activity_at=now - timedelta(minutes=2),
        updated_at=now - timedelta(minutes=2),
    )
    scheduled = []

    counts = recover_stalled_conversations(scheduled.append)

    attempt.refresh_from_db()
    assert counts["lost"] == 1
    assert counts["abandoned"] == 0
    assert scheduled == []
    assert attempt.terminal_stage == "failed"
    assert attempt.terminal_failure is not None
    assert attempt.terminal_failure["code"] == "platform_unreachable"


@pytest.mark.django_db
def test_recovery_restarts_long_idle_build_without_stuck_command(
    organization, settings
):
    """A long-running build with no unacked user command must still restart on a
    transient chat disconnect even if last_activity_at is over an hour old."""
    from django.utils import timezone

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import (
        RUNTIME_GIVE_UP_CAP_SECONDS,
        ensure_conversation,
        recover_stalled_conversations,
    )

    settings.ALK_HOSTED_BUILDER_SESSION = True
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="long-idle-build-restart"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sb-idle"
    ).attempt
    conversation = ensure_conversation(job)
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sb-idle",
        attempt=attempt,
        ttl_seconds=3600,
    )
    now = timezone.now()
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(
        state=HostedHarnessConversationLease.State.ACTIVE,
        heartbeat_at=now - timedelta(minutes=2),
        expires_at=now + timedelta(minutes=50),
    )
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        last_activity_at=now - timedelta(seconds=RUNTIME_GIVE_UP_CAP_SECONDS + 60),
        updated_at=now - timedelta(minutes=2),
    )
    scheduled = []

    counts = recover_stalled_conversations(scheduled.append)

    attempt.refresh_from_db()
    assert counts["lost"] == 0
    assert counts["restarted"] == 1
    assert scheduled == [str(conversation.id)]
    assert attempt.terminal_stage is None


@pytest.mark.django_db
def test_fail_out_of_touch_build_spares_build_that_recovered_before_lock(
    organization, settings
):
    """If event ingestion acknowledges the stuck command and refreshes the lease
    after the pre-lock snapshot is read, _fail_out_of_touch_build must re-check
    under the conversation lock and spare the recovered build."""
    from django.utils import timezone

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import (
        RUNTIME_GIVE_UP_CAP_SECONDS,
        _fail_out_of_touch_build,
        ensure_conversation,
    )

    settings.ALK_HOSTED_BUILDER_SESSION = True
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="recovered-before-lock"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sb-rec"
    ).attempt
    conversation = ensure_conversation(job)
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="sb-rec",
        attempt=attempt,
        ttl_seconds=3600,
    )
    now = timezone.now()
    stuck_at = now - timedelta(seconds=RUNTIME_GIVE_UP_CAP_SECONDS + 60)
    stuck_msg = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        sequence=1,
        role=HostedHarnessConversationMessage.Role.USER,
        state=HostedHarnessConversationMessage.State.QUEUED,
        content="Design an environment.",
        client_request_id="recovered-before-lock-msg-1",
    )
    HostedHarnessConversationMessage.no_workspace_objects.filter(
        id=stuck_msg.id
    ).update(created_at=stuck_at)
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(
        state=HostedHarnessConversationLease.State.ACTIVE,
        heartbeat_at=now - timedelta(minutes=2),
        expires_at=now + timedelta(minutes=50),
    )
    # Capture stale pre-lock snapshots before concurrent recovery updates DB.
    stale_conversation = HostedHarnessConversation.no_workspace_objects.select_related(
        "job"
    ).get(id=conversation.id)
    stale_lease = HostedHarnessConversationLease.no_workspace_objects.get(
        id=capability.lease.id
    )
    stale_oldest = HostedHarnessConversationMessage.no_workspace_objects.get(
        id=stuck_msg.id
    )

    # Simulate event ingestion acknowledging the command and heartbeating the lease.
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        command_acked_through=1,
        last_activity_at=now,
    )
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(heartbeat_at=now)

    failed = _fail_out_of_touch_build(
        stale_conversation, stale_lease, now, oldest=stale_oldest
    )

    attempt.refresh_from_db()
    assert failed is False
    assert attempt.terminal_stage is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "job_metadata",
    [
        {"design": {"kind": "scratch", "name": "Retail Banking Desk"}},
        {
            "customization": {"from_release_id": str(uuid.uuid4())},
            "design": {"kind": "customize"},
        },
    ],
)
def test_project_question_accepts_design_proposal_with_longer_prompt_and_payload(
    organization, job_metadata
):
    """Structured propose_design question_requested events on design/customization
    jobs (with >1000-char prompt and >16 KiB payload) must be accepted and set
    conversation.blocking_input."""
    from simulate.services.hosted_harness_conversation import (
        _project_question,
        ensure_conversation,
    )

    payload_in = _payload()
    payload_in["metadata"] = job_metadata
    job, _ = create_hosted_job(
        organization,
        payload_in,
        idempotency_key=f"design-proposal-large-ok-{uuid.uuid4().hex}",
    )
    conversation = ensure_conversation(job)
    question_id = uuid.uuid4()
    long_prompt = "Design outline: " + ("tool_spec " * 300)  # >3000 chars
    proposal = {
        "name": "Retail Banking Desk",
        "tools": [
            {"name": f"tool_{i}", "description": "d" * 600} for i in range(30)
        ],  # >19 KiB total payload
    }
    payload = {
        "prompt": long_prompt,
        "header": "Design proposal",
        "options": [
            "Build this: proceed with the proposed environment",
            "Change something: revise the tools or policies",
        ],
        "design_proposal": proposal,
    }
    assert len(long_prompt) > 3000
    assert len(json.dumps(payload).encode("utf-8")) > 20000

    projected = _project_question(
        conversation,
        event={"sequence": 1, "stage": "designing"},
        message_id=question_id,
        kind="question_requested",
        payload=payload,
    )

    assert projected is True
    assert conversation.state == HostedHarnessConversation.State.WAITING_FOR_USER
    assert conversation.blocking_input is not None
    assert conversation.blocking_input["message_id"] == str(question_id)
    assert conversation.blocking_input["kind"] == "question_requested"
    assert conversation.blocking_input["source"] == "chat"
    assert (
        conversation.blocking_input["design_proposal"]["name"] == "Retail Banking Desk"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("job_metadata", "kind", "bad_payload"),
    [
        ({}, "question_requested", {"prompt": "x" * 1001}),
        ({}, "question_requested", {"prompt": "ok", "blob": "z" * 16500}),
        # Non-design job cannot claim elevated caps by attaching design_proposal.
        (
            {},
            "question_requested",
            {"prompt": "x" * 2000, "design_proposal": {"x": 1}},
        ),
        (
            {"design": {"kind": "scratch"}},
            "question_requested",
            {"prompt": "x" * 1001, "design_proposal": {}},
        ),
        (
            {"design": {"kind": "scratch"}},
            "confirmation_requested",
            {"prompt": "x" * 1001, "design_proposal": {"name": "not-a-question"}},
        ),
    ],
)
def test_project_question_still_rejects_oversized_non_design_questions(
    organization, job_metadata, kind, bad_payload, caplog
):
    """Normal questions, non-design jobs stuffing design_proposal, empty
    design_proposal dicts, and confirmations keep the strict 16 KiB / 1000-char caps."""
    from simulate.services.hosted_harness_conversation import (
        _project_question,
        ensure_conversation,
    )

    payload_in = _payload()
    payload_in["metadata"] = job_metadata
    job, _ = create_hosted_job(
        organization,
        payload_in,
        idempotency_key=f"non-design-reject-{uuid.uuid4().hex}",
    )
    conversation = ensure_conversation(job)
    with caplog.at_level("WARNING"):
        projected = _project_question(
            conversation,
            event={"sequence": 1, "stage": "designing"},
            message_id=uuid.uuid4(),
            kind=kind,
            payload=bad_payload,
        )

    assert projected is False
    assert conversation.blocking_input is None
    assert "conversation_question_payload_rejected" in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize(
    "oversized_proposal_payload",
    [
        {"prompt": "p" * 32769, "design_proposal": {"name": "too-long-prompt"}},
        {
            "prompt": "Valid prompt",
            "design_proposal": {"name": "too-big-payload", "spec": "s" * 132000},
        },
    ],
)
def test_project_question_rejects_design_proposal_over_elevated_caps(
    organization, oversized_proposal_payload, caplog
):
    """Design proposals exceeding 128 KiB payload or 32,768-char text are still rejected."""
    from simulate.services.hosted_harness_conversation import (
        _project_question,
        ensure_conversation,
    )

    payload_in = _payload()
    payload_in["metadata"] = {"design": {"kind": "scratch"}}
    job, _ = create_hosted_job(
        organization,
        payload_in,
        idempotency_key=f"design-cap-reject-{uuid.uuid4().hex}",
    )
    conversation = ensure_conversation(job)
    with caplog.at_level("WARNING"):
        projected = _project_question(
            conversation,
            event={"sequence": 1, "stage": "designing"},
            message_id=uuid.uuid4(),
            kind="question_requested",
            payload=oversized_proposal_payload,
        )

    assert projected is False
    assert conversation.blocking_input is None
    assert "conversation_question_payload_rejected" in caplog.text


@pytest.mark.django_db
def test_reemitted_question_clears_stale_closed_reason_and_accepts_reply(organization):
    """When a resumed runtime (e.g., after continuing a parked customization) re-emits
    question_requested with the same message_id that was closed on turn_completed,
    _project_question must clear stale closed_reason so replying succeeds while a
    genuinely closed question remains rejected."""
    from simulate.services.hosted_harness_conversation import (
        QUESTION_CLOSED,
        _project_event,
        _project_question,
        ensure_conversation,
    )

    payload_in = _payload()
    payload_in["metadata"] = {
        "customization": {"from_release_id": str(uuid.uuid4())},
        "design": {"kind": "customize"},
    }
    job, _ = create_hosted_job(
        organization, payload_in, idempotency_key="reopen-question-after-continue"
    )
    conversation = ensure_conversation(job)
    question_id = uuid.uuid4()
    proposal_payload = {
        "prompt": "Approve the customized banking environment?",
        "options": ["Build this", "Change something"],
        "design_proposal": {"name": "Retail Banking Desk"},
    }

    # Phase A: question asked, then turn ends without an answer -> closed_reason set.
    _project_event(
        conversation,
        {
            "sequence": 1,
            "kind": "question_requested",
            "message_id": str(question_id),
            "stage": "designing",
            "payload": proposal_payload,
        },
    )
    conversation.save()
    _project_event(
        conversation,
        {"sequence": 2, "kind": "turn_completed", "payload": {}},
    )
    conversation.save()

    closed_msg = conversation.messages.get(id=question_id)
    assert closed_msg.payload.get("closed_reason") == QUESTION_CLOSED
    assert conversation.blocking_input is None

    # Replying while genuinely closed still raises 409 conversation_question_closed.
    with pytest.raises(HostedHarnessError) as closed_err:
        enqueue_message(
            job,
            content="Build this",
            client_request_id="reply-while-closed",
            kind="user_response",
            reply_to=question_id,
        )
    assert (closed_err.value.code, closed_err.value.status_code) == (
        "conversation_question_closed",
        409,
    )

    # Mismatched kind (confirmation_requested targeting a QUESTION row) and build-origin
    # question rows must be rejected rather than overwritten.
    assert (
        _project_question(
            conversation,
            event={"sequence": 3, "stage": "designing"},
            message_id=question_id,
            kind="confirmation_requested",
            payload={"prompt": "Attempt to overwrite question as confirmation"},
        )
        is False
    )
    build_question_id = uuid.uuid4()
    HostedHarnessConversationMessage.no_workspace_objects.create(
        id=build_question_id,
        conversation=conversation,
        sequence=conversation.next_message_sequence,
        role=HostedHarnessConversationMessage.Role.ASSISTANT,
        kind=HostedHarnessConversationMessage.Kind.QUESTION,
        state=HostedHarnessConversationMessage.State.COMPLETED,
        stage="validating_environment",
        content="Pick entrypoint",
        payload={
            "question_id": "q-build-1",
            "source": "build",
            "kind": "build_question",
            "title": "Pick entrypoint",
        },
    )
    conversation.next_message_sequence += 1
    conversation.save(update_fields=["next_message_sequence"])
    assert (
        _project_question(
            conversation,
            event={"sequence": 3, "stage": "designing"},
            message_id=build_question_id,
            kind="question_requested",
            payload={"prompt": "Attempt to overwrite build question"},
        )
        is False
    )
    assert conversation.messages.get(id=build_question_id).payload["source"] == "build"

    # Phase B: resumed runtime re-emits question_requested with the same message_id.
    updated_payload = {
        **proposal_payload,
        "prompt": "Approve the resumed banking environment?",
    }
    _project_event(
        conversation,
        {
            "sequence": 3,
            "kind": "question_requested",
            "message_id": str(question_id),
            "stage": "designing",
            "payload": updated_payload,
        },
    )
    conversation.save()

    reopened_msg = conversation.messages.get(id=question_id)
    assert "closed_reason" not in (reopened_msg.payload or {})
    assert reopened_msg.content == "Approve the resumed banking environment?"
    assert conversation.state == HostedHarnessConversation.State.WAITING_FOR_USER
    assert (conversation.blocking_input or {}).get("message_id") == str(question_id)

    # Reply now succeeds without raising conversation_question_closed.
    _conv, reply_msg, created = enqueue_message(
        job,
        content="Build this",
        client_request_id="reply-after-reopen",
        kind="user_response",
        reply_to=question_id,
    )
    assert created is True
    assert reply_msg.reply_to == question_id
    assert reply_msg.content == "Build this"
