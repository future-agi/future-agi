"""Post-build check settlement: cold starts compose from settled check files, expired
publishes fence late landings once, stop-only settlement respects build questions, and
rebuild replay guards reject interrupted or failed turns."""

from __future__ import annotations

import io
import json
import tarfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.utils import timezone

from simulate.models import (
    HarnessNudge,
    HostedHarnessAttempt,
    HostedHarnessConversationEvent,
    HostedHarnessJob,
)
from simulate.services import hosted_harness
from simulate.services.harness_versioning import rebuild
from simulate.services.hosted_harness import canonical_digest, create_hosted_job
from simulate.services.hosted_harness_conversation import (
    PLATFORM_LANDING_NOT_KEPT,
    PLATFORM_LANDING_WAIT_SECONDS,
    QUESTION_CLOSED,
    _platform_check_checkpoint,
    enqueue_message,
    ensure_conversation,
    environment_authoring_revision,
    give_up_platform_landing,
    parse_checkpoint_entry,
    platform_landing_pending,
    promote_turn_checkpoint,
    record_platform_landing_refused,
    settle_stop_only_queue,
    start_chat_after_platform_landing,
)
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    store_authoring_archive,
    with_authoring_basis,
)
from simulate.tasks import harness_nudges as nudge_tasks
from simulate.tasks import hosted_harness_conversation as conversation_tasks
from simulate.tests import test_hosted_harness_check_sandbox as sandbox_tests
from simulate.tests.test_harness_amend_archive import NAMES, _run_environment
from simulate.tests.test_hosted_harness_check_sandbox import (
    ENSURE,
    GUEST,
    URL,
    Conversation,
    Lease,
    Message,
    _built,
    _checked,
    _conversation,
    _ensure,
    _gateway,
    _job,
    _lease,
    _live_sandbox,
    _names,
    _post,
    _sandbox,
)
from simulate.tests.test_hosted_harness_conversation import (
    _chat_checkpoint,
    _commit_checkpoint,
    _payload,
)

inline = sandbox_tests.inline
storage = sandbox_tests.storage

PROMOTE = conversation_tasks.promote_hosted_harness_conversation_checkpoint.name
WORKSPACE = "/work/conversation.tar.gz"


@pytest.fixture(autouse=True)
def public_url(settings):
    settings.HARNESS_PUBLIC_BASE_URL = URL


class _Provider:
    """In-memory sandbox provider capturing uploads by sandbox ref."""

    name = "daytona"
    runtime_name = "r"
    runtime_digest = "d"
    create_timeout_seconds = 300
    max_egress_domains = None

    def __init__(self):
        self.uploads = {}
        self.deleted = []

    def create(self, _spec, timeout):
        del timeout
        ref = f"sandbox-chat-{len(self.uploads) + 1}"
        files = self.uploads.setdefault(ref, {})
        return SimpleNamespace(
            id=ref,
            fs=SimpleNamespace(
                upload_file=lambda body, path: files.__setitem__(path, body)
            ),
            process=SimpleNamespace(
                exec=lambda command, timeout: SimpleNamespace(exit_code=0, result=""),
                create_session=lambda name: None,
                execute_session_command=lambda name, request: SimpleNamespace(
                    cmd_id="chat-command"
                ),
            ),
        )

    def get(self, provider_ref, request_timeout):
        del request_timeout
        return SimpleNamespace(id=provider_ref)

    def delete(self, target, *_args, **_kwargs):
        self.deleted.append(target.id)
        return True

    def renew_ttl(self, target, ttl_seconds):
        del target, ttl_seconds


@pytest.fixture
def provider(monkeypatch):
    """Stub source checkout and egress lookup while running real workspace composition."""
    from simulate.services import hosted_harness_gateway as gateway_module

    monkeypatch.setattr(
        gateway_module.HostedSourceAcquirer, "acquire", lambda _self, _job: (b"", None)
    )
    monkeypatch.setattr(gateway_module, "_platform_simulator_material", lambda: {})
    monkeypatch.setattr(
        gateway_module,
        "_resolved_egress_domains",
        lambda *_args, **_kwargs: {"a.example"},
    )
    return _Provider()


def _cold_start(ctx, provider):
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = provider
    lease = gateway.ensure_conversation_runtime(
        _job(ctx), conversation=_conversation(ctx), endpoint_base_url=URL
    )
    assert lease is not None, "chat did not start"
    return provider.uploads[lease.provider_ref][WORKSPACE]


def _one_liner(archive):
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as files:
        return json.loads(files.extractfile("contract.json").read())["one_liner"]


def _checked_environment(user, workspace, capture, key):
    """Built environment whose files say 'original', with post-build check queued and polled."""
    environment = _run_environment(user, workspace, key)
    store_authoring_archive(
        environment,
        _chat_checkpoint(NAMES[:2], one_liner="original"),
        advance_lifecycle=False,
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.get(job=environment)
    conversation, build, _ = enqueue_message(
        environment,
        content="Build it",
        client_request_id=f"build-{attempt.id}",
        payload={"from_platform": True},
    )
    Message.no_workspace_objects.filter(id=build.id).update(
        state=Message.State.COMPLETED
    )
    Conversation.no_workspace_objects.filter(id=conversation.id).update(
        command_acked_through=build.sequence
    )
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        terminal_at=timezone.now() - timedelta(minutes=1)
    )
    ctx = SimpleNamespace(
        job=environment, conversation=conversation, build=build, capture=capture
    )
    hosted_harness._ask_builder_to_check(str(environment.id), str(attempt.id))
    ctx.check = Message.no_workspace_objects.get(
        conversation=conversation, client_request_id=f"check-{attempt.id}"
    )
    _sandbox(ctx, "sandbox-check", after=build.sequence)
    ctx.revision = _job(ctx).payload["metadata"]["authoring_revision"]
    return ctx


