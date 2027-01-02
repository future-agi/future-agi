"""Post-build check sandbox lifecycle: the check's own sandbox stops when its turn ends,
the check is requested once per build, stop-only queues start no sandbox, and chat waits
for the check's checkpoint to settle."""

from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import (
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services import chat_sandbox_cleanup, hosted_harness
from simulate.services.harness_versioning import rebuild
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_conversation import (
    PLATFORM_LANDING_WAIT_SECONDS,
    RUNTIME_GIVE_UP_SECONDS,
    RUNTIME_RETRY_BACKOFF_SECONDS,
    _is_post_build_check_command,
    enqueue_message,
    issue_conversation_capability,
    platform_landing_pending,
    record_platform_landing_refused,
    recover_stalled_conversations,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.tasks import harness_nudges as nudge_tasks
from simulate.tasks import hosted_harness_conversation as conversation_tasks
from simulate.tests.test_harness_amend_archive import NAMES
from simulate.tests.test_harness_versioning_rebuild import _send
from simulate.tests.test_hosted_harness_conversation import (
    _chat_checkpoint,
    _commit_checkpoint,
    _headers,
    _payload,
    _Storage,
)

URL = "https://platform.example"
GUEST = "/simulate/api/harness/conversations"
STOP = nudge_tasks.stop_harness_nudge_sandbox.name
ENSURE = conversation_tasks.ensure_hosted_harness_conversation_runtime.name
Lease = HostedHarnessConversationLease
Message = HostedHarnessConversationMessage
Conversation = HostedHarnessConversation


class _CleanupStorage(_Storage):
    """In-memory object store supporting list and delete for pending-stop markers."""

    def list_objects(self, _bucket, prefix="", recursive=False):
        del recursive
        return [
            SimpleNamespace(object_name=name)
            for name in sorted(self.objects)
            if name.startswith(prefix)
        ]

    def remove_object(self, _bucket, object_name):
        self.objects.pop(object_name, None)


@pytest.fixture(autouse=True)
def public_url(settings):
    settings.HARNESS_PUBLIC_BASE_URL = URL


@pytest.fixture
def storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _CleanupStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


@pytest.fixture
def inline(monkeypatch):
    """Record dispatched stop, runtime start, promotion, and nudge tasks without running them."""
    calls = []
    for task in (
        nudge_tasks.stop_harness_nudge_sandbox,
        conversation_tasks.ensure_hosted_harness_conversation_runtime,
        conversation_tasks.promote_hosted_harness_conversation_checkpoint,
        nudge_tasks.check_harness_nudges,
    ):

        def apply_async(*, args, _name=task.name, **_options):
            calls.append((_name, list(args)))

        monkeypatch.setattr(task, "apply_async", apply_async)
    return calls


def _names(calls, name):
    return [args for task, args in calls if task == name]


def _built(organization, capture):
    """A builder-session build: the job, its attempt and the platform's build message."""
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=str(uuid4()))
    capability = register_attempt(
        job.id, endpoint_base_url=URL, provider_ref="sandbox-build"
    )
    conversation, build, _ = enqueue_message(
        job,
        content="Build it",
        client_request_id=f"build-{capability.attempt.id}",
        payload={"from_platform": True},
    )
    return SimpleNamespace(
        job=job,
        attempt=capability.attempt,
        conversation=conversation,
        build=build,
        capture=capture,
    )


def _finished(ctx):
    """The build's own turn acked its message, and the build completed."""
    Message.no_workspace_objects.filter(id=ctx.build.id).update(
        state=Message.State.COMPLETED
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        command_acked_through=ctx.build.sequence
    )
    HostedHarnessJob.no_workspace_objects.filter(id=ctx.job.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=timezone.now() - timedelta(minutes=1),
    )
    ctx.job = _job(ctx)


def _job(ctx):
    return HostedHarnessJob.no_workspace_objects.get(id=ctx.job.id)


def _conversation(ctx):
    return Conversation.no_workspace_objects.get(id=ctx.conversation.id)


def _sandbox(ctx, provider_ref, *, attempt=None, after=0):
    """A sandbox's chat process holds the lease and has polled once."""
    ctx.capability = issue_conversation_capability(
        ctx.conversation,
        endpoint_base_url=URL,
        provider_ref=provider_ref,
        attempt=attempt,
        ttl_seconds=1800,
        control_only=attempt is not None,
    )
    ctx.client, ctx.headers = APIClient(), _headers(ctx.capability)
    assert _poll(ctx, after) == 200


def _poll(ctx, after):
    return ctx.client.get(
        f"{GUEST}/{ctx.conversation.id}/commands/?after={after}", **ctx.headers
    ).status_code


def _checked(organization, capture):
    """The build finished, the platform asked the check, and its sandbox polled."""
    ctx = _built(organization, capture)
    _finished(ctx)
    hosted_harness._ask_builder_to_check(str(ctx.job.id), str(ctx.attempt.id))
    ctx.check = Message.no_workspace_objects.get(
        conversation=ctx.conversation, client_request_id=f"check-{ctx.attempt.id}"
    )
    _sandbox(ctx, "sandbox-check", after=ctx.build.sequence)
    return ctx


def _post(ctx, acknowledged, *events, execute=True):
    """The guest's events, numbered on from the last one the platform took."""
    first = _conversation(ctx).event_acked_through + 1
    numbered = [
        (first + offset, kind, payload) for offset, (kind, payload) in enumerate(events)
    ]
    with ctx.capture(execute=execute) as callbacks:
        response = _send(
            ctx.client, ctx.conversation, ctx.headers, acknowledged, *numbered
        )
    assert response.status_code == 200, response.content
    return numbered, callbacks


def _turn(ctx, command, *, checkpoint=False, outcome="success", before_end=None):
    """One command's turn, start to end, optionally committing a workspace first."""
    ran = {"command_message_id": str(command.id)}
    _post(ctx, _conversation(ctx).command_acked_through, ("turn_started", ran))
    if before_end is not None:
        before_end()
    ending = []
    if checkpoint:
        body = _chat_checkpoint(NAMES, one_liner="checked")
        ending.append(
            (
                "checkpoint_committed",
                _commit_checkpoint(ctx.client, ctx.conversation, ctx.headers, body),
            )
        )
    ending.append(("turn_completed", {**ran, "outcome": outcome}))
    numbered, _ = _post(ctx, command.sequence, *ending)
    ctx.turn_sequence = numbered[-1][0]
    if checkpoint:
        ctx.checkpoint_sequence, _, committed = numbered[0]
        ctx.digest = committed["digest"]


def _lease(ctx):
    return Lease.no_workspace_objects.get(conversation=ctx.conversation)


def _gateway():
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = MagicMock(runtime_name="r", runtime_digest="d")
    return gateway


def _ensure(ctx):
    """One chat start for the conversation; provider calls are recorded."""
    gateway = _gateway()
    with (
        patch.object(gateway, "_start_chat_sandbox") as start,
        patch.object(gateway, "_delete_chat_sandbox", return_value=True) as delete,
    ):
        result = gateway.ensure_conversation_runtime(
            _job(ctx), conversation=ctx.conversation, endpoint_base_url=URL
        )
    return result, start, delete


def _publish(ctx, entry):
    """The environment's record of this conversation's published checkpoint."""
    environment = _job(ctx)
    payload = dict(environment.payload or {})
    metadata = dict(payload.get("metadata") or {})
    metadata["conversation_checkpoints"] = {str(ctx.conversation.id): entry}
    payload["metadata"] = metadata
    environment.payload = payload
    environment.save(update_fields=["payload", "updated_at"])
    ctx.job = _job(ctx)
    return ctx.job


@pytest.mark.django_db
@pytest.mark.parametrize(
    "ending", ["success", "failed", "replayed", "stop_after_the_turn"]
)
def test_the_end_of_the_platforms_turn_stops_its_sandbox(
    organization, inline, django_capture_on_commit_callbacks, ending
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    ran = {"command_message_id": str(ctx.check.id)}
    stop = None
    if ending == "replayed":
        _post(ctx, ctx.check.sequence, ("turn_completed", {**ran, "replayed": True}))
    else:
        if ending == "stop_after_the_turn":
            _post(ctx, ctx.build.sequence, ("turn_started", ran))
            stop = enqueue_message(
                ctx.job, content="", client_request_id="stop-it", kind="interrupt"
            )[1]
            _post(
                ctx,
                ctx.check.sequence,
                ("turn_completed", {**ran, "outcome": "success"}),
            )
        else:
            _turn(ctx, ctx.check, outcome=ending)

    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _conversation(ctx).state == Conversation.State.COLD
    assert _names(inline, STOP) == [[str(ctx.conversation.id), "sandbox-check"]]
    assert _poll(ctx, ctx.check.sequence) == 409
    if stop is not None:
        stop.refresh_from_db()
        assert stop.state == Message.State.COMPLETED


@pytest.mark.django_db
def test_a_stop_that_cannot_be_scheduled_retains_marker_and_is_redispatched(
    organization,
    storage,
    inline,
    django_capture_on_commit_callbacks,
    monkeypatch,
    caplog,
):
    real = nudge_tasks.schedule_sandbox_stop

    def unreachable(*_args):
        raise RuntimeError("scheduler unreachable")

    monkeypatch.setattr(nudge_tasks, "schedule_sandbox_stop", unreachable)
    ctx = _checked(organization, django_capture_on_commit_callbacks)

    with caplog.at_level(logging.ERROR):
        _turn(ctx, ctx.check)

    lease = _lease(ctx)
    assert lease.state == Lease.State.EXPIRED
    assert lease.fence_hash != "stop-unsent"
    assert _conversation(ctx).state == Conversation.State.COLD
    assert _names(inline, STOP) == []
    assert len(storage.objects) == 1
    logged = [record.getMessage() for record in caplog.records]
    assert any("harness_platform_turn_sandbox_stop_failed" in line for line in logged)
    assert not any("harness_nudge_turn_event_failed" in line for line in logged)

    monkeypatch.setattr(nudge_tasks, "schedule_sandbox_stop", real)
    chat_sandbox_cleanup.retry_pending_sandbox_stops()

    assert _names(inline, STOP) == [[str(ctx.conversation.id), "sandbox-check"]]
    chat_sandbox_cleanup.clear_completed_sandbox_stop(
        str(ctx.conversation.id), "sandbox-check"
    )
    assert storage.objects == {}


@pytest.mark.django_db
def test_a_stop_during_the_check_stops_its_sandbox_when_the_turn_ends(
    organization, inline, django_capture_on_commit_callbacks
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    ran = {"command_message_id": str(ctx.check.id)}
    _post(ctx, ctx.build.sequence, ("turn_started", ran))
    interrupt = enqueue_message(
        ctx.job, content="", client_request_id="stop-it", kind="interrupt"
    )[1]
    _post(
        ctx,
        ctx.build.sequence,
        ("turn_interrupted", {**ran, "interrupt_message_id": str(interrupt.id)}),
    )
    assert _names(inline, STOP) == []
    assert _lease(ctx).state == Lease.State.ACTIVE

    _post(
        ctx,
        interrupt.sequence,
        ("turn_completed", {**ran, "outcome": "interrupted"}),
    )

    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _names(inline, STOP) == [[str(ctx.conversation.id), "sandbox-check"]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    [
        "build_turn",
        "person_waiting",
        "reply_under_way",
        "reply_under_way_with_stop",
        "question_open",
        "question_open_with_stop",
        "person_turn",
    ],
)
def test_the_sandbox_is_kept(
    organization, inline, django_capture_on_commit_callbacks, case
):
    expected_state = Conversation.State.WARM_IDLE
    stop = None
    if case == "build_turn":
        ctx = _built(organization, django_capture_on_commit_callbacks)
        _sandbox(ctx, "sandbox-build", attempt=ctx.attempt)
        _turn(ctx, ctx.build)
    elif case == "person_turn":
        ctx = _built(organization, django_capture_on_commit_callbacks)
        _finished(ctx)
        person = enqueue_message(ctx.job, content="hi", client_request_id="p0")[1]
        _sandbox(ctx, "sandbox-chat", after=ctx.build.sequence)
        _turn(ctx, person)
    elif case == "person_waiting":
        ctx = _checked(organization, django_capture_on_commit_callbacks)
        _turn(
            ctx,
            ctx.check,
            before_end=lambda: enqueue_message(
                ctx.job, content="hi", client_request_id="p1"
            ),
        )
        waiting = Message.no_workspace_objects.get(
            conversation=ctx.conversation, client_request_id="p1"
        )
        assert waiting.state == Message.State.QUEUED
        assert waiting.sequence > _conversation(ctx).command_acked_through
    else:
        ctx = _checked(organization, django_capture_on_commit_callbacks)
        ran = {"command_message_id": str(ctx.check.id)}
        _post(ctx, ctx.build.sequence, ("turn_started", ran))
        _, callbacks = _post(
            ctx,
            ctx.check.sequence,
            ("turn_completed", {**ran, "outcome": "success"}),
            execute=False,
        )
        if case in ("reply_under_way", "reply_under_way_with_stop"):
            expected_state = Conversation.State.RESPONDING
            Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
                state=expected_state
            )
            if case == "reply_under_way_with_stop":
                stop = enqueue_message(
                    ctx.job, content="", client_request_id="stop-it", kind="interrupt"
                )[1]
        else:
            expected_state = Conversation.State.WAITING_FOR_USER
            Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
                blocking_input={
                    "message_id": str(uuid4()),
                    "kind": "question_requested",
                },
                state=expected_state,
            )
            if case == "question_open_with_stop":
                stop = enqueue_message(
                    ctx.job, content="", client_request_id="stop-it", kind="interrupt"
                )[1]
        for callback in callbacks:
            callback()

    assert _lease(ctx).state == Lease.State.ACTIVE
    assert _names(inline, STOP) == []
    assert _conversation(ctx).state == expected_state
    if stop is not None:
        stop.refresh_from_db()
        assert stop.state == Message.State.QUEUED


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("client_request_id", "kind", "payload"),
    [
        (
            "fix-123-variations",
            "fix_variations",
            {"from_platform": True, "land_on_turn_complete": True},
        ),
        ("evidence-123", "user_message", {"from_platform": True}),
        ("check-spoof-user", "user_message", {}),
        ("check-spoof-kind", "post_build_check", {}),
        ("check-spoof-false", "post_build_check", {"from_platform": False}),
    ],
    ids=[
        "agent_fix_variations",
        "evidence_drafts",
        "http_spoof_check_id",
        "http_spoof_check_kind",
        "http_spoof_from_platform_false",
    ],
)
def test_non_check_and_spoofed_commands_do_not_trigger_post_build_check_stop(
    organization,
    inline,
    django_capture_on_commit_callbacks,
    client_request_id,
    kind,
    payload,
):
    ctx = _built(organization, django_capture_on_commit_callbacks)
    _finished(ctx)
    command = enqueue_message(
        ctx.job,
        content="not a post-build check",
        client_request_id=client_request_id,
        kind=kind,
        payload=payload,
    )[1]
    assert rebuild._is_post_build_check(command) is False
    assert _is_post_build_check_command(command) is False

    _sandbox(ctx, "sandbox-keep", after=ctx.build.sequence)
    _turn(ctx, command)

    assert _lease(ctx).state == Lease.State.ACTIVE
    assert _names(inline, STOP) == []


