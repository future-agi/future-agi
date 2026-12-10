import json
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime

import structlog
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import (  # SimulatorAgent
    CallExecution,
    RunTest,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.chat_simulator import SDKPromptChatSend
from simulate.pydantic_schemas.chat import (
    ChatMessage,
    ChatRole,
    SimulationCallType,
)
from simulate.services.chat_initial_message import get_chat_initial_message
from simulate.services.chat_service_manager import ChatServiceManager
from simulate.services.sdk_prompt_chat_send import (
    SDK_PROMPT_CHAT_LAST_SEND_KEY,
    SDKPromptChatSendConflict,
    complete_send,
    reserve_send,
)
from simulate.services.test_executor import (
    PROMPT_CHAT_CLAIM_KEY,
    PROMPT_CHAT_RECEIPTS_KEY,
    PROMPT_CHAT_TERMINAL_KEY,
    PROMPT_CHAT_USAGE_RUN_KEY,
    PromptChatUsage,
    PromptChatUsagePersistenceError,
    PromptChatUsagePublishError,
    TestExecutor,
    flush_prompt_chat_receipts,
)
from simulate.services.types.chat import ChatProviderChoices, SendMessageResult
from simulate.utils.ended_reason import EndedReasonSource, set_ended_reason
from simulate.utils.test_execution_utils import generate_simulator_agent_prompt
from simulate.utils.websocket_notifications import notify_simulation_update

logger = structlog.get_logger(__name__)

# A call in one of these states has finished: a failed send never rewrites it.
# Same set as TERMINAL_CALL_STATUSES in alk_simulate_ingestion, kept here so
# this module does not import that one.
_FINISHED_CALL_STATUSES = (
    CallExecution.CallStatus.COMPLETED,
    CallExecution.CallStatus.FAILED,
    CallExecution.CallStatus.CANCELLED,
    CallExecution.CallStatus.ANALYZING,
)

# Default for a write's own start: the call's ``started_at`` as the caller
# read it (see send_message_to_chat and finalize_chat_execution).
_START_AS_READ = object()


class ChatStartClaimLost(Exception):
    """Another initiate took over this call's start claim."""


class ChatUsageRefused(ValueError):
    """The usage check did not allow a chat to start: a limit, a budget pause,
    unpaid invoices, an empty or frozen balance, or a check that failed.
    Callers answer with their own sentence for this case."""


# What a failed chat's call shows as the reason it ended. The error itself
# goes to the server log.
CHAT_COULD_NOT_START = "The chat could not start because of an error. Re-run it."
CHAT_STOPPED = "The chat stopped because of an error. Re-run it."
# The chat service's own fixed reasons for refusing a message
# (services/futureagi_chat/service.py). A call keeps these as written.
SEND_REFUSAL_REASONS = frozenset(
    {
        "Session not found",
        "Chat has already ended",
        "Simulator returned an empty message twice",
    }
)


class ChatSendRefused(Exception):
    """The chat service refused a message with one of its own fixed reasons."""

    def __init__(self, reason: str):
        super().__init__(f"Failed to send message: {reason}")
        self.reason = reason


def _stopped_reason(error: BaseException) -> str:
    """The reason a stopped chat's call shows: the chat service's own fixed
    refusal when that is what stopped it, otherwise CHAT_STOPPED."""
    for cause in (error, error.__cause__):
        if isinstance(cause, ChatSendRefused):
            return cause.reason
    return CHAT_STOPPED


def _write_call_fields(call_execution: CallExecution, fence, **fields) -> None:
    """Write ``fields`` to the call. With a ``fence`` (the filter terms of the
    row this initiate holds: its start, and the status and close the call was
    claimed in), the write lands only while the row still matches it, and
    ChatStartClaimLost is raised otherwise: another initiate took the claim,
    or the call was cancelled or closed meanwhile. Without one, a plain save
    of those fields."""
    if fence is not None:
        if not CallExecution.objects.filter(id=call_execution.id, **fence).update(
            **fields
        ):
            raise ChatStartClaimLost()
    for name, value in fields.items():
        setattr(call_execution, name, value)
    if fence is None:
        call_execution.save(update_fields=list(fields))


def _fail_unless_finished(
    call_execution: CallExecution,
    reason: str,
    *,
    started_at,
    protected=_FINISHED_CALL_STATUSES,
) -> None:
    """Fail the call only while it still holds this attempt's own start
    (``started_at``, the value the attempt's start wrote or the request read;
    None matches a call with no start) and is not in one of the
    ``protected`` statuses (by default every finished one). A call that
    reached such a state (concurrently, or before this failure), or that
    another attempt started meanwhile (a retry, or a new start after a
    rerun), is never rewritten. The caller's copy follows only when the row
    changed."""
    failed_at = timezone.now()
    marked_failed = (
        CallExecution.objects.filter(id=call_execution.id, started_at=started_at)
        .exclude(status__in=protected)
        .update(
            status=CallExecution.CallStatus.FAILED,
            ended_reason=reason,
            ended_at=failed_at,
        )
    )
    if marked_failed:
        call_execution.status = CallExecution.CallStatus.FAILED
        call_execution.ended_reason = reason
        call_execution.ended_at = failed_at


def _get_chat_service(
    organization: Organization,
    workspace: Workspace | None = None,
    provider: ChatProviderChoices | None = None,
) -> ChatServiceManager:
    """Get configured chat service manager.

    Args:
        organization: Organization for API key resolution.
        workspace: Workspace for API key resolution (optional).
        provider: Override the default provider (optional).

    Returns:
        ChatServiceManager instance configured for the org/workspace.
    """
    return ChatServiceManager(
        provider=provider,
        organization_id=str(organization.id),
        workspace_id=str(workspace.id) if workspace else None,
    )


def _get_session_id_from_metadata(call_execution: CallExecution) -> str:
    """Safely retrieve session ID from call execution metadata.

    Args:
        call_execution: CallExecution instance

    Returns:
        Session ID string

    Raises:
        ValueError: If no session ID is found in metadata
    """
    metadata = call_execution.call_metadata or {}

    # Try new key first, fallback to legacy VAPI key for backward compatibility
    session_id = metadata.get("chat_session_id") or metadata.get("vapi_chat_session_id")

    # Validate we got something
    if not session_id:
        available_keys = list(metadata.keys())
        logger.error(
            "session_id_not_found",
            call_execution_id=str(call_execution.id),
            available_metadata_keys=available_keys,
        )
        raise ValueError(
            f"Chat session ID not found in call execution {call_execution.id}. "
            f"Available metadata keys: {available_keys}. "
            "The chat may not have been initialized properly. "
            "Please ensure initiate_chat was called before sending messages."
        )

    # Validate it's actually a non-empty string
    if not isinstance(session_id, str) or len(session_id) == 0:
        logger.error(
            "invalid_session_id",
            call_execution_id=str(call_execution.id),
            session_id=session_id,
            session_id_type=type(session_id).__name__,
        )
        raise ValueError(
            f"Invalid session ID in call execution {call_execution.id}: "
            f"{session_id} (type: {type(session_id).__name__}). "
            "Expected a non-empty string."
        )

    return session_id


def _metadata_session_id(metadata: dict) -> str | None:
    return metadata.get("chat_session_id") or metadata.get("vapi_chat_session_id")


def _prompt_chat_attempt(call_execution: CallExecution) -> PromptChatUsage | None:
    metadata = call_execution.call_metadata or {}
    if (
        PROMPT_CHAT_CLAIM_KEY in metadata
        or PROMPT_CHAT_USAGE_RUN_KEY in metadata
        or call_execution.test_execution.run_test.source_type == RunTest.SourceTypes.PROMPT
    ):
        return PromptChatUsage.from_call(call_execution)
    return None


def prompt_chat_write_is_current(
    current: CallExecution,
    attempt: PromptChatUsage,
    *,
    allowed_statuses: tuple[str, ...],
    session_id: str | None,
) -> bool:
    """Check the attempt's ownership on the locked row before writing it."""
    metadata = current.call_metadata or {}
    if metadata.get(PROMPT_CHAT_CLAIM_KEY) != attempt.claim_token:
        reason = "claim_superseded"
    elif current.deleted or current.status not in allowed_statuses:
        reason = "status_closed"
    elif metadata.get(PROMPT_CHAT_USAGE_RUN_KEY) != attempt.run_id:
        reason = "run_mismatch"
    elif _metadata_session_id(metadata) != session_id:
        reason = "session_mismatch"
    else:
        return True

    logger.info(
        "prompt_chat_stale_write_refused",
        reason=reason,
        call_execution_id=str(current.id),
    )
    return False


def _mark_chat_failed(
    call_execution: CallExecution,
    reason: str,
    source: EndedReasonSource,
    *,
    attempt: PromptChatUsage | None,
    session_id: str | None,
) -> None:
    with transaction.atomic() if attempt is not None else nullcontext():
        current = call_execution
        if attempt is not None:
            current = CallExecution.all_objects.select_for_update().get(
                pk=call_execution.pk
            )
            # Commit observed provider work even if the failure no longer owns
            # the row. An already committed terminal handoff must also survive.
            attempt.freeze_recorded_receipt(current, session_id=session_id)
            if not prompt_chat_write_is_current(
                current,
                attempt,
                allowed_statuses=(CallExecution.CallStatus.ONGOING,),
                session_id=session_id,
            ):
                return
        current.status = CallExecution.CallStatus.FAILED
        if source == EndedReasonSource.USAGE:
            set_ended_reason(current, reason, EndedReasonSource.USAGE)
        else:
            set_ended_reason(current, reason, EndedReasonSource.FIXED)
        current.ended_at = timezone.now()
        current.save(
            update_fields=["status", "ended_reason", "call_metadata", "ended_at"]
        )


def initiate_chat(
    call_execution: CallExecution,
    organization: Organization,
    workspace: Workspace,
    claimed_at=None,
    *,
    prompt_usage: PromptChatUsage | None = None,
) -> list[ChatMessage] | None:
    """Initiate a chat; a stale prompt attempt or lost start claim cannot install its session."""
    attempt = prompt_usage or _prompt_chat_attempt(call_execution)
    prior_session_id = _metadata_session_id(call_execution.call_metadata or {})
    fence = None
    if claimed_at is not None:
        # The row as claimed, or as this initiate's ONGOING left it. A cancel,
        # an outside FAILED, or a sweep that closes the call breaks the fence.
        fence = {
            "started_at": claimed_at,
            "status__in": [call_execution.status, CallExecution.CallStatus.ONGOING],
            "completed_at": call_execution.completed_at,
        }
    try:
        # Step 1 : Check if balance is there to initiate the chat. A chat never
        # reaches a voice provider, so it builds no voice services.
        test_executor = TestExecutor(initialize_voice_service=False)
        (
            has_sufficient_balance,
            current_balance,
            estimated_cost,
            balance_error,
        ) = test_executor._check_call_balance(
            organization=organization, call_type=SimulationCallType.TEXT
        )

        if not has_sufficient_balance:
            _mark_chat_failed(
                call_execution,
                balance_error,
                EndedReasonSource.USAGE,
                attempt=attempt,
                session_id=prior_session_id,
            )
            if fence is not None:
                # Only this write's own FAILED, for the failure write below.
                fence = {**fence, "status__in": [CallExecution.CallStatus.FAILED]}

            raise ChatUsageRefused(
                f"Insufficient balance for call {call_execution.id}: {balance_error}"
            )

        # Step 2: Create simulation assistant using ChatServiceManager
        chat_service = _get_chat_service(organization, workspace)

        # Get system prompt from CallExecution metadata (already enhanced with row data if applicable)
        system_prompt = (
            call_execution.call_metadata.get("system_prompt")
            or call_execution.call_metadata.get("dynamic_prompt")
            or call_execution.call_metadata.get("base_prompt")
        )

        if not system_prompt:
            # Fallback: Resolve SimulatorAgent and get prompt
            scenario = call_execution.scenario
            run_test = call_execution.test_execution.run_test

            simulator_agent = (
                scenario.simulator_agent
                if scenario.simulator_agent
                else run_test.simulator_agent
            )

            if simulator_agent:
                system_prompt = simulator_agent.prompt
            else:
                # Last resort: Generate from agent definition or use generic prompt
                agent_definition = (
                    scenario.agent_definition or run_test.agent_definition
                )
                # generate_simulator_agent_prompt now handles None agent_definition
                # by returning a generic prompt for prompt-based simulations
                system_prompt = generate_simulator_agent_prompt(
                    agent_definition=agent_definition
                )

        # Resolve the simulated customer's first message (LLM → provided initial_message → default).
        initial_message, initial_message_source = get_chat_initial_message(
            call_execution
        )

        # Create assistant using ChatServiceManager
        assistant_result = chat_service.create_assistant(
            name=f"Sim Chat Customer - {(call_execution.scenario.name or '')[:10]} - {str(call_execution.id)}",
            system_prompt=system_prompt,  # Use enhanced prompt from CallExecution
            voice_settings={
                "initial_message": initial_message,
            },
        )

        if not assistant_result.success:
            raise Exception(
                f"Failed to create simulation assistant: {assistant_result.error}"
            )

        simulation_assistant_id = assistant_result.assistant_id

        # Step 3: Create a chat session

        if not initial_message or (
            isinstance(initial_message, str) and len(initial_message) == 0
        ):
            initial_message = "Hi!"

        # Create session using ChatServiceManager
        session_result = chat_service.create_session(
            assistant_id=simulation_assistant_id,
            name=f"Sim Chat Customer - {(call_execution.scenario.name or '')[:10]}",
            initial_message=ChatMessage(
                role=ChatRole.ASSISTANT, content=initial_message
            ),
        )

        if not session_result.success:
            raise Exception(f"Failed to create chat session: {session_result.error}")

        chat_session_id = session_result.session_id

        message = ChatMessage(role=ChatRole.USER, content=initial_message)

        # Calculate tokens for the initial message
        initial_msg_text = (
            initial_message
            if isinstance(initial_message, str)
            else str(initial_message)
        )
        initial_tokens = 0
        if initial_msg_text:
            try:
                from ee.agenthub.traceerroragent.token_utils import (
                    estimate_tokens_text,
                )

                initial_tokens = estimate_tokens_text(initial_msg_text)
            except ImportError:
                # OSS fallback: token count is informational; carry on with 0.
                if settings.DEBUG:
                    logger.warning(
                        "Could not import ee.agenthub.traceerroragent.token_utils",
                        exc_info=True,
                    )

        if prompt_usage is not None:
            if prompt_usage.record_turn(call_execution, 0, initial_tokens, complete=True) is False:
                return None

        # The session and its opening message belong to the same claim. Commit
        # them together so a rerun cannot clear one and then receive the other.
        with transaction.atomic():
            current = CallExecution.all_objects.select_for_update().get(
                pk=call_execution.pk
            )
            if fence is not None and (
                current.started_at != fence["started_at"]
                or current.status not in fence["status__in"]
                or current.completed_at != fence["completed_at"]
            ):
                raise ChatStartClaimLost()
            startable = (CallExecution.CallStatus.ONGOING,)
            if attempt is None:
                # An SDK chat starts from PENDING; the prompt dispatcher has
                # already moved its own claims to ONGOING before init runs.
                startable += (
                    CallExecution.CallStatus.PENDING,
                    CallExecution.CallStatus.REGISTERED,
                )
            if not prompt_chat_write_is_current(
                current,
                attempt or PromptChatUsage(run_id=None),
                allowed_statuses=startable,
                session_id=prior_session_id,
            ):
                if prompt_usage is not None:
                    prompt_usage.freeze_recorded_receipt(
                        current, session_id=prior_session_id
                    )
                return None

            current.assistant_id = simulation_assistant_id
            current.call_metadata = {
                **(current.call_metadata or {}),
                "chat_session_id": chat_session_id,
                "simulation_assistant_id": simulation_assistant_id,
                "chat_provider": chat_service.provider.value,
            }
            current.started_at = timezone.now()
            current.simulation_call_type = CallExecution.SimulationCallType.TEXT
            update_fields = [
                "assistant_id",
                "call_metadata",
                "started_at",
                "simulation_call_type",
            ]
            if fence is not None:
                current.ended_reason = None
                current.ended_at = None
                update_fields.extend(["ended_reason", "ended_at"])
                fence = {**fence, "started_at": current.started_at}
            if current.status != CallExecution.CallStatus.ONGOING:
                current.status = CallExecution.CallStatus.ONGOING
                update_fields.append("status")
            current.save(update_fields=update_fields)

            ChatMessageModel.objects.create(
                id=uuid.uuid4(),
                role=ChatRole.USER,
                call_execution=current,
                messages=(
                    [initial_message]
                    if isinstance(initial_message, str)
                    else initial_message
                ),
                content=[message.model_dump(exclude_none=True)],
                session_id=chat_session_id,
                created_at=timezone.now(),
                organization=organization,
                workspace=workspace,
                tokens=initial_tokens,
            )

        # Keep the caller's instance in sync without reading a newer claim.
        for field in update_fields:
            setattr(call_execution, field, getattr(current, field))
        prior_session_id = chat_session_id

        # Start a run still PENDING. One UPDATE, so a run stopped since the
        # request read it is never moved back to RUNNING.
        run = call_execution.test_execution
        if run.status == TestExecution.ExecutionStatus.PENDING:
            if TestExecution.objects.filter(
                id=run.id, status=TestExecution.ExecutionStatus.PENDING
            ).update(status=TestExecution.ExecutionStatus.RUNNING):
                run.status = TestExecution.ExecutionStatus.RUNNING

        # Notify frontend so the simulation runs grid shows the new execution
        notify_simulation_update(
            organization_id=str(organization.id),
            run_test_id=str(call_execution.test_execution.run_test_id),
            test_execution_id=str(call_execution.test_execution_id),
        )

        return [message]

    except PromptChatUsagePersistenceError:
        raise
    except ChatUsageRefused as e:
        # The usage check's reason was already recorded under the row lock.
        raise ValueError(f"Error initiating chat: {e}") from e

    except Exception as e:
        _mark_chat_failed(
            call_execution,
            CHAT_COULD_NOT_START,
            EndedReasonSource.FIXED,
            attempt=attempt,
            session_id=prior_session_id,
        )
        if isinstance(e, ValueError):
            logger.warning(
                "chat_start_failed",
                call_execution_id=str(call_execution.id),
                error=str(e),
            )
            raise ValueError(f"Error initiating chat: {e}") from e
        logger.exception("chat_start_failed", call_execution_id=str(call_execution.id))
        raise Exception(f"Error initiating chat: {e}") from e


def run_prompt_based_conversation(
    call_execution: CallExecution,
    organization: Organization,
    workspace: Workspace,
    max_turns: int = 10,
    *,
    prompt_usage: PromptChatUsage | None = None,
) -> bool:
    """
    Run a full conversation for prompt-based simulations.

    This function handles the back-and-forth between:
    - The prompt template (agent under test) - uses PromptBasedAgentAdapter
    - The simulator agent (customer) - uses Vapi chat session

    Args:
        call_execution: The CallExecution instance
        organization: The organization
        workspace: The workspace
        max_turns: Maximum number of conversation turns (default 10)
        prompt_usage: Tracks event settlement in the synchronous finalizer

    Returns:
        True if conversation completed successfully, False otherwise
    """
    from simulate.pydantic_schemas.chat import ChatMessage, ChatRole
    from simulate.services.prompt_based_agent_adapter import (
        create_adapter_from_call_execution,
    )

    prompt_usage = prompt_usage or _prompt_chat_attempt(call_execution)
    session_id = _metadata_session_id(call_execution.call_metadata or {})
    reserved_turn = None
    attempt_start = call_execution.started_at
    try:
        # Create the prompt-based agent adapter
        # Get variable values from scenario row data if available
        variable_values = {}
        if call_execution.call_metadata:
            row_data = call_execution.call_metadata.get("row_data", {})
            variable_values.update(row_data)

        adapter = create_adapter_from_call_execution(
            call_execution,
            organization_id=organization.id,
            workspace_id=workspace.id if workspace else None,
            variable_values=variable_values,
        )

        # Build conversation history from existing messages
        conversation_history = []
        existing_messages = ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).order_by("created_at")

        # Each committed turn writes one assistant row. Resume at the next
        # logical turn, including replay of a provider turn whose transcript
        # never committed. Re-opening the session does not advance this index.
        turn = 0
        for msg in existing_messages:
            if (
                prompt_usage is not None
                and msg.role == ChatMessageModel.RoleChoices.ASSISTANT
            ):
                turn += 1
            for content_item in msg.content or []:
                if isinstance(content_item, dict):
                    raw_content = content_item.get("content", "")
                    # Ensure content is a string (handle potential list/dict content)
                    if isinstance(raw_content, list):
                        # Extract text from list content
                        text_parts = []
                        for part in raw_content:
                            if isinstance(part, str):
                                text_parts.append(part)
                            elif isinstance(part, dict) and part.get("type") == "text":
                                text_parts.append(part.get("text", ""))
                        raw_content = "\n".join(text_parts)
                    elif not isinstance(raw_content, str):
                        raw_content = str(raw_content) if raw_content else ""

                    conversation_history.append(
                        {
                            "role": content_item.get("role", "user"),
                            "content": raw_content,
                        }
                    )

        if prompt_usage is not None:
            # Older transcripts may lack a stored index; count their rows as a
            # fallback. A recorded index also accounts for previous gaps.
            turn = max(turn, prompt_usage.stored_through(call_execution))

        logger.info(
            "prompt_based_conversation_starting",
            call_execution_id=str(call_execution.id),
            max_turns=max_turns,
            initial_history_length=len(conversation_history),
        )

        while turn < max_turns:
            turn += 1

            # Step 1: Generate response from the prompt template (agent under test)
            logger.info(
                "prompt_based_agent_turn",
                call_execution_id=str(call_execution.id),
                turn=turn,
                history_length=len(conversation_history),
            )

            if prompt_usage is not None:
                if not prompt_usage.reserve_turn(call_execution, turn, session_id=session_id):
                    return False
                reserved_turn = turn

            agent_response = adapter.generate_response(conversation_history)
            agent_content = agent_response.get("content", "")

            if not agent_content:
                if prompt_usage is not None:
                    prompt_usage.finish_unsuccessful_send(call_execution, turn)
                    reserved_turn = None
                logger.warning(
                    "prompt_based_agent_empty_response",
                    call_execution_id=str(call_execution.id),
                    turn=turn,
                )
                break

            # Add agent response to conversation history
            conversation_history.append(
                {
                    "role": "assistant",
                    "content": agent_content,
                }
            )

            # Step 2: Send agent response to simulator and get next message
            # Note: For the SDK, agent sends "user" messages (agent-under-test perspective)
            # But for storage, we swap roles (agent becomes assistant)
            messages_to_send = [ChatMessage(role=ChatRole.USER, content=agent_content)]

            chat_result = send_message_to_chat(
                call_execution=call_execution,
                organization=organization,
                workspace=workspace,
                messages=messages_to_send,
                metrics={
                    "prompt_tokens": agent_response.get("usage", {}).get(
                        "prompt_tokens"
                    ),
                    "completion_tokens": agent_response.get("usage", {}).get(
                        "completion_tokens"
                    ),
                    "latency": agent_response.get("latency_ms"),
                },
                store_sync=True,
                prompt_usage=prompt_usage,
                prompt_turn=turn,
                started_at=attempt_start,
            )
            reserved_turn = None

            if chat_result is None:
                return False
            if chat_result.get("chat_ended"):
                logger.info(
                    "prompt_based_conversation_ended_by_simulator",
                    call_execution_id=str(call_execution.id),
                    turn=turn,
                )
                # Completed only when this attempt's chat-ended write landed:
                # a call cancelled, closed or started again meanwhile keeps
                # that outcome, and this attempt is not a completed one.
                return bool(chat_result.get("chat_end_recorded"))

            # Get simulator's response for next turn.
            # output_message is List[ChatMessage] (Pydantic models) from
            # ChatSessionSendMessageResponse.output.
            output_messages: list[ChatMessage] = chat_result.get("output_message") or []
            sim_content = ""
            for msg in output_messages:
                if isinstance(msg, ChatMessage) and msg.content:
                    sim_content = msg.content
                    break

            if sim_content:
                conversation_history.append(
                    {
                        "role": "user",
                        "content": sim_content,
                    }
                )

            # Refresh call execution status
            call_execution.refresh_from_db()
            if call_execution.started_at != attempt_start:
                # Another attempt (a retry of the run, after this one
                # outran its time limit) started the call again. The
                # reloaded row carries that attempt's chat session: stop
                # before a send could post this attempt's turns into it.
                logger.info(
                    "prompt_based_conversation_taken_over",
                    call_execution_id=str(call_execution.id),
                    status=call_execution.status,
                    turn=turn,
                )
                return False
            if call_execution.status != CallExecution.CallStatus.ONGOING:
                logger.info(
                    "prompt_based_conversation_stopped",
                    call_execution_id=str(call_execution.id),
                    status=call_execution.status,
                    turn=turn,
                )
                return call_execution.status == CallExecution.CallStatus.COMPLETED
            if prompt_usage is not None and not prompt_chat_write_is_current(
                call_execution,
                prompt_usage,
                allowed_statuses=(CallExecution.CallStatus.ONGOING,),
                session_id=session_id,
            ):
                return False

        # Max turns reached or agent returned empty content
        logger.info(
            "prompt_based_conversation_loop_exited",
            call_execution_id=str(call_execution.id),
            turns_completed=turn,
        )
        return _finalize_prompt_conversation(
            call_execution, prompt_usage=prompt_usage, started_at=attempt_start
        )

    except (PromptChatUsagePersistenceError, PromptChatUsagePublishError):
        raise
    except Exception as e:
        if prompt_usage is not None and reserved_turn is not None:
            prompt_usage.finish_unsuccessful_send(call_execution, reserved_turn)
        logger.exception(
            "prompt_based_conversation_error",
            call_execution_id=str(call_execution.id),
            error=str(e),
        )
        _mark_chat_failed(
            call_execution,
            _stopped_reason(e),
            EndedReasonSource.FIXED,
            attempt=prompt_usage,
            session_id=session_id,
        )
        return False