def _check_commits_its_files(ctx):
    ran = {"command_message_id": str(ctx.check.id)}
    _post(ctx, ctx.build.sequence, ("turn_started", ran))
    body = with_authoring_basis(
        _chat_checkpoint(NAMES[:2], one_liner="checked"), ctx.revision
    )
    committed = _commit_checkpoint(ctx.client, ctx.conversation, ctx.headers, body)
    _post(ctx, ctx.build.sequence, ("checkpoint_committed", committed))
    return ran


def _person_turn(ctx, command, one_liner):
    _sandbox(ctx, f"sandbox-person-{command.sequence}", after=ctx.check.sequence)
    ran = {"command_message_id": str(command.id)}
    acked = _conversation(ctx).command_acked_through
    _post(ctx, acked, ("turn_started", ran))
    body = with_authoring_basis(
        _chat_checkpoint(NAMES[:2], one_liner=one_liner), ctx.revision
    )
    committed = _commit_checkpoint(ctx.client, ctx.conversation, ctx.headers, body)
    _post(ctx, acked, ("checkpoint_committed", committed))
    numbered, _ = _post(
        ctx, command.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    return numbered[-1][0], committed["digest"]


def _published(ctx):
    metadata = (_job(ctx).payload or {}).get("metadata") or {}
    return (metadata.get("conversation_checkpoints") or {}).get(
        str(ctx.conversation.id)
    ) or {}


def _lines(ctx, containing):
    return list(
        Message.no_workspace_objects.filter(
            conversation=ctx.conversation,
            role=Message.Role.ASSISTANT,
            content__contains=containing,
        )
    )


def _members(archive):
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as files:
        return {
            member.name: files.extractfile(member).read()
            for member in files.getmembers()
            if member.isfile()
        }


def _events(ctx, acknowledged, *events):
    first = _conversation(ctx).event_acked_through + 1
    signed = []
    for offset, (kind, payload, message_id) in enumerate(events):
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"ce-{ctx.conversation.id}-{first + offset}",
            "conversation_id": str(ctx.conversation.id),
            "sequence": first + offset,
            "kind": kind,
            "message_id": message_id,
            "stage": "scenarios",
            "invocation_id": "turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }
        event["digest"] = canonical_digest(event)
        signed.append(event)
    with ctx.capture(execute=True):
        response = ctx.client.post(
            f"{GUEST}/{ctx.conversation.id}/events/",
            {
                "schema_version": "futureagi.harness-conversation-event.v1",
                "acknowledged_through": acknowledged,
                "events": signed,
            },
            format="json",
            **ctx.headers,
        )
    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_the_next_chat_is_given_the_checks_files_and_the_chats_own_state(
    user,
    workspace,
    storage,
    inline,
    provider,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-lifecycle"
    )
    ran = {"command_message_id": str(ctx.check.id)}
    _post(ctx, ctx.build.sequence, ("turn_started", ran))
    body = with_authoring_basis(
        _chat_checkpoint(NAMES[:1], one_liner="checked"), ctx.revision
    )
    committed = _commit_checkpoint(ctx.client, ctx.conversation, ctx.headers, body)
    _post(ctx, ctx.build.sequence, ("checkpoint_committed", committed))
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    assert _names(inline, PROMOTE) == [[str(ctx.conversation.id), turn_sequence]]

    promote_turn_checkpoint(str(ctx.conversation.id), turn_sequence)
    assert _published(ctx)["digest"] == committed["digest"]
    enqueue_message(ctx.job, content="run them", client_request_id="p1")
    files = _members(_cold_start(ctx, provider))

    assert json.loads(files["contract.json"]) == {"one_liner": "checked"}
    assert f"scenarios/{NAMES[0]}/scenario.json" in files
    assert not [name for name in files if name.startswith(f"scenarios/{NAMES[1]}/")]
    assert [one["name"] for one in json.loads(files["scenarios.json"])] == list(
        NAMES[:1]
    )
    assert files[".claude/sessions/1.key"] == b"private"
    assert files[".futureagi-conversation.json"] == b"{}"


@pytest.mark.django_db
def test_chat_started_after_the_wait_does_not_keep_the_checks_files_and_fences_them(
    user,
    workspace,
    storage,
    inline,
    provider,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-slow-publish"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    checkpoint_sequence = turn_sequence - 1
    assert _lease(ctx).state == Lease.State.EXPIRED
    assert _names(inline, PROMOTE) == [[str(ctx.conversation.id), turn_sequence]]
    assert (
        platform_landing_pending(job=_job(ctx), conversation=_conversation(ctx)) is True
    )
    waiting = enqueue_message(ctx.job, content="run them", client_request_id="p1")[1]

    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=turn_sequence
    ).update(
        created_at=timezone.now() - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
    )
    archive = _cold_start(ctx, provider)

    assert _one_liner(archive) == "original"
    assert _published(ctx).get("refused_sequence") == checkpoint_sequence
    assert len(_lines(ctx, "were not kept")) == 1
    assert (
        platform_landing_pending(job=_job(ctx), conversation=_conversation(ctx))
        is False
    )

    revision = environment_authoring_revision(_job(ctx))
    promote_turn_checkpoint(str(ctx.conversation.id), turn_sequence)
    assert environment_authoring_revision(_job(ctx)) == revision == ctx.revision
    assert _published(ctx).get("digest") is None

    person_turn, person_digest = _person_turn(ctx, waiting, "mine")
    promote_turn_checkpoint(str(ctx.conversation.id), person_turn)
    assert _published(ctx)["digest"] == person_digest
    assert _published(ctx)["refused_sequence"] == checkpoint_sequence
    assert environment_authoring_revision(_job(ctx)) != revision
    assert _lines(ctx, "were not saved") == []
    assert len(_lines(ctx, "were not kept")) == 1


@pytest.mark.django_db
def test_a_refusal_survives_a_newer_checkpoint_being_published(
    user,
    workspace,
    storage,
    inline,
    provider,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-refused-kept"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    record_platform_landing_refused(
        conversation_id=str(ctx.conversation.id), turn_sequence=turn_sequence
    )
    refused = _published(ctx)["refused_sequence"]
    assert refused == turn_sequence - 1
    person = enqueue_message(ctx.job, content="run them", client_request_id="p1")[1]

    person_turn, person_digest = _person_turn(ctx, person, "mine")
    promote_turn_checkpoint(str(ctx.conversation.id), person_turn)

    assert _published(ctx)["digest"] == person_digest
    assert _published(ctx)["refused_sequence"] == refused


@pytest.mark.django_db
def test_record_platform_landing_refused_uses_checkpoint_sequence_and_ignores_non_checks(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-seq-parity"
    )
    # Normal user turn and HTTP check-prefix spoof never record refused_sequence.
    person = enqueue_message(ctx.job, content="edit", client_request_id="p1")[1]
    person_turn, _ = _person_turn(ctx, person, "user-edit")
    assert (
        record_platform_landing_refused(
            conversation_id=str(ctx.conversation.id), turn_sequence=person_turn
        )
        is False
    )
    spoof = enqueue_message(
        ctx.job,
        content="spoof",
        client_request_id="check-spoof",
        kind="post_build_check",
    )[1]
    spoof_turn, _ = _person_turn(ctx, spoof, "spoof-edit")
    assert (
        record_platform_landing_refused(
            conversation_id=str(ctx.conversation.id), turn_sequence=spoof_turn
        )
        is False
    )
    assert "refused_sequence" not in _published(ctx)

    # Genuine post-build check writes checkpoint_committed.sequence, not turn_completed.sequence.
    _sandbox(ctx, "sandbox-check-2", after=spoof.sequence)
    ran = {"command_message_id": str(ctx.check.id)}
    acked = _conversation(ctx).command_acked_through
    _post(ctx, acked, ("turn_started", ran))
    body = with_authoring_basis(
        _chat_checkpoint(NAMES[:2], one_liner="checked"), ctx.revision
    )
    committed = _commit_checkpoint(ctx.client, ctx.conversation, ctx.headers, body)
    committed_events, _ = _post(ctx, acked, ("checkpoint_committed", committed))
    checkpoint_sequence = committed_events[0][0]
    # Extra event between checkpoint_committed and turn_completed ensures distinct sequences.
    _post(ctx, acked, ("stage_changed", {"to": "scenarios"}))
    completed_events, _ = _post(
        ctx, acked, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = completed_events[-1][0]
    assert turn_sequence > checkpoint_sequence + 1

    assert (
        record_platform_landing_refused(
            conversation_id=str(ctx.conversation.id), turn_sequence=turn_sequence
        )
        is True
    )
    assert _published(ctx)["refused_sequence"] == checkpoint_sequence


@pytest.mark.django_db
def test_start_chat_after_platform_landing_ignores_normal_turns_and_live_runtimes(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-wakeup-gate"
    )
    person = enqueue_message(ctx.job, content="hi", client_request_id="p0")[1]
    person_turn, _ = _person_turn(ctx, person, "user-edit")
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.EXPIRED
    )
    enqueue_message(ctx.job, content="waiting", client_request_id="p1")
    before = len(_names(inline, ENSURE))

    # Normal user turn must not trigger a landing wakeup.
    start_chat_after_platform_landing(
        conversation_id=str(ctx.conversation.id), turn_sequence=person_turn
    )
    assert _names(inline, ENSURE)[before:] == []

    # Post-build check with a live runtime must not trigger a duplicate wakeup.
    _sandbox(ctx, "sandbox-check-live", after=person.sequence)
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    check_turn_sequence = numbered[-1][0]
    _live_sandbox(ctx, "sandbox-still-live")
    before = len(_names(inline, ENSURE))
    start_chat_after_platform_landing(
        conversation_id=str(ctx.conversation.id), turn_sequence=check_turn_sequence
    )
    assert _names(inline, ENSURE)[before:] == []

    # Once the runtime is no longer live, the post-build check wakes waiting commands
    # under a distinct wakeup task ID.
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.EXPIRED
    )
    dispatched = []
    real_apply = (
        conversation_tasks.ensure_hosted_harness_conversation_runtime.apply_async
    )

    def capture_apply_async(*, args, task_id=None, **options):
        dispatched.append((task_id, list(args)))
        return real_apply(args=args, task_id=task_id, **options)

    with patch.object(
        conversation_tasks.ensure_hosted_harness_conversation_runtime,
        "apply_async",
        capture_apply_async,
    ):
        start_chat_after_platform_landing(
            conversation_id=str(ctx.conversation.id), turn_sequence=check_turn_sequence
        )
    assert dispatched == [
        (
            f"hosted-conversation-runtime-{ctx.conversation.id}-landing-{check_turn_sequence}",
            [str(ctx.conversation.id), URL],
        )
    ]