@pytest.mark.django_db
def test_post_build_check_on_changed_agent_stops_and_waits_for_landing(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: False)
    ensured_before = len(_names(inline, ENSURE))

    _turn(
        ctx,
        ctx.check,
        checkpoint=True,
        outcome="success",
        before_end=lambda: enqueue_message(
            ctx.job, content="run next", client_request_id="p1"
        ),
    )

    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _conversation(ctx).state == Conversation.State.COLD
    assert _names(inline, STOP) == [[str(ctx.conversation.id), "sandbox-check"]]
    assert (
        platform_landing_pending(job=_job(ctx), conversation=_conversation(ctx)) is True
    )
    # Must not restart while the check's checkpoint is still pending promotion.
    assert _names(inline, ENSURE)[ensured_before:] == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("outcome", "checkpoint"),
    [("failed", False), ("success", False)],
    ids=["failed_check", "zero_checkpoint_success"],
)
def test_post_build_check_on_changed_agent_wakes_waiting_message_without_pending_landing(
    organization,
    storage,
    inline,
    django_capture_on_commit_callbacks,
    monkeypatch,
    outcome,
    checkpoint,
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: False)
    ensured_before = len(_names(inline, ENSURE))

    _turn(
        ctx,
        ctx.check,
        checkpoint=checkpoint,
        outcome=outcome,
        before_end=lambda: enqueue_message(
            ctx.job, content="run next", client_request_id="p1"
        ),
    )

    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _conversation(ctx).state == Conversation.State.COLD
    assert _names(inline, STOP) == [[str(ctx.conversation.id), "sandbox-check"]]
    assert (
        platform_landing_pending(job=_job(ctx), conversation=_conversation(ctx))
        is False
    )
    assert _names(inline, ENSURE)[ensured_before:] == [[str(ctx.conversation.id), URL]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "second_ask", ["while_the_check_waits", "after_the_check_ended"]
)
def test_the_check_is_asked_for_once_per_build(
    organization, inline, django_capture_on_commit_callbacks, second_ask
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    if second_ask == "after_the_check_ended":
        _turn(ctx, ctx.check)
        assert _lease(ctx).state == Lease.State.EXPIRED

    hosted_harness._ask_builder_to_check(str(ctx.job.id), str(ctx.attempt.id))

    assert (
        Message.no_workspace_objects.filter(
            conversation=ctx.conversation, client_request_id__startswith="check-"
        ).count()
        == 1
    )
    assert _names(inline, ENSURE) == [[str(ctx.conversation.id), URL]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "queue",
    [
        ["interrupt"],
        ["cancel_operation"],
        ["interrupt", "user_message"],
        ["user_message"],
        "live_runtime",
        "live_elsewhere",
    ],
    ids=[
        "interrupt",
        "cancel",
        "interrupt_then_message",
        "message",
        "live_runtime",
        "live_elsewhere",
    ],
)
def test_a_stop_with_nothing_running_starts_no_sandbox(
    organization, inline, django_capture_on_commit_callbacks, queue
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    _turn(ctx, ctx.check)
    assert (
        platform_landing_pending(job=_job(ctx), conversation=ctx.conversation) is False
    )
    live = None
    elsewhere = queue == "live_elsewhere"
    if queue in ("live_runtime", "live_elsewhere"):
        live = issue_conversation_capability(
            ctx.conversation,
            endpoint_base_url=URL,
            provider_ref="sandbox-build" if elsewhere else "sandbox-live",
            attempt=ctx.attempt if elsewhere else None,
            ttl_seconds=3600,
            control_only=elsewhere,
        ).lease
        Lease.no_workspace_objects.filter(id=live.id).update(
            state=Lease.State.ACTIVE, heartbeat_at=timezone.now()
        )
        queue = ["interrupt"]
    messages = [
        enqueue_message(
            ctx.job,
            content="" if kind != "user_message" else "run them",
            client_request_id=f"q{index}",
            kind=kind,
        )[1]
        for index, kind in enumerate(queue)
    ]

    result, start, _delete = _ensure(ctx)

    states = {
        message.payload["command_kind"]: Message.no_workspace_objects.get(
            id=message.id
        ).state
        for message in messages
    }
    if elsewhere:
        assert states == {"interrupt": Message.State.QUEUED}
        assert _conversation(ctx).state != Conversation.State.COLD
        start.assert_called_once()
    elif live is not None:
        assert result.id == live.id
        start.assert_not_called()
        assert states == {"interrupt": Message.State.QUEUED}
    elif "user_message" in queue:
        start.assert_called_once()
        assert set(states.values()) == {Message.State.QUEUED}
    else:
        assert result is None
        start.assert_not_called()
        assert set(states.values()) == {Message.State.COMPLETED}
        assert _conversation(ctx).state == Conversation.State.COLD


def _stale_chat_sandbox(organization, capture):
    """A person's chat in a sandbox of its own that has idled out: the lease is still
    ACTIVE on paper, its heartbeat and deadline have run out, nothing is waiting."""
    ctx = _built(organization, capture)
    _finished(ctx)
    first = enqueue_message(ctx.job, content="hi", client_request_id="p0")[1]
    _sandbox(ctx, "sandbox-chat", after=ctx.build.sequence)
    _turn(ctx, first)
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        heartbeat_at=timezone.now() - timedelta(minutes=31),
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    assert _lease(ctx).state == Lease.State.ACTIVE
    return ctx


@pytest.mark.django_db
def test_a_stop_with_nothing_running_retires_the_stale_chat_sandbox(
    organization, inline, django_capture_on_commit_callbacks
):
    ctx = _stale_chat_sandbox(organization, django_capture_on_commit_callbacks)
    stop = enqueue_message(
        ctx.job, content="", client_request_id="stop-it", kind="interrupt"
    )[1]

    result, start, delete = _ensure(ctx)

    assert result is None
    start.assert_not_called()
    stop.refresh_from_db()
    assert stop.state == Message.State.COMPLETED
    delete.assert_called_once_with("sandbox-chat", ctx.conversation.id)
    assert _lease(ctx).state == Lease.State.EXPIRED


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["late_after_the_checks_retire", "stale_sandbox"])
def test_an_ensure_with_nothing_queued_starts_no_sandbox(
    organization, inline, django_capture_on_commit_callbacks, case
):
    if case == "stale_sandbox":
        ctx = _stale_chat_sandbox(organization, django_capture_on_commit_callbacks)
    else:
        ctx = _checked(organization, django_capture_on_commit_callbacks)
        _turn(ctx, ctx.check)
        assert _lease(ctx).state == Lease.State.EXPIRED
    assert (
        platform_landing_pending(job=_job(ctx), conversation=ctx.conversation) is False
    )

    first = _ensure(ctx)
    second = _ensure(ctx)

    for result, start, _delete in (first, second):
        assert result is None
        start.assert_not_called()
    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _conversation(ctx).state != Conversation.State.STARTING
    if case == "stale_sandbox":
        first[2].assert_called_once_with("sandbox-chat", ctx.conversation.id)
        second[2].assert_not_called()


@pytest.mark.django_db
def test_a_landing_wakeup_sent_while_a_start_runs_still_starts_the_chat(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    from simulate.services import hosted_harness_conversation as conversation_module

    ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    enqueue_message(ctx.job, content="run them", client_request_id="p1")
    running = f"hosted-conversation-runtime-{ctx.conversation.id}"
    asked = []

    def apply_async(*, args, task_id=None, **_options):
        if task_id != running:
            asked.append((task_id, list(args)))

    monkeypatch.setattr(
        conversation_tasks.ensure_hosted_harness_conversation_runtime,
        "apply_async",
        apply_async,
    )
    real = conversation_module.platform_landing_pending
    reads = []

    def read_then_settle(*args, **kwargs):
        value = real(*args, **kwargs)
        reads.append(value)
        if len(reads) == 1:
            _publish(ctx, {"digest": ctx.digest, "sequence": ctx.checkpoint_sequence})
            conversation_module.start_chat_after_platform_landing(
                conversation_id=str(ctx.conversation.id),
                turn_sequence=ctx.turn_sequence,
            )
        return value

    monkeypatch.setattr(
        conversation_module, "platform_landing_pending", read_then_settle
    )

    started = _ensure(ctx)[1].called
    if not started:
        assert asked == [
            (
                f"{running}-landing-{ctx.turn_sequence}",
                [str(ctx.conversation.id), URL],
            )
        ]
        started = _ensure(ctx)[1].called

    assert started


def _checked_with_files(organization, capture):
    """The check's turn succeeded after committing a workspace; nothing published yet."""
    ctx = _checked(organization, capture)
    _turn(ctx, ctx.check, checkpoint=True)
    return ctx


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    ["unpublished", "published", "past_the_wait", "build_turn_only", "cleanup_retried"],
)
def test_chat_start_waits_for_the_checks_files(
    organization, storage, inline, django_capture_on_commit_callbacks, case
):
    if case == "build_turn_only":
        ctx = _built(organization, django_capture_on_commit_callbacks)
        _sandbox(ctx, "sandbox-build", attempt=ctx.attempt)
        _turn(ctx, ctx.build, checkpoint=True)
        _finished(ctx)
    else:
        ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    if case == "published":
        _publish(ctx, {"digest": ctx.digest, "sequence": ctx.checkpoint_sequence})
    elif case == "past_the_wait":
        HostedHarnessConversationEvent.no_workspace_objects.filter(
            conversation=ctx.conversation, sequence=ctx.turn_sequence
        ).update(
            created_at=timezone.now()
            - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
        )
    elif case == "cleanup_retried":
        HostedHarnessJob.no_workspace_objects.filter(id=ctx.job.id).update(
            terminal_at=timezone.now() + timedelta(seconds=1)
        )
    person = enqueue_message(ctx.job, content="run them", client_request_id="p1")[1]

    result, start, delete = _ensure(ctx)

    if case in ("unpublished", "cleanup_retried"):
        assert result is None
        start.assert_not_called()
        person.refresh_from_db()
        assert person.state == Message.State.QUEUED
    else:
        start.assert_called_once()
    if case == "published":
        delete.assert_called_once_with("sandbox-check", ctx.conversation.id)


@pytest.mark.django_db
@pytest.mark.parametrize("settled", ["refused", "environment_not_completed"])
def test_the_wait_ends_when_the_publish_cannot_land(
    organization, storage, inline, django_capture_on_commit_callbacks, settled
):
    ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    assert (
        platform_landing_pending(job=_job(ctx), conversation=ctx.conversation) is True
    )

    if settled == "refused":
        earlier = {
            "digest": "sha256:" + "0" * 64,
            "sequence": ctx.checkpoint_sequence - 1,
            "draft_basis": {"token": "t0"},
        }
        _publish(ctx, earlier)
        assert (
            platform_landing_pending(job=_job(ctx), conversation=ctx.conversation)
            is True
        )
        record_platform_landing_refused(
            conversation_id=str(ctx.conversation.id), turn_sequence=ctx.turn_sequence
        )
        assert _job(ctx).payload["metadata"]["conversation_checkpoints"] == {
            str(ctx.conversation.id): {
                **earlier,
                "refused_sequence": ctx.checkpoint_sequence,
            }
        }
    else:
        HostedHarnessJob.no_workspace_objects.filter(id=ctx.job.id).update(
            state=HostedHarnessJob.State.FAILED
        )

    assert (
        platform_landing_pending(job=_job(ctx), conversation=ctx.conversation) is False
    )


@pytest.mark.django_db
def test_the_wait_ends_just_past_its_bound(
    organization, storage, inline, django_capture_on_commit_callbacks
):
    ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    turn = HostedHarnessConversationEvent.no_workspace_objects.get(
        conversation=ctx.conversation, sequence=ctx.turn_sequence
    )
    bound = turn.created_at + timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS)
    assert PLATFORM_LANDING_WAIT_SECONDS == (
        RUNTIME_GIVE_UP_SECONDS - 2 * RUNTIME_RETRY_BACKOFF_SECONDS
    )

    assert (
        platform_landing_pending(
            job=_job(ctx), conversation=ctx.conversation, now=bound
        )
        is True
    )
    assert (
        platform_landing_pending(
            job=_job(ctx),
            conversation=ctx.conversation,
            now=bound + timedelta(microseconds=1),
        )
        is False
    )