_SDK_PROMPT_CHAT_RETRY_WINDOW_SECONDS = 900


def _sdk_prompt_chat_send_fingerprint(
    call_execution: CallExecution,
    attempt: PromptChatUsage,
    session_id: str,
    request_messages: list[dict],
    request_metrics: dict[str, float | int | None] | None,
) -> str:
    scope = json.dumps(
        [
            str(call_execution.pk),
            attempt.run_id,
            attempt.claim_token,
            session_id,
            request_messages,
            request_metrics,
        ],
        sort_keys=True,
        separators=(",", ":"),
    )
    return salted_hmac("sdk-prompt-chat-send:v3", scope, algorithm="sha256").hexdigest()


def _sdk_prompt_chat_retry_receipt(
    metadata: dict, fingerprint: str, now: float
) -> str | None:
    last_send = metadata.get(SDK_PROMPT_CHAT_LAST_SEND_KEY, {})
    if (
        last_send.get("fingerprint") == fingerprint
        and last_send["expires_at"] > now
        and last_send["receipt"] in metadata.get(PROMPT_CHAT_RECEIPTS_KEY, {})
    ):
        return last_send["receipt"]
    return None


def _freeze_sdk_prompt_chat_receipt(
    locked_call: CallExecution,
    fingerprint: str | None,
    amount: int,
    *,
    run_id: str | None,
    advance_cursor: bool,
    retry_receipt: str | None,
    keyed_send: SDKPromptChatSend | None,
    replay_response: dict | None,
) -> str:
    """Append a per-send receipt without settling the dispatch's turn journal."""
    metadata = locked_call.call_metadata or {}
    receipts = metadata.setdefault(PROMPT_CHAT_RECEIPTS_KEY, {})
    if keyed_send is not None:
        receipt_key = complete_send(keyed_send, replay_response)
        # An explicitly identified send also advances the legacy cursor.
        if advance_cursor:
            metadata.pop(SDK_PROMPT_CHAT_LAST_SEND_KEY, None)
    else:
        if retry_receipt is not None and retry_receipt in receipts:
            # An intervening turn may have advanced the cursor during provider work.
            # Reuse the pinned receipt without rewinding the cursor.
            return retry_receipt

        now = timezone.now().timestamp()
        concurrent_receipt = _sdk_prompt_chat_retry_receipt(metadata, fingerprint, now)
        if concurrent_receipt is not None:
            return concurrent_receipt

        receipt_key = str(uuid.uuid4())
        if advance_cursor:
            metadata[SDK_PROMPT_CHAT_LAST_SEND_KEY] = {
                "fingerprint": fingerprint,
                "expires_at": now + _SDK_PROMPT_CHAT_RETRY_WINDOW_SECONDS,
                "receipt": receipt_key,
            }
    receipts[receipt_key] = {
        "run": run_id,
        "amount": amount,
        "turns": 1,
        "state": "pending",
    }
    locked_call.call_metadata = metadata
    return receipt_key