@pytest.mark.django_db(transaction=True)
def test_give_up_platform_landing_is_idempotent_under_concurrency(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-giveup-idempotent"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=turn_sequence
    ).update(
        created_at=timezone.now() - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
    )

    barrier = Barrier(2)

    def attempt_give_up():
        close_old_connections()
        try:
            job = _job(ctx)
            conversation = _conversation(ctx)
            barrier.wait(timeout=15)
            return give_up_platform_landing(job=job, conversation=conversation)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            future.result(timeout=30)
            for future in (
                pool.submit(attempt_give_up),
                pool.submit(attempt_give_up),
            )
        ]

    assert sorted(outcomes) == [False, True]
    # A subsequent sequential call is also a no-op.
    assert (
        give_up_platform_landing(job=_job(ctx), conversation=_conversation(ctx))
        is False
    )
    notices = _lines(ctx, PLATFORM_LANDING_NOT_KEPT)
    assert len(notices) == 1


@pytest.mark.django_db
def test_a_promotion_that_lands_during_the_give_up_is_not_fenced_or_reported(
    user,
    workspace,
    storage,
    inline,
    provider,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from simulate.services import hosted_harness_conversation as conversation_module

    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-lands-in-give-up"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=turn_sequence
    ).update(
        created_at=timezone.now() - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
    )
    real = conversation_module.record_platform_landing_refused

    def promotion_commits_first(**kwargs):
        promote_turn_checkpoint(str(ctx.conversation.id), turn_sequence)
        return real(**kwargs)

    monkeypatch.setattr(
        conversation_module, "record_platform_landing_refused", promotion_commits_first
    )

    gave_up = give_up_platform_landing(job=_job(ctx), conversation=_conversation(ctx))

    assert gave_up is False
    assert _lines(ctx, "were not kept") == []
    assert "refused_sequence" not in _published(ctx)
    assert _published(ctx)["digest"] is not None