@pytest.mark.django_db
def test_a_message_sent_after_the_check_starts_when_its_publish_never_settles(
    organization, storage, inline, django_capture_on_commit_callbacks
):
    ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    _, person, _ = enqueue_message(ctx.job, content="run them", client_request_id="p1")
    starts = []

    def schedule(conversation_id):
        assert conversation_id == str(ctx.conversation.id)
        starts.append(_ensure(ctx)[1].called)

    def sweep(after_turn, *, last_asked):
        turn_at = timezone.now() - timedelta(seconds=after_turn)
        HostedHarnessConversationEvent.no_workspace_objects.filter(
            conversation=ctx.conversation, sequence=ctx.turn_sequence
        ).update(created_at=turn_at)
        Message.no_workspace_objects.filter(id=person.id).update(
            created_at=turn_at + timedelta(seconds=30)
        )
        Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
            updated_at=turn_at + timedelta(seconds=last_asked)
        )
        return recover_stalled_conversations(schedule)

    last = PLATFORM_LANDING_WAIT_SECONDS - 10
    held = sweep(last, last_asked=last - RUNTIME_RETRY_BACKOFF_SECONDS - 1)
    released = sweep(last + RUNTIME_RETRY_BACKOFF_SECONDS + 1, last_asked=last)

    assert (held["restarted"], held["abandoned"]) == (1, 0)
    assert (released["restarted"], released["abandoned"]) == (1, 0)
    assert starts == [False, True]
    person.refresh_from_db()
    assert person.state == Message.State.QUEUED