def _sdk_prompt_outcome_is_atomic(chat_service: ChatServiceManager) -> bool:
    return (
        isinstance(chat_service, ChatServiceManager)
        and chat_service.provider == ChatProviderChoices.FUTUREAGI
    )


def _reserve_keyed_sdk_prompt_send(
    call_execution, attempt, session_id, send_key, messages, metrics, *, outcome_is_atomic
):
    with transaction.atomic():
        current = (
            CallExecution.all_objects.select_for_update(of=("self",))
            .select_related("test_execution")
            .get(pk=call_execution.pk)
        )
        if current.deleted or not attempt.matches(current, session_id=session_id):
            return None
        can_start = (
            current.status == CallExecution.CallStatus.ONGOING
            and current.test_execution.status
            in (
                TestExecution.ExecutionStatus.RUNNING,
                TestExecution.ExecutionStatus.EVALUATING,
            )
        )
        return reserve_send(
            current,
            attempt,
            session_id,
            send_key,
            messages,
            metrics,
            can_start=can_start,
            outcome_is_atomic=outcome_is_atomic,
        )


def _flush_sdk_prompt_chat_receipts(call_execution: CallExecution) -> None:
    try:
        flush_prompt_chat_receipts(call_execution)
    except PromptChatUsagePublishError:
        # The publisher logged publish_failed. Unconfirmed receipts stay pending
        # for the scheduled sweep, without discarding the successful SDK response.
        pass


