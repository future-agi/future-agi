"""Replay prompt chat receipts even when no new activity delivery arrives."""

import structlog
from django.db import transaction
from django.db.models import BooleanField, Exists, F, OuterRef, Q
from django.db.models.expressions import RawSQL
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from simulate.models import CallExecution, ChatMessageModel, RunTest
from simulate.services.sdk_prompt_chat_send import (
    SDK_PROMPT_CHAT_LAST_SEND_KEY,
    sdk_prompt_terminal_payload,
)
from simulate.services.test_executor import (
    PROMPT_CHAT_ACTIVE_STATUSES,
    PROMPT_CHAT_RECEIPTS_KEY,
    PROMPT_CHAT_TERMINAL_KEY,
    PROMPT_CHAT_TURNS_KEY,
    PROMPT_CHAT_USAGE_RUN_KEY,
    PromptChatUsagePublishError,
    flush_prompt_chat_receipts,
    recover_prompt_chat_receipts,
)
from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)

_SWEEP_BATCH_LIMIT = 100
_LAST_SWEEP_KEY = "prompt_chat_usage_last_sweep"
_PENDING_RECEIPT_PATH = f'$.{PROMPT_CHAT_RECEIPTS_KEY}.* ? (@.state == "pending")'
_UNFROZEN = f'$.{PROMPT_CHAT_TURNS_KEY}.* ? (!exists(@.receipt) && exists(@.turns.*)'


def _has_metadata_path(path: str) -> RawSQL:
    return RawSQL("call_metadata @? %s::jsonpath", (path,), output_field=BooleanField())


@temporal_activity(time_limit=45, max_retries=0, queue="tasks_s")
def flush_pending_prompt_chat_usage() -> dict[str, int]:
    """Try unswept and least recently swept calls first."""
    # Soft deletion closes a journal for recovery even if its status was active.
    rows = CallExecution.all_objects
    pending = rows.filter(_has_metadata_path(_PENDING_RECEIPT_PATH))
    now = int(timezone.now().timestamp())
    recoverable = f"{_UNFROZEN} && (!exists(@.recover_after) || @.recover_after <= {now})"
    detached = rows.filter(_has_metadata_path(f"{recoverable} && @.detached == true)"))
    closed = rows.filter(
        Q(deleted=True)
        | ~Q(status__in=PROMPT_CHAT_ACTIVE_STATUSES)
        | Q(
            status=CallExecution.CallStatus.ANALYZING,
            call_metadata__has_key=PROMPT_CHAT_TERMINAL_KEY,
        )
    )
    # The first journal-aware worker can be the sweep rather than a retry.
    legacy = closed.filter(
        _has_metadata_path(f'$.{PROMPT_CHAT_USAGE_RUN_KEY} ? (@.type() == "string" && @ != "")'),
        Exists(ChatMessageModel.no_workspace_objects.filter(
            call_execution_id=OuterRef("pk"), role=ChatMessageModel.RoleChoices.USER,
        )),
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        test_execution__run_test__source_type=RunTest.SourceTypes.PROMPT,
        call_metadata__has_any_keys=["chat_session_id", "vapi_chat_session_id"],
    ).exclude(call_metadata__has_any_keys=[
        PROMPT_CHAT_TURNS_KEY, PROMPT_CHAT_RECEIPTS_KEY, PROMPT_CHAT_TERMINAL_KEY,
    ])
    closed = closed.filter(_has_metadata_path(f"{recoverable})"))
    sdk_terminal = rows.filter(
        Q(**{f"call_metadata__{PROMPT_CHAT_TERMINAL_KEY}__sdk": True})
        | Q(**{
            f"call_metadata__{PROMPT_CHAT_TERMINAL_KEY}__receipt": F(
                f"call_metadata__{SDK_PROMPT_CHAT_LAST_SEND_KEY}__receipt"
            ),
        }),
        deleted=False,
        status__in=(CallExecution.CallStatus.ANALYZING, CallExecution.CallStatus.COMPLETED),
    )
    calls = list(
        (pending | detached | closed | legacy | sdk_terminal)
        .select_related("test_execution__run_test")
        .order_by(
            KeyTextTransform(_LAST_SWEEP_KEY, "call_metadata").asc(nulls_first=True),
            "created_at",
            "pk",
        )[:_SWEEP_BATCH_LIMIT]
    )
    failures = 0
    for call in calls:
        try:
            with transaction.atomic():
                locked = rows.select_for_update().get(pk=call.pk)
                recover_prompt_chat_receipts(locked)
                # Record the attempt before any transport work. Persistently
                # unacknowledgeable receipts go to the back of the queue.
                locked.call_metadata[_LAST_SWEEP_KEY] = timezone.now().isoformat()
                locked.save(update_fields=["call_metadata"])
            publish_failed = False
            try:
                flush_prompt_chat_receipts(call)
            except PromptChatUsagePublishError:
                # Still replay terminal storage and other calls in the batch.
                publish_failed = True

            if not locked.deleted and sdk_prompt_terminal_payload(locked.call_metadata):
                from simulate.tasks.chat_sim import recover_sdk_prompt_terminal

                try:
                    if recover_sdk_prompt_terminal(locked) is None:
                        logger.warning(
                            "sdk_prompt_chat_terminal_replay_failed",
                            call_execution_id=str(locked.pk),
                        )
                except PromptChatUsagePublishError:
                    publish_failed = True
                except CallExecution.DoesNotExist:
                    pass
                except Exception:
                    # The saved handoff remains eligible for a later sweep.
                    logger.exception(
                        "sdk_prompt_chat_terminal_replay_failed",
                        call_execution_id=str(locked.pk),
                    )
            failures += publish_failed
        except CallExecution.DoesNotExist:
            # The call was removed since the batch was read.
            continue
    return {"scanned": len(calls), "publish_failures": failures}