REFUSALS = {
    "refused_reported": "conversation_checkpoint_stale",
    "refused_unreported": "conversation_checkpoint_conflict",
}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    ["landed", *REFUSALS, "nothing_waiting", "person_turn", "live_runtime"],
)
def test_a_settled_check_starts_the_waiting_chat(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch, case
):
    if case == "person_turn":
        ctx = _built(organization, django_capture_on_commit_callbacks)
        _finished(ctx)
        first = enqueue_message(ctx.job, content="hi", client_request_id="p0")[1]
        _sandbox(ctx, "sandbox-chat", after=ctx.build.sequence)
        _turn(ctx, first, checkpoint=True)
    else:
        ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    if case == "live_runtime":
        _live_sandbox(ctx)
    if case != "nothing_waiting":
        _, waiting, _ = enqueue_message(
            ctx.job, content="run them", client_request_id="p1"
        )
        assert waiting.state == Message.State.QUEUED
        assert waiting.sequence > _conversation(ctx).command_acked_through

    reported = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_conversation.report_checkpoint_rejection",
        lambda conversation_id, message: reported.append((conversation_id, message)),
    )

    def landed(_conversation_id, _turn_sequence):
        return _publish(
            ctx, {"digest": ctx.digest, "sequence": ctx.checkpoint_sequence}
        )

    def refused(_conversation_id, _turn_sequence):
        raise HostedHarnessError(REFUSALS[case], "refused", status_code=409)

    monkeypatch.setattr(
        "simulate.services.hosted_harness_conversation.promote_turn_checkpoint",
        refused if case in REFUSALS else landed,
    )
    waits_at_start = []
    record = conversation_tasks.ensure_hosted_harness_conversation_runtime.apply_async

    def apply_async(*, args, **options):
        waits_at_start.append(
            platform_landing_pending(job=_job(ctx), conversation=ctx.conversation)
        )
        record(args=args, **options)

    monkeypatch.setattr(
        conversation_tasks.ensure_hosted_harness_conversation_runtime,
        "apply_async",
        apply_async,
    )
    before = len(_names(inline, ENSURE))

    conversation_tasks.promote_hosted_harness_conversation_checkpoint._original_func(
        str(ctx.conversation.id), ctx.turn_sequence
    )

    started = _names(inline, ENSURE)[before:]
    if case in ("nothing_waiting", "person_turn", "live_runtime"):
        assert started == []
        return
    assert started == [[str(ctx.conversation.id), URL]]
    assert waits_at_start == [False]
    assert reported == (
        [(str(ctx.conversation.id), "refused")] if case == "refused_reported" else []
    )
    if case in REFUSALS:
        entry = _job(ctx).payload["metadata"]["conversation_checkpoints"]
        assert entry[str(ctx.conversation.id)] == {
            "refused_sequence": ctx.checkpoint_sequence
        }
    _result, start, _delete = _ensure(ctx)
    start.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["present", "already_gone", "provider_down"])
