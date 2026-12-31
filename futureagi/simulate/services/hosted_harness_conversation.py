from __future__ import annotations

import hashlib
import io
import json
import logging
import secrets
import tarfile
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Any, TypedDict

from django.conf import settings
from django.db import Error as DatabaseDriverError
from django.db import connection, transaction
from django.db.models import Exists, F, Func, JSONField, OuterRef, Q, Value
from django.utils import timezone
from minio.error import S3Error

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessConversationTranscript,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
    TestExecution,
)
from simulate.models.hosted_harness import MAX_SCENARIOS_PER_JOB
from simulate.selectors.runs import user_environment_runs
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    current_receipt_filter,
    hash_secret,
)
from simulate.services.hosted_harness_validation import validate_jsonb_strings
from simulate.services.run_outcome import (
    receipt_outcome_expressions,
    receipt_outcome_with_evals,
    required_evals_by_job,
)
from simulate.services.run_results_v3_page import run_outcome_summaries
from simulate.services.run_results_v3_scoring import HARNESS_PASSED
from simulate.utils.processing_outcomes import is_harness_verdict_withheld
from tfc.utils.private_storage import get_private_object, put_private_object
from tfc.utils.storage_client import get_storage_client

CONVERSATION_SCHEMA_VERSION = "futureagi.harness-conversation.v1"
EVENT_SCHEMA_VERSION = "futureagi.harness-conversation-event.v1"
WORKSPACE_MAX_BYTES = 256 * 1024 * 1024
COMMAND_LIMIT = 100
EVENT_LIMIT = 200
TRANSCRIPT_ENTRY_LIMIT = 20_000
TRANSCRIPT_BYTES_LIMIT = 32 * 1024 * 1024
logger = logging.getLogger(__name__)

# A chat process polls for commands every half second, even mid-turn; one that has not
# polled for this long is gone, whatever its provider still reports.
RUNTIME_STALE_SECONDS = 90
# Own-chat leases silent this long are reaped and their sandboxes stopped even when idle.
RUNTIME_DEAD_SECONDS = max(10 * 60, 6 * RUNTIME_STALE_SECONDS)
_HEARTBEAT_WRITE_SECONDS = 5
# Restarts that keep failing back off, then give up so the user is not left waiting forever.
RUNTIME_RETRY_BACKOFF_SECONDS = 60
RUNTIME_GIVE_UP_SECONDS = 15 * 60
# A poll restarts that wait, but no command waits longer than this in all: a runtime that
# keeps coming back and stopping is still given up.
RUNTIME_GIVE_UP_CAP_SECONDS = 60 * 60
# Only a runtime start writes a starting lease, so one this fresh is a start still in progress.
RUNTIME_START_SECONDS = 10 * 60
# The most scenarios one chat save may hold; Extend's added total counts against it too.
CHAT_CHECKPOINT_MAX_SCENARIOS = MAX_SCENARIOS_PER_JOB
_TERMINAL_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
        # A parked copy's chat waits for Continue: nothing runs it until then.
        HostedHarnessJob.State.PARKED,
    }
)
_ACTIVE_CONVERSATION_STATES = (
    HostedHarnessConversation.State.STARTING,
    HostedHarnessConversation.State.HYDRATING,
    HostedHarnessConversation.State.RESPONDING,
)


@dataclass(frozen=True)
class ConversationCapability:
    lease: HostedHarnessConversationLease
    token: str
    fence: str
    document: dict[str, Any]


def _window(rows, *, before: int | None = None) -> tuple[list, bool]:
    """The newest `EVENT_LIMIT` rows before `before` (all when None), oldest first, and whether older ones are left
    out of it."""
    if before is not None:
        rows = rows.filter(sequence__lt=before)
    page = list(rows.order_by("-sequence")[: EVENT_LIMIT + 1])
    return list(reversed(page[:EVENT_LIMIT])), len(page) > EVENT_LIMIT


def _after(rows, after: int) -> tuple[list, bool]:
    """The oldest `EVENT_LIMIT` rows past `after`, oldest first, and whether newer ones are left for the next read."""
    page = list(rows.filter(sequence__gt=after).order_by("sequence")[: EVENT_LIMIT + 1])
    return page[:EVENT_LIMIT], len(page) > EVENT_LIMIT


def _history(rows: list, older: bool) -> dict[str, Any]:
    """Where a window of the newest items starts and whether items before it were left out."""
    return {
        "oldest_sequence": rows[0].sequence if rows else None,
        "has_older": older,
    }


def unbuilt_prelaunch_closed(job: HostedHarnessJob) -> bool:
    """Whether ``job`` ended before any build attempt ever started (reading failed,
    design discarded, or held build check failed).

    Keyed strictly on ``current_attempt_number == 0`` and never on ``READING_STAGE``
    (``"understanding_agent"``) because launched attempts can also fail in that stage.
    """
    if getattr(job, "current_attempt_number", 0) != 0:
        return False
    from simulate.services.harness_design_review import (
        DISCARDED,
        READING_FAILED,
        stored_review,
    )
    from simulate.services.harness_held_builds import HOLD_STAGE

    review = stored_review(job)
    if isinstance(review, Mapping) and review.get("status") in {
        READING_FAILED,
        DISCARDED,
    }:
        return True
    failure = getattr(job, "failure", None)
    return isinstance(failure, Mapping) and failure.get("stage") == HOLD_STAGE


def serialize_conversation(
    conversation: HostedHarnessConversation,
    *,
    events_after: int | None = None,
    audience: str = "customer",
    scrub_ctx: Any = None,
) -> dict[str, Any]:
    """The conversation with its newest messages and events. Messages change in place (a streamed reply, a state), so
    every read carries the newest ones whole. Events never change, so `events_after` limits them to the ones past the
    sequence the reader already has, oldest first, `events_has_newer` saying whether more are left to read.
    """
    from simulate.services.hosted_harness_read_scrub import (
        resolve_job_read_scrub_context,
        scrub_value_for_read,
    )

    resolved_ctx = (
        scrub_ctx
        if scrub_ctx is not None
        else resolve_job_read_scrub_context(conversation.job)
    )
    messages, older_messages = _window(conversation.messages)
    if events_after is None:
        events, older_events = _window(conversation.events)
        newer_events = False
    else:
        events, newer_events = _after(conversation.events, events_after)
    job_metadata = (conversation.job.payload or {}).get("metadata") or {}
    lease = HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=conversation
    ).first()
    from simulate.services.harness_designs import is_design

    # A live job always accepts messages: they wait in order until its sandbox can run chat.
    terminal = conversation.job.state in _TERMINAL_JOB_STATES
    chat_available = (
        conversation.state != HostedHarnessConversation.State.RETIRED
        and not unbuilt_prelaunch_closed(conversation.job)
        # Only a design's own process answers it: a finished design is continued or started
        # again, never chatted with.
        and not (terminal and is_design(job_metadata))
        and bool(
            not terminal
            or conversation.latest_workspace_object_key
            or job_metadata.get("authoring_object_key")
            # A composition's workspace is assembled from its releases (contract §7.8).
            or job_metadata.get("release_composition")
        )
    )
    return {
        "conversation_id": str(conversation.id),
        "job_id": str(conversation.job_id),
        "state": conversation.state,
        "stage": conversation.current_stage,
        "active_invocation_id": conversation.active_invocation_id,
        "blocking_input": scrub_value_for_read(
            conversation.blocking_input, resolved_ctx
        ),
        "messages": [
            _serialize_message(
                message,
                acked_through=conversation.command_acked_through,
                audience=audience,
                scrub_ctx=resolved_ctx,
            )
            for message in messages
        ],
        "events": [
            _serialize_event(event, audience=audience, scrub_ctx=resolved_ctx)
            for event in events
        ],
        "event_watermark": conversation.event_acked_through,
        "history": {
            "messages": _history(messages, older_messages),
            **(
                {"events": _history(events, older_events)}
                if events_after is None
                else {}
            ),
        },
        "events_has_newer": newer_events,
        "runtime": {
            "state": lease.state if lease else "cold",
            "warm_until": lease.expires_at.isoformat() if lease else None,
            "degraded": conversation.state == HostedHarnessConversation.State.DEGRADED,
            "available": chat_available,
        },
    }


class MessageNotInConversation(LookupError):
    """The message a history read is asked to show is not one of this conversation's."""


def conversation_history(
    conversation: HostedHarnessConversation,
    *,
    kind: str,
    before: int | None = None,
    around: uuid.UUID | None = None,
    audience: str = "customer",
    scrub_ctx: Any = None,
) -> dict[str, Any]:
    """One page of `EVENT_LIMIT` messages or events, oldest first: the ones just before sequence `before`, for reading
    back past the window a conversation read carries, or, with `around`, the messages around that message, so a change
    that cites it can show it in place. Raises `MessageNotInConversation` when `around` is not this conversation's."""
    from simulate.services.hosted_harness_read_scrub import (
        resolve_job_read_scrub_context,
    )

    resolved_ctx = (
        scrub_ctx
        if scrub_ctx is not None
        else resolve_job_read_scrub_context(conversation.job)
    )
    rows_of = conversation.messages if kind == "messages" else conversation.events
    rows: list
    if around is not None:
        target = (
            conversation.messages.filter(id=around)
            .values_list("sequence", flat=True)
            .first()
        )
        if target is None:
            raise MessageNotInConversation(str(around))
        older = list(
            rows_of.filter(sequence__lt=target).order_by("-sequence")[
                : EVENT_LIMIT // 2
            ]
        )
        newer = list(
            rows_of.filter(sequence__gte=target).order_by("sequence")[
                : EVENT_LIMIT - len(older)
            ]
        )
        if len(older) + len(newer) < EVENT_LIMIT:
            older = list(
                rows_of.filter(sequence__lt=target).order_by("-sequence")[
                    : EVENT_LIMIT - len(newer)
                ]
            )
        rows = [*reversed(older), *newer]
    else:
        rows, _ = _window(rows_of, before=before)
    oldest = rows[0].sequence if rows else None
    newest = rows[-1].sequence if rows else None
    return {
        "kind": kind,
        "messages": (
            [
                _serialize_message(row, audience=audience, scrub_ctx=resolved_ctx)
                for row in rows
            ]
            if kind == "messages"
            else []
        ),
        "events": (
            [
                _serialize_event(row, audience=audience, scrub_ctx=resolved_ctx)
                for row in rows
            ]
            if kind == "events"
            else []
        ),
        "oldest_sequence": oldest,
        "newest_sequence": newest,
        "has_older": oldest is not None
        and rows_of.filter(sequence__lt=oldest).exists(),
        "has_newer": newest is not None
        and rows_of.filter(sequence__gt=newest).exists(),
    }


def runtime_is_live(lease: HostedHarnessConversationLease | None, *, now=None) -> bool:
    now = now or timezone.now()
    return bool(
        lease is not None
        and lease.state == HostedHarnessConversationLease.State.ACTIVE
        and lease.expires_at > now + timedelta(seconds=60)
        and lease.heartbeat_at is not None
        and now - lease.heartbeat_at < timedelta(seconds=RUNTIME_STALE_SECONDS)
    )


def runtime_start_pending(
    lease: HostedHarnessConversationLease | None, *, now=None
) -> bool:
    """Whether another worker is still starting this conversation's runtime."""
    now = now or timezone.now()
    return bool(
        lease is not None
        and lease.state == HostedHarnessConversationLease.State.STARTING
        and lease.heartbeat_at is not None
        and now - lease.heartbeat_at < timedelta(seconds=RUNTIME_START_SECONDS)
    )


def _unacked_commands(conversation: HostedHarnessConversation):
    return conversation.messages.filter(
        role=HostedHarnessConversationMessage.Role.USER,
        sequence__gt=conversation.command_acked_through,
        state__in=(
            HostedHarnessConversationMessage.State.QUEUED,
            HostedHarnessConversationMessage.State.DELIVERED,
        ),
    )


def settle_interrupted_turn(conversation: HostedHarnessConversation) -> None:
    """Close a reply that a dead chat process was streaming; its command is redelivered."""
    conversation.messages.filter(
        role=HostedHarnessConversationMessage.Role.ASSISTANT,
        state=HostedHarnessConversationMessage.State.STREAMING,
    ).update(
        state=HostedHarnessConversationMessage.State.FAILED,
        updated_at=timezone.now(),
    )
    if not _unacked_commands(conversation).exists():
        conversation.active_invocation_id = None


_STOP_COMMANDS = ("interrupt", "cancel_operation")


def settle_stop_only_queue(conversation: HostedHarnessConversation) -> bool:
    """Under the conversation's lock, with no turn running: settle Stop commands that
    have nothing to stop so no sandbox starts or stays for them."""
    waiting = _unacked_commands(conversation)
    count = waiting.count()
    if (
        not count
        or waiting.filter(payload__command_kind__in=_STOP_COMMANDS).count() != count
    ):
        return False
    waiting.update(
        state=HostedHarnessConversationMessage.State.COMPLETED,
        updated_at=timezone.now(),
    )
    settle_interrupted_turn(conversation)
    _close_open_question(conversation)
    if (conversation.blocking_input or {}).get("source") != "build":
        conversation.state = HostedHarnessConversation.State.COLD
    conversation.save(
        update_fields=["state", "active_invocation_id", "blocking_input", "updated_at"]
    )
    return True


def _command_ids(turn: HostedHarnessConversationEvent) -> list[str]:
    command_id = (turn.payload or {}).get("command_message_id")
    return [str(command_id)] if command_id else []


def _is_post_build_check_command(
    command: HostedHarnessConversationMessage | None,
) -> bool:
    if command is None:
        return False
    payload = command.payload or {}
    return bool(payload.get("from_platform")) and (
        payload.get("command_kind") == "post_build_check"
        or str(command.client_request_id or "").startswith("check-")
    )


def _platform_check_checkpoint(
    turn: HostedHarnessConversationEvent | None,
) -> HostedHarnessConversationEvent | None:
    """The checkpoint a successful post-build check turn committed, chosen as its
    promotion chooses it."""
    if turn is None or (turn.payload or {}).get("outcome") != "success":
        return None
    command = HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation_id=turn.conversation_id,
        id__in=_command_ids(turn),
        role=HostedHarnessConversationMessage.Role.USER,
    ).first()
    if not _is_post_build_check_command(command):
        return None
    checkpoints = HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation_id=turn.conversation_id,
        kind="checkpoint_committed",
        sequence__lt=turn.sequence,
        payload__has_key="digest",
    )
    if turn.invocation_id:
        checkpoints = checkpoints.filter(invocation_id=turn.invocation_id)
    return checkpoints.order_by("-sequence").first()


# Two sweep backoffs short of the give-up so a message queued after the check is
# restarted, not abandoned, if its publish never settles.
PLATFORM_LANDING_WAIT_SECONDS = (
    RUNTIME_GIVE_UP_SECONDS - 2 * RUNTIME_RETRY_BACKOFF_SECONDS
)


class ConversationCheckpointEntry(TypedDict, total=False):
    """Published checkpoint record stored under
    ``metadata.conversation_checkpoints[<conversation id>]``."""

    digest: str
    sequence: int
    content_revision: str
    refused_sequence: int
    draft_basis: dict[str, Any]


def parse_checkpoint_entry(raw: Any) -> ConversationCheckpointEntry:
    """Normalize a stored checkpoint entry while keeping unknown fields and legacy
    entries without ``refused_sequence`` intact."""
    if not isinstance(raw, dict):
        return {}
    entry: dict[str, Any] = dict(raw)
    for name in ("sequence", "refused_sequence"):
        if name in entry:
            try:
                entry[name] = int(entry[name] or 0)
            except (TypeError, ValueError):
                del entry[name]
    return entry  # type: ignore[return-value]


def _unsettled_platform_landing(
    *, job: HostedHarnessJob, conversation: HostedHarnessConversation
) -> tuple[HostedHarnessConversationEvent, HostedHarnessConversationEvent] | None:
    """The post-build check turn and its committed checkpoint while neither landed
    nor refused."""
    environment = job.environment or job
    if environment.state != HostedHarnessJob.State.COMPLETED:
        return None
    turn = (
        conversation.events.filter(kind="turn_completed").order_by("-sequence").first()
    )
    committed = _platform_check_checkpoint(turn)
    if turn is None or committed is None:
        return None
    env_id = job.environment_id or job.id
    fresh = (
        HostedHarnessJob.no_workspace_objects.filter(id=env_id)
        .values("state", "payload")
        .first()
    )
    if fresh is None or fresh["state"] != HostedHarnessJob.State.COMPLETED:
        return None
    settled = parse_checkpoint_entry(
        (
            ((fresh["payload"] or {}).get("metadata") or {}).get(
                "conversation_checkpoints"
            )
            or {}
        ).get(str(conversation.id))
    )
    if (
        settled.get("digest") != (committed.payload or {}).get("digest")
        and settled.get("sequence", 0) < committed.sequence
        and settled.get("refused_sequence", 0) < committed.sequence
    ):
        return turn, committed
    return None


def platform_landing_pending(
    *,
    job: HostedHarnessJob,
    conversation: HostedHarnessConversation,
    now: datetime | None = None,
) -> bool:
    """True while a successful post-build check's files have neither landed nor been
    refused within ``PLATFORM_LANDING_WAIT_SECONDS``."""
    now = now or timezone.now()
    unsettled = _unsettled_platform_landing(job=job, conversation=conversation)
    return unsettled is not None and now - unsettled[0].created_at <= timedelta(
        seconds=PLATFORM_LANDING_WAIT_SECONDS
    )


def last_post_build_check_finished_at(
    conversation: HostedHarnessConversation,
) -> datetime | None:
    """When the latest completed post-build check turn finished.

    A person's message queued while the check ran could not start until the check
    ended (and, if the agent changed mid-check, its sandbox stopped), so the wait
    clock starts no earlier than that turn's completion even after an earlier
    queued message has already been answered.
    """
    check_command_ids = list(
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation_id=conversation.id,
            role=HostedHarnessConversationMessage.Role.USER,
            payload__from_platform=True,
        )
        .filter(
            Q(payload__command_kind="post_build_check")
            | Q(client_request_id__startswith="check-")
        )
        .order_by("-sequence")
        .values_list("id", flat=True)[:5]
    )
    if not check_command_ids:
        return None
    return (
        conversation.events.filter(
            kind="turn_completed",
            payload__command_message_id__in=[str(cid) for cid in check_command_ids],
        )
        .order_by("-sequence")
        .values_list("created_at", flat=True)
        .first()
    )


PLATFORM_LANDING_NOT_KEPT = (
    "The build's check changed your files, but they were not published in time, so "
    "those changes were not kept. Ask again if you want them."
)