@pytest.mark.django_db
def test_a_check_is_not_fenced_once_a_newer_checkpoint_is_published(
    user,
    workspace,
    storage,
    inline,
    provider,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-newer-published"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    person = enqueue_message(ctx.job, content="run them", client_request_id="p1")[1]
    person_turn, person_digest = _person_turn(ctx, person, "mine")
    promote_turn_checkpoint(str(ctx.conversation.id), person_turn)
    assert _published(ctx)["digest"] == person_digest

    recorded = record_platform_landing_refused(
        conversation_id=str(ctx.conversation.id), turn_sequence=turn_sequence
    )

    assert recorded is False
    assert "refused_sequence" not in _published(ctx)


@pytest.mark.django_db
def test_settle_stop_only_queue_closes_chat_question_with_closed_reason(
    organization,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    ran = {"command_message_id": str(ctx.check.id)}
    question_id = str(uuid4())
    _events(ctx, ctx.check.sequence, ("turn_started", ran, None))
    _events(
        ctx,
        ctx.check.sequence,
        ("question_requested", {"prompt": "Which agent?", "options": []}, question_id),
    )
    assert _conversation(ctx).blocking_input["message_id"] == question_id
    assert _conversation(ctx).blocking_input["source"] == "chat"

    # Sandbox dies while waiting on the unanswered question; user sends Stop.
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        heartbeat_at=timezone.now() - timedelta(minutes=31),
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    stop = enqueue_message(
        ctx.job, content="", client_request_id="stop-it", kind="interrupt"
    )[1]

    result, start, _delete = _ensure(ctx)

    stop.refresh_from_db()
    conversation = _conversation(ctx)
    question = Message.no_workspace_objects.get(id=question_id)
    assert result is None
    start.assert_not_called()
    assert stop.state == Message.State.COMPLETED
    assert conversation.blocking_input is None
    assert conversation.state == Conversation.State.COLD
    assert question.payload.get("closed_reason") == QUESTION_CLOSED


@pytest.mark.django_db
def test_settle_stop_only_queue_preserves_open_build_question(
    organization,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    build_question_id = str(uuid4())
    build_blocking = {
        "message_id": build_question_id,
        "kind": "question_requested",
        "source": "build",
        "prompt": "Provide build input",
    }
    question = Message.no_workspace_objects.create(
        id=build_question_id,
        conversation=ctx.conversation,
        sequence=_conversation(ctx).next_message_sequence,
        role=Message.Role.ASSISTANT,
        kind=Message.Kind.QUESTION,
        state=Message.State.COMPLETED,
        stage="scenarios",
        content="Provide build input",
        payload={"prompt": "Provide build input"},
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        blocking_input=build_blocking,
        state=Conversation.State.WAITING_FOR_USER,
        next_message_sequence=_conversation(ctx).next_message_sequence + 1,
        command_acked_through=ctx.check.sequence,
    )
    stop = enqueue_message(
        ctx.job, content="", client_request_id="stop-build", kind="interrupt"
    )[1]

    settled = settle_stop_only_queue(_conversation(ctx))

    assert settled is True
    stop.refresh_from_db()
    question.refresh_from_db()
    conversation = _conversation(ctx)
    assert stop.state == Message.State.COMPLETED
    assert conversation.blocking_input == build_blocking
    assert conversation.state == Conversation.State.WAITING_FOR_USER
    assert "closed_reason" not in (question.payload or {})


@pytest.mark.django_db
def test_settle_stop_only_queue_skipped_while_build_attempt_keeps_warm(
    organization,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _built(organization, django_capture_on_commit_callbacks)
    # Job is still RUNNING with an active attempt, so keeps_warm=True.
    HostedHarnessAttempt.no_workspace_objects.filter(id=ctx.attempt.id).update(
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sandbox-build",
    )
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        command_acked_through=ctx.build.sequence
    )
    stop = enqueue_message(
        ctx.job, content="", client_request_id="stop-running-build", kind="interrupt"
    )[1]

    gateway = _gateway()
    started_lease = SimpleNamespace(id=uuid4(), provider_ref="sandbox-build")
    with (
        patch.object(
            gateway, "_start_chat_in_sandbox", return_value=started_lease
        ) as start_in,
        patch.object(gateway, "_delete_chat_sandbox", return_value=True),
    ):
        result = gateway.ensure_conversation_runtime(
            _job(ctx), conversation=_conversation(ctx), endpoint_base_url=URL
        )

    assert result is started_lease
    start_in.assert_called_once()
    stop.refresh_from_db()
    assert stop.state == Message.State.QUEUED


@pytest.mark.django_db
def test_nothing_to_start_retires_stale_lease_while_preserving_empty_chat_warm_start(
    organization,
    inline,
    django_capture_on_commit_callbacks,
):
    # Brand-new 0-message conversation on a COMPLETED job warm-starts as before.
    empty_job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=f"empty-warm-{uuid4()}"
    )
    HostedHarnessJob.no_workspace_objects.filter(id=empty_job.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    empty_job.refresh_from_db()
    empty_conversation = ensure_conversation(empty_job)
    gateway = _gateway()
    warm_lease = SimpleNamespace(id=uuid4(), provider_ref="sandbox-empty-warm")
    with (
        patch.object(gateway, "_start_chat_sandbox", return_value=warm_lease) as start,
        patch.object(gateway, "_delete_chat_sandbox", return_value=True),
    ):
        result = gateway.ensure_conversation_runtime(
            empty_job, conversation=empty_conversation, endpoint_base_url=URL
        )
    assert result is warm_lease
    start.assert_called_once()

    # Once a USER message has existed and settled, a stale own-chat lease is retired
    # without restarting an idle sandbox.
    ctx = _checked(organization, django_capture_on_commit_callbacks)
    Conversation.no_workspace_objects.filter(id=ctx.conversation.id).update(
        command_acked_through=ctx.check.sequence
    )
    Lease.no_workspace_objects.filter(conversation=ctx.conversation).update(
        state=Lease.State.ACTIVE,
        heartbeat_at=timezone.now() - timedelta(minutes=31),
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    result, start, delete = _ensure(ctx)
    assert result is None
    start.assert_not_called()
    delete.assert_called_once_with("sandbox-check", ctx.conversation.id)
    assert _lease(ctx).state == Lease.State.EXPIRED


def _event(ctx, sequence, kind, payload):
    return HostedHarnessConversationEvent.no_workspace_objects.create(
        event_id=f"{ctx.conversation.id}:{sequence}",
        conversation=ctx.conversation,
        sequence=sequence,
        kind=kind,
        payload=payload,
        digest=f"sha256:{sequence}",
        emitted_at=timezone.now(),
        invocation_id="turn-9",
    )


LATER = 900


def _replayed_rebuild_history(ctx, *earlier):
    ran = {"command_message_id": str(ctx.check.id)}
    for offset, (kind, extra) in enumerate(earlier):
        _event(ctx, LATER + offset, kind, {**ran, **extra})
    return rebuild._replay_finished_well(
        str(ctx.conversation.id),
        LATER + len(earlier),
        {**ran, "replayed": True},
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("earlier", "finished_well"),
    [
        ((), True),
        ((("turn_completed", {}),), False),
        ((("turn_completed", {"outcome": "failed"}),), False),
        ((("turn_completed", {"outcome": "success"}),), True),
        ((("turn_completed", {"replayed": True}),), True),
        ((("turn_completed", {"replayed": True, "interrupted": True}),), False),
        ((("turn_interrupted", {}),), False),
    ],
    ids=[
        "nothing_before",
        "end_with_no_outcome",
        "failed_end",
        "successful_end",
        "earlier_replay",
        "earlier_interrupted_replay",
        "interrupted",
    ],
)
def test_rebuild_replay_guard_judges_earlier_ends(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
    earlier,
    finished_well,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-judged"
    )

    assert _replayed_rebuild_history(ctx, *earlier) is finished_well


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("history", "finished_well"),
    [
        (
            (("turn_started", {}), ("turn_interrupted", {}), ("turn_started", {})),
            True,
        ),
        ((("turn_started", {}), ("turn_interrupted", {})), False),
        (
            (
                ("turn_started", {}),
                ("turn_completed", {"outcome": "failed"}),
                ("turn_started", {}),
                ("turn_completed", {}),
            ),
            False,
        ),
    ],
    ids=["resumed_in_full", "never_resumed", "bad_end_in_the_latest_run"],
)
def test_rebuild_replay_guard_uses_latest_run_only(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
    history,
    finished_well,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-latest-run"
    )

    assert _replayed_rebuild_history(ctx, *history) is finished_well


@pytest.mark.django_db
def test_non_rebuild_check_promotion_requires_explicit_success_outcome(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-strict-success"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "replayed": True})
    )
    turn = HostedHarnessConversationEvent.no_workspace_objects.get(
        conversation=ctx.conversation, sequence=numbered[-1][0]
    )

    assert _platform_check_checkpoint(turn) is None
    assert _names(inline, PROMOTE) == []
    assert (
        platform_landing_pending(job=_job(ctx), conversation=_conversation(ctx))
        is False
    )


def test_a_checkpoint_entry_from_before_the_refusal_mark_still_parses():
    legacy = {
        "digest": "sha256:" + "1" * 64,
        "sequence": 4,
        "content_revision": "r1",
        "draft_basis": {"token": "t", "environment": {"id": "d", "revision": 2}},
    }

    assert parse_checkpoint_entry(legacy) == legacy
    assert parse_checkpoint_entry({**legacy, "refused_sequence": 7}) == {
        **legacy,
        "refused_sequence": 7,
    }
    assert parse_checkpoint_entry({"refused_sequence": "9"}) == {"refused_sequence": 9}
    assert parse_checkpoint_entry(None) == {}
    assert parse_checkpoint_entry("not an entry") == {}


@pytest.mark.django_db
def test_the_landing_functions_take_their_arguments_by_keyword(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-keywords"
    )
    for call, args in (
        (platform_landing_pending, (ctx.job, ctx.conversation)),
        (give_up_platform_landing, (ctx.job, ctx.conversation)),
        (record_platform_landing_refused, (str(ctx.conversation.id), 1)),
        (start_chat_after_platform_landing, (str(ctx.conversation.id), 1)),
    ):
        with pytest.raises(TypeError):
            call(*args)


@pytest.mark.django_db
def test_a_live_sandbox_of_another_agent_past_the_wait_gives_up_like_a_cold_start(
    user,
    workspace,
    storage,
    inline,
    provider,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-other-agent-live"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    checkpoint_sequence = turn_sequence - 1
    _live_sandbox(ctx, "sandbox-other-agent")
    monkeypatch.setattr(rebuild, "runs_as_wanted_agent", lambda _lease, _wanted: False)
    enqueue_message(ctx.job, content="run them", client_request_id="p1")
    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=turn_sequence
    ).update(
        created_at=timezone.now() - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
    )

    archive = _cold_start(ctx, provider)

    assert _one_liner(archive) == "original"
    assert _published(ctx).get("refused_sequence") == checkpoint_sequence
    assert len(_lines(ctx, "were not kept")) == 1
    assert provider.deleted == ["sandbox-other-agent"]
    revision = environment_authoring_revision(_job(ctx))
    promote_turn_checkpoint(str(ctx.conversation.id), turn_sequence)
    assert environment_authoring_revision(_job(ctx)) == revision == ctx.revision
    assert _published(ctx).get("digest") is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("extra_payload", "expected_code"),
    [
        ({"replayed": True, "outcome": "failed"}, "turn_failed"),
        ({"replayed": True, "outcome": "interrupted"}, "turn_interrupted"),
        ({"replayed": True, "interrupted": True}, "turn_interrupted"),
    ],
    ids=["replayed_failed", "replayed_interrupted_outcome", "replayed_interrupted"],
)
def test_replayed_failed_or_interrupted_rebuild_never_promotes(
    user,
    workspace,
    storage,
    inline,
    monkeypatch,
    django_capture_on_commit_callbacks,
    extra_payload,
    expected_code,
):
    ctx = _checked_environment(
        user,
        workspace,
        django_capture_on_commit_callbacks,
        f"check-bad-replay-{expected_code}",
    )
    nudge = HarnessNudge.no_workspace_objects.create(
        job=ctx.job,
        organization=ctx.job.organization,
        workspace=ctx.job.workspace,
        target=HarnessNudge.Target.ENVIRONMENT,
        state=HarnessNudge.State.RUNNING,
        draft_snapshot={},
    )
    command = enqueue_message(
        ctx.job,
        content="rebuild",
        client_request_id=f"nudge-{nudge.id}",
        server_payload={"nudge_id": str(nudge.id)},
    )[1]
    nudge.command_message = command
    nudge.save(update_fields=["command_message", "updated_at"])

    turn_payload = {"command_message_id": str(command.id), **extra_payload}
    ended = _event(ctx, LATER, "turn_completed", turn_payload)

    assert (
        rebuild._replay_finished_well(str(ctx.conversation.id), LATER, turn_payload)
        is False
    )

    finish_calls = []
    monkeypatch.setattr(
        nudge_tasks,
        "schedule_finish_turn",
        lambda conversation_id, turn_sequence: finish_calls.append(
            (conversation_id, turn_sequence)
        ),
    )
    promote_before = len(_names(inline, PROMOTE))

    rebuild.end_nudge_turn(str(ctx.conversation.id), nudge.id, LATER, turn_payload)

    assert _names(inline, PROMOTE)[promote_before:] == []
    assert finish_calls == [(str(ctx.conversation.id), LATER)]
    nudge.refresh_from_db()
    assert nudge.state == HarnessNudge.State.RUNNING
    assert (nudge.draft_snapshot or {}).get("turn_sequence") == LATER

    HostedHarnessConversationEvent.no_workspace_objects.filter(
        event_id=ended.event_id
    ).update(
        created_at=timezone.now()
        - rebuild.NUDGE_LANDING_RETRY_AFTER
        - timedelta(seconds=30)
    )
    promote_calls = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_conversation.promote_turn_checkpoint",
        lambda conversation_id, turn_sequence: promote_calls.append(
            (conversation_id, turn_sequence)
        ),
    )

    with django_capture_on_commit_callbacks(execute=True):
        rebuild.check_nudges(ctx.job.id)

    assert promote_calls == []
    nudge.refresh_from_db()
    assert nudge.state == HarnessNudge.State.FAILED
    assert nudge.error == {"code": expected_code}


@pytest.mark.django_db
def test_message_arriving_before_lock_past_wait_fences_before_cold_start(
    user,
    workspace,
    storage,
    inline,
    provider,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    from simulate.services import hosted_harness_conversation as conversation_module

    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-race-before-lock"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    checkpoint_sequence = turn_sequence - 1
    assert _lease(ctx).state == Lease.State.EXPIRED
    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=turn_sequence
    ).update(
        created_at=timezone.now() - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
    )

    real_pending = conversation_module.platform_landing_pending
    enqueued = []

    def enqueue_before_lock(*args, **kwargs):
        pending = real_pending(*args, **kwargs)
        if not enqueued:
            enqueued.append(
                enqueue_message(
                    ctx.job, content="run them", client_request_id="p-race"
                )[1]
            )
        return pending

    monkeypatch.setattr(
        conversation_module, "platform_landing_pending", enqueue_before_lock
    )
    observed_at_start = []
    real_create = provider.create

    def create_recording_fence(*args, **kwargs):
        observed_at_start.append(
            (
                _published(ctx).get("refused_sequence"),
                len(_lines(ctx, PLATFORM_LANDING_NOT_KEPT)),
            )
        )
        return real_create(*args, **kwargs)

    monkeypatch.setattr(provider, "create", create_recording_fence)

    archive = _cold_start(ctx, provider)

    assert len(enqueued) == 1
    assert observed_at_start == [(checkpoint_sequence, 1)]
    assert _one_liner(archive) == "original"
    assert _published(ctx).get("refused_sequence") == checkpoint_sequence
    assert len(_lines(ctx, PLATFORM_LANDING_NOT_KEPT)) == 1
    revision = environment_authoring_revision(_job(ctx))
    promote_turn_checkpoint(str(ctx.conversation.id), turn_sequence)
    assert environment_authoring_revision(_job(ctx)) == revision == ctx.revision
    assert _published(ctx).get("digest") is None


@pytest.mark.django_db
def test_late_give_up_reentry_is_bounded(
    user,
    workspace,
    storage,
    inline,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    from simulate.services import hosted_harness_gateway as gateway_module

    ctx = _checked_environment(
        user, workspace, django_capture_on_commit_callbacks, "check-bounded-reentry"
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]
    checkpoint_sequence = turn_sequence - 1
    _live_sandbox(ctx, "sandbox-flapping")
    enqueue_message(ctx.job, content="run them", client_request_id="p-flap")
    HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=ctx.conversation, sequence=turn_sequence
    ).update(
        created_at=timezone.now() - timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1)
    )

    real_live = gateway_module.runtime_is_live
    monkeypatch.setattr(
        gateway_module,
        "runtime_is_live",
        lambda lease, *, now=None: now is None and real_live(lease, now=now),
    )
    entries = []
    real_ensure = HostedHarnessGateway.ensure_conversation_runtime

    def counted_ensure(self, *args, **kwargs):
        entries.append(kwargs.get("_allow_late_give_up", True))
        return real_ensure(self, *args, **kwargs)

    monkeypatch.setattr(
        HostedHarnessGateway, "ensure_conversation_runtime", counted_ensure
    )

    result, start, _delete = _ensure(ctx)

    assert result is None
    start.assert_not_called()
    assert entries == [True, False]
    assert _published(ctx).get("refused_sequence") == checkpoint_sequence
    assert len(_lines(ctx, PLATFORM_LANDING_NOT_KEPT)) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("settlement", ["promoted", "refused", "failed_state"])