def test_the_stop_step_deletes_the_sandbox(storage, monkeypatch, provider):
    deleted = []

    class Provider:
        def get(self, provider_ref, request_timeout):
            del request_timeout
            if provider == "already_gone":
                raise SandboxNotFoundError("gone", status_code=404)
            return SimpleNamespace(id=provider_ref)

        def delete(self, handle, timeout, wait):
            del timeout, wait
            if provider == "provider_down":
                raise RuntimeError("provider down")
            deleted.append(handle.id)
            return True

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.get_sandbox_provider",
        lambda: Provider(),
    )

    stop = nudge_tasks.stop_harness_nudge_sandbox._original_func
    if provider == "provider_down":
        with pytest.raises(
            RuntimeError, match="The provider did not confirm chat sandbox deletion."
        ):
            stop(str(uuid4()), "sandbox-check")
        assert deleted == []
        return
    result = stop(str(uuid4()), "sandbox-check")
    assert result == "stopped"
    assert deleted == (["sandbox-check"] if provider == "present" else [])


def _not_kept_lines(ctx):
    return list(
        Message.no_workspace_objects.filter(
            conversation=ctx.conversation,
            role=Message.Role.ASSISTANT,
            content__contains="were not kept",
        )
    )


def _fenced(ctx):
    entry = (
        ((_job(ctx).payload or {}).get("metadata") or {}).get(
            "conversation_checkpoints"
        )
        or {}
    ).get(str(ctx.conversation.id)) or {}
    return "refused_sequence" in entry