def give_up_platform_landing(
    *,
    job: HostedHarnessJob,
    conversation: HostedHarnessConversation,
    now: datetime | None = None,
) -> bool:
    """Stop waiting for an expired post-build check publish: fence its checkpoint so a
    late landing stays out and post ``PLATFORM_LANDING_NOT_KEPT`` once."""
    now = now or timezone.now()
    unsettled = _unsettled_platform_landing(job=job, conversation=conversation)
    if unsettled is None or now - unsettled[0].created_at <= timedelta(
        seconds=PLATFORM_LANDING_WAIT_SECONDS
    ):
        return False
    if not record_platform_landing_refused(
        conversation_id=str(conversation.id), turn_sequence=unsettled[0].sequence
    ):
        return False
    try:
        _post_chat_line(str(conversation.id), PLATFORM_LANDING_NOT_KEPT)
    except Exception:  # noqa: BLE001 - the fence holds; chat still starts
        logger.exception(
            "conversation landing give-up not reported conversation=%s", conversation.id
        )
    return True


def record_platform_landing_refused(
    *, conversation_id: str, turn_sequence: int
) -> bool:
    """Record a post-build check checkpoint as refused under the environment lock.
    Returns True only when ``refused_sequence`` actually advances."""
    try:
        committed = _platform_check_checkpoint(
            HostedHarnessConversationEvent.no_workspace_objects.filter(
                conversation__id=conversation_id,
                kind="turn_completed",
                sequence=turn_sequence,
            ).first()
        )
        if committed is None:
            return False
        job = (
            HostedHarnessConversation.no_workspace_objects.select_related("job")
            .get(id=conversation_id)
            .job
        )
        with transaction.atomic():
            environment = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.environment_id or job.id
            )
            payload = dict(environment.payload or {})
            metadata = dict(payload.get("metadata") or {})
            checkpoints = dict(metadata.get("conversation_checkpoints") or {})
            entry = parse_checkpoint_entry(checkpoints.get(str(conversation_id)))
            if (
                entry.get("refused_sequence", 0) >= committed.sequence
                # Keep files that landed between the read above and this lock.
                or entry.get("digest") == (committed.payload or {}).get("digest")
                or entry.get("sequence", 0) >= committed.sequence
            ):
                return False
            entry["refused_sequence"] = committed.sequence
            checkpoints[str(conversation_id)] = entry
            metadata["conversation_checkpoints"] = checkpoints
            payload["metadata"] = metadata
            environment.payload = payload
            environment.save(update_fields=["payload", "updated_at"])
        return True
    except Exception:  # noqa: BLE001 - chat still starts past the wait bound
        logger.exception(
            "conversation landing refusal not recorded conversation=%s",
            conversation_id,
        )
        return False


def start_chat_after_platform_landing(
    *, conversation_id: str, turn_sequence: int
) -> None:
    """Wake waiting commands once a post-build check's files land or are refused and
    no chat runtime is already live."""
    from simulate.services.hosted_harness_ingress import _public_base_url
    from simulate.tasks.hosted_harness_conversation import schedule_conversation_runtime

    try:
        turn = HostedHarnessConversationEvent.no_workspace_objects.filter(
            conversation__id=conversation_id,
            kind="turn_completed",
            sequence=turn_sequence,
        ).first()
        command = (
            HostedHarnessConversationMessage.no_workspace_objects.select_related(
                "conversation"
            )
            .filter(
                conversation__id=conversation_id,
                id__in=_command_ids(turn),
                role=HostedHarnessConversationMessage.Role.USER,
            )
            .first()
            if turn is not None
            else None
        )
        if command is None or not _is_post_build_check_command(command):
            return
        if not _unacked_commands(command.conversation).exists():
            return
        lease = HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation__id=conversation_id
        ).first()
        if runtime_is_live(lease):
            return
        # Distinct wakeup ID so an in-flight start that read pending cannot absorb it.
        schedule_conversation_runtime(
            conversation_id,
            _public_base_url(None),
            wakeup=f"landing-{turn_sequence}",
        )
    except Exception:  # noqa: BLE001 - the recovery sweep starts it
        logger.exception(
            "conversation start after landing failed conversation=%s", conversation_id
        )


def _past_give_up(
    conversation: HostedHarnessConversation,
    oldest: HostedHarnessConversationMessage,
    lease: HostedHarnessConversationLease | None,
    now,
) -> bool:
    """Whether the oldest command has waited too long. A chat process that polled after
    it was queued was still working on it, so the wait counts from its last poll."""
    from simulate.models import SandboxSlot
    from simulate.services.harness_versioning.rebuild import waiting_since
    from simulate.services.sandbox_admission import has_fresh_waiting_slot

    since = waiting_since(conversation, oldest)
    if now - since > timedelta(seconds=RUNTIME_GIVE_UP_CAP_SECONDS):
        return True
    if has_fresh_waiting_slot(
        SandboxSlot.Kind.CHAT, owner_id=str(conversation.id), now=now
    ):
        return False
    # Only the process's own polls make a lease active; a start sets it to starting.
    last_poll = (
        lease.heartbeat_at
        if lease is not None
        and lease.state == HostedHarnessConversationLease.State.ACTIVE
        and lease.heartbeat_at is not None
        else since
    )
    return now - max(since, last_poll) > timedelta(seconds=RUNTIME_GIVE_UP_SECONDS)


def recover_stalled_conversations(
    schedule: Callable[[str], Any], *, limit: int = 100
) -> dict[str, int]:
    """Restart chat runtimes that died with messages outstanding; settle ones that died idle."""
    from simulate.services.harness_versioning.rebuild import holds_conversation

    now = timezone.now()
    unacked = HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation=OuterRef("pk"),
        role=HostedHarnessConversationMessage.Role.USER,
        sequence__gt=OuterRef("command_acked_through"),
        state__in=(
            HostedHarnessConversationMessage.State.QUEUED,
            HostedHarnessConversationMessage.State.DELIVERED,
        ),
    )
    healthy = HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=OuterRef("pk"),
    ).filter(
        Q(
            state=HostedHarnessConversationLease.State.ACTIVE,
            expires_at__gt=now + timedelta(seconds=60),
            heartbeat_at__gt=now - timedelta(seconds=RUNTIME_STALE_SECONDS),
        )
        | Q(
            state=HostedHarnessConversationLease.State.STARTING,
            heartbeat_at__gt=now - timedelta(seconds=RUNTIME_START_SECONDS),
        )
    )
    session_builds = getattr(settings, "ALK_HOSTED_BUILDER_SESSION", True)
    candidates = list(
        HostedHarnessConversation.no_workspace_objects.select_related("job")
        .annotate(
            outstanding=Exists(unacked),
            healthy=Exists(healthy),
            overdue=Exists(
                unacked.filter(
                    created_at__lt=now - timedelta(seconds=RUNTIME_GIVE_UP_SECONDS)
                )
            ),
        )
        .filter(
            Q(outstanding=True)
            | Q(state__in=_ACTIVE_CONVERSATION_STATES)
            | (
                Q(job__environment__isnull=True)
                & ~Q(
                    job__state__in=(
                        *_TERMINAL_JOB_STATES,
                        HostedHarnessJob.State.RECEIVED,
                    )
                )
                # An uploaded bundle builds nothing: its harness is never the build. (A
                # missing key compares as NULL, so it is matched explicitly.)
                & (
                    Q(job__payload__metadata__provided_bundle__isnull=True)
                    | ~Q(job__payload__metadata__provided_bundle=True)
                )
                & (
                    Q(job__payload__source__kind__isnull=True)
                    | ~Q(job__payload__source__kind="website")
                )
                if session_builds
                else Q(pk__in=[])
            )
        )
        .filter(healthy=False)
        .filter(
            Q(outstanding=False)
            | Q(overdue=True)
            | Q(updated_at__lte=now - timedelta(seconds=RUNTIME_RETRY_BACKOFF_SECONDS))
        )
        .order_by("last_activity_at")[:limit]
    )
    leases = {
        lease.conversation_id: lease
        for lease in HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation_id__in=[candidate.id for candidate in candidates]
        )
    }
    counts = {
        "candidates": len(candidates),
        "restarted": 0,
        "settled": 0,
        "abandoned": 0,
        "lost": 0,
        "errors": 0,
        "reaped": 0,
    }
    for candidate in candidates:
        lease = leases.get(candidate.id)
        if runtime_is_live(lease, now=now) or runtime_start_pending(lease, now=now):
            continue
        # While its environment is being built, the harness is the build: bring it back.
        building = (
            session_builds
            and candidate.job.environment_id is None
            and candidate.job.state not in _TERMINAL_JOB_STATES
            and candidate.job.state != HostedHarnessJob.State.RECEIVED
            and not ((candidate.job.payload or {}).get("metadata") or {}).get(
                "provided_bundle"
            )
            and ((candidate.job.payload or {}).get("source") or {}).get("kind")
            != "website"
        )
        if not candidate.outstanding and not building:
            counts["settled"] += _settle_idle(candidate.id)
            continue
        oldest = _unacked_commands(candidate).order_by("sequence").first()
        if building and _fail_out_of_touch_build(candidate, lease, now, oldest=oldest):
            counts["lost"] += 1
            continue
        if (
            oldest is not None
            and _past_give_up(candidate, oldest, lease, now)
            # A rebuild's own checks or a pending check publish hold abandonment.
            and not holds_conversation(candidate, now=now)
        ):
            counts["abandoned"] += _abandon_outstanding(candidate.id)
            continue
        try:
            # Also back off starts waiting for an attempt to reach RUNNING.
            HostedHarnessConversation.no_workspace_objects.filter(
                id=candidate.id
            ).update(updated_at=now)
            schedule(str(candidate.id))
        except Exception:
            logger.exception(
                "conversation runtime scheduling failed conversation=%s", candidate.id
            )
            counts["errors"] += 1
            continue
        counts["restarted"] += 1
    # Run after the candidates loop so give-up and abandon still observe ACTIVE leases.
    counts["reaped"] = _reap_dead_chat_leases(now, limit=limit)
    return counts


# How long a build's harness may go without reaching the platform before the build fails instead of
# being restarted again. Every restart of a sandbox that cannot call back stops the same way.
BUILD_LOST_SECONDS = 15 * 60


def _build_out_of_touch_since(conversation, lease, now, *, oldest, bound: int):
    """Return the timestamp from which a build has been out of touch or stuck on an
    unacked command, or ``None`` if it is still within both bounds."""
    from simulate.services.harness_versioning.rebuild import waiting_since

    contact = conversation.last_activity_at
    if (
        lease.state == HostedHarnessConversationLease.State.ACTIVE
        and lease.heartbeat_at is not None
        and (contact is None or lease.heartbeat_at > contact)
    ):
        contact = lease.heartbeat_at
    if contact is not None and now - contact >= timedelta(seconds=bound):
        return contact
    if oldest is not None:
        stuck_since = waiting_since(conversation, oldest)
        if now - stuck_since >= timedelta(seconds=RUNTIME_GIVE_UP_CAP_SECONDS):
            return stuck_since
    return None


def _fail_out_of_touch_build(conversation, lease, now, *, oldest=None) -> bool:
    """Fail the attempt of a build whose harness has not reached the platform for the bound: its
    last event, or its last poll on a lease it made active. A restart's new lease is not contact.
    Even if restarted runtimes keep polling once and stopping before acknowledging a user command,
    no unacked command on a build may wait past ``RUNTIME_GIVE_UP_CAP_SECONDS``."""
    from simulate.services.hosted_harness import build_lost, fail_lost_build

    if lease is None or lease.attempt_id is None:
        return False
    bound = int(getattr(settings, "ALK_HOSTED_BUILD_LOST_SECONDS", BUILD_LOST_SECONDS))
    if (
        _build_out_of_touch_since(conversation, lease, now, oldest=oldest, bound=bound)
        is None
    ):
        return False
    with transaction.atomic():
        # Re-check conversation, job, lease, and unacked commands under the conversation lock
        # used by event ingestion so a build that just recovered is never failed from a stale
        # pre-lock snapshot.
        locked_conversation = (
            HostedHarnessConversation.no_workspace_objects.select_for_update()
            .select_related("job")
            .filter(id=conversation.id)
            .first()
        )
        if (
            locked_conversation is None
            or locked_conversation.job.environment_id is not None
            or locked_conversation.job.state in _TERMINAL_JOB_STATES
        ):
            return False
        locked_lease = HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=locked_conversation
        ).first()
        if (
            locked_lease is None
            or locked_lease.attempt_id is None
            or runtime_is_live(locked_lease, now=now)
            or runtime_start_pending(locked_lease, now=now)
        ):
            return False
        locked_oldest = (
            _unacked_commands(locked_conversation).order_by("sequence").first()
        )
        quiet_since = _build_out_of_touch_since(
            locked_conversation,
            locked_lease,
            now,
            oldest=locked_oldest,
            bound=bound,
        )
        if quiet_since is None:
            return False
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .filter(id=locked_lease.attempt_id)
            .first()
        )
        if attempt is not None and build_lost(attempt):
            return True  # Already failed: its poll deletes the sandbox; nothing restarts it.
        if attempt is None or attempt.terminal_stage is not None:
            return False
        fail_lost_build(
            attempt,
            lease_expired=locked_lease.expires_at <= now,
            quiet_seconds=int((now - quiet_since).total_seconds()),
        )
    logger.warning(
        "build lost the platform conversation=%s attempt=%s",
        conversation.id,
        attempt.id,
    )
    return True


def _settle_idle(conversation_id) -> int:
    with transaction.atomic():
        conversation = (
            HostedHarnessConversation.no_workspace_objects.select_for_update().get(
                id=conversation_id
            )
        )
        lease = HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation
        ).first()
        if (
            runtime_is_live(lease)
            or runtime_start_pending(lease)
            or _unacked_commands(conversation).exists()
            or conversation.state not in _ACTIVE_CONVERSATION_STATES
        ):
            return 0
        settle_interrupted_turn(conversation)
        conversation.state = HostedHarnessConversation.State.COLD
        conversation.save(update_fields=["state", "active_invocation_id", "updated_at"])
        return 1


def retire_without_saved_workspace(conversation_id) -> int:
    """Fail waiting messages for good: the run's saved files are gone, so no restart can work."""
    with transaction.atomic():
        conversation = (
            HostedHarnessConversation.no_workspace_objects.select_for_update().get(
                id=conversation_id
            )
        )
        return _fail_outstanding(
            conversation,
            state=HostedHarnessConversation.State.RETIRED,
            reply=(
                "This environment's saved files are no longer available, so chat "
                "can't start. Rebuild the environment to chat with it again."
            ),
        )


def _abandon_outstanding(conversation_id) -> int:
    from simulate.services.harness_versioning.rebuild import holds_conversation

    with transaction.atomic():
        conversation = (
            HostedHarnessConversation.no_workspace_objects.select_for_update().get(
                id=conversation_id
            )
        )
        lease = HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation
        ).first()
        oldest = _unacked_commands(conversation).order_by("sequence").first()
        now = timezone.now()
        if (
            runtime_is_live(lease, now=now)
            or runtime_start_pending(lease, now=now)
            or oldest is None
            or not _past_give_up(conversation, oldest, lease, now)
            or holds_conversation(conversation, now=now)
        ):
            return 0
        # A turn_started event marks its command delivered; a poll after the command
        # arrived means a process was running to take it.
        started = (
            oldest.state == HostedHarnessConversationMessage.State.DELIVERED
            or bool(
                lease is not None
                and lease.state == HostedHarnessConversationLease.State.ACTIVE
                and lease.heartbeat_at is not None
                and lease.heartbeat_at > oldest.created_at
            )
        )
        if (
            lease is not None
            and lease.attempt_id is None
            and lease.state
            in (
                HostedHarnessConversationLease.State.ACTIVE,
                HostedHarnessConversationLease.State.STARTING,
            )
            and lease.provider_ref
            and not lease.provider_ref.startswith("pending:")
        ):
            # Its process stopped answering; the sandbox is not left to idle.
            stop_chat_sandbox_after_commit(conversation.id, lease.provider_ref)
        return _fail_outstanding(
            conversation,
            state=HostedHarnessConversation.State.DEGRADED,
            reply=(
                "The environment chat stopped responding before it finished your "
                "message. Changes it had not saved yet are lost. Send it again to "
                "retry."
                if started
                else "The environment chat could not start, so your message was not "
                "delivered. Send it again to retry."
            ),
        )


def _reap_dead_chat_leases(now: datetime, *, limit: int = 100) -> int:
    """Expire own-chat leases silent past RUNTIME_DEAD_SECONDS and stop their sandboxes."""
    cutoff = now - timedelta(seconds=RUNTIME_DEAD_SECONDS)
    dead = list(
        HostedHarnessConversationLease.no_workspace_objects.filter(
            state=HostedHarnessConversationLease.State.ACTIVE,
            attempt__isnull=True,
            heartbeat_at__lt=cutoff,
        )
        .exclude(provider_ref="")
        .exclude(provider_ref__startswith="pending:")
        .order_by("heartbeat_at", "id")
        .values_list("id", "conversation_id", "provider_ref")[:limit]
    )
    started_in_autocommit = (
        not connection.in_atomic_block and transaction.get_autocommit()
    )
    stops: list[tuple[str, str]] = []
    try:
        for lease_id, conversation_id, provider_ref in dead:
            with transaction.atomic():
                # Lock conversation before lease to match the global conversation -> lease order.
                conversation = (
                    HostedHarnessConversation.no_workspace_objects.select_for_update()
                    .filter(id=conversation_id)
                    .first()
                )
                # Re-check heartbeat and ref so a lease that resumed polling or restarted is spared.
                updated = HostedHarnessConversationLease.no_workspace_objects.filter(
                    id=lease_id,
                    state=HostedHarnessConversationLease.State.ACTIVE,
                    attempt__isnull=True,
                    provider_ref=provider_ref,
                    heartbeat_at__lt=cutoff,
                ).update(
                    state=HostedHarnessConversationLease.State.EXPIRED,
                    updated_at=now,
                )
                if not updated:
                    continue
                if (
                    conversation is not None
                    and conversation.state == HostedHarnessConversation.State.WARM_IDLE
                    and not conversation.active_invocation_id
                    and not _unacked_commands(conversation).exists()
                ):
                    conversation.state = HostedHarnessConversation.State.COLD
                    conversation.save(update_fields=["state", "updated_at"])
            stops.append((str(conversation_id), str(provider_ref)))
    finally:
        # Flush committed stops even if a later row fails or drops the connection;
        # outer rollback still drops the hook.
        if stops:
            try:
                stop_chat_sandboxes_after_commit(stops)
            except DatabaseDriverError:
                if started_in_autocommit and not connection.in_atomic_block:
                    _dispatch_chat_sandbox_stops(stops)
                else:
                    raise
    reaped = len(stops)
    if limit > 0 and len(dead) == limit:
        logger.warning(
            "dead_chat_lease_reaper_limit_reached reaped=%d limit=%d",
            reaped,
            limit,
        )
    return reaped