class _SDKPromptOutcomeStale(Exception):
    """The provider outcome no longer belongs to the active chat."""


def _chat_message_to_dict(message):
    if hasattr(message, "model_dump"):
        return message.model_dump(mode="json")
    if hasattr(message, "dict"):
        return message.dict()
    return message


@dataclass(frozen=True)
class _PreparedChatSend:
    result: SendMessageResult
    history: list[ChatMessage]
    input_messages: list[dict]
    output_messages: list[dict]
    metrics: dict[str, float | int | None] | None
    timestamp: datetime
    tokens: int

    def response(self, *, serialize: bool = False) -> dict:
        # The SDK uses this turn's full message history to rebuild its local
        # context. Replaying from the current cursor would change that response.
        history = [
            *self.history,
            *(self.result.input_messages or []),
            *(self.result.output_messages or []),
        ]
        if serialize:
            history = [_chat_message_to_dict(m) for m in history]
        input_messages = self.result.input_messages
        output_messages = self.result.output_messages
        if serialize:
            if input_messages is not None:
                input_messages = self.input_messages
            if output_messages is not None:
                output_messages = self.output_messages
        return {
            "input_message": input_messages,
            "output_message": output_messages,
            "message_history": history,
            "chat_ended": self.result.has_chat_ended,
            "ended_reason": self.result.ended_reason,
        }

    def terminal_payload(self, receipt_key: str | None, session_id: str) -> dict:
        return {
            "receipt": receipt_key,
            "session": session_id,
            "turn": {
                "input": self.input_messages,
                "output": self.output_messages,
                "timestamp": self.timestamp.isoformat(),
                "metrics": self.metrics,
            },
        }