def _past_the_wait(ctx):
    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=ctx.turn_sequence
    ).update(
        created_at=timezone.now() - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
    )


def _live_sandbox(ctx, provider_ref="sandbox-live"):
    """A chat sandbox of its own that still polls."""
    lease = issue_conversation_capability(
        ctx.conversation,
        endpoint_base_url=URL,
        provider_ref=provider_ref,
        attempt=None,
        ttl_seconds=3600,
    ).lease
    Lease.no_workspace_objects.filter(id=lease.id).update(
        state=Lease.State.ACTIVE, heartbeat_at=timezone.now()
    )
    return lease


@pytest.mark.django_db
def test_a_kept_warm_sandbox_past_the_wait_gives_up_on_nothing(
    organization, storage, inline, django_capture_on_commit_callbacks
):
    ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    live = _live_sandbox(ctx)
    enqueue_message(ctx.job, content="run them", client_request_id="p1")
    _past_the_wait(ctx)

    result, start, _delete = _ensure(ctx)

    assert result.id == live.id
    start.assert_not_called()
    assert _not_kept_lines(ctx) == []
    assert not _fenced(ctx)


@pytest.mark.django_db
def test_a_repeated_ensure_with_nothing_queued_past_the_wait_gives_up_on_nothing(
    organization, storage, inline, django_capture_on_commit_callbacks
):
    ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    _past_the_wait(ctx)

    for _ in range(2):
        result, start, _delete = _ensure(ctx)
        assert result is None
        start.assert_not_called()

    assert _not_kept_lines(ctx) == []
    assert not _fenced(ctx)


@pytest.mark.django_db
def test_a_live_sandbox_of_another_agent_is_not_replaced_by_an_idle_one(
    organization, inline, django_capture_on_commit_callbacks, monkeypatch
):
    ctx = _built(organization, django_capture_on_commit_callbacks)
    _finished(ctx)
    _live_sandbox(ctx)
    before = _conversation(ctx).state
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: False)

    first = _ensure(ctx)
    second = _ensure(ctx)

    for result, start, _delete in (first, second):
        assert result is None
        start.assert_not_called()
    first[2].assert_called_once_with("sandbox-live", ctx.conversation.id)
    second[2].assert_not_called()
    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _conversation(ctx).state == before


def _live_other_agents_sandbox(ctx, monkeypatch):
    ctx_lease = _live_sandbox(ctx)
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: False)
    return ctx_lease


def _failing_gateway():
    gateway = _gateway()
    gateway.client.delete.side_effect = RuntimeError("provider down")
    return gateway


@pytest.mark.django_db
def test_a_retired_sandbox_that_could_not_be_deleted_hands_off_to_detached_stop(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    ctx = _built(organization, django_capture_on_commit_callbacks)
    _finished(ctx)
    _live_other_agents_sandbox(ctx, monkeypatch)
    gateway = _failing_gateway()

    with patch.object(gateway, "_start_chat_sandbox") as start:
        result = gateway.ensure_conversation_runtime(
            _job(ctx), conversation=ctx.conversation, endpoint_base_url=URL
        )

    assert result is None
    start.assert_not_called()
    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _lease(ctx).fence_hash != "stop-unsent"
    assert len(storage.objects) == 1
    assert _names(inline, STOP) == [[str(ctx.conversation.id), "sandbox-live"]]


@pytest.mark.django_db
def test_a_replaced_sandbox_that_could_not_be_deleted_hands_off_to_detached_stop(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    ctx = _built(organization, django_capture_on_commit_callbacks)
    _finished(ctx)
    _live_other_agents_sandbox(ctx, monkeypatch)
    enqueue_message(ctx.job, content="hi", client_request_id="p1")
    gateway = _failing_gateway()

    with patch.object(gateway, "_start_chat_sandbox") as start:
        gateway.ensure_conversation_runtime(
            _job(ctx), conversation=ctx.conversation, endpoint_base_url=URL
        )

    start.assert_called_once()
    assert len(storage.objects) == 1
    assert _names(inline, STOP) == [[str(ctx.conversation.id), "sandbox-live"]]


def _checked_with_mid_check_message_and_agent_change(
    organization, capture, monkeypatch, *, checkpoint=True, outcome="success"
):
    """Run a post-build check whose wanted agent changed mid-check while a person's
    message waited in the queue; returns ``(ctx, person, turn)``."""
    ctx = _checked(organization, capture)
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: False)
    queued: list[Message] = []

    def queue_person():
        queued.append(
            enqueue_message(ctx.job, content="run next", client_request_id="p1")[1]
        )

    _turn(
        ctx,
        ctx.check,
        checkpoint=checkpoint,
        outcome=outcome,
        before_end=queue_person,
    )
    assert _lease(ctx).state == Lease.State.EXPIRED
    turn = HostedHarnessConversationEvent.no_workspace_objects.get(
        conversation=ctx.conversation, sequence=ctx.turn_sequence
    )
    return ctx, queued[0], turn


@pytest.mark.django_db
def test_message_queued_during_changed_agent_check_is_not_abandoned_while_publishing(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    from simulate.services.hosted_harness_conversation import _abandon_outstanding

    ctx, person, turn = _checked_with_mid_check_message_and_agent_change(
        organization, django_capture_on_commit_callbacks, monkeypatch
    )
    now = timezone.now()
    turn_at = now - timedelta(seconds=60)
    HostedHarnessConversationEvent.no_workspace_objects.filter(pk=turn.pk).update(
        created_at=turn_at
    )
    Message.no_workspace_objects.filter(id=person.id).update(
        created_at=now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 120)
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        updated_at=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS + 5)
    )
    person.refresh_from_db()

    assert rebuild.holds_conversation(_conversation(ctx)) is True
    assert rebuild.waiting_since(_conversation(ctx), person) == turn_at

    starts = []

    def schedule(conversation_id):
        assert conversation_id == str(ctx.conversation.id)
        starts.append(_ensure(ctx)[1].called)

    counts = recover_stalled_conversations(schedule)
    assert (counts["restarted"], counts["abandoned"]) == (1, 0)
    assert starts == [False]
    assert _abandon_outstanding(ctx.conversation.id) == 0
    person.refresh_from_db()
    assert person.state == Message.State.QUEUED