def test_platform_landing_pending_sees_committed_settlement_with_stale_job(
    user,
    workspace,
    storage,
    inline,
    django_capture_on_commit_callbacks,
    settlement,
):
    ctx = _checked_environment(
        user,
        workspace,
        django_capture_on_commit_callbacks,
        f"check-stale-job-{settlement}",
    )
    ran = _check_commits_its_files(ctx)
    numbered, _ = _post(
        ctx, ctx.check.sequence, ("turn_completed", {**ran, "outcome": "success"})
    )
    turn_sequence = numbered[-1][0]

    stale_job = _job(ctx)
    conversation = _conversation(ctx)
    assert platform_landing_pending(job=stale_job, conversation=conversation) is True

    if settlement == "promoted":
        promote_turn_checkpoint(str(ctx.conversation.id), turn_sequence)
    elif settlement == "refused":
        assert (
            record_platform_landing_refused(
                conversation_id=str(ctx.conversation.id),
                turn_sequence=turn_sequence,
            )
            is True
        )
    else:
        HostedHarnessJob.no_workspace_objects.filter(id=ctx.job.id).update(
            state=HostedHarnessJob.State.FAILED
        )

    stale_checkpoints = ((stale_job.payload or {}).get("metadata") or {}).get(
        "conversation_checkpoints"
    ) or {}
    assert stale_job.state == HostedHarnessJob.State.COMPLETED
    assert str(ctx.conversation.id) not in stale_checkpoints

    assert platform_landing_pending(job=stale_job, conversation=conversation) is False
    assert (
        give_up_platform_landing(
            job=stale_job,
            conversation=conversation,
            now=timezone.now() + timedelta(seconds=PLATFORM_LANDING_WAIT_SECONDS + 1),
        )
        is False
    )