def _prepare_chat_send(
    result: SendMessageResult,
    history: list[ChatMessage],
    metrics: dict[str, float | int | None] | None,
    *,
    track_usage: bool,
    sdk_send: bool,
) -> _PreparedChatSend:
    from simulate.tasks.chat_sim import _chat_message_tokens

    provider_usage = getattr(result, "usage", None)
    if metrics is None and provider_usage:
        metrics = {
            "input_tokens": provider_usage.input_tokens or 0,
            "output_tokens": provider_usage.output_tokens or 0,
            "total_tokens": provider_usage.total_tokens or 0,
            "latency_ms": None,
        }
    # Queued storage round-trips through JSON; Pydantic models must not be
    # passed to the queue (they would become strings, not message dictionaries).
    input_messages = [_chat_message_to_dict(m) for m in (result.input_messages or [])]
    output_messages = [_chat_message_to_dict(m) for m in (result.output_messages or [])]
    tokens = 0
    if track_usage:
        # SDK-supplied metrics can describe the agent, not the simulator.
        count = provider_usage if sdk_send else None
        token_metrics = metrics or {}
        tokens = _chat_message_tokens(
            input_messages,
            provider_tokens=getattr(
                count, "input_tokens", token_metrics.get("input_tokens")
            ),
        ) + _chat_message_tokens(
            output_messages,
            provider_tokens=getattr(
                count, "output_tokens", token_metrics.get("output_tokens")
            ),
        )
    return _PreparedChatSend(
        result, history, input_messages, output_messages, metrics, timezone.now(), tokens
    )