@pytest.mark.django_db
def test_message_queued_during_changed_agent_check_starts_when_publish_never_settles_and_gives_up_after_margin(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    ctx, person, turn = _checked_with_mid_check_message_and_agent_change(
        organization, django_capture_on_commit_callbacks, monkeypatch
    )
    starts = []

    def schedule(conversation_id):
        assert conversation_id == str(ctx.conversation.id)
        starts.append(_ensure(ctx)[1].called)

    def sweep(after_turn, *, last_asked):
        turn_at = timezone.now() - timedelta(seconds=after_turn)
        HostedHarnessConversationEvent.no_workspace_objects.filter(pk=turn.pk).update(
            created_at=turn_at
        )
        # Queued 4 minutes before the check ended, so the message itself is already
        # past RUNTIME_GIVE_UP_SECONDS while publish is still pending.
        Message.no_workspace_objects.filter(id=person.id).update(
            created_at=turn_at - timedelta(minutes=4)
        )
        Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
            updated_at=turn_at + timedelta(seconds=last_asked)
        )
        return recover_stalled_conversations(schedule)

    last = PLATFORM_LANDING_WAIT_SECONDS - 10
    held = sweep(last, last_asked=last - RUNTIME_RETRY_BACKOFF_SECONDS - 1)
    assert (held["restarted"], held["abandoned"]) == (1, 0)
    assert starts == [False]
    person.refresh_from_db()
    assert person.state == Message.State.QUEUED

    # Past PLATFORM_LANDING_WAIT_SECONDS, still inside the post-check give-up margin:
    # sweep schedules start, which fences the expired publish and starts the new sandbox.
    released = sweep(last + RUNTIME_RETRY_BACKOFF_SECONDS + 1, last_asked=last)
    assert (released["restarted"], released["abandoned"]) == (1, 0)
    assert starts == [False, True]
    assert _fenced(ctx) is True
    assert len(_not_kept_lines(ctx)) == 1
    person.refresh_from_db()
    assert person.state == Message.State.QUEUED

    # If the restarted sandbox also dies and we cross RUNTIME_GIVE_UP_SECONDS past
    # the check's completion, the message is cleanly abandoned rather than held forever.
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.EXPIRED
    )
    past = RUNTIME_GIVE_UP_SECONDS + 10
    abandoned = sweep(past, last_asked=past - RUNTIME_RETRY_BACKOFF_SECONDS - 1)
    assert (abandoned["restarted"], abandoned["abandoned"]) == (0, 1)
    person.refresh_from_db()
    assert person.state == Message.State.FAILED


@pytest.mark.django_db
def test_message_queued_during_long_changed_agent_check_survives_sweep_after_landing_settles(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    ctx, person, turn = _checked_with_mid_check_message_and_agent_change(
        organization, django_capture_on_commit_callbacks, monkeypatch
    )
    _publish(ctx, {"digest": ctx.digest, "sequence": ctx.checkpoint_sequence})
    assert (
        platform_landing_pending(job=_job(ctx), conversation=_conversation(ctx))
        is False
    )

    now = timezone.now()
    HostedHarnessConversationEvent.no_workspace_objects.filter(pk=turn.pk).update(
        created_at=now - timedelta(seconds=30)
    )
    Message.no_workspace_objects.filter(id=person.id).update(
        created_at=now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 120)
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        updated_at=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS + 5)
    )
    starts = []
    counts = recover_stalled_conversations(
        lambda _cid: starts.append(_ensure(ctx)[1].called)
    )

    assert (counts["restarted"], counts["abandoned"]) == (1, 0)
    assert starts == [True]
    person.refresh_from_db()
    assert person.state == Message.State.QUEUED


@pytest.mark.django_db
def test_message_queued_during_long_failed_changed_agent_check_gets_fresh_wait_window(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    ctx, person, turn = _checked_with_mid_check_message_and_agent_change(
        organization,
        django_capture_on_commit_callbacks,
        monkeypatch,
        checkpoint=False,
        outcome="failed",
    )
    now = timezone.now()
    HostedHarnessConversationEvent.no_workspace_objects.filter(pk=turn.pk).update(
        created_at=now - timedelta(seconds=30)
    )
    Message.no_workspace_objects.filter(id=person.id).update(
        created_at=now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 120)
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        updated_at=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS + 5)
    )
    starts = []
    counts = recover_stalled_conversations(
        lambda _cid: starts.append(_ensure(ctx)[1].called)
    )

    assert (counts["restarted"], counts["abandoned"]) == (1, 0)
    assert starts == [True]
    person.refresh_from_db()
    assert person.state == Message.State.QUEUED