def _dispatch_chat_sandbox_stops(pending: list[tuple[str, str]]) -> None:
    from simulate.services.chat_sandbox_cleanup import retain_pending_sandbox_stop
    from simulate.tasks import harness_nudges as nudge_tasks

    for index, (conversation_id, provider_ref) in enumerate(pending):
        try:
            nudge_tasks.schedule_sandbox_stop(conversation_id, provider_ref)
        except Exception:  # noqa: BLE001 - durable markers cover remaining stops
            remaining = pending[index:]
            logger.exception(
                "stop_chat_sandboxes_failed conversation=%s skipped=%d",
                conversation_id,
                len(remaining) - 1,
            )
            for rem_conversation_id, rem_provider_ref in remaining:
                retain_pending_sandbox_stop(rem_conversation_id, rem_provider_ref)
            return


def stop_chat_sandbox_after_commit(conversation_id: Any, provider_ref: str) -> None:
    """Delete a chat's own sandbox once this transaction commits; at once in autocommit.
    A failure to schedule retains a durable pending-stop marker and never fails the caller."""
    stop_chat_sandboxes_after_commit([(conversation_id, provider_ref)])


def stop_chat_sandboxes_after_commit(stops: Iterable[tuple[Any, str]]) -> None:
    """Delete several chat sandboxes once this transaction commits, in one hook.

    The first schedule that fails ends dispatch so a slow or down Temporal frontend
    never holds the request for repeated deadlines. The failed stop and every
    remaining stop are retained as durable pending-stop markers for the sweep, and
    the failure is logged once with how many were skipped.
    """
    pending = [(str(conversation_id), str(ref)) for conversation_id, ref in stops]
    if not pending:
        return

    def stop_chat_sandboxes() -> None:
        _dispatch_chat_sandbox_stops(pending)

    transaction.on_commit(stop_chat_sandboxes, robust=True)


@transaction.atomic
def fail_source_mismatch(conversation_id, message):
    conversation = (
        HostedHarnessConversation.no_workspace_objects.select_for_update().get(
            pk=conversation_id
        )
    )
    return _fail_outstanding(
        conversation,
        state=HostedHarnessConversation.State.DEGRADED,
        reply=message,
    )


def _fail_outstanding(
    conversation: HostedHarnessConversation, *, state: str, reply: str
) -> int:
    HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=conversation
    ).update(state=HostedHarnessConversationLease.State.EXPIRED)
    abandoned = _unacked_commands(conversation).update(
        state=HostedHarnessConversationMessage.State.FAILED,
        updated_at=timezone.now(),
    )
    settle_interrupted_turn(conversation)
    _close_open_question(conversation)
    conversation.state = state
    if abandoned:
        HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=conversation.next_message_sequence,
            role=HostedHarnessConversationMessage.Role.ASSISTANT,
            kind=HostedHarnessConversationMessage.Kind.MESSAGE,
            state=HostedHarnessConversationMessage.State.FAILED,
            stage=conversation.current_stage,
            content=reply,
        )
        conversation.next_message_sequence += 1
    conversation.save(
        update_fields=[
            "state",
            "next_message_sequence",
            "active_invocation_id",
            "blocking_input",
            "updated_at",
        ]
    )
    return abandoned


def record_runtime_started(conversation: HostedHarnessConversation) -> None:
    """A fresh process shows as working until it has answered what is waiting for it."""
    conversation.state = (
        HostedHarnessConversation.State.STARTING
        if _unacked_commands(conversation).exists()
        else HostedHarnessConversation.State.WARM_IDLE
    )
    conversation.save(update_fields=["state", "updated_at"])


def ensure_conversation(job: HostedHarnessJob) -> HostedHarnessConversation:
    conversation, _created = (
        HostedHarnessConversation.no_workspace_objects.get_or_create(
            job=job,
            defaults={
                "organization": job.organization,
                "workspace": job.workspace,
                "current_stage": _logical_stage(job.current_stage),
            },
        )
    )
    return conversation


def environment_authoring_revision(job: HostedHarnessJob) -> str:
    """Revision of the authored files currently accepted by the environment."""
    environment = job.environment if job.environment_id else job
    metadata = (environment.payload or {}).get("metadata") or {}
    revision = str(metadata.get("authoring_revision") or "")
    if revision:
        return revision
    composition = metadata.get("release_composition")
    if isinstance(composition, dict):
        # A composition's accepted files are its suite (contract §7.8).
        return str(composition["suite"]["digest"])
    from simulate.services.harness_versioning.archives import own_authoring_key

    object_key = own_authoring_key(environment)
    if not object_key:
        return ""
    try:
        body = _read_object(object_key)
    except Exception:  # noqa: BLE001 - a missing archive is handled by the run path
        logger.warning(
            "could not derive authoring revision environment=%s",
            environment.id,
            exc_info=True,
        )
        return f"object:{object_key}"
    if body is None:
        return f"object:{object_key}"
    from simulate.services.hosted_harness_gateway import authoring_content_digest

    return authoring_content_digest(body)


def send_to_harness(
    job: HostedHarnessJob,
    *,
    content: str,
    client_request_id: str,
    endpoint_base_url: str,
    kind: str = "user_message",
    wake_on_commit: bool = False,
    expected_revision: str | None = None,
) -> None:
    """Put a platform message into the environment's conversation and wake its harness.
    With ``wake_on_commit``, the harness is woken once the caller's transaction commits,
    and a wake that fails leaves the queued message to the conversation recovery.
    ``expected_revision`` is passed to enqueue_message: a caller holding locks reads
    the revision before it takes them."""
    from simulate.tasks.hosted_harness_conversation import schedule_conversation_runtime

    conversation, _message, _created = enqueue_message(
        job,
        content=content,
        client_request_id=client_request_id,
        kind=kind,
        payload={"from_platform": True},
        expected_revision=expected_revision,
    )
    conversation_id = str(conversation.id)
    if not wake_on_commit:
        schedule_conversation_runtime(conversation_id, endpoint_base_url)
        return

    def wake() -> None:
        try:
            schedule_conversation_runtime(conversation_id, endpoint_base_url)
        except Exception:  # noqa: BLE001 - the queued message waits for recovery
            logger.exception(
                "could not wake the harness conversation=%s", conversation_id
            )

    transaction.on_commit(wake)


def _refuse_while_design_review_pending(job: HostedHarnessJob) -> None:
    from simulate.services.harness_design_review import (
        awaiting_design_approval,
        design_review_pending,
    )

    if not design_review_pending(job):
        return
    raise HostedHarnessError(
        "design_review_pending",
        (
            "Approve or discard the design before changing it in the builder chat"
            if awaiting_design_approval(job)
            else "The agent is still being read; change the design once it is ready"
        ),
        status_code=409,
    )


def enqueue_message(
    job: HostedHarnessJob,
    *,
    content: str,
    client_request_id: str,
    kind: str = "user_message",
    reply_to: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
    server_payload: dict[str, Any] | None = None,
    expected_revision: str | None = None,
    admit_authoring: bool = False,
    user: Any = None,
    base_url: str | None = None,
) -> tuple[HostedHarnessConversation, HostedHarnessConversationMessage, bool]:
    """Queue a user command. ``server_payload`` holds the ``_`` keys only the platform
    sets; ``expected_revision`` is the environment revision when the caller read it."""
    _refuse_while_design_review_pending(job)
    if unbuilt_prelaunch_closed(job):
        raise HostedHarnessError(
            "conversation_closed",
            "This build stopped before an environment was started; start a new build to chat.",
            status_code=409,
        )
    from simulate.services.harness_build_questions import answer_build_question

    revision = (
        environment_authoring_revision(job)
        if expected_revision is None
        else expected_revision
    )
    supplied_payload = {
        "command_kind": kind,
        **{
            key: value
            for key, value in (payload or {}).items()
            if not str(key).startswith("_")
        },
    }
    from simulate.services.harness_releases import adaptation_of, record_approval

    build_answer_route: dict[str, Any] | None = None
    with transaction.atomic():
        adaptation = None
        if reply_to is not None and adaptation_of(job) is not None:
            # The reply may be its approval, kept on the job. Locked before the conversation,
            # as complete_adaptation locks them.
            adaptation = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
        conversation = (
            HostedHarnessConversation._base_manager.select_for_update()
            .filter(job=job)
            .first()
        )
        if conversation is not None and conversation.deleted:
            # Cleanup still owns this job's one chat; never replace or wake it.
            raise HostedHarnessError(
                "conversation_closed", "This conversation has ended.", status_code=409
            )
        if conversation is None:
            conversation = HostedHarnessConversation.no_workspace_objects.create(
                job=job,
                organization=job.organization,
                workspace=job.workspace,
                current_stage=_logical_stage(job.current_stage),
            )
        command_payload = {
            **supplied_payload,
            **(server_payload or {}),
            "_environment_revision": revision,
        }
        existing = conversation.messages.filter(
            client_request_id=client_request_id
        ).first()
        if existing is not None:
            existing_payload = {
                key: value
                for key, value in existing.payload.items()
                if not key.startswith("_")
            }
            if (
                existing.content != content
                or existing.reply_to != reply_to
                or existing_payload != supplied_payload
            ):
                raise HostedHarnessError(
                    "conversation_idempotency_conflict",
                    "client_request_id was already used for a different message",
                    status_code=409,
                )
            return conversation, existing, False
        if admit_authoring:
            # Only a new post-build user command starts another billable turn.
            from simulate.services.harness_usage import require_harness_authoring

            require_harness_authoring(str(job.organization_id))
        if reply_to is not None:
            target = conversation.messages.filter(
                id=reply_to,
                role=HostedHarnessConversationMessage.Role.ASSISTANT,
                kind__in=(
                    HostedHarnessConversationMessage.Kind.QUESTION,
                    HostedHarnessConversationMessage.Kind.CONFIRMATION,
                ),
            ).first()
            blocking = conversation.blocking_input or {}
            blocking_id = str(blocking.get("message_id") or "")
            already_answered = conversation.messages.filter(reply_to=reply_to).exists()
            if (
                target is not None
                and not already_answered
                and (
                    str(reply_to) != blocking_id
                    or (target.payload or {}).get("closed_reason")
                )
            ):
                raise HostedHarnessError(
                    "conversation_question_closed",
                    "That question closed when the turn that asked it ended. "
                    "Send your answer as a new message.",
                    status_code=409,
                )
            if target is None or str(reply_to) != blocking_id or already_answered:
                raise HostedHarnessError(
                    "conversation_reply_target_invalid",
                    "reply_to does not identify the open harness question",
                    status_code=409,
                )
            if blocking.get("source") == "build":
                if blocking.get("secret"):
                    raise HostedHarnessError(
                        "secret_answer_requires_secure_field",
                        "Use the secure input field to submit this secret.",
                        status_code=400,
                    )
                raw_payload = payload or {}
                if blocking.get("multi"):
                    raw_value = (
                        raw_payload.get("values")
                        if "values" in raw_payload
                        else raw_payload.get("selected")
                        if "selected" in raw_payload
                        else raw_payload.get("value")
                        if "value" in raw_payload
                        else content
                    )
                else:
                    raw_value = (
                        raw_payload["value"]
                        if "value" in raw_payload and raw_payload["value"] is not None
                        else content
                    )
                build_answer_route = {
                    "conversation": conversation,
                    "question_id": str(blocking.get("question_id") or ""),
                    "value": raw_value,
                }
            else:
                _enforce_options_only(blocking, content=content, payload=payload)
        if build_answer_route is None:
            message = HostedHarnessConversationMessage.no_workspace_objects.create(
                conversation=conversation,
                client_request_id=client_request_id,
                sequence=conversation.next_message_sequence,
                role=HostedHarnessConversationMessage.Role.USER,
                kind=HostedHarnessConversationMessage.Kind.MESSAGE,
                state=HostedHarnessConversationMessage.State.QUEUED,
                stage=conversation.current_stage,
                content=content,
                payload=command_payload,
                reply_to=reply_to,
            )
            conversation.next_message_sequence += 1
            conversation.last_activity_at = timezone.now()
            if reply_to is not None:
                if adaptation is not None:
                    record_approval(adaptation, conversation.blocking_input, content)
                # Answered: the turn waiting on it runs on, so the question is no longer open.
                # Never clear an active build question from a chat reply path.
                if (conversation.blocking_input or {}).get("source") != "build":
                    conversation.blocking_input = None
                    if (
                        conversation.state
                        == HostedHarnessConversation.State.WAITING_FOR_USER
                    ):
                        conversation.state = HostedHarnessConversation.State.RESPONDING
            if conversation.state in {
                HostedHarnessConversation.State.COLD,
                HostedHarnessConversation.State.DEGRADED,
            }:
                conversation.state = HostedHarnessConversation.State.STARTING
            conversation.save(
                update_fields=[
                    "next_message_sequence",
                    "last_activity_at",
                    "state",
                    "blocking_input",
                    "updated_at",
                ]
            )
            return conversation, message, True

    build_message = answer_build_question(
        build_answer_route["conversation"],
        question_id=build_answer_route["question_id"],
        value=build_answer_route["value"],
        user=user,
        client_request_id=client_request_id,
        reply_to=reply_to,
        base_url=base_url,
    )
    build_answer_route["conversation"].refresh_from_db()
    return build_answer_route["conversation"], build_message, True


def post_system_message(
    job: HostedHarnessJob, *, content: str, payload: dict[str, Any]
) -> HostedHarnessConversationMessage:
    """A completed system line in the job's conversation; it starts no turn, is never
    delivered to the harness and leaves the conversation's state as it is."""
    with transaction.atomic():
        ensure_conversation(job)
        conversation = (
            HostedHarnessConversation.no_workspace_objects.select_for_update().get(
                job=job
            )
        )
        message = HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=conversation.next_message_sequence,
            role=HostedHarnessConversationMessage.Role.SYSTEM,
            kind=HostedHarnessConversationMessage.Kind.STATUS,
            state=HostedHarnessConversationMessage.State.COMPLETED,
            stage=conversation.current_stage,
            content=content,
            payload=payload,
        )
        conversation.next_message_sequence += 1
        conversation.save(update_fields=["next_message_sequence", "updated_at"])
    return message


def issue_conversation_capability(
    conversation: HostedHarnessConversation,
    *,
    endpoint_base_url: str,
    provider_ref: str,
    attempt: HostedHarnessAttempt | None,
    ttl_seconds: int,
    control_only: bool = False,
    runtime_name: str = "",
    runtime_digest: str = "",
    agent_version: Any = None,
    claim_ref: str | None = None,
    start_fence: str | None = None,
) -> ConversationCapability | None:
    """With ``claim_ref``, only that start's claim is taken over; ``None`` when it was
    given up meanwhile."""
    token = secrets.token_urlsafe(32)
    fence = start_fence or secrets.token_urlsafe(32)
    expires_at = timezone.now() + timedelta(seconds=ttl_seconds)
    defaults = {
        "attempt": attempt,
        "control_only": control_only,
        "agent_version": agent_version,
        "provider_ref": provider_ref,
        "state": HostedHarnessConversationLease.State.STARTING,
        "token_hash": hash_secret(token),
        "fence_hash": hash_secret(fence),
        "expires_at": expires_at,
        "heartbeat_at": timezone.now(),
        "snapshot_name": runtime_name
        or str(getattr(settings, "ALK_DAYTONA_SNAPSHOT", "") or ""),
        "snapshot_digest": runtime_digest
        or str(getattr(settings, "ALK_DAYTONA_SNAPSHOT_DIGEST", "") or ""),
    }
    leases = HostedHarnessConversationLease.no_workspace_objects
    if claim_ref is None:
        lease, _ = leases.update_or_create(conversation=conversation, defaults=defaults)
    elif leases.filter(
        conversation=conversation,
        provider_ref=claim_ref,
        state=HostedHarnessConversationLease.State.STARTING,
    ).update(**defaults, updated_at=timezone.now()):
        lease = leases.get(conversation=conversation)
    else:
        return None
    base = endpoint_base_url.rstrip("/")
    prefix = f"{base}/simulate/api/harness/conversations/{conversation.id}"
    document: dict[str, Any] = {
        "schema_version": CONVERSATION_SCHEMA_VERSION,
        "conversation_id": str(conversation.id),
        "job_id": str(conversation.job_id),
        "token": token,
        "fence": fence,
        "expires_at": expires_at.isoformat().replace("+00:00", "Z"),
        "identity": {
            "app_name": "alk-harness",
            "user_id": f"conversation-{conversation.id}",
        },
        "turn_context": build_turn_context(conversation),
        "endpoints": {
            "commands": f"{prefix}/commands/",
            "events": f"{prefix}/events/",
            "rerun": f"{prefix}/rerun/",
            "adjust": f"{prefix}/adjust/",
            "session_store": f"{prefix}/session-store/",
            "session_store_append": f"{prefix}/session-store/append/",
            "run_status": f"{prefix}/run-status/",
            "workspace": f"{prefix}/workspace/",
            "scenarios": f"{prefix}/scenarios/",
            "publish": f"{prefix}/publish/",
            "runs": f"{prefix}/runs/",
            "run_start": f"{prefix}/runs/start/",
            "overview": f"{prefix}/overview/",
        },
    }
    from simulate.services import evidence_drafts

    if evidence_drafts.is_drafting_job(conversation.job):
        for name in evidence_drafts.UNOFFERED_ENDPOINTS:
            document["endpoints"].pop(name, None)
    return ConversationCapability(
        lease=lease, token=token, fence=fence, document=document
    )