@pytest.mark.django_db
def test_recover_stalled_conversations_skips_received_jobs(
    organization, settings
) -> None:
    from simulate.services.harness_design_review import (
        AWAITING_APPROVAL,
        READING,
        REVIEW_KEY,
    )
    from simulate.services.harness_held_builds import HOLD_KEY
    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )

    settings.ALK_HOSTED_BUILDER_SESSION = True
    conv_ids: list[str] = []
    cases = [
        ("received-reading", {REVIEW_KEY: {"status": READING}}),
        ("received-awaiting", {REVIEW_KEY: {"status": AWAITING_APPROVAL}}),
        ("received-held", {HOLD_KEY: {"agent_version_id": str(uuid4())}}),
    ]
    for key, metadata in cases:
        payload = _payload()
        payload["metadata"] = {**(payload.get("metadata") or {}), **metadata}
        job, _ = create_hosted_job(organization, payload, idempotency_key=key)
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RECEIVED
        )
        conv = ensure_conversation(job)
        conv_ids.append(str(conv.id))

    scheduled: list[str] = []
    recover_stalled_conversations(scheduled.append)
    for conv_id in conv_ids:
        assert conv_id not in scheduled


@pytest.mark.django_db
def test_ensure_conversation_runtime_never_boots_sandbox_after_reading_failed(
    organization,
) -> None:
    from simulate.services.harness_design_review import READING_FAILED, REVIEW_KEY

    payload = _payload()
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        REVIEW_KEY: {"status": READING_FAILED},
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="reading-failed-no-sandbox"
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.FAILED,
        current_attempt_number=0,
    )
    job.refresh_from_db()
    conv = ensure_conversation(job)

    provider = _Provider()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = provider
    with patch.object(
        gateway,
        "_start_chat_sandbox",
        side_effect=AssertionError("_start_chat_sandbox must not be called"),
    ):
        assert (
            gateway.ensure_conversation_runtime(
                job, conversation=conv, endpoint_base_url=URL
            )
            is None
        )
    assert provider.uploads == {}

    # Also verify the in-lock race: stale in-memory job says FAILED without reading_failed
    # while DB is FAILED + reading_failed, AND an existing orphan chat lease is retired.
    orphan = Lease.no_workspace_objects.create(
        conversation=conv,
        attempt=None,
        provider_ref="stale-orphan-sandbox",
        state=Lease.State.ACTIVE,
        token_hash="h",
        fence_hash="f",
        expires_at=timezone.now() + timedelta(minutes=10),
        heartbeat_at=timezone.now(),
    )
    stale_job = HostedHarnessJob.no_workspace_objects.get(pk=job.id)
    stale_job.state = HostedHarnessJob.State.FAILED
    stale_job.payload = {**stale_job.payload, "metadata": {}}
    with patch.object(
        gateway,
        "_start_chat_sandbox",
        side_effect=AssertionError(
            "_start_chat_sandbox must not be called on stale read"
        ),
    ):
        assert (
            gateway.ensure_conversation_runtime(
                stale_job, conversation=conv, endpoint_base_url=URL
            )
            is None
        )
    orphan.refresh_from_db()
    assert orphan.state == Lease.State.EXPIRED
    assert provider.deleted == ["stale-orphan-sandbox"]