@transaction.atomic
def _commit_sdk_prompt_outcome(
    call_execution: CallExecution,
    usage: PromptChatUsage,
    session_id: str,
    turn: _PreparedChatSend,
    *,
    workspace_id: str,
    fingerprint: str | None,
    retry_receipt: str | None,
    keyed_send: SDKPromptChatSend | None,
    remote_committed: bool,
) -> bool:
    current = CallExecution.all_objects.select_for_update().get(pk=call_execution.pk)
    is_current = prompt_chat_write_is_current(
        current,
        usage,
        allowed_statuses=(CallExecution.CallStatus.ONGOING,),
        session_id=session_id,
    )
    if not is_current and not remote_committed:
        # A native session write can still be rolled back with this transaction.
        raise _SDKPromptOutcomeStale

    replay_response = None
    if keyed_send is not None:
        # A fenced remote result completes the key without exposing a stale
        # response or leaving the operation eligible for another provider send.
        replay_response = turn.response(serialize=True) if is_current else {}
    receipt_key = _freeze_sdk_prompt_chat_receipt(
        current,
        fingerprint,
        turn.tokens,
        run_id=usage.run_id,
        advance_cursor=is_current,
        retry_receipt=retry_receipt,
        keyed_send=keyed_send,
        replay_response=replay_response,
    )
    usage.receipt_key = receipt_key
    fields = ["call_metadata"]
    if is_current and turn.result.has_chat_ended:
        current.status = CallExecution.CallStatus.ANALYZING
        current.completed_at = turn.timestamp
        current.call_metadata[PROMPT_CHAT_TERMINAL_KEY] = {
            **turn.terminal_payload(receipt_key, session_id),
            "sdk": True,
            "workspace_id": workspace_id,
        }
        fields.extend(["status", "completed_at"])
        if turn.result.ended_reason:
            set_ended_reason(
                current, turn.result.ended_reason, EndedReasonSource.SIMULATOR
            )
            fields.append("ended_reason")
    current.save(update_fields=fields)
    for field in fields:
        setattr(call_execution, field, getattr(current, field))
    return is_current