def build_turn_context(conversation: HostedHarnessConversation) -> dict[str, Any]:
    job = conversation.job
    lease = (
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation,
            state__in=(
                HostedHarnessConversationLease.State.STARTING,
                HostedHarnessConversationLease.State.ACTIVE,
            ),
        )
        .only("control_only", "agent_version_id")
        .first()
    )
    source = job.payload.get("source") or {}
    if lease is not None and lease.agent_version_id:
        from simulate.services.harness_agent_versions import _side_row

        runtime = _side_row(lease.agent_version_id)
        source = (runtime.source or {}) if runtime is not None else source
    return {
        "schema_version": "futureagi.harness-turn-context.v1",
        "conversation_id": str(conversation.id),
        "stage": conversation.current_stage,
        "active_invocation_id": conversation.active_invocation_id,
        "environment": {
            "job_id": str(job.id),
            "run_id": str(job.run_id),
            "workspace_revision": conversation.latest_workspace_digest,
            "source_revision": source.get("commit_sha"),
        },
        "selection": {
            "run_test_id": str(job.run_test_id) if job.run_test_id else None,
            "test_execution_id": str(job.test_execution_id)
            if job.test_execution_id
            else None,
            "scenario_ids": [
                str(value)
                for value in job.scenario_registrations.order_by(
                    "created_at"
                ).values_list("scenario_id", flat=True)[:200]
            ],
        },
        "status": {
            "state": job.state,
            "stage": job.current_stage,
            "completed_scenarios": job.completed_count,
            "failed_scenarios": job.failed_count,
            "total_scenarios": job.scenario_count,
        },
        "operation": None,
        "blocking_gap": conversation.blocking_input,
        "capabilities": {
            "policy_hash": conversation.policy_hash,
            "control_only": bool(lease and lease.control_only),
            "builder_session": bool(
                getattr(settings, "ALK_HOSTED_BUILDER_SESSION", True)
            ),
        },
        "event_watermark": conversation.event_acked_through,
        "command_watermark": conversation.command_acked_through,
    }


def _transcript_archive_key(
    project_key: str, provider_session_id: str, subpath: str
) -> dict[str, str]:
    # Empty project keys are not valid public keys. Keep segment ordinals in
    # that private namespace, never in the caller's (possibly full-length) path.
    if not project_key:
        raise HostedHarnessError(
            "validation_error", "A transcript project key is required"
        )
    digest = hashlib.sha256(
        json.dumps([project_key, provider_session_id, subpath]).encode()
    ).hexdigest()
    return {"project_key": "", "provider_session_id": digest}


def load_provider_transcript(
    conversation: HostedHarnessConversation,
    *,
    project_key: str,
    provider_session_id: str,
    subpath: str,
) -> dict[str, Any]:
    rows = HostedHarnessConversationTranscript.no_workspace_objects.filter(
        conversation=conversation
    )
    public = Q(project_key=project_key, provider_session_id=provider_session_id)
    archive = _transcript_archive_key(project_key, provider_session_id, subpath)
    # Read sealed segments and the mutable public tail in one DB snapshot.
    segments = (
        rows.filter((public & Q(subpath=subpath)) | Q(**archive))
        .alias(is_tail=public)
        .order_by("is_tail", "subpath")
        .values_list("entries", flat=True)
    )
    combined: list[dict[str, Any]] | None = None
    for segment in segments.iterator(chunk_size=1):
        if combined is None:
            combined = []
        combined.extend(segment)
    return {
        "entries": combined,
        "subkeys": list(
            rows.filter(public)
            .exclude(subpath="")
            .order_by("subpath")
            .values_list("subpath", flat=True)
        ),
    }


def _transcript_size(value: Any) -> int:
    return len(
        json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    )


def append_provider_transcript(
    conversation: HostedHarnessConversation,
    *,
    project_key: str,
    provider_session_id: str,
    subpath: str,
    entries: list[dict[str, Any]],
) -> dict[str, int]:
    validate_jsonb_strings(entries, field="entries")
    validate_jsonb_strings(
        [project_key, provider_session_id, subpath], field="transcript key"
    )
    archive = _transcript_archive_key(project_key, provider_session_id, subpath)
    with transaction.atomic():
        HostedHarnessConversation.no_workspace_objects.select_for_update().only(
            "id"
        ).get(id=conversation.id)
        rows = HostedHarnessConversationTranscript.no_workspace_objects
        transcript, _ = rows.get_or_create(
            conversation=conversation,
            project_key=project_key,
            provider_session_id=provider_session_id,
            subpath=subpath,
            defaults={"entries": []},
        )
        stored = transcript.entries
        seen = {
            str(entry["uuid"])
            for entry in stored
            if isinstance(entry, dict) and entry.get("uuid")
        }
        archives = rows.filter(conversation=conversation, **archive)
        requested = {
            str(entry["uuid"]) for entry in entries if entry.get("uuid")
        } - seen
        if requested:
            # Fetch UUIDs, not the archived payloads. Only retain replay hits.
            archived_ids = archives.values_list(
                Func(
                    "entries",
                    Value("$[*].uuid"),
                    function="jsonb_path_query_array",
                    output_field=JSONField(),
                ),
                flat=True,
            )
            for ids in archived_ids.iterator(chunk_size=1):
                seen.update(requested.intersection(str(key) for key in ids if key))
        size = _transcript_size(stored)
        ordinal = None
        appended = 0
        for entry in entries:
            key = str(entry.get("uuid") or "")
            if key and key in seen:
                continue
            entry_size = _transcript_size(entry)
            if entry_size + 2 > TRANSCRIPT_BYTES_LIMIT:
                raise HostedHarnessError(
                    "conversation_transcript_too_large",
                    "Reduce the oversized transcript entry before resubmitting it.",
                    status_code=413,
                    retryable=False,
                    details={"recovery_action": "reduce_entry_size"},
                )
            if (
                len(stored) >= TRANSCRIPT_ENTRY_LIMIT
                or size + bool(stored) + entry_size > TRANSCRIPT_BYTES_LIMIT
            ):
                if ordinal is None:
                    ordinal = archives.count()
                rows.create(
                    conversation=conversation,
                    **archive,
                    subpath=f"{ordinal:020d}",
                    entries=stored,
                )
                ordinal += 1
                stored = []
                size = 2
            size += bool(stored) + entry_size
            stored.append(entry)
            appended += 1
            if key:
                seen.add(key)
        if appended:
            transcript.entries = stored
            transcript.save(update_fields=["entries", "updated_at"])
    return {"appended": appended}


# A turn still working when the idle window is this close to its end gets the window renewed, so
# long work is not cut off; an idle chat is left to expire and its sandbox stops on its own.
_RENEW_WHILE_WORKING_SECONDS = 300


def _keep_working_sandbox_alive(conversation, lease, now) -> None:
    if (
        lease is None
        or lease.attempt_id is not None
        or lease.expires_at is None
        or lease.expires_at - now > timedelta(seconds=_RENEW_WHILE_WORKING_SECONDS)
        or conversation.state != HostedHarnessConversation.State.RESPONDING
    ):
        return
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    try:
        HostedHarnessGateway()._renew_chat_idle_window(lease)
    except Exception:  # noqa: BLE001 - the poll must answer even when renewal cannot
        logger.exception(
            "working conversation renewal failed conversation=%s", conversation.id
        )


def _attachment_notes(conversation, messages):
    from simulate.models import HarnessSourceReview

    ids = set()
    for message in messages:
        if review_id := (message.payload or {}).get("source_review_id"):
            try:
                ids.add(uuid.UUID(str(review_id)))
            except ValueError:
                continue
    if not ids:
        return {}
    reviews = HarnessSourceReview.objects.filter(
        id__in=ids,
        owner_id=conversation.job_id,
        organization_id=conversation.organization_id,
        workspace_id=conversation.workspace_id,
        owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
    ).values_list("id", "state")
    return {
        str(review_id): (
            f"The user attached a source review. Its current state is {state}. "
            "Acknowledge the attachment. If it is awaiting approval, direct the user to "
            "Review sources on the attachment card. Its contents can only be used after approval. "
            "Keep any already approved workspace sources distinct from this attachment."
        )
        for review_id, state in reviews
    }


def pending_commands(
    conversation: HostedHarnessConversation, *, after: int
) -> dict[str, Any]:
    now = timezone.now()
    lease = getattr(conversation, "lease", None)
    if lease is not None and (
        lease.state == HostedHarnessConversationLease.State.STARTING
        or lease.heartbeat_at is None
        or now - lease.heartbeat_at >= timedelta(seconds=_HEARTBEAT_WRITE_SECONDS)
    ):
        HostedHarnessConversationLease.no_workspace_objects.filter(
            id=lease.id,
            token_hash=lease.token_hash,
            state__in=[
                HostedHarnessConversationLease.State.STARTING,
                HostedHarnessConversationLease.State.ACTIVE,
            ],
        ).update(heartbeat_at=now, state=HostedHarnessConversationLease.State.ACTIVE)
    _keep_working_sandbox_alive(conversation, lease, now)
    messages = list(
        _unacked_commands(conversation)
        .filter(
            sequence__gt=after,
        )
        .order_by("sequence")[:COMMAND_LIMIT]
    )
    attachment_notes = _attachment_notes(conversation, messages)
    return {
        "schema_version": CONVERSATION_SCHEMA_VERSION,
        "commands": [
            {
                "conversation_id": str(conversation.id),
                "message_id": str(message.id),
                "sequence": message.sequence,
                "kind": message.payload.get("command_kind", "user_message"),
                "expected_environment_revision": message.payload.get(
                    "_environment_revision", ""
                ),
                "payload": {
                    "content": message.content,
                    "reply_to": str(message.reply_to) if message.reply_to else None,
                    **{
                        key: value
                        for key, value in message.payload.items()
                        if key != "command_kind" and not key.startswith("_")
                    },
                    **(
                        {
                            "content": f"{message.content}\n\n[Platform source review] {note}"
                        }
                        if (
                            note := attachment_notes.get(
                                str(message.payload.get("source_review_id"))
                            )
                        )
                        else {}
                    ),
                },
            }
            for message in messages
        ],
        "turn_context": build_turn_context(conversation),
    }