@pytest.mark.django_db
def test_ensure_conversation_runtime_never_boots_sandbox_after_held_build_failed(
    organization,
) -> None:
    from simulate.services.harness_held_builds import HOLD_STAGE

    payload = _payload()
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="held-failed-no-sandbox"
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.FAILED,
        current_attempt_number=0,
        failure={"code": "agent_check_failed", "stage": HOLD_STAGE},
    )
    job.refresh_from_db()
    conv = ensure_conversation(job)

    provider = _Provider()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = provider
    with patch.object(
        gateway,
        "_start_chat_sandbox",
        side_effect=AssertionError("_start_chat_sandbox must not be called"),
    ):
        assert (
            gateway.ensure_conversation_runtime(
                job, conversation=conv, endpoint_base_url=URL
            )
            is None
        )
    assert provider.uploads == {}


@pytest.mark.django_db
def test_launched_attempt_failed_at_understanding_agent_still_allows_chat(
    organization,
) -> None:
    from simulate.services.harness_design_review import READING_STAGE
    from simulate.services.hosted_harness_conversation import (
        serialize_conversation,
        unbuilt_prelaunch_closed,
    )

    payload = _payload()
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launched-understanding-failed"
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.FAILED,
        current_attempt_number=1,
        failure={"code": "seed_not_accepted", "stage": READING_STAGE},
    )
    job.refresh_from_db()
    conv = ensure_conversation(job)
    conv.latest_workspace_object_key = "ws/checkpoint.tar.gz"
    conv.save(update_fields=["latest_workspace_object_key"])

    assert unbuilt_prelaunch_closed(job) is False
    assert serialize_conversation(conv)["runtime"]["available"] is True
    _, msg, created = enqueue_message(
        job,
        content="Please retry the build",
        client_request_id="req-launched-1",
        base_url=URL,
    )
    assert created is True
    assert msg.content == "Please retry the build"