def send_message_to_chat(
    call_execution: CallExecution,
    organization: Organization,
    workspace: Workspace,
    messages: list[ChatMessage],
    metrics: dict[str, float | int | None] | None = None,
    store_sync: bool = False,
    *,
    prompt_usage: PromptChatUsage | None = None,
    prompt_turn: int | None = None,
    sdk_send_key: uuid.UUID | None = None,
    started_at=_START_AS_READ,
):
    # Capture the attempt that owns this session before accessing the provider.
    delivery_usage = prompt_usage or _prompt_chat_attempt(call_execution)
    sdk_usage = delivery_usage if prompt_usage is None else None
    chat_session_id = _metadata_session_id(call_execution.call_metadata or {})
    own_start = (
        call_execution.started_at if started_at is _START_AS_READ else started_at
    )
    try:
        # Lazy import to avoid circular dependency.
        from simulate.tasks.chat_sim import _chat_message_tokens, store_chat_messages

        # The prompt model has already returned these messages. Keep this
        # part of the turn even if the simulator fails or the call was stopped.
        if prompt_usage is not None and prompt_turn is not None:
            agent_tokens = _chat_message_tokens(
                [_chat_message_to_dict(m) for m in messages],
                provider_tokens=(metrics or {}).get("input_tokens"),
            )
            if prompt_usage.record_turn(
                call_execution, prompt_turn, agent_tokens, complete=False
            ) is False:
                return None

        chat_service = keyed_send = None
        if sdk_send_key is not None:
            if sdk_usage is None:
                raise SDKPromptChatSendConflict(
                    "Idempotency-Key is only supported for prompt chats"
                )
            if not chat_session_id:
                return None
            chat_service = _get_chat_service(organization, workspace)
            keyed_send = _reserve_keyed_sdk_prompt_send(
                call_execution,
                sdk_usage,
                chat_session_id,
                sdk_send_key,
                [_chat_message_to_dict(message) for message in messages],
                metrics,
                outcome_is_atomic=_sdk_prompt_outcome_is_atomic(chat_service),
            )
            if keyed_send is None:
                return None
            if keyed_send.response is not None:
                transaction.on_commit(
                    lambda: _flush_sdk_prompt_chat_receipts(call_execution)
                )
                return keyed_send.response or None

        if delivery_usage is not None:
            if not prompt_chat_write_is_current(
                call_execution,
                delivery_usage,
                allowed_statuses=(CallExecution.CallStatus.ONGOING,),
                session_id=chat_session_id,
            ):
                if prompt_usage is not None and prompt_turn is not None:
                    prompt_usage.finish_unsuccessful_send(call_execution, prompt_turn)
                return None
        elif call_execution.status != CallExecution.CallStatus.ONGOING:
            raise Exception("Call execution is not ongoing")

        chat_session_id = _get_session_id_from_metadata(call_execution)
        sdk_fingerprint = sdk_retry_receipt = None
        if sdk_usage is not None and keyed_send is None:
            sdk_fingerprint = _sdk_prompt_chat_send_fingerprint(
                call_execution,
                sdk_usage,
                chat_session_id,
                [_chat_message_to_dict(m) for m in messages],
                metrics,
            )
            # Pin a matching receipt before provider work changes the session.
            metadata = CallExecution.objects.values_list("call_metadata", flat=True).get(
                pk=call_execution.pk
            )
            sdk_retry_receipt = _sdk_prompt_chat_retry_receipt(
                metadata or {}, sdk_fingerprint, timezone.now().timestamp()
            )

        # Get current session state
        if chat_service is None:
            chat_service = _get_chat_service(organization, workspace)
        session_result = chat_service.get_session(chat_session_id)
        if not session_result.success:
            raise Exception(f"Chat session not found: {session_result.error}")

        chat_session_messages = session_result.messages or []

        turn = None
        turn_is_current = True

        def persist_sdk_outcome(result, *, remote_committed=False):
            nonlocal turn, turn_is_current
            turn = _prepare_chat_send(
                result, chat_session_messages, metrics, track_usage=True, sdk_send=True
            )
            try:
                turn_is_current = _commit_sdk_prompt_outcome(
                    call_execution,
                    sdk_usage,
                    chat_session_id,
                    turn,
                    workspace_id=str(workspace.id),
                    fingerprint=sdk_fingerprint,
                    retry_receipt=sdk_retry_receipt,
                    keyed_send=keyed_send,
                    remote_committed=remote_committed,
                )
            except DatabaseError as exc:
                raise PromptChatUsagePersistenceError(
                    "SDK prompt chat outcome could not be recorded"
                ) from exc

        if sdk_usage is not None and _sdk_prompt_outcome_is_atomic(chat_service):
            # Native provider session changes and the receipt commit together.
            send_result = chat_service.send_message(
                session_id=chat_session_id,
                messages=messages,
                persist_outcome=persist_sdk_outcome,
            )
        else:
            send_result = chat_service.send_message(
                session_id=chat_session_id,
                messages=messages,
            )

        if not send_result.success:
            if send_result.error in SEND_REFUSAL_REASONS:
                raise ChatSendRefused(send_result.error)
            raise Exception(f"Failed to send message: {send_result.error}")

        if turn is None:
            if sdk_usage is not None:
                # The Vapi result is already committed remotely. Persist its
                # receipt even if the conversation lost its write fence.
                persist_sdk_outcome(
                    send_result,
                    remote_committed=(
                        isinstance(chat_service, ChatServiceManager)
                        and chat_service.provider == ChatProviderChoices.VAPI
                    ),
                )
                if not turn_is_current:
                    transaction.on_commit(
                        lambda: _flush_sdk_prompt_chat_receipts(call_execution)
                    )
                    return None
            else:
                turn = _prepare_chat_send(
                    send_result,
                    chat_session_messages,
                    metrics,
                    track_usage=prompt_usage is not None,
                    sdk_send=False,
                )
        if prompt_usage is not None and prompt_turn is not None:
            if prompt_usage.record_turn(
                call_execution, prompt_turn, turn.tokens, complete=True
            ) is False:
                return None
            prompt_usage.terminal = send_result.has_chat_ended

        # Store synchronously in the prompt conversation loop so every message
        # is available for aggregation before it advances to the next turn.
        store_args = (
            str(call_execution.id),
            str(organization.id),
            str(workspace.id),
            turn.input_messages,
            turn.output_messages,
            send_result.has_chat_ended,
            chat_session_id,
            turn.timestamp,
            turn.metrics,
        )
        sdk_store_kwargs = {"flush_pending_usage": True} if sdk_usage is not None else {}
        store_kwargs = dict(sdk_store_kwargs)
        if prompt_turn is not None:
            store_kwargs["prompt_turn"] = prompt_turn
        if delivery_usage is not None:
            store_kwargs["prompt_attempt"] = {
                "claim_token": delivery_usage.claim_token,
                "run_id": delivery_usage.run_id,
                "legacy_dispatch": delivery_usage.legacy_dispatch,
            }

        if sdk_usage is not None:
            store_kwargs["prompt_attempt"]["receipt_key"] = sdk_usage.receipt_key
            transaction.on_commit(lambda: _flush_sdk_prompt_chat_receipts(call_execution))
        elif send_result.has_chat_ended:
            # Set ANALYZING before storage dispatch so it sees the right status.
            with transaction.atomic():
                current = call_execution
                if prompt_usage is not None:
                    current = CallExecution.all_objects.select_for_update().get(
                        pk=call_execution.pk
                    )
                    if not prompt_chat_write_is_current(
                        current,
                        prompt_usage,
                        allowed_statuses=(CallExecution.CallStatus.ONGOING,),
                        session_id=chat_session_id,
                    ):
                        prompt_usage.freeze_recorded_receipt(
                            current, session_id=chat_session_id
                        )
                        return None
                current.status = CallExecution.CallStatus.ANALYZING
                current.completed_at = timezone.now()
                update_fields = ["status", "completed_at"]
                if send_result.ended_reason:
                    set_ended_reason(
                        current, send_result.ended_reason, EndedReasonSource.SIMULATOR
                    )
                    update_fields.extend(["call_metadata", "ended_reason"])
                if prompt_usage is not None:
                    # Older prompt callers can lack a journal turn index.
                    receipt_key = prompt_usage.freeze_receipt(
                        current,
                        unstored_usage=(turn.tokens, 1) if prompt_turn is None else (0, 0),
                    )
                    store_kwargs["prompt_attempt"]["receipt_key"] = receipt_key
                    current.call_metadata[PROMPT_CHAT_TERMINAL_KEY] = turn.terminal_payload(
                        receipt_key, chat_session_id
                    )
                    if "call_metadata" not in update_fields:
                        update_fields.append("call_metadata")
                current.save(update_fields=update_fields)

            for field in update_fields:
                setattr(call_execution, field, getattr(current, field))

        def _store_inline(store):
            try:
                return store(
                    *store_args,
                    prompt_usage=delivery_usage,
                    prompt_turn=prompt_turn,
                    **sdk_store_kwargs,
                )
            except PromptChatUsagePublishError:
                if sdk_usage is None:
                    raise
                # The accepted send still has a durable receipt to replay.
                return True

        if store_sync:
            result = _store_inline(store_chat_messages)
            # An SDK send was accepted at the locked receipt write. Later
            # storage may be fenced out without invalidating that response.
            if result is False and sdk_usage is None:
                return None
            if result is None:
                logger.error(
                    "store_chat_messages_failed_sync",
                    call_execution_id=str(call_execution.id),
                )
        else:
            try:
                store_chat_messages.apply_async(args=store_args, kwargs=store_kwargs)
                if prompt_usage is not None and send_result.has_chat_ended:
                    prompt_usage.settlement_deferred = True
            except Exception as dispatch_error:
                logger.exception(
                    "store_chat_messages_dispatch_failed_falling_back_sync",
                    call_execution_id=str(call_execution.id),
                    error=str(dispatch_error),
                )
                sync_store = getattr(
                    store_chat_messages, "_original_func", store_chat_messages
                )
                result = _store_inline(sync_store)
                if result is False and sdk_usage is None:
                    return None
                if result is None:
                    logger.error(
                        "store_chat_messages_failed_after_dispatch_fallback",
                        call_execution_id=str(call_execution.id),
                    )

        if send_result.has_chat_ended:
            notify_simulation_update(
                organization_id=str(organization.id),
                run_test_id=str(call_execution.test_execution.run_test_id),
                test_execution_id=str(call_execution.test_execution_id),
            )

        return turn.response()

    except _SDKPromptOutcomeStale:
        return None
    except (
        PromptChatUsagePersistenceError,
        PromptChatUsagePublishError,
        SDKPromptChatSendConflict,
    ):
        raise
    except Exception as e:
        if prompt_usage is not None and prompt_turn is not None:
            prompt_usage.finish_unsuccessful_send(call_execution, prompt_turn)
        logger.exception(f"Error sending message to chat: {str(e)}")
        if delivery_usage is None:
            call_execution.refresh_from_db(fields=["call_metadata"])
        _mark_chat_failed(
            call_execution,
            _stopped_reason(e),
            EndedReasonSource.FIXED,
            attempt=delivery_usage,
            session_id=chat_session_id,
        )
        raise Exception(f"Error sending message to chat: {str(e)}") from e