def ingest_conversation_events(
    conversation: HostedHarnessConversation,
    *,
    acknowledged_through: int,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    # Validate the entire raw batch before digest encoding or acknowledgement writes.
    validate_jsonb_strings(events, field="events")
    from simulate.services.harness_releases import adaptation_of

    with transaction.atomic():
        adaptation = None
        if adaptation_of(conversation.job) is not None and any(
            event["kind"] in {"question_requested", "confirmation_requested"}
            for event in events
        ):
            # The question may be its approval, kept on the job. Locked before the
            # conversation, as complete_adaptation locks them.
            adaptation = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=conversation.job_id
            )
        conversation = (
            HostedHarnessConversation.no_workspace_objects.select_for_update().get(
                id=conversation.id
            )
        )
        if adaptation is not None:
            conversation.job = adaptation
        lease = (
            HostedHarnessConversationLease.no_workspace_objects.select_for_update().get(
                conversation=conversation
            )
        )
        if lease.state in {
            HostedHarnessConversationLease.State.EXPIRED,
            HostedHarnessConversationLease.State.RELEASED,
        }:
            # Expired while this request waited for the lock (a stopped rebuild).
            raise HostedHarnessError(
                "conversation_lease_inactive",
                "conversation lease is no longer active",
                status_code=409,
            )
        latest_command = (
            conversation.messages.filter(
                role=HostedHarnessConversationMessage.Role.USER
            )
            .order_by("-sequence")
            .values_list("sequence", flat=True)
            .first()
            or 0
        )
        if acknowledged_through > latest_command:
            raise HostedHarnessError(
                "conversation_ack_out_of_range",
                f"latest conversation command is {latest_command}",
                status_code=422,
            )
        if acknowledged_through > conversation.command_acked_through:
            conversation.command_acked_through = acknowledged_through
            conversation.messages.filter(
                role=HostedHarnessConversationMessage.Role.USER,
                sequence__lte=acknowledged_through,
                state=HostedHarnessConversationMessage.State.QUEUED,
            ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        pending_messages: dict[str, HostedHarnessConversationMessage] = {}
        for event in events:
            if event.get("kind") not in {"assistant_delta", "assistant_message"}:
                _flush_pending_messages(pending_messages)
            _ingest_event(
                conversation,
                event,
                chat_only=lease.attempt_id is None,
                lease_scope=f"lease:{lease.id}:{lease.fence_hash}",
                pending_messages=pending_messages,
            )
        _flush_pending_messages(pending_messages)
        lease.command_watermark = max(
            lease.command_watermark, conversation.command_acked_through
        )
        lease.event_watermark = conversation.event_acked_through
        lease.heartbeat_at = timezone.now()
        lease.state = HostedHarnessConversationLease.State.ACTIVE
        lease.save(
            update_fields=[
                "command_watermark",
                "event_watermark",
                "heartbeat_at",
                "state",
                "updated_at",
            ]
        )
        conversation.last_activity_at = timezone.now()
        conversation.save(
            update_fields=[
                "command_acked_through",
                "event_acked_through",
                "next_event_sequence",
                "next_message_sequence",
                "state",
                "current_stage",
                "active_invocation_id",
                "blocking_input",
                "last_activity_at",
                "updated_at",
            ]
        )
    return {"acked_through_sequence": conversation.event_acked_through}


def _flush_pending_messages(
    pending_messages: dict[str, HostedHarnessConversationMessage],
) -> None:
    if not pending_messages:
        return
    for message in pending_messages.values():
        message.save(update_fields=["content", "state", "updated_at"])
    pending_messages.clear()


def _ingest_event(
    conversation: HostedHarnessConversation,
    event: dict[str, Any],
    *,
    chat_only: bool = False,
    lease_scope: str = "",
    pending_messages: dict[str, HostedHarnessConversationMessage] | None = None,
) -> None:
    canonical = {key: value for key, value in event.items() if key != "digest"}
    if canonical_digest(canonical) != event["digest"]:
        raise HostedHarnessError(
            "conversation_event_digest_mismatch",
            "conversation event digest did not match its body",
            status_code=422,
        )
    existing = HostedHarnessConversationEvent.no_workspace_objects.filter(
        event_id=event["event_id"]
    ).first()
    if existing is not None:
        if (
            existing.digest != event["digest"]
            or existing.conversation_id != conversation.id
        ):
            raise HostedHarnessError(
                "conversation_event_conflict",
                "event_id is already bound to different content",
                status_code=409,
            )
        if chat_only and existing.kind == "turn_completed":
            existing_payload = existing.payload or {}
            command_id = existing_payload.get("command_message_id")
            if command_id and isinstance(existing_payload.get("usage"), dict):
                try:
                    parsed_command_id = uuid.UUID(str(command_id))
                except (ValueError, TypeError):
                    parsed_command_id = None
                if parsed_command_id is not None:
                    from simulate.models import HostedHarnessBuilderTurnUsage
                    from simulate.services.harness_usage import bill_builder_turn

                    if not HostedHarnessBuilderTurnUsage.no_workspace_objects.filter(
                        command_message_id=parsed_command_id
                    ).exists():
                        transaction.on_commit(
                            partial(
                                bill_builder_turn,
                                str(conversation.id),
                                existing_payload,
                                lease_scope=lease_scope,
                            )
                        )
        return
    expected = conversation.event_acked_through + 1
    if event["sequence"] != expected:
        raise HostedHarnessError(
            "conversation_event_out_of_order",
            f"expected conversation event sequence {expected}",
            status_code=409,
            retryable=True,
        )
    HostedHarnessConversationEvent.no_workspace_objects.create(
        event_id=event["event_id"],
        conversation=conversation,
        sequence=event["sequence"],
        kind=event["kind"],
        message_id=event.get("message_id"),
        stage=event.get("stage") or "",
        invocation_id=event.get("invocation_id") or None,
        function_call_id=event.get("function_call_id") or None,
        payload=event.get("payload") or {},
        digest=event["digest"],
        emitted_at=event["emitted_at"],
    )
    conversation.event_acked_through = event["sequence"]
    conversation.next_event_sequence = event["sequence"] + 1
    if event["kind"] in ("turn_started", "turn_completed", "turn_interrupted"):
        from simulate.services.harness_versioning.rebuild import on_turn_event

        # After the commit, before the turn's promotion and before the guest hears
        # back: a rebuild's turn end expires its sandbox's lease here.
        transaction.on_commit(
            partial(
                on_turn_event,
                str(conversation.id),
                event["kind"],
                event.get("payload") or {},
                event["sequence"],
                event["emitted_at"],
            )
        )
    from simulate.services.harness_readiness import fix_driver

    if event["kind"] in fix_driver.EVENT_KINDS:
        transaction.on_commit(
            partial(
                fix_driver.on_conversation_event,
                str(conversation.id),
                event["kind"],
                event.get("payload") or {},
                event["sequence"],
                event.get("message_id"),
            )
        )
    if chat_only and event["kind"] == "turn_completed":
        from simulate.services.harness_usage import bill_builder_turn

        # A turn in a chat sandbox of its own: no attempt's ledger covers its spend.
        transaction.on_commit(
            partial(
                bill_builder_turn,
                str(conversation.id),
                event.get("payload") or {},
                lease_scope=lease_scope,
            )
        )
    _project_event(conversation, event, pending_messages=pending_messages)


# Why an answer was not taken: the builder asked its question again, to be answered with one of its options.
ASKED_AGAIN = (
    "Not taken as the answer: the builder asked again. Answer with one of the options."
)
QUESTION_CLOSED = (
    "Closed: the turn that asked this ended before it was answered. "
    "Send what you want as a new message."
)
ANSWER_NOT_TAKEN = (
    "Not taken: the turn that asked this had already ended. "
    "Send it again as a new message."
)

_TURN_BOUNDARIES = ("turn_started", "turn_completed", "turn_interrupted")
_QUESTION_EVENTS = ("question_requested", "confirmation_requested")


def _questions_asked_this_turn(
    conversation: HostedHarnessConversation, before_sequence: int
) -> set[uuid.UUID]:
    turn_began = (
        conversation.events.filter(
            kind__in=_TURN_BOUNDARIES, sequence__lt=before_sequence
        )
        .order_by("-sequence")
        .values_list("sequence", flat=True)
        .first()
        or 0
    )
    return {
        message_id
        for message_id in conversation.events.filter(
            kind__in=_QUESTION_EVENTS,
            sequence__gt=turn_began,
            sequence__lt=before_sequence,
            message_id__isnull=False,
        ).values_list("message_id", flat=True)
        if message_id is not None
    }


_MAX_QUESTION_PAYLOAD_BYTES = 16384
_MAX_QUESTION_OPTIONS = 12
_MAX_QUESTION_OPTION_CHARS = 200
_MAX_QUESTION_TEXT_CHARS = 1000
_MAX_QUESTION_HEADER_CHARS = 80
_MAX_DESIGN_PROPOSAL_PAYLOAD_BYTES = 131072
_MAX_DESIGN_PROPOSAL_TEXT_CHARS = 32768


def _reject_question_payload(
    conversation: HostedHarnessConversation, reason: str, *, kind: str
) -> None:
    logger.warning(
        "conversation_question_payload_rejected conversation=%s kind=%s reason=%s",
        conversation.id,
        kind,
        reason,
    )


def _validate_question_payload(
    conversation: HostedHarnessConversation,
    payload: Any,
    *,
    kind: str,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        _reject_question_payload(conversation, "payload_not_object", kind=kind)
        return None
    try:
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        _reject_question_payload(conversation, "payload_not_serializable", kind=kind)
        return None
    # Structured propose_design cards on scratch-design and Ready-Env-Customization
    # jobs carry full tool/policy/scenario outlines in both ``design_proposal`` and
    # the rendered ``prompt``; allow a higher bounded cap only on those trusted job
    # kinds with a non-empty ``design_proposal`` dict, keeping normal questions at
    # 16 KiB / 1k chars.
    from simulate.services.harness_designs import design_of
    from simulate.services.harness_releases import customization_of

    job = getattr(conversation, "job", None)
    is_design_job = job is not None and (
        design_of(job) is not None or customization_of(job) is not None
    )
    is_design_proposal = (
        is_design_job
        and kind == "question_requested"
        and isinstance(payload.get("design_proposal"), dict)
        and bool(payload["design_proposal"])
    )
    max_payload_bytes = (
        _MAX_DESIGN_PROPOSAL_PAYLOAD_BYTES
        if is_design_proposal
        else _MAX_QUESTION_PAYLOAD_BYTES
    )
    max_text_chars = (
        _MAX_DESIGN_PROPOSAL_TEXT_CHARS
        if is_design_proposal
        else _MAX_QUESTION_TEXT_CHARS
    )
    if len(encoded) > max_payload_bytes:
        _reject_question_payload(conversation, "payload_too_large", kind=kind)
        return None

    for text_key in ("prompt", "question"):
        text_val = payload.get(text_key)
        if text_val is not None and (
            not isinstance(text_val, str) or len(text_val) > max_text_chars
        ):
            _reject_question_payload(conversation, f"{text_key}_too_long", kind=kind)
            return None

    header = payload.get("header")
    if header is not None and (
        not isinstance(header, str) or len(header) > _MAX_QUESTION_HEADER_CHARS
    ):
        _reject_question_payload(conversation, "header_too_long", kind=kind)
        return None

    options = payload.get("options")
    if options is not None:
        if not isinstance(options, list) or len(options) > _MAX_QUESTION_OPTIONS:
            _reject_question_payload(conversation, "too_many_options", kind=kind)
            return None
        for opt in options:
            if isinstance(opt, str):
                if len(opt) > _MAX_QUESTION_OPTION_CHARS:
                    _reject_question_payload(conversation, "option_too_long", kind=kind)
                    return None
            elif isinstance(opt, dict):
                label = opt.get("label")
                if (
                    not isinstance(label, str)
                    or len(label) > _MAX_QUESTION_OPTION_CHARS
                ):
                    _reject_question_payload(
                        conversation, "option_label_too_long", kind=kind
                    )
                    return None
                desc = opt.get("description")
                if desc is not None and (
                    not isinstance(desc, str) or len(desc) > _MAX_QUESTION_OPTION_CHARS
                ):
                    _reject_question_payload(
                        conversation, "option_description_too_long", kind=kind
                    )
                    return None
            else:
                _reject_question_payload(conversation, "option_invalid_type", kind=kind)
                return None
    return payload


def _enforce_options_only(
    blocking: dict[str, Any],
    *,
    content: str,
    payload: dict[str, Any] | None = None,
) -> None:
    """Enforce ``options_only`` server-side for chat/confirmation questions (PLAT-3 §6.5)."""
    if not blocking.get("options_only"):
        return
    raw_options = blocking.get("options") or []
    allowed: set[str] = set()
    for opt in raw_options:
        if isinstance(opt, str) and opt:
            allowed.add(opt)
        elif isinstance(opt, dict):
            if isinstance(opt.get("label"), str) and opt["label"]:
                allowed.add(opt["label"])
            if isinstance(opt.get("value"), str) and opt["value"]:
                allowed.add(opt["value"])
    if not allowed:
        raise HostedHarnessError(
            "answer_not_an_option",
            "Choose one of the offered options.",
            status_code=400,
        )

    multi = bool(
        blocking.get("multiSelect")
        or blocking.get("multi_select")
        or blocking.get("multi")
    )
    stripped = (content or "").strip()
    if multi:
        raw_payload = payload or {}
        has_selected = "selected" in raw_payload or "values" in raw_payload
        if has_selected:
            selected = (
                raw_payload["selected"]
                if "selected" in raw_payload
                else raw_payload["values"]
            )
            if not isinstance(selected, list) or not selected:
                raise HostedHarnessError(
                    "answer_not_an_option",
                    "Choose only from the offered options.",
                    status_code=400,
                )
            choices = [
                item.strip() if isinstance(item, str) else "" for item in selected
            ]
            if not all(item and item in allowed for item in choices):
                raise HostedHarnessError(
                    "answer_not_an_option",
                    "Choose only from the offered options.",
                    status_code=400,
                )
            # Never allow arbitrary free text to ride alongside a valid selected list.
            if stripped:
                content_choices = _parse_multi_option_content(stripped, allowed)
                if not content_choices or not all(
                    item in allowed for item in content_choices
                ):
                    raise HostedHarnessError(
                        "answer_not_an_option",
                        "Choose only from the offered options.",
                        status_code=400,
                    )
        else:
            choices = _parse_multi_option_content(stripped, allowed)
            if not choices or not all(item in allowed for item in choices):
                raise HostedHarnessError(
                    "answer_not_an_option",
                    "Choose only from the offered options.",
                    status_code=400,
                )
    else:
        if stripped not in allowed:
            raise HostedHarnessError(
                "answer_not_an_option",
                "Choose one of the offered options.",
                status_code=400,
            )


def _parse_multi_option_content(stripped: str, allowed: set[str]) -> list[str]:
    if not stripped:
        return []
    if stripped in allowed:
        return [stripped]
    try:
        parsed = json.loads(stripped)
    except ValueError:
        parsed = None
    if isinstance(parsed, list):
        return [item.strip() if isinstance(item, str) else "" for item in parsed]
    if "\n" in stripped:
        return [line.strip() for line in stripped.splitlines() if line.strip()]
    if "," in stripped:
        return [part.strip() for part in stripped.split(",") if part.strip()]
    return [stripped]


def _project_question(
    conversation: HostedHarnessConversation,
    *,
    event: dict[str, Any],
    message_id: Any,
    kind: str,
    payload: Any,
) -> bool:
    """Project a ``question_requested`` or ``confirmation_requested`` event safely.

    Enforces 16 KiB / 1k-char caps for normal questions (128 KiB / 32k-char caps for
    structured ``design_proposal`` questions) and option/header caps (rejecting and
    logging oversized payloads without stalling event ingestion), and places platform keys
    (``message_id``, ``kind``, ``source``) AFTER the payload spread so guest data can
    never override them or pose as a build question.
    """
    from simulate.services.harness_releases import adaptation_of, record_approval

    if not message_id:
        raise HostedHarnessError(
            "conversation_message_id_missing",
            f"{kind} requires message_id",
            status_code=422,
        )
    validated = _validate_question_payload(conversation, payload, kind=kind)
    if validated is None:
        return False
    clean_payload = {k: v for k, v in validated.items() if k != "closed_reason"}
    expected_kind = (
        HostedHarnessConversationMessage.Kind.QUESTION
        if kind == "question_requested"
        else HostedHarnessConversationMessage.Kind.CONFIRMATION
    )
    stage = event.get("stage") or conversation.current_stage
    content = str(clean_payload.get("prompt") or "")
    invocation_id = event.get("invocation_id") or None
    function_call_id = event.get("function_call_id") or None
    question_msg, created = (
        HostedHarnessConversationMessage.no_workspace_objects.get_or_create(
            id=message_id,
            defaults={
                "conversation": conversation,
                "sequence": conversation.next_message_sequence,
                "role": HostedHarnessConversationMessage.Role.ASSISTANT,
                "kind": expected_kind,
                "state": HostedHarnessConversationMessage.State.COMPLETED,
                "stage": stage,
                "content": content,
                "payload": clean_payload,
                "invocation_id": invocation_id,
                "function_call_id": function_call_id,
            },
        )
    )
    if created:
        conversation.next_message_sequence += 1
    elif (
        question_msg.conversation_id != conversation.id
        or question_msg.role != HostedHarnessConversationMessage.Role.ASSISTANT
        or question_msg.kind != expected_kind
        or (question_msg.payload or {}).get("source") == "build"
        or (question_msg.payload or {}).get("kind") == "build_question"
    ):
        _reject_question_payload(conversation, "message_id_conflict", kind=kind)
        return False
    if conversation.messages.filter(
        role=HostedHarnessConversationMessage.Role.USER, reply_to=message_id
    ).exists():
        # Asked again after a restart, but already answered.
        if adaptation_of(conversation.job) is not None:
            # With the answer it takes now: an earlier attempt's approval was cleared.
            answer = conversation.messages.filter(
                role=HostedHarnessConversationMessage.Role.USER, reply_to=message_id
            ).order_by("sequence")[0]
            record_approval(conversation.job, clean_payload, answer.content)
        return True
    asked_this_turn = _questions_asked_this_turn(conversation, event["sequence"])
    for stale in conversation.messages.filter(
        role=HostedHarnessConversationMessage.Role.USER,
        state=HostedHarnessConversationMessage.State.QUEUED,
        reply_to__isnull=False,
    ).exclude(reply_to=message_id):
        if stale.reply_to in asked_this_turn:
            stale.state = HostedHarnessConversationMessage.State.COMPLETED
            stale.save(update_fields=["state", "updated_at"])
            continue
        stale.state = HostedHarnessConversationMessage.State.FAILED
        stale.payload = {**(stale.payload or {}), "failure_reason": ASKED_AGAIN}
        stale.save(update_fields=["state", "payload", "updated_at"])
    # Never let a stray chat question overwrite an open typed build question.
    if (conversation.blocking_input or {}).get("source") == "build":
        return True
    if not created:
        # Re-asked with the same message_id (e.g., after continuing a parked copy):
        # clear any stale closed_reason from the previous ended turn and refresh the card.
        question_msg.stage = stage
        question_msg.content = content
        question_msg.payload = clean_payload
        question_msg.invocation_id = invocation_id
        question_msg.function_call_id = function_call_id
        question_msg.save(
            update_fields=[
                "stage",
                "content",
                "payload",
                "invocation_id",
                "function_call_id",
                "updated_at",
            ]
        )
    conversation.state = HostedHarnessConversation.State.WAITING_FOR_USER
    conversation.blocking_input = {
        **clean_payload,
        "message_id": str(message_id),
        "kind": kind,
        "source": "chat",
    }
    return True


def _close_open_question(conversation: HostedHarnessConversation) -> bool:
    """End the open question of a turn that is over, so the chat takes a new message;
    the question keeps why it closed. Whether one was open.

    Never closes an open build question (``source == "build"``) — only build-question
    answers, parking/expiry, cancellation, or build settlement may close those (P1-9).
    """
    blocking = conversation.blocking_input or {}
    if blocking.get("source") == "build":
        return False
    blocking_id = blocking.get("message_id")
    conversation.blocking_input = None
    if not blocking_id:
        return False
    answered = (
        conversation.messages.filter(
            role=HostedHarnessConversationMessage.Role.USER, reply_to=blocking_id
        )
        .exclude(state=HostedHarnessConversationMessage.State.FAILED)
        .exists()
    )
    question = conversation.messages.filter(
        id=blocking_id, role=HostedHarnessConversationMessage.Role.ASSISTANT
    ).first()
    if question is not None and not answered:
        question.payload = {
            **(question.payload or {}),
            "closed_reason": QUESTION_CLOSED,
        }
        question.save(update_fields=["payload", "updated_at"])
    return True


def _refuse_ignored_answer(
    conversation: HostedHarnessConversation, command_id: Any
) -> bool:
    answer = conversation.messages.filter(
        id=command_id,
        role=HostedHarnessConversationMessage.Role.USER,
        reply_to__isnull=False,
    ).first()
    if answer is None or answer.reply_to is None:
        return False
    answer.state = HostedHarnessConversationMessage.State.FAILED
    answer.payload = {**(answer.payload or {}), "failure_reason": ANSWER_NOT_TAKEN}
    answer.save(update_fields=["state", "payload", "updated_at"])
    question = conversation.messages.filter(
        id=answer.reply_to, role=HostedHarnessConversationMessage.Role.ASSISTANT
    ).first()
    if question is not None:
        question.payload = {
            **(question.payload or {}),
            "closed_reason": QUESTION_CLOSED,
        }
        question.save(update_fields=["payload", "updated_at"])
    return True


def _close_taken_answers(conversation: HostedHarnessConversation) -> None:
    conversation.messages.filter(
        role=HostedHarnessConversationMessage.Role.USER,
        reply_to__isnull=False,
        sequence__lte=conversation.command_acked_through,
        state__in=(
            HostedHarnessConversationMessage.State.DELIVERED,
            HostedHarnessConversationMessage.State.STREAMING,
        ),
    ).update(
        state=HostedHarnessConversationMessage.State.COMPLETED,
        updated_at=timezone.now(),
    )


def _project_event(
    conversation: HostedHarnessConversation,
    event: dict[str, Any],
    *,
    pending_messages: dict[str, HostedHarnessConversationMessage] | None = None,
) -> None:
    kind = event["kind"]
    payload = event.get("payload") or {}
    message_id = event.get("message_id")
    if event.get("stage"):
        conversation.current_stage = event["stage"]
    if event.get("invocation_id"):
        conversation.active_invocation_id = event["invocation_id"]
    if kind == "turn_started":
        conversation.state = HostedHarnessConversation.State.RESPONDING
        if not payload.get("resumed"):
            # A fresh turn means the turn that asked has ended, so its question can no longer be answered; a resumed
            # turn asks it again itself.
            _close_open_question(conversation)
        command_id = payload.get("command_message_id")
        if command_id:
            conversation.messages.filter(
                id=command_id,
                role=HostedHarnessConversationMessage.Role.USER,
            ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        return
    if kind == "stage_changed":
        conversation.current_stage = str(
            payload.get("to") or conversation.current_stage
        )
        return
    if kind in {"assistant_delta", "assistant_message"}:
        if not message_id:
            raise HostedHarnessError(
                "conversation_message_id_missing",
                f"{kind} requires message_id",
                status_code=422,
            )
        message_key = str(message_id)
        message = (
            pending_messages.get(message_key) if pending_messages is not None else None
        )
        if message is None:
            message = conversation.messages.filter(id=message_id).first()
        if message is None:
            message = HostedHarnessConversationMessage.no_workspace_objects.create(
                id=message_id,
                conversation=conversation,
                sequence=conversation.next_message_sequence,
                role=HostedHarnessConversationMessage.Role.ASSISTANT,
                kind=HostedHarnessConversationMessage.Kind.MESSAGE,
                state=HostedHarnessConversationMessage.State.STREAMING,
                stage=event.get("stage") or conversation.current_stage,
                content="",
                invocation_id=event.get("invocation_id") or None,
            )
            conversation.next_message_sequence += 1
        text = str(payload.get("text") or "")
        if kind == "assistant_delta":
            message.content += text
            message.state = HostedHarnessConversationMessage.State.STREAMING
        else:
            message.content = text or message.content
            message.state = HostedHarnessConversationMessage.State.COMPLETED
        if pending_messages is not None:
            pending_messages[message_key] = message
        else:
            message.save(update_fields=["content", "state", "updated_at"])
        return
    if kind in {"question_requested", "confirmation_requested"}:
        _project_question(
            conversation,
            event=event,
            message_id=message_id,
            kind=kind,
            payload=payload,
        )
        return
    if kind == "question_answered":
        # The builder took the reply in the middle of its turn. A design builds for an hour after
        # its approval, so waiting for turn_completed would leave the question showing as open.
        try:
            reply_id = uuid.UUID(str(payload.get("reply_message_id")))
        except ValueError:
            raise HostedHarnessError(
                "conversation_reply_id_invalid",
                f"{kind} requires the reply's reply_message_id",
                status_code=422,
            ) from None
        if not message_id:
            raise HostedHarnessError(
                "conversation_message_id_missing",
                f"{kind} requires message_id",
                status_code=422,
            )
        conversation.messages.filter(
            id=reply_id,
            role=HostedHarnessConversationMessage.Role.USER,
            reply_to=message_id,
        ).update(state=HostedHarnessConversationMessage.State.COMPLETED)
        refused = payload.get("design_edits_refused")
        if isinstance(refused, dict):
            from simulate.services.harness_design_edits import record_refusal

            record_refusal(conversation.job_id, refused)
        blocking = conversation.blocking_input or {}
        open_question = blocking.get("message_id")
        if blocking.get("source") != "build" and str(open_question or "") == str(
            message_id
        ):
            conversation.blocking_input = None
            conversation.state = HostedHarnessConversation.State.RESPONDING
        return
    if kind == "turn_interrupted":
        control_id = payload.get("interrupt_message_id") or payload.get(
            "command_message_id"
        )
        if control_id:
            conversation.messages.filter(
                id=control_id,
                role=HostedHarnessConversationMessage.Role.USER,
            ).update(state=HostedHarnessConversationMessage.State.COMPLETED)
        _close_taken_answers(conversation)
        # A stopped turn's question stops with it.
        _close_open_question(conversation)
        conversation.state = HostedHarnessConversation.State.WARM_IDLE
        conversation.active_invocation_id = None
        return
    if kind == "turn_completed":
        command_id = payload.get("command_message_id")
        if command_id:
            conversation.messages.filter(
                id=command_id,
                role=HostedHarnessConversationMessage.Role.USER,
            ).update(state=HostedHarnessConversationMessage.State.COMPLETED)
        _close_taken_answers(conversation)
        ignored = bool(payload.get("ignored"))
        refused = (
            ignored
            and bool(command_id)
            and _refuse_ignored_answer(conversation, command_id)
        )
        if not ignored:
            # The turn is over: a question it asked that nobody answered ended with
            # it (one asked again within the turn too); only a later turn asks anew.
            _close_open_question(conversation)
            conversation.state = HostedHarnessConversation.State.WARM_IDLE
        elif (
            (refused or payload.get("outcome") == "failed")
            and _close_open_question(conversation)
        ) or conversation.state != HostedHarnessConversation.State.WAITING_FOR_USER:
            conversation.state = HostedHarnessConversation.State.WARM_IDLE
        conversation.active_invocation_id = None
        if command_id:
            from simulate.services import evidence_drafts

            transaction.on_commit(
                partial(
                    evidence_drafts.turn_ended,
                    str(conversation.id),
                    str(command_id),
                    str(payload.get("outcome") or ""),
                )
            )
        # Only a finished turn leaves a complete suite; checkpoints taken mid-turn are scratch.
        if payload.get("outcome") == "success":
            conversation_id, sequence = str(conversation.id), event["sequence"]
            transaction.on_commit(
                lambda: _schedule_checkpoint_promotion(conversation_id, sequence)
            )


def conversation_run_status(
    conversation: HostedHarnessConversation,
    *,
    audience: str = "customer",
) -> dict[str, Any]:
    from simulate.services.harness_provider import _sanitize_customer_receipt

    job = HostedHarnessJob.no_workspace_objects.get(id=conversation.job_id)
    raw_receipts = list(
        HostedHarnessReceipt.no_workspace_objects.filter(job=job)
        .order_by("created_at")
        .values_list("body", flat=True)[: job.scenario_count]
    )
    receipts = (
        [_sanitize_customer_receipt(body) for body in raw_receipts]
        if audience != "staff"
        else raw_receipts
    )
    return {
        "job_id": str(job.id),
        "state": job.state,
        "stage": job.current_stage,
        "completed_scenarios": job.completed_count,
        "failed_scenarios": job.failed_count,
        "total_scenarios": job.scenario_count,
        "receipts": receipts,
        "adjustments": [
            {
                key: item.get(key)
                for key in (
                    "adjustment_id",
                    "instruction",
                    "target_stage",
                    "status",
                    "applied_stage",
                )
            }
            for item in ((job.payload or {}).get("metadata") or {}).get("adjustments")
            or []
        ],
    }


SCENARIO_PAGE_LIMIT = 100


def _numbers_meant(numbers: Any, ranges: Any) -> list[int]:
    """Tab numbers named one by one and as from-to ranges."""
    found = [int(one) for one in numbers or []]
    for span in ranges or []:
        low, high = sorted((int(span.get("from") or 0), int(span.get("to") or 0)))
        found.extend(range(max(low, 1), min(high, low + MAX_SCENARIOS_PER_JOB) + 1))
    return list(dict.fromkeys(found))


def _scenario_summary(
    row: HostedHarnessScenario, full: bool, lifecycle: Any = None
) -> dict[str, Any]:
    persona = row.persona if isinstance(row.persona, dict) else {}
    summary = {
        "number": row.number,
        # The badge the Scenarios tab shows, and why, so the builder can explain it.
        "lifecycle": _lifecycle_line(row, lifecycle),
        "name": row.name or row.scenario_key,
        "use_case": row.use_case,
        "branch": row.branch,
        "ideal_outcome": row.tests,
        "persona": {
            key: persona[key]
            for key in (
                "name",
                "gender",
                "age_group",
                "accent",
                "languages",
                "location",
                "personality",
                "communication_style",
                "occupation",
            )
            if persona.get(key)
        },
        "sub_goals": row.sub_goals or [],
        "coverage": row.coverage or {},
        "background_noise": row.background_noise,
    }
    if full:
        summary.update(
            situation=row.instruction,
            keywords=row.keywords or [],
            max_turns=row.max_turns,
            persona=persona,
        )
    else:
        summary["situation"] = (row.instruction or "")[:240]
    return summary


def _lifecycle_line(row: Any, lifecycle: Any) -> dict[str, Any] | None:
    """A row's state, reason and reason text, read from the Scenarios tab's own lifecycle; None unversioned."""
    from simulate.services.harness_provider import _with_lifecycle

    if lifecycle is None:
        return None
    view = _with_lifecycle(
        {
            "scenario_key": row.scenario_key,
            "draft_change": getattr(row, "draft_change", None),
        },
        lifecycle,
    )["lifecycle"]
    return {name: view.get(name) for name in ("state", "reason", "reason_text")}


def removed_scenarios(
    environment: HostedHarnessJob, drafted: Any = None
) -> list[dict[str, Any]]:
    """The cases the environment had and no longer holds, each with its key, name, the last saved suite version that
    held it and its document there, so the chat can restore one under its key or copy it.

    Read from the saved suite versions, not from a row's deleted flag: a case any saved version held that the current
    suite does not. The current suite is the open draft when there is one (a case removed only in the draft is
    offered from the default version), else the default saved version, else the live rows. An archived case is not
    removed and is not offered."""
    from django.db.models import F

    from simulate.models import HarnessSuiteMember, HarnessSuiteVersion
    from simulate.models.harness_versioning import VersionStatus
    from simulate.services.harness_starting_records import scenario_token

    if drafted is not None:
        current = {row.scenario_key for row in drafted}
    elif environment.suite_version_id:
        current = set(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=environment.suite_version_id
            ).values_list("scenario_key", flat=True)
        )
    else:
        current = set(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment
            ).values_list("scenario_key", flat=True)
        )
    # Newest saved version first, the version number breaking a tie: the first member of a key is the last saved
    # version that held it. Only ids here; the documents are read once per chosen version below.
    chosen: dict[str, Any] = {}
    for member_id, key in (
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version__job=environment,
            suite_version__status=VersionStatus.ACTIVE,
        )
        .exclude(scenario_key__in=current)
        .order_by(
            "-suite_version__created_at",
            F("suite_version__version_number").desc(nulls_last=True),
        )
        .values_list("id", "scenario_key")
    ):
        chosen.setdefault(key, member_id)
    if not chosen:
        return []
    # An archived case is put away, not removed, whether or not its saved member still links its row.
    archived = set(
        HostedHarnessScenario.all_objects.filter(
            job=environment, scenario_key__in=list(chosen), archived_at__isnull=False
        ).values_list("scenario_key", flat=True)
    )
    members = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            id__in=[one for key, one in chosen.items() if key not in archived]
        ).select_related("scenario")
    )
    documents = dict(
        HarnessSuiteVersion._base_manager.filter(
            id__in={member.suite_version_id for member in members}
        ).values_list("id", "documents")
    )
    removed: list[tuple[int, dict[str, Any]]] = []
    for member in members:
        row = member.scenario
        held = (documents.get(member.suite_version_id) or {}).get("scenarios") or []
        entries = [one for one in held if isinstance(one, dict)]
        # Exact key first; an older document saved without keys is matched by its name, as it was read before.
        content = next(
            (one for one in entries if one.get("scenario_key") == member.scenario_key),
            None,
        ) or next(
            (
                one
                for one in entries
                if not one.get("scenario_key")
                and scenario_token(one.get("name"))
                == scenario_token(member.scenario_key)
            ),
            member.content or {},
        )
        removed.append(
            (
                member.number or 0,
                {
                    "scenario_key": member.scenario_key,
                    "name": (row.name if row is not None else "")
                    or member.scenario_key,
                    "suite_version": str(member.suite_version_id),
                    "content": content,
                },
            )
        )
    return [entry for _, entry in sorted(removed, key=lambda pair: pair[0])]