@pytest.mark.django_db
def test_enqueue_message_refuses_reading_failed_and_discarded_but_allows_post_retry(
    organization,
) -> None:
    from simulate.services.harness_design_review import (
        APPROVED,
        DISCARDED,
        READING_FAILED,
        REVIEW_KEY,
    )
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_conversation import serialize_conversation

    payload = _payload()
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        REVIEW_KEY: {"status": READING_FAILED},
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="enqueue-reading-failed-retry"
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.FAILED,
        current_attempt_number=0,
    )
    job.refresh_from_db()
    conv = ensure_conversation(job)
    assert serialize_conversation(conv)["runtime"]["available"] is False

    with pytest.raises(HostedHarnessError) as exc_rf:
        enqueue_message(job, content="hello", client_request_id="req-rf", base_url=URL)
    assert exc_rf.value.status_code == 409
    assert exc_rf.value.code == "conversation_closed"

    job.payload["metadata"][REVIEW_KEY]["status"] = DISCARDED
    job.save(update_fields=["payload"])
    assert serialize_conversation(conv)["runtime"]["available"] is False
    with pytest.raises(HostedHarnessError) as exc_disc:
        enqueue_message(
            job, content="hello", client_request_id="req-disc", base_url=URL
        )
    assert exc_disc.value.status_code == 409
    assert exc_disc.value.code == "conversation_closed"

    # After retry succeeds (approved + attempt ran + completed), chat works again.
    job.payload["metadata"][REVIEW_KEY]["status"] = APPROVED
    job.state = HostedHarnessJob.State.COMPLETED
    job.current_attempt_number = 1
    job.save(update_fields=["payload", "state", "current_attempt_number"])
    conv.latest_workspace_object_key = "ws/post-retry.tar.gz"
    conv.save(update_fields=["latest_workspace_object_key"])
    conv.refresh_from_db()
    assert serialize_conversation(conv)["runtime"]["available"] is True
    _, msg, created = enqueue_message(
        job, content="post retry chat", client_request_id="req-ok", base_url=URL
    )
    assert created is True
    assert msg.content == "post retry chat"