def finalize_chat_execution(
    call_execution: CallExecution,
    started_at=_START_AS_READ,
    *,
    prompt_usage: PromptChatUsage | None = None,
) -> bool:
    """Finalize a chat that reached its turn limit or ended without endCall."""
    from simulate.tasks.chat_sim import resume_prompt_terminal

    attempt = prompt_usage or PromptChatUsage.from_call(call_execution)
    attempt.terminal = True
    session_id = _metadata_session_id(call_execution.call_metadata or {})
    with transaction.atomic():
        current = CallExecution.all_objects.select_for_update().get(pk=call_execution.pk)
        if not prompt_chat_write_is_current(
            current,
            attempt,
            allowed_statuses=(CallExecution.CallStatus.ONGOING,),
            session_id=session_id,
        ):
            attempt.freeze_recorded_receipt(current, session_id=session_id)
            return False

        current.status = CallExecution.CallStatus.ANALYZING
        current.completed_at = timezone.now()
        receipt_key = attempt.freeze_receipt(current)
        current.call_metadata[PROMPT_CHAT_TERMINAL_KEY] = {
            "receipt": receipt_key,
            "session": session_id,
        }
        current.save(update_fields=["status", "completed_at", "call_metadata"])

    return resume_prompt_terminal(current, attempt) is True


def _finalize_prompt_conversation(
    call_execution: CallExecution,
    started_at=_START_AS_READ,
    *,
    prompt_usage: PromptChatUsage | None = None,
) -> bool:
    """Finalize a prompt-based conversation that hit its turn limit or returned empty."""
    return finalize_chat_execution(
        call_execution, started_at=started_at, prompt_usage=prompt_usage
    )