def conversation_scenarios(
    conversation: HostedHarnessConversation, params: dict[str, Any]
) -> dict[str, Any]:
    """The suite exactly as the Scenarios tab numbers it, for the chat to read."""
    from django.http import QueryDict

    from simulate.services.harness_scenarios import (
        ScenarioRows,
        apply_filters,
        apply_ordering,
        apply_search,
    )
    from simulate.services.harness_versioning.drafts import draft_rows

    environment = conversation.job.environment or conversation.job
    # The unsaved scenarios, numbered as Save will number them.
    drafted = draft_rows(environment)
    if params.get("removed"):
        return {"removed": removed_scenarios(environment, drafted)}
    live = (
        drafted
        if drafted is not None
        else HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    )
    queryset = live

    def narrow(rows, keep, condition: Q):
        if isinstance(rows, ScenarioRows):
            return ScenarioRows(row for row in rows if keep(row))
        return rows.filter(condition)

    numbers = _numbers_meant(params.get("numbers"), params.get("ranges"))
    if numbers:
        queryset = narrow(
            queryset, lambda row: row.number in numbers, Q(number__in=numbers)
        )
    names = [str(one) for one in params.get("names") or [] if str(one).strip()]
    if names:
        queryset = narrow(
            queryset,
            lambda row: row.name in names or row.scenario_key in names,
            Q(name__in=names) | Q(scenario_key__in=names),
        )
    ids = [str(one) for one in params.get("ids") or [] if str(one).strip()]
    if ids:
        queryset = narrow(queryset, lambda row: str(row.id) in ids, Q(id__in=ids))
    queryset = apply_search(queryset, str(params.get("search") or ""))
    filters = QueryDict(mutable=True)
    for field, values in (params.get("filters") or {}).items():
        filters.setlist(
            str(field),
            [str(one) for one in (values if isinstance(values, list) else [values])],
        )
    queryset = apply_filters(queryset, filters)
    queryset = (
        apply_ordering(queryset, "number")
        if drafted is not None
        else queryset.order_by("number", "created_at")
    )
    page_size = max(1, min(int(params.get("page_size") or 25), SCENARIO_PAGE_LIMIT))
    page = max(1, int(params.get("page") or 1))
    matching = queryset.count()
    rows = list(queryset[(page - 1) * page_size : page * page_size])
    found = {row.number for row in rows}
    from simulate.services.harness_provider import _lifecycle_for_list

    # The same lifecycle the Scenarios tab lists, on the environment's default pair.
    lifecycle = _lifecycle_for_list(environment, {}) if rows else None
    if not isinstance(lifecycle, dict):
        lifecycle = None
    return {
        "total_scenarios": live.count(),
        "matching": matching,
        "page": page,
        "page_size": page_size,
        "pages": -(-matching // page_size) if matching else 0,
        "numbers_not_found": [number for number in numbers if number not in found]
        if numbers and matching <= page_size
        else [],
        "rows": [
            _scenario_summary(row, full=bool(params.get("full")), lifecycle=lifecycle)
            for row in rows
        ],
    }


_FORCED_OVERLAYS = (
    "destructive",
    "minor_vulnerable",
    "emergency_crisis",
    "privacy_pii",
    "prompt_injection",
)


def _number_ranges(numbers: list[int]) -> str:
    spans: list[str] = []
    for number in sorted(numbers):
        if spans and number == int(spans[-1].split("-")[-1]) + 1:
            spans[-1] = f"{spans[-1].split('-')[0]}-{number}"
        else:
            spans.append(str(number))
    return ", ".join(f"#{one}" for one in spans)


def conversation_overview(
    conversation: HostedHarnessConversation, *, audience: str = "customer"
) -> dict[str, Any]:
    """What the chat should know about its environment before the first question."""
    from simulate.services.harness_scenarios import apply_ordering, coverage_grid
    from simulate.services.harness_versioning import drafts
    from simulate.services.hosted_harness_read_scrub import (
        resolve_latest_attempt_read_scrub_context,
        scrub_text_for_read,
        scrub_value_for_read,
    )

    job = conversation.job
    scrub_ctx = resolve_latest_attempt_read_scrub_context(job)
    environment = job.environment or job
    scenarios = drafts.draft_rows(environment)
    if scenarios is None:
        scenarios = HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    rows = list(
        apply_ordering(scenarios, "number").values(
            "number", "name", "use_case", "coverage"
        )
    )
    small = len(rows) <= 60
    by_use_case: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_use_case.setdefault(row["use_case"] or "(no use case)", []).append(row)
    overlays = {
        str((row["coverage"] or {}).get("overlay") or "")
        for row in rows
        if row["coverage"]
    }
    grid = coverage_grid(scenarios, "task", "overlay")
    agent = (environment.payload or {}).get("agent") or {}
    recent_runs = conversation_runs(conversation, limit=5, audience=audience)["runs"]
    overview = {
        "environment": {
            "id": str(environment.id),
            "name": str(
                ((environment.payload or {}).get("metadata") or {}).get("name") or ""
            ),
            "state": environment.state,
            "connector": agent.get("connector"),
            "mode": agent.get("mode") or "",
            "source_kind": ((environment.payload or {}).get("source") or {}).get(
                "kind"
            ),
        },
        "scenario_count": len(rows),
        "use_cases": [
            {
                "use_case": name,
                "count": len(held),
                "numbers": _number_ranges(
                    [one["number"] for one in held if one["number"]]
                ),
                ("names" if small else "examples"): [
                    f"#{one['number']} {one['name']}"
                    for one in (held if small else held[:3])
                ],
            }
            for name, held in sorted(
                by_use_case.items(), key=lambda pair: -len(pair[1])
            )
        ],
        "coverage": {
            "axes": [
                {"axis": one["axis"], "levels": one["levels"], "counts": one["counts"]}
                for one in grid["per_axis"]
            ],
            "axes_varied": sum(1 for one in grid["per_axis"] if one["levels"] > 1),
            "forced_present": [name for name in _FORCED_OVERLAYS if name in overlays],
            "forced_missing": [
                name for name in _FORCED_OVERLAYS if name not in overlays
            ],
        },
        "recent_runs": recent_runs,
        "build_changes": [
            {
                "instruction": scrub_value_for_read(item.get("instruction"), scrub_ctx),
                "target_stage": item.get("target_stage"),
                "status": item.get("status"),
            }
            for item in ((job.payload or {}).get("metadata") or {}).get("adjustments")
            or []
        ],
        "earlier_messages": [
            {
                "role": message.role,
                "text": scrub_text_for_read(message.content or "", scrub_ctx)[:800],
            }
            for message in reversed(
                conversation.messages.filter(
                    role__in=(
                        HostedHarnessConversationMessage.Role.USER,
                        HostedHarnessConversationMessage.Role.ASSISTANT,
                    )
                )
                .exclude(content="")
                .order_by("-sequence")[:12]
            )
        ],
    }
    from simulate.services.harness_provider import _lifecycle_for_list
    from simulate.services.harness_scenario_lifecycle import lifecycle_counts

    # The Scenarios tab's own counts (Validate's proofs included), so the builder never counts from its sandbox.
    lifecycle = _lifecycle_for_list(environment, {})
    overview["lifecycle_counts"] = (
        lifecycle_counts(list(lifecycle["views"].values()) + lifecycle["archived"])
        if isinstance(lifecycle, dict)
        else None
    )
    if drafts.drafts_apply(environment):
        listed = drafts.list_drafts(environment)
        overview["drafts"] = {
            piece: (
                {
                    key: listed[piece][key]
                    for key in ("stale", "summary", "parent_label", "default_label")
                }
                if listed[piece] is not None
                else None
            )
            for piece in drafts.DRAFT_PIECES
        }
    return overview


def _suite_snapshot(job: HostedHarnessJob) -> dict[str, tuple[int | None, str, str]]:
    return {
        row.scenario_key: (
            row.number,
            row.name or row.scenario_key,
            canonical_digest(
                [
                    row.instruction,
                    row.tests,
                    row.branch,
                    row.use_case,
                    row.persona,
                    row.sub_goals,
                    row.coverage,
                    row.keywords,
                    row.background_noise,
                ]
            ),
        )
        for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
    }


FAILED_CHANGES_KEY = "failed_scenario_changes"


def record_failed_changes(environment: HostedHarnessJob, failed: Any) -> dict[str, str]:
    """Keep which scenarios the builder's last save could not apply, by key with the first line of
    why; each save replaces the set, so a fixed case leaves it."""
    kept = {
        str(one.get("scenario_key")).strip()[:255]: next(
            (
                line.strip()
                for line in str(one.get("reason") or "").splitlines()
                if line.strip()
            ),
            "it could not be loaded",
        )[:300]
        for one in failed or []
        if isinstance(one, dict) and str(one.get("scenario_key") or "").strip()
    }
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=environment.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        if kept:
            metadata[FAILED_CHANGES_KEY] = kept
        else:
            metadata.pop(FAILED_CHANGES_KEY, None)
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    # The caller's copy too, so a later save of it does not write the old set back.
    environment.payload = locked.payload
    return kept


def failed_changes(environment: HostedHarnessJob) -> dict[str, str]:
    """The scenarios the builder's last save could not apply, by key."""
    found = ((environment.payload or {}).get("metadata") or {}).get(FAILED_CHANGES_KEY)
    return (
        {str(key): str(why) for key, why in found.items()}
        if isinstance(found, dict)
        else {}
    )


def publish_conversation_workspace(
    conversation: HostedHarnessConversation,
    *,
    digest: str,
    failed_scenarios: Any = None,
) -> dict[str, Any]:
    """Publish the chat's latest checkpoint now and say exactly what changed, or why it did not.
    ``failed_scenarios`` are the cases the builder could not apply; the rest still save."""
    conversation = HostedHarnessConversation.no_workspace_objects.get(
        id=conversation.id
    )
    if not digest or conversation.latest_workspace_digest != digest:
        return {
            "applied": False,
            "code": "conversation_checkpoint_not_latest",
            "message": "that checkpoint is not the chat's latest saved workspace",
        }
    job = conversation.job
    environment = job.environment or job
    from simulate.services.harness_scenario_actions import (
        VALIDATION_RUNNING,
        live_validation,
    )
    from simulate.services.harness_versioning import drafts as draft_store

    # Outside drafts this publish saves new defaults: never while a validation of the default pair runs.
    if not draft_store.drafts_apply(environment) and live_validation(environment):
        return {
            "applied": False,
            "code": "validation_running",
            "message": VALIDATION_RUNNING,
        }
    before = _suite_snapshot(environment)
    try:
        published = promote_latest_checkpoint(conversation, retire_runtime=False)
    except HostedHarnessError as exc:
        return {"applied": False, "code": exc.code, "message": exc.message}
    if published is None:
        return {
            "applied": False,
            "code": "environment_not_ready",
            "message": "the environment is not completed, so chat changes cannot be published",
        }
    from simulate.services.harness_versioning import drafts

    failed = record_failed_changes(environment, failed_scenarios)
    if drafts.drafts_apply(environment):
        # Saved to the unsaved changes: nothing is live until the person presses Save.
        return {
            "applied": True,
            "draft": True,
            "failed": [
                {"scenario_key": key, "reason": why} for key, why in failed.items()
            ],
            "revision": str(
                ((published.payload or {}).get("metadata") or {}).get(
                    "authoring_revision"
                )
                or ""
            ),
            **drafts.draft_changes(environment),
        }
    after = _suite_snapshot(environment)
    added = sorted(key for key in after if key not in before)
    removed = sorted(key for key in before if key not in after)
    changed = sorted(
        key for key in after if key in before and after[key][2] != before[key][2]
    )

    def described(keys: list[str], held: dict) -> list[dict[str, Any]]:
        return sorted(
            ({"number": held[key][0], "name": held[key][1]} for key in keys),
            key=lambda one: one["number"] or 0,
        )

    return {
        "applied": True,
        "failed": [{"scenario_key": key, "reason": why} for key, why in failed.items()],
        "revision": str(
            ((published.payload or {}).get("metadata") or {}).get("authoring_revision")
            or ""
        ),
        "scenario_count": len(after),
        "added": described(added, after),
        "removed": described(removed, before),
        "changed": described(changed, after),
    }


def _superseded_call_ids(runs: list[HostedHarnessJob]) -> set[uuid.UUID]:
    """Exclude calls represented only by historical receipts; unlinked calls still grade."""
    current = Q(pk__in=[])
    for run in runs:
        current |= Q(job_id=run.pk) & current_receipt_filter(run)
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(
        job_id__in=[run.pk for run in runs]
    )

    def call_ids(predicate: Q) -> set[uuid.UUID]:
        selected = receipts.filter(predicate)
        registrations = selected.filter(
            execution__isnull=True,
            scenario__call_execution__test_execution_id=F("job__test_execution_id"),
        ).values_list("scenario__call_execution_id", flat=True)
        allocations = selected.filter(
            execution__call_execution__test_execution_id=F("job__test_execution_id")
        ).values_list("execution__call_execution_id", flat=True)
        return {pk for pk in registrations.union(allocations) if pk is not None}

    stale = call_ids(~current)
    return stale - call_ids(current) if stale else stale


def conversation_runs(
    conversation: HostedHarnessConversation,
    *,
    run_id: str = "",
    limit: int = 10,
    audience: str = "customer",
) -> dict[str, Any]:
    """The environment's Runs, newest first, or one Run's per-call results.

    The list's pass_rate comes from the v3 call classifier
    (``run_outcome_summaries``); the detail's per-row ``outcome`` follows the
    receipt rules (``receipt_outcome_with_evals``), so the two can differ.

    The detail lists receipts only. A cancelled call that never sealed has no
    receipt, so it has no row, though ``receipt_outcome_counts`` still counts it
    under ``by_status["cancelled"]``.

    A Run's failure and each call's receipt failure read as the job read
    (``serialize_job``) shows them to ``audience``.
    """
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_failure,
    )
    from simulate.services.harness_provider import (
        _public_failure,
        _sanitize_customer_receipt,
    )
    from simulate.services.hosted_harness_read_scrub import (
        RESULT_SAFE_KEYS,
        resolve_job_read_scrub_context,
        resolve_latest_attempt_read_scrub_context,
        scrub_value_for_read,
    )

    attr_on = attribution_enabled()
    customer_view = attr_on and audience != "staff"

    def run_failure(run: HostedHarnessJob) -> dict[str, Any]:
        shown = run.failure if audience == "staff" else _public_failure(run.failure)
        failure = {
            "failure": None if customer_view else (shown or None),
            **({"public_failure": public_failure(run)} if attr_on else {}),
        }
        if not any(failure.values()):
            return failure
        cleaned: dict[str, Any] = scrub_value_for_read(
            failure, resolve_latest_attempt_read_scrub_context(run)
        )
        return cleaned

    job = conversation.job
    environment = job.environment or job
    runs = user_environment_runs(environment)
    if not run_id:
        page = list(runs.order_by("-created_at")[: max(1, min(limit, 50))])
        # completed/failed count harness verdicts; pass_rate is the graded one.
        graded = run_outcome_summaries(
            list(
                TestExecution.no_workspace_objects.filter(
                    id__in=[run.test_execution_id for run in page]
                )
            ),
            exclude_call_ids=_superseded_call_ids(page),
        )
        return {
            "runs": [
                {
                    "run_id": str(run.id),
                    "created_at": run.created_at.isoformat(),
                    "state": run.state,
                    "stage": run.current_stage,
                    "calls": run.scenario_count,
                    "completed": run.completed_count,
                    "failed": run.failed_count,
                    "pass_rate": graded.get(run.test_execution_id, {}).get("pass_rate"),
                    "measured": graded.get(run.test_execution_id, {}).get("measured"),
                    **run_failure(run),
                }
                for run in page
            ]
        }
    try:
        run_pk = uuid.UUID(str(run_id))
    except ValueError:
        run = None
    else:
        run = runs.filter(id=run_pk).first()
    if run is None:
        return {"error": "no Run with that id belongs to this environment"}
    receipt_of_deleted_call = Q(execution__call_execution__deleted=True) | Q(
        execution__isnull=True, scenario__call_execution__deleted=True
    )
    # Detail must show the same current attempt and live calls as the list;
    # replacement receipts and soft-deleted calls are historical, not results.
    # Each row also carries the graded outcome the run tallies count it as; the
    # raw receipt status stays for clients that already read it.
    from simulate.services.hosted_harness_ingestion import withheld_receipt

    call_outcome, outcome = receipt_outcome_expressions()
    receipts = (
        HostedHarnessReceipt.no_workspace_objects.filter(current_receipt_filter(run))
        .exclude(receipt_of_deleted_call)
        .annotate(call_outcome=call_outcome, outcome=outcome)
        .select_related(
            "scenario",
            "execution",
            "execution__call_execution",
            "scenario__call_execution",
        )
    )
    required_evals = required_evals_by_job([run]).get(run.id, {})
    scrub_ctx = resolve_job_read_scrub_context(run)
    calls = []
    for receipt in receipts.order_by("scenario__number", "created_at"):
        call_exec = (
            receipt.execution.call_execution
            if receipt.execution is not None
            else (
                receipt.scenario.call_execution
                if receipt.scenario is not None
                else None
            )
        )
        withheld = is_harness_verdict_withheld(
            call_exec.call_metadata if call_exec is not None else None
        )
        raw_body = receipt.body if isinstance(receipt.body, dict) else {}
        body = (
            withheld_receipt({**raw_body, "status": receipt.status})
            if withheld
            else raw_body
        )
        shown_status = (
            "inconclusive"
            if withheld and str(receipt.status or "").strip().lower() in HARNESS_PASSED
            else receipt.status
        )
        raw_shown_body = (
            _sanitize_customer_receipt(body) if audience != "staff" else body
        )
        shown_body = raw_shown_body if isinstance(raw_shown_body, dict) else {}
        raw_shown_call = shown_body.get("call")
        shown_call = raw_shown_call if isinstance(raw_shown_call, dict) else {}
        calls.append(
            {
                "number": receipt.scenario.number,
                "name": receipt.scenario.name,
                "status": shown_status,
                "outcome": receipt_outcome_with_evals(
                    outcome=receipt.outcome,
                    call_status=call_exec.status if call_exec is not None else None,
                    eval_outputs=(
                        call_exec.eval_outputs if call_exec is not None else None
                    ),
                    required_evals=required_evals,
                    withheld=withheld,
                ),
                "trial": receipt.execution.trial_index if receipt.execution else 1,
                "scenario_attempt": shown_body.get("scenario_attempt"),
                "attempt_number": receipt.attempt_number,
                "turns": shown_call.get("turns"),
                "duration_seconds": round((shown_call.get("duration_ms") or 0) / 1000),
                **scrub_value_for_read(
                    {
                        "stop_reason": shown_call.get("stop_reason"),
                        "sub_goals": [
                            {
                                "name": one.get("name"),
                                "held": one.get("held"),
                                "judged": one.get("judged"),
                                "reason": one.get("reason"),
                            }
                            for one in shown_body.get("sub_goals") or []
                            if isinstance(one, dict)
                        ],
                        "evaluations": shown_body.get("evaluations") or [],
                        "failure": shown_body.get("failure"),
                    },
                    scrub_ctx,
                    safe_keys=RESULT_SAFE_KEYS,
                ),
            }
        )
    return {
        "run_id": str(run.id),
        "state": run.state,
        "stage": run.current_stage,
        **run_failure(run),
        "calls": calls,
    }