@pytest.mark.django_db
def test_message_sent_after_check_keeps_its_own_wait_clock_and_abandons_after_give_up(
    organization, storage, inline, django_capture_on_commit_callbacks
):
    ctx = _checked_with_files(organization, django_capture_on_commit_callbacks)
    _publish(ctx, {"digest": ctx.digest, "sequence": ctx.checkpoint_sequence})
    _, person, _ = enqueue_message(
        ctx.job, content="later", client_request_id="p-later"
    )

    now = timezone.now()
    turn_at = now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 600)
    msg_at = now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 10)
    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=ctx.turn_sequence
    ).update(created_at=turn_at)
    Message.no_workspace_objects.filter(id=person.id).update(created_at=msg_at)
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        updated_at=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS + 5)
    )
    person.refresh_from_db()

    assert rebuild.waiting_since(_conversation(ctx), person) == msg_at
    assert rebuild.holds_conversation(_conversation(ctx)) is False

    starts = []
    counts = recover_stalled_conversations(lambda _cid: starts.append(True))
    assert (counts["restarted"], counts["abandoned"]) == (0, 1)
    assert starts == []
    person.refresh_from_db()
    assert person.state == Message.State.FAILED


@pytest.mark.django_db
def test_abandon_outstanding_rechecks_holds_conversation_under_lock(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    from simulate.services import hosted_harness_conversation as conversation_service

    ctx, person, _turn = _checked_with_mid_check_message_and_agent_change(
        organization, django_capture_on_commit_callbacks, monkeypatch
    )
    monkeypatch.setattr(
        conversation_service, "_past_give_up", lambda *_args, **_kwargs: True
    )

    assert conversation_service._abandon_outstanding(ctx.conversation.id) == 0
    person.refresh_from_db()
    assert person.state == Message.State.QUEUED


@pytest.mark.django_db
def test_second_message_queued_during_long_check_keeps_post_check_clock_after_first_is_answered(
    organization, storage, inline, django_capture_on_commit_callbacks, monkeypatch
):
    """Two messages queued during a long check: answering the first must not reset
    the second's give-up clock back to its creation time if the sandbox then dies."""
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: False)
    queued: list[Message] = []

    def queue_two():
        queued.append(
            enqueue_message(ctx.job, content="first", client_request_id="p1")[1]
        )
        queued.append(
            enqueue_message(ctx.job, content="second", client_request_id="p2")[1]
        )

    _turn(ctx, ctx.check, checkpoint=True, before_end=queue_two)
    check_turn = HostedHarnessConversationEvent.no_workspace_objects.get(
        conversation=ctx.conversation, sequence=ctx.turn_sequence
    )
    _publish(ctx, {"digest": ctx.digest, "sequence": ctx.checkpoint_sequence})

    # New sandbox takes the conversation on the wanted agent, answers only the first
    # message, and dies before taking the second.
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: True)
    _sandbox(ctx, "sandbox-next", after=ctx.check.sequence)
    first, second = queued
    _turn(ctx, first)
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.EXPIRED
    )

    now = timezone.now()
    check_turn_at = now - timedelta(seconds=60)
    HostedHarnessConversationEvent.no_workspace_objects.filter(pk=check_turn.pk).update(
        created_at=check_turn_at
    )
    Message.no_workspace_objects.filter(id=second.id).update(
        created_at=now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 600)
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        updated_at=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS + 5)
    )
    second.refresh_from_db()

    assert rebuild.waiting_since(_conversation(ctx), second) == check_turn_at
    starts = []
    counts = recover_stalled_conversations(
        lambda _cid: starts.append(_ensure(ctx)[1].called)
    )
    assert (counts["restarted"], counts["abandoned"]) == (1, 0)
    assert starts == [True]
    second.refresh_from_db()
    assert second.state == Message.State.QUEUED

    # Once RUNTIME_GIVE_UP_SECONDS elapses past the check's completion with no live
    # sandbox, the second message still abandons rather than waiting forever.
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.EXPIRED
    )
    HostedHarnessConversationEvent.no_workspace_objects.filter(pk=check_turn.pk).update(
        created_at=now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 10)
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        updated_at=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS + 5)
    )
    abandoned = recover_stalled_conversations(lambda _cid: starts.append(True))
    assert (abandoned["restarted"], abandoned["abandoned"]) == (0, 1)
    second.refresh_from_db()
    assert second.state == Message.State.FAILED


@pytest.mark.django_db
def test_non_check_turn_completed_does_not_restart_waiting_clock(
    organization, storage, inline, django_capture_on_commit_callbacks
):
    from simulate.services.hosted_harness_conversation import (
        last_post_build_check_finished_at,
    )

    ctx = _built(organization, django_capture_on_commit_callbacks)
    _finished(ctx)
    _sandbox(ctx, "sandbox-chat", after=ctx.build.sequence)
    _, first, _ = enqueue_message(ctx.job, content="normal", client_request_id="p-norm")
    _, spoof, _ = enqueue_message(
        ctx.job,
        content="spoof",
        client_request_id="check-spoof",
        payload={"from_platform": False, "command_kind": "post_build_check"},
    )
    _turn(ctx, first)
    _turn(ctx, spoof)
    _, overdue, _ = enqueue_message(
        ctx.job, content="waiting", client_request_id="p-overdue"
    )
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.EXPIRED
    )

    now = timezone.now()
    overdue_at = now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS + 10)
    Message.no_workspace_objects.filter(id=overdue.id).update(created_at=overdue_at)
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        updated_at=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS + 5)
    )
    overdue.refresh_from_db()

    assert last_post_build_check_finished_at(_conversation(ctx)) is None
    assert rebuild.waiting_since(_conversation(ctx), overdue) == overdue_at
    counts = recover_stalled_conversations(lambda _cid: None)
    assert (counts["restarted"], counts["abandoned"]) == (0, 1)
    overdue.refresh_from_db()
    assert overdue.state == Message.State.FAILED


@pytest.mark.django_db
def test_waiting_since_short_circuits_for_child_run_jobs(
    organization, django_capture_on_commit_callbacks, monkeypatch
):
    from simulate.services import hosted_harness_conversation as conversation_service

    parent = _built(organization, django_capture_on_commit_callbacks)
    _finished(parent)
    child_job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=str(uuid4()),
    )
    HostedHarnessJob.no_workspace_objects.filter(id=child_job.id).update(
        environment=parent.job
    )
    child_job.refresh_from_db()
    conversation, msg, _ = enqueue_message(
        child_job, content="child", client_request_id="child-1"
    )
    conversation.refresh_from_db()

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("child run job should not query post-build checks")

    monkeypatch.setattr(
        conversation_service, "last_post_build_check_finished_at", fail_if_called
    )
    assert rebuild.waiting_since(conversation, msg) == msg.created_at