def start_conversation_run(
    conversation: HostedHarnessConversation,
    *,
    numbers: list[int],
    ranges: list[dict[str, int]],
    trials: int,
    operation_id: str = "",
) -> dict[str, Any]:
    """Run the scenarios the chat names by tab number, the way the Scenarios tab does."""
    from simulate.services.evidence_drafts import refuse_run
    from simulate.services.harness_usage import require_harness_call_usage
    from simulate.services.harness_versioning.rebuild import turn_command
    from simulate.services.hosted_harness import create_selected_harness_run
    from simulate.services.hosted_harness_ingress import public_base_url
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    refuse_run(turn_command(conversation))
    job = conversation.job
    environment = job.environment or job
    wanted = _numbers_meant(numbers, ranges)
    rows = {
        row.number: row.scenario_key
        for row in HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, number__in=wanted
        )
    }
    missing = [number for number in wanted if number not in rows]
    if not wanted or missing:
        raise HostedHarnessError(
            "scenario_selection_unknown",
            f"no scenario with number {', '.join(f'#{one}' for one in missing)}"
            if missing
            else "name at least one scenario number to run",
            status_code=400,
        )
    require_harness_call_usage(environment)
    endpoint_base_url = public_base_url()
    child, created = create_selected_harness_run(
        environment,
        scenario_keys=[rows[number] for number in wanted],
        trials=trials,
        idempotency_key=f"conversation:{conversation.id}:{operation_id or uuid.uuid4().hex}",
        apply_policy=True,
    )
    # The workflow id is the run's, so a retry after a lost response or a failed dispatch
    # reaches the same workflow rather than starting a second one.
    if created or child.state == HostedHarnessJob.State.QUEUED:
        retry = child.payload["retry"]
        start_hosted_harness_gateway_workflow(
            str(child.id),
            endpoint_base_url,
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    from simulate.services.harness_versioning.drafts import any_fresh_draft

    return {
        "run_id": str(child.id),
        "state": child.state,
        "scenarios": [f"#{number}" for number in wanted],
        "trials": trials,
        "calls": len(wanted) * trials,
        # A run uses the saved versions; unsaved changes are not part of it.
        "draft_not_included": any_fresh_draft(environment),
    }


# What a chat workspace reproduces faithfully. Build outputs (the bundle manifest, seeded
# stores) are not in it, so those keep what the last build produced.
_CHECKPOINT_STAGE_KINDS = (
    "contract",
    "scenarios",
    "sub_goals",
    "coverage",
    "call_actors",
)


def _schedule_checkpoint_promotion(conversation_id: str, turn_sequence: int) -> None:
    from simulate.tasks.hosted_harness_conversation import (
        promote_hosted_harness_conversation_checkpoint,
    )

    try:
        promote_hosted_harness_conversation_checkpoint.apply_async(
            args=[conversation_id, turn_sequence]
        )
    except Exception:  # noqa: BLE001 - the turn is recorded; the next finished turn publishes
        logger.exception(
            "could not schedule checkpoint promotion conversation=%s", conversation_id
        )


def promote_turn_checkpoint(
    conversation_id: str, turn_sequence: int
) -> HostedHarnessJob | None:
    """Publish the workspace a successful chat turn committed just before it finished."""
    conversation = HostedHarnessConversation.no_workspace_objects.get(
        id=conversation_id
    )
    turn = HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=conversation,
        kind="turn_completed",
        sequence=turn_sequence,
    ).first()
    if turn is None:
        return None
    from simulate.services.harness_readiness import fix_driver
    from simulate.services.harness_versioning import drafts, rebuild

    command = HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation=conversation,
        id=(turn.payload or {}).get("command_message_id"),
        role=HostedHarnessConversationMessage.Role.USER,
    ).first()
    nudge = rebuild.nudge_for_command(command)
    fix = fix_driver.run_for_command(command)
    refs_before = drafts.draft_refs(conversation.job) if fix else None
    checkpoints = HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=conversation,
        kind="checkpoint_committed",
        sequence__lt=turn_sequence,
        # A control-only checkpoint stored chat state, not the workspace.
        payload__has_key="digest",
    )
    if turn.invocation_id:
        checkpoints = checkpoints.filter(invocation_id=turn.invocation_id)
    committed = (
        checkpoints.order_by("-sequence").values_list("sequence", "payload").first()
    )
    if committed is None:
        if nudge is not None:
            rebuild.land_nudge_result(nudge, checkpoint_key=None, turn_event=turn)
        if fix:
            fix_driver.on_published(fix, turn, wrote=False)
        return None
    sequence, payload = committed
    digest = str(payload["digest"])
    expected_revision = (
        str((command.payload or {}).get("_environment_revision") or "")
        if command is not None
        else ""
    )
    object_key = _workspace_object_key(conversation, digest)
    try:
        environment = promote_conversation_checkpoint(
            conversation,
            object_key=object_key,
            digest=digest,
            sequence=sequence,
            expected_revision=expected_revision,
            command=command,
        )
    except HostedHarnessError as exc:
        if fix and not exc.retryable:
            fix_driver.on_publish_refused(fix, exc, turn)
        if nudge is None or exc.retryable:
            raise
        rebuild.fail_landing(nudge, exc, turn_event=turn)
        return None
    if nudge is not None:
        rebuild.land_nudge_result(nudge, checkpoint_key=object_key, turn_event=turn)
    if fix and environment is not None:
        fix_driver.on_published(
            fix, turn, wrote=drafts.draft_refs(conversation.job) != refs_before
        )
    return environment


def report_checkpoint_rejection(conversation_id: str, message: str) -> None:
    """Tell the person in chat that a turn's changes were not saved, and why."""
    _post_chat_line(conversation_id, f"These changes were not saved: {message}")


def _post_chat_line(conversation_id: str, content: str) -> None:
    """Post a standalone assistant status line without starting a turn."""
    with transaction.atomic():
        conversation = (
            HostedHarnessConversation.no_workspace_objects.select_for_update()
            .filter(id=conversation_id)
            .first()
        )
        if conversation is None:
            return
        HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=conversation.next_message_sequence,
            role=HostedHarnessConversationMessage.Role.ASSISTANT,
            kind=HostedHarnessConversationMessage.Kind.MESSAGE,
            state=HostedHarnessConversationMessage.State.FAILED,
            stage=conversation.current_stage,
            content=content,
        )
        conversation.next_message_sequence += 1
        conversation.save(update_fields=["next_message_sequence", "updated_at"])


def promote_latest_checkpoint(
    conversation: HostedHarnessConversation, *, retire_runtime: bool = True
) -> HostedHarnessJob | None:
    """Publish the workspace the chat checkpointed right before asking for a run."""
    conversation = HostedHarnessConversation.no_workspace_objects.get(
        id=conversation.id
    )
    if not conversation.latest_workspace_object_key:
        raise HostedHarnessError(
            "conversation_workspace_not_ready",
            "The conversation has not committed an environment checkpoint",
            status_code=409,
            retryable=True,
        )
    from simulate.services.harness_versioning.rebuild import turn_command

    command = turn_command(conversation)
    expected_revision = (
        str((command.payload or {}).get("_environment_revision") or "")
        if command is not None
        else environment_authoring_revision(conversation.job)
    )
    return promote_conversation_checkpoint(
        conversation,
        object_key=conversation.latest_workspace_object_key,
        digest=conversation.latest_workspace_digest,
        # Every event acknowledged so far was emitted before this checkpoint was taken.
        sequence=conversation.event_acked_through,
        expected_revision=expected_revision,
        retire_runtime=retire_runtime,
        command=command,
    )


@dataclass(frozen=True)
class _DraftCommand:
    """Who a chat save is from and how it lands in the drafts."""

    origin: str
    author: Any
    draft_kwargs: dict[str, Any]
    # The person's message the turn answered, which each change it makes cites.
    message_id: str


def _draft_command(
    command: HostedHarnessConversationMessage | None,
    environment: HostedHarnessJob,
    sequence: int | None = None,
) -> _DraftCommand | None:
    """``None`` drops the save (event ``sequence``): it is a rebuild's, and that
    rebuild is over, or a fix's whose run ended or whose command settled, or it came
    from a sandbox a fix gave up."""
    from simulate.services.harness_readiness import fix_driver
    from simulate.services.harness_versioning.drafts import command_author
    from simulate.services.harness_versioning.rebuild import draft_command

    payload = (command.payload or {}) if command is not None else {}
    rebuild = draft_command(command)
    if rebuild is None:
        return None
    if rebuild == ("", {}) and fix_driver.draft_command(command, sequence) is None:
        return None
    origin, draft_kwargs = rebuild
    return _DraftCommand(
        origin=origin or ("extend" if payload.get("_origin") == "extend" else "chat"),
        author=command_author(payload, environment),
        draft_kwargs=draft_kwargs,
        message_id=str(command.id) if command is not None else "",
    )


def require_checkpoint_scenarios(suite: Any) -> None:
    """A chat save holds 1 to ``CHAT_CHECKPOINT_MAX_SCENARIOS`` uniquely named scenarios."""
    from simulate.services.hosted_harness_gateway import _scenario_token

    tokens = [
        _scenario_token(one.get("scenario_key") or one.get("name"))
        for one in (suite if isinstance(suite, list) else [])
        if isinstance(one, dict)
    ]
    if (
        not 1 <= len(tokens) <= CHAT_CHECKPOINT_MAX_SCENARIOS
        or len(tokens) != len(suite)
        or "" in tokens
        or len(set(tokens)) != len(tokens)
    ):
        raise HostedHarnessError(
            "conversation_checkpoint_invalid",
            f"the chat checkpoint does not hold 1 to {CHAT_CHECKPOINT_MAX_SCENARIOS} uniquely named scenarios",
            status_code=422,
        )


def promote_conversation_checkpoint(
    conversation: HostedHarnessConversation,
    *,
    object_key: str,
    digest: str,
    sequence: int,
    expected_revision: str,
    retire_runtime: bool = True,
    command: HostedHarnessConversationMessage | None = None,
) -> HostedHarnessJob | None:
    """Make a chat checkpoint the environment's authored snapshot: the archive Runs replay,
    the documents the environment shows, and the scenarios a Run can select.

    Where drafts apply, it goes to the environment's unsaved changes instead; the person
    makes them live with Save. ``command`` is the user command whose turn saved it.

    Only a completed environment is published to; while authoring runs, its pipeline owns
    these. A checkpoint older than the published one is ignored, so a late delivery never
    rolls the environment back. A fix's request for variations lands in the fix instead.
    """
    from simulate.services.harness_scenarios import index_scenarios
    from simulate.services.harness_versioning import drafts, rebuild
    from simulate.services.hosted_harness_gateway import (
        authoring_basis,
        authoring_content_digest,
        authoring_stage_outputs_from_archive,
        draft_basis_token,
        store_authoring_archive,
    )

    job = HostedHarnessJob.no_workspace_objects.select_related("environment").get(
        id=conversation.job_id
    )
    environment = job.environment or job
    if environment.state != HostedHarnessJob.State.COMPLETED:
        return None
    from simulate.services.harness_designs import is_design

    # A design's checkpoints are for continuing it; what it made is the releases it sealed.
    if is_design((environment.payload or {}).get("metadata") or {}):
        return None
    checkpoint = _read_object(object_key)
    if checkpoint is None:
        raise HostedHarnessError(
            "conversation_checkpoint_missing",
            "the chat checkpoint is no longer stored",
            status_code=409,
        )
    from simulate.services.harness_releases import composition_of

    if composition_of(environment) is not None:
        from simulate.services.harness_composition_edits import (
            promote_composition_checkpoint,
        )

        return promote_composition_checkpoint(
            conversation,
            environment,
            checkpoint,
            digest=digest,
            sequence=sequence,
            expected_revision=expected_revision,
            retire_runtime=retire_runtime,
        )
    archive = _authoring_archive(checkpoint)
    from simulate.services import agent_fix_variations, evidence_drafts

    if command is not None and evidence_drafts.is_evidence_command(command):
        # An evidence turn read untrusted production text: its saves never reach
        # the environment; its scenarios become proposals on the import.
        evidence_drafts.land(environment, conversation, archive, command)
        return environment
    if command is not None and agent_fix_variations.is_fix_command(command):
        # A fix's variations land in the fix's own suite version, never in the
        # environment's drafts or defaults.
        agent_fix_variations.land(
            environment,
            conversation,
            archive,
            command,
            workspace_token=draft_basis_token(checkpoint) or None,
        )
        return environment
    content_revision = authoring_content_digest(archive)
    checkpoint_basis = authoring_basis(checkpoint)
    outputs = {
        output["kind"]: output
        for output in authoring_stage_outputs_from_archive(archive)
        if output["kind"] in _CHECKPOINT_STAGE_KINDS
    }
    suite = (outputs.get("scenarios") or {}).get("data")
    require_checkpoint_scenarios(suite)
    from simulate.services.harness_starting_record_rework import refuse_invented

    refuse_invented(environment, archive, command)

    observed_revision = environment_authoring_revision(environment)
    stale_revision = None
    draft_conflict = None
    outdated = False
    with transaction.atomic():
        environment = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=environment.id
        )
        if environment.state != HostedHarnessJob.State.COMPLETED:
            return None
        payload = dict(environment.payload or {})
        metadata = dict(payload.get("metadata") or {})
        current_revision = str(metadata.get("authoring_revision") or observed_revision)
        checkpoints = dict(metadata.get("conversation_checkpoints") or {})
        conversation_id = str(conversation.id)
        published = parse_checkpoint_entry(checkpoints.get(conversation_id))
        published_sequence = published.get("sequence", 0)
        if published.get("digest") == digest:
            return environment
        if sequence < published_sequence:
            return environment
        # Refused for good when chat gave up waiting: keep late landings out.
        refused_sequence = published.get("refused_sequence", 0)
        if refused_sequence and sequence <= refused_sequence:
            return environment
        # A composed workspace records its draft basis before anything is published.
        if sequence == published_sequence and published.get("digest"):
            raise HostedHarnessError(
                "conversation_checkpoint_conflict",
                "the conversation sequence is already bound to another checkpoint",
                status_code=409,
            )
        entry: ConversationCheckpointEntry = {
            "digest": digest,
            "sequence": sequence,
            "content_revision": content_revision,
        }
        if refused_sequence:
            entry["refused_sequence"] = refused_sequence

        def store_checkpoints() -> HostedHarnessJob:
            metadata["conversation_checkpoints"] = checkpoints
            metadata.pop("conversation_checkpoint", None)
            payload["metadata"] = metadata
            environment.payload = payload
            environment.save(update_fields=["payload", "updated_at"])
            return environment

        basis = checkpoint_basis or expected_revision
        if basis != current_revision and not rebuild.only_agent_moved(
            command, environment, basis
        ):
            stale_revision = current_revision
        elif drafts.drafts_apply(environment):
            token = draft_basis_token(checkpoint)
            expected = drafts.expected_for(published, token)
            # An outdated working copy: a newer one holds the drafts, so it is not
            # recomposed.
            outdated = expected is None
            draft_command = _draft_command(command, environment, sequence)
            if draft_command is None:
                return environment
            try:
                if outdated:
                    raise drafts.draft_changed()
                drafts.record_draft(
                    environment,
                    archive,
                    origin=draft_command.origin,
                    user=draft_command.author,
                    expected=expected,
                    message_id=draft_command.message_id,
                    **draft_command.draft_kwargs,
                )
            except HostedHarnessError as exc:
                if exc.code != "draft_changed":
                    raise
                draft_conflict = exc
            else:
                if token:
                    entry["draft_basis"] = drafts.draft_basis(
                        token,
                        {
                            piece: ref
                            for piece, ref in drafts.draft_refs(environment).items()
                            if piece in (published.get("draft_basis") or {})
                        },
                    )
                checkpoints[conversation_id] = entry
                return store_checkpoints()
        else:
            checkpoints[conversation_id] = entry
            if content_revision == current_revision:
                return store_checkpoints()

            if environment.environment_version_id is not None:
                from simulate.services.harness_versioning.versions import (
                    record_authoring,
                )
                from simulate.services.hosted_harness_gateway import _authored_payload

                # The versions are the save: they move the archive pointer, and a
                # failure rolls this promote back instead of leaving them behind.
                recorded = record_authoring(
                    environment,
                    archive,
                    origin="chat",
                    prepare_payload=lambda payload: _authored_payload(payload, archive),
                )
                if recorded is None:
                    raise HostedHarnessError(
                        "versioning_failed",
                        "the saved workspace could not be recorded as a version",
                        status_code=409,
                    )
            else:
                store_authoring_archive(environment, archive, advance_lifecycle=False)
            metadata = dict(environment.payload["metadata"])
            metadata["conversation_checkpoints"] = checkpoints
            metadata.pop("conversation_checkpoint", None)
            environment.payload["metadata"] = metadata
            fresh = dict(outputs)
            stage_outputs = [
                (
                    fresh.pop(item["kind"])
                    if isinstance(item, dict) and item.get("kind") in fresh
                    else item
                )
                for item in environment.stage_outputs or []
            ]
            environment.stage_outputs = stage_outputs + list(fresh.values())
            environment.scenario_count = len(suite)
            environment.payload["scenario_count"] = len(suite)
            environment.save(
                update_fields=[
                    "payload",
                    "stage_outputs",
                    "scenario_count",
                    "updated_at",
                ]
            )
            for output in HostedHarnessStageOutput.no_workspace_objects.filter(
                job=environment, kind__in=list(outputs)
            ):
                output.data = outputs[output.kind]["data"]
                output.summary = outputs[output.kind]["summary"]
                output.save(update_fields=["data", "summary", "updated_at"])
            index_scenarios(environment, suite, prune=True)
            _bind_added_scenarios(environment)
    if outdated:
        if retire_runtime:
            # Its sandbox, once idle, restarts from a fresh composition.
            drafts.retire_chat_runtime(environment, conversation)
        raise drafts.draft_changed()
    if stale_revision is not None or draft_conflict is not None:
        _rebase_conversation_workspace(
            conversation,
            environment,
            current_revision=stale_revision or current_revision,
            expected_key=object_key,
            retire_runtime=retire_runtime,
        )
    if draft_conflict is not None:
        raise draft_conflict
    if stale_revision is not None:
        raise HostedHarnessError(
            "conversation_checkpoint_stale",
            "the environment changed after this chat workspace was loaded",
            status_code=409,
        )
    return environment


def _rebase_conversation_workspace(
    conversation: HostedHarnessConversation,
    environment: HostedHarnessJob,
    *,
    current_revision: str,
    expected_key: str,
    retire_runtime: bool = True,
) -> None:
    """Replace a stale chat workspace with the environment's accepted files, and its
    unsaved changes where drafts apply."""
    from simulate.services.harness_versioning import drafts
    from simulate.services.hosted_harness_gateway import (
        _scenario_token,
        authoring_stage_outputs_from_archive,
        chat_workspace_for,
        replace_conversation_workspace,
        with_authoring_basis,
    )

    body = (
        chat_workspace_for(environment, conversation, chat_state=None)
        if drafts.drafts_apply(environment)
        else None
    )
    if body is None:
        from simulate.services.harness_versioning.archives import own_authoring_key

        object_key = own_authoring_key(environment)
        body = _read_object(object_key) if object_key else None
        if body is None:
            return
        body = with_authoring_basis(body, current_revision)
    suite = next(
        (
            output.get("data")
            for output in authoring_stage_outputs_from_archive(body)
            if output.get("kind") == "scenarios"
        ),
        [],
    )
    replace_conversation_workspace(
        conversation,
        body,
        expected_key=expected_key,
        scenario_count=len(
            {
                _scenario_token(one.get("scenario_key") or one.get("name"))
                for one in suite
                if isinstance(one, dict)
            }
        ),
    )
    if not retire_runtime:
        # A live turn learns of it from its own save and restarts once the turn is over.
        return
    # A sandbox with a turn running keeps going; its own save is refused and reported.
    drafts.retire_chat_runtime(environment, conversation)


def _authoring_archive(checkpoint: bytes) -> bytes:
    """The checkpoint as authoring packs it: without the chat's session state (the hidden
    entries at its root, some of them credentials) or files no simulation reads."""
    out = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(checkpoint), mode="r:gz") as source,
        tarfile.open(fileobj=out, mode="w:gz") as target,
    ):
        for member in source.getmembers():
            parts = [
                part
                for part in member.name.replace("\\", "/").split("/")
                if part not in {"", "."}
            ]
            if (
                not parts
                or parts[0].startswith(".")
                or parts == ["cost.json"]
                or "__pycache__" in parts
            ):
                continue
            target.addfile(
                member, source.extractfile(member) if member.isfile() else None
            )
    return out.getvalue()


def _bind_added_scenarios(
    environment: HostedHarnessJob,
    rows: list[HostedHarnessScenario] | None = None,
    *,
    personas: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Bind newly added scenarios to the platform identities used by Runs.

    ``rows`` limits it to those scenarios, dropped ones included; by default every live
    unbound scenario of the environment is bound. ``personas`` gives each new scenario's
    persona by key, exactly as its sealed suite presents it (a composition's
    ``provision.json``); otherwise it is derived from the indexed row.
    """
    from simulate.services.alk_simulate_ingestion import (
        ALKSimulateIngestionError,
        append_alk_sim_scenarios,
    )
    from simulate.services.harness_scenarios import provision_persona

    added = (
        sorted(
            (row for row in rows if row.scenario_id is None),
            key=lambda row: (row.number is None, row.number or 0, row.created_at),
        )
        if rows is not None
        else list(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment, scenario__isnull=True
            ).order_by("number", "created_at")
        )
    )
    if not added or environment.run_test_id is None:
        return
    try:
        shared, created = append_alk_sim_scenarios(
            environment.run_test,
            [
                personas[one.scenario_key] if personas else provision_persona(one)
                for one in added
            ],
        )
    except ALKSimulateIngestionError as exc:
        raise HostedHarnessError("scenario_provision_failed", str(exc)) from exc
    bound_at = timezone.now()
    for registration, one in zip(added, created, strict=True):
        # Jobs from before grouped datasets get one scenario per persona and no row.
        registration.scenario, registration.dataset_row = (
            (shared, one) if shared is not None else (one, None)
        )
        registration.updated_at = bound_at
    HostedHarnessScenario._base_manager.bulk_update(
        added, ["scenario", "dataset_row", "updated_at"]
    )


def _workspace_object_key(conversation: HostedHarnessConversation, digest: str) -> str:
    return (
        f"harness-conversations/{conversation.organization_id}/"
        f"{conversation.id}/{digest.removeprefix('sha256:')}.tar.gz"
    )


def store_workspace_archive(
    conversation: HostedHarnessConversation,
    *,
    digest: str,
    size: int,
    body: bytes,
) -> dict[str, Any]:
    if size != len(body) or size > WORKSPACE_MAX_BYTES:
        raise HostedHarnessError(
            "workspace_size_invalid",
            "workspace archive size is invalid or exceeds 256 MiB",
            status_code=413,
        )
    actual = "sha256:" + hashlib.sha256(body).hexdigest()
    if digest != actual:
        raise HostedHarnessError(
            "workspace_digest_mismatch",
            "workspace archive digest did not match",
            status_code=422,
        )
    validate_workspace_archive(body)
    scenario_count = _workspace_scenario_count(body)
    key = _workspace_object_key(conversation, actual)
    put_private_object(
        key,
        io.BytesIO(body),
        len(body),
        content_type="application/gzip",
        client=get_storage_client(),
    )
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        latest_workspace_digest=actual,
        latest_workspace_object_key=key,
        latest_scenario_count=scenario_count,
        last_activity_at=timezone.now(),
    )
    from simulate.utils.websocket_notifications import (
        EnvironmentUpdateResource,
        schedule_environment_update,
    )

    schedule_environment_update(
        organization_id=conversation.organization_id,
        workspace_id=conversation.workspace_id,
        resource=EnvironmentUpdateResource.CONVERSATION,
        environment_id=conversation.job_id,
        job_id=conversation.job_id,
        state=conversation.state,
        stage=conversation.current_stage,
    )
    return {"digest": actual, "size": size}


def load_workspace_archive(conversation: HostedHarnessConversation) -> bytes | None:
    if not conversation.latest_workspace_object_key:
        return None
    body = _read_object(conversation.latest_workspace_object_key)
    if body is None:
        # The checkpoint object is gone; treat it like no checkpoint so chat falls back
        # to the authoring archive rather than retiring. The user's edits are lost.
        logger.warning(
            "conversation checkpoint object missing; falling back to authoring archive conversation=%s",
            conversation.id,
        )
    return body


def _read_object(object_key: str) -> bytes | None:
    try:
        response = get_private_object(object_key, client=get_storage_client())
    except S3Error as exc:
        if exc.code != "NoSuchKey":
            raise
        return None
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def validate_workspace_archive(body: bytes) -> None:
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            for member in archive.getmembers():
                path = member.name.replace("\\", "/")
                if (
                    not path
                    or path.startswith("/")
                    or ".." in path.split("/")
                    or member.issym()
                    or member.islnk()
                    or member.isdev()
                ):
                    raise ValueError(path)
    except (tarfile.TarError, ValueError) as exc:
        raise HostedHarnessError(
            "workspace_archive_invalid",
            "workspace archive contains an invalid or unsafe member",
            status_code=422,
        ) from exc


def _workspace_scenario_count(body: bytes) -> int:
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        return len(
            {
                parts[1]
                for member in archive.getmembers()
                if len(parts := member.name.replace("\\", "/").split("/")) == 3
                and parts[0] == "scenarios"
                and parts[2] == "scenario.json"
            }
        )


def _shown_state(message: HostedHarnessConversationMessage, acked_through: int) -> str:
    if (
        message.role == HostedHarnessConversationMessage.Role.USER
        and message.reply_to is not None
        and message.state == HostedHarnessConversationMessage.State.DELIVERED
        and message.sequence <= acked_through
    ):
        return HostedHarnessConversationMessage.State.COMPLETED
    return message.state


_SANITIZED_CONVERSATION_KINDS = frozenset(
    {"tool_result", "authoring_activity", "turn_interrupted"}
)


def _serialize_message(
    message: HostedHarnessConversationMessage,
    *,
    acked_through: int = 0,
    audience: str = "customer",
    scrub_ctx: Any = None,
) -> dict[str, Any]:
    from simulate.services.agent_fix_variations import (
        FIX_VARIATIONS_COMMAND_KIND,
        is_fix_command,
    )
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        sanitize_payload_strings,
        sanitize_public_text,
    )
    from simulate.services.hosted_harness_read_scrub import (
        scrub_text_for_read,
        scrub_value_for_read,
    )

    is_fix = is_fix_command(message)
    payload = message.payload
    payload_dict = payload if isinstance(payload, dict) else {}
    content = (
        "" if payload_dict.get("command_kind") == "nudge" or is_fix else message.content
    )
    if is_fix and payload_dict.get("command_kind") != FIX_VARIATIONS_COMMAND_KIND:
        payload = {**payload_dict, "command_kind": FIX_VARIATIONS_COMMAND_KIND}
    if (
        attribution_enabled()
        and audience != "staff"
        and message.kind in _SANITIZED_CONVERSATION_KINDS
    ):
        content = sanitize_public_text(content, limit=2000)
        payload = sanitize_payload_strings(payload, limit=2000)
    content = scrub_text_for_read(content, scrub_ctx)
    payload = scrub_value_for_read(payload, scrub_ctx)
    return {
        "message_id": str(message.id),
        "sequence": message.sequence,
        "role": message.role,
        "kind": message.kind,
        "state": _shown_state(message, acked_through),
        "stage": message.stage,
        # A rebuild or epoch variations briefing is for its sandbox; the workspace shows its labels.
        "content": content,
        "payload": payload,
        "invocation_id": message.invocation_id,
        "function_call_id": message.function_call_id,
        "reply_to": str(message.reply_to) if message.reply_to else None,
        "created_at": message.created_at.isoformat(),
    }


def _serialize_event(
    event: HostedHarnessConversationEvent,
    *,
    audience: str = "customer",
    scrub_ctx: Any = None,
) -> dict[str, Any]:
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        sanitize_payload_strings,
    )
    from simulate.services.hosted_harness_read_scrub import scrub_value_for_read

    payload = event.payload
    if (
        attribution_enabled()
        and audience != "staff"
        and event.kind in _SANITIZED_CONVERSATION_KINDS
    ):
        payload = sanitize_payload_strings(payload, limit=2000)
    payload = scrub_value_for_read(payload, scrub_ctx)
    return {
        "event_id": event.event_id,
        "sequence": event.sequence,
        "kind": event.kind,
        "message_id": str(event.message_id) if event.message_id else None,
        "stage": event.stage,
        "invocation_id": event.invocation_id,
        "function_call_id": event.function_call_id,
        "payload": payload,
        "emitted_at": event.emitted_at.isoformat(),
    }


def _logical_stage(stage: str) -> str:
    if stage in {"understanding_agent"}:
        return "understand"
    if stage in {
        "generating_environment",
        "building_environment",
        "validating_environment",
    }:
        return "build"
    if stage in {"generating_scenarios", "validating_scenarios"}:
        return "scenarios"
    if stage in {
        "connecting_agent",
        "running",
        "grading",
        "uploading_artifacts",
        "completed",
        "failed",
        "canceled",
    }:
        return "run"
    return "reception"
