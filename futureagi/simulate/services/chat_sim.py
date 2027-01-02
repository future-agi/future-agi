import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import (  # SimulatorAgent
    CallExecution,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.pydantic_schemas.chat import (
    ChatMessage,
    ChatRole,
    SimulationCallType,
)
from simulate.services.chat_initial_message import get_chat_initial_message
from simulate.services.chat_service_manager import ChatServiceManager
from simulate.services.sdk_prompt_chat_send import (
    SDKPromptChatSendConflict,
    SDKPromptChatSendOutcomeUnknown,
    complete_send,
    reserve_send,
)
from simulate.services.test_executor import (
    TestExecutor,
    merge_call_metadata_preserving_watermark,
)
from simulate.services.types.chat import ChatProviderChoices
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


def _write_call_fields(call_execution: CallExecution, fence, **fields) -> None:
    """Write ``fields`` to the call. With a ``fence`` (the filter terms of the
    row this initiate holds: its start, and the status and close the call was
    claimed in), the write lands only while the row still matches it, and
    ChatStartClaimLost is raised otherwise: another initiate took the claim,
    or the call was cancelled or closed meanwhile. Without one, updates only
    those fields while preserving the billing watermark in ``call_metadata``."""
    metadata_patch = fields.pop("call_metadata", None)
    if metadata_patch is not None:
        updated = merge_call_metadata_preserving_watermark(
            call_execution,
            metadata_patch,
            fence=fence,
            extra_fields=fields,
        )
        if fence is not None and not updated:
            raise ChatStartClaimLost()
        for name, value in fields.items():
            setattr(call_execution, name, value)
        return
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


def initiate_chat(
    call_execution: CallExecution,
    organization: Organization,
    workspace: Workspace,
    claimed_at=None,
) -> list[ChatMessage] | None:
    """
    Initiate a chat

    ``claimed_at`` is the start claim the caller holds on the call. When
    given, every write here is fenced on the start this initiate holds and
    on the status and ``completed_at`` the call was claimed in (as
    ``call_execution`` holds them on entry), so an initiate whose claim was
    taken over, or whose call was cancelled or closed meanwhile, writes
    nothing and raises ChatStartClaimLost.
    """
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
        # Step 1 : Check if balance is there to initiate the chat
        test_executor = TestExecutor()
        (
            has_sufficient_balance,
            current_balance,
            estimated_cost,
            balance_error,
        ) = test_executor._check_call_balance(
            organization=organization, call_type=SimulationCallType.TEXT
        )

        if not has_sufficient_balance:
            _write_call_fields(
                call_execution,
                fence,
                status=CallExecution.CallStatus.FAILED,
                ended_reason=balance_error,
                ended_at=timezone.now(),
            )
            if fence is not None:
                # Only this write's own FAILED, for the failure write below.
                fence = {**fence, "status__in": [CallExecution.CallStatus.FAILED]}

            raise ValueError(
                f"Insufficient balance for call {call_execution.id}: {balance_error}"
            )

        # Step 2: Create simulation assistant using ChatServiceManager
        chat_service = _get_chat_service(organization, workspace)

        # Get system prompt from CallExecution metadata (already enhanced with row data if applicable)
        from simulate.services.call_metadata_prompts import (
            resolve_call_metadata_prompt,
        )

        exec_meta = (
            getattr(call_execution.test_execution, "execution_metadata", None)
            if call_execution.test_execution_id
            else None
        )
        system_prompt = (
            resolve_call_metadata_prompt(
                call_execution.call_metadata,
                "system_prompt",
                execution_metadata=exec_meta,
            )
            or resolve_call_metadata_prompt(
                call_execution.call_metadata,
                "dynamic_prompt",
                execution_metadata=exec_meta,
            )
            or resolve_call_metadata_prompt(
                call_execution.call_metadata,
                "base_prompt",
                execution_metadata=exec_meta,
            )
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

        # Step 4: Update call execution. Under a claim the end fields are
        # cleared: a start that failed before (see _is_retryable_failed_start
        # in the chat views) left its failure reason and time, which are not
        # this chat's. A plain save never clears them: it could erase a
        # cancel's reason.
        started_at = timezone.now()
        cleared = {} if fence is None else {"ended_reason": None, "ended_at": None}
        _write_call_fields(
            call_execution,
            fence,
            assistant_id=simulation_assistant_id,
            call_metadata={
                "chat_session_id": chat_session_id,
                "simulation_assistant_id": simulation_assistant_id,
                "chat_provider": chat_service.provider.value,
            },
            status=CallExecution.CallStatus.ONGOING,
            started_at=started_at,
            simulation_call_type="text",  # Set to TEXT for chat simulations
            **cleared,
        )
        if fence is not None:
            fence = {**fence, "started_at": started_at}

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

        ChatMessageModel.objects.create(
            id=uuid.uuid4(),
            role=ChatRole.USER,
            call_execution=call_execution,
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
            workspace_id=call_execution.test_execution.run_test.workspace_id,
            call_execution_id=str(call_execution.id),
            status=str(run.status),
            publish_environment=True,
        )

        return [message]

    except ChatStartClaimLost:
        raise

    except ValueError as e:
        _write_call_fields(
            call_execution,
            fence,
            status=CallExecution.CallStatus.FAILED,
            ended_reason=str(e),
            ended_at=timezone.now(),
        )
        raise ValueError(f"Error initiating chat: {str(e)}") from e

    except Exception as e:
        _write_call_fields(
            call_execution,
            fence,
            status=CallExecution.CallStatus.FAILED,
            ended_reason=str(e),
            ended_at=timezone.now(),
        )
        logger.exception(f"Error initiating chat: {str(e)}")
        raise Exception(f"Error initiating chat: {str(e)}") from e


def run_prompt_based_conversation(
    call_execution: CallExecution,
    organization: Organization,
    workspace: Workspace,
    max_turns: int = 10,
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

    Returns:
        True if conversation completed successfully, False otherwise
    """
    from simulate.pydantic_schemas.chat import ChatMessage, ChatRole
    from simulate.services.prompt_based_agent_adapter import (
        create_adapter_from_run_test,
    )

    # This attempt's own start, as its initiate wrote it. Read once here: the
    # loop reloads the row, which a retry of the run may have started again
    # meanwhile. Every status write below is fenced on it.
    attempt_start = call_execution.started_at

    try:
        run_test = call_execution.test_execution.run_test

        # Create the prompt-based agent adapter
        # Get variable values from scenario row data if available
        variable_values = {}
        if call_execution.call_metadata:
            row_data = call_execution.call_metadata.get("row_data", {})
            variable_values.update(row_data)

        adapter = create_adapter_from_run_test(
            run_test,
            organization_id=organization.id,
            workspace_id=workspace.id if workspace else None,
            variable_values=variable_values,
        )

        # Build conversation history from existing messages
        conversation_history = []
        existing_messages = ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).order_by(*ChatMessageModel.TRANSCRIPT_ORDER)

        for msg in existing_messages:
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

        logger.info(
            "prompt_based_conversation_starting",
            call_execution_id=str(call_execution.id),
            max_turns=max_turns,
            initial_history_length=len(conversation_history),
        )

        turn = 0
        while turn < max_turns:
            turn += 1

            # Step 1: Generate response from the prompt template (agent under test)
            logger.info(
                "prompt_based_agent_turn",
                call_execution_id=str(call_execution.id),
                turn=turn,
                history_length=len(conversation_history),
            )

            agent_response = adapter.generate_response(conversation_history)
            agent_content = agent_response.get("content", "")

            if not agent_content:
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
                started_at=attempt_start,
            )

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

        # Max turns reached or agent returned empty content
        logger.info(
            "prompt_based_conversation_loop_exited",
            call_execution_id=str(call_execution.id),
            turns_completed=turn,
        )
        if not _finalize_prompt_conversation(call_execution, started_at=attempt_start):
            # Cancelled, closed, or started again by another attempt
            # meanwhile: the call keeps that outcome.
            return False

        return True

    except Exception as e:
        logger.exception(
            "prompt_based_conversation_error",
            call_execution_id=str(call_execution.id),
            error=str(e),
        )
        # A call that finished meanwhile (cancelled, completed, or failed
        # already) keeps its outcome. ANALYZING is not protected here: this
        # attempt's own ANALYZING (its chat-ended send, or its finalize step)
        # is not a finished call, so a failure after it still fails the call,
        # as in _run_single_prompt_chat's fallback. Another attempt's
        # ANALYZING, or its ongoing chat, is never failed: a time-out of the
        # run may leave this attempt live while a retry starts the call
        # again, so the failure is fenced on this attempt's own start.
        _fail_unless_finished(
            call_execution,
            str(e),
            started_at=attempt_start,
            protected=(
                CallExecution.CallStatus.COMPLETED,
                CallExecution.CallStatus.FAILED,
                CallExecution.CallStatus.CANCELLED,
            ),
        )
        return False


# The ended reason of a chat the SDK closed at its own turn limit.
SDK_TURN_LIMIT_ENDED_REASON = "Chat ended: the SDK reached its turn limit"


def _metadata_session_id(metadata: dict) -> str | None:
    return metadata.get("chat_session_id") or metadata.get("vapi_chat_session_id")


def _chat_message_to_dict(message):
    if hasattr(message, "model_dump"):
        return message.model_dump(mode="json")
    if hasattr(message, "dict"):
        return message.dict()
    return message


def _sdk_prompt_outcome_is_atomic(chat_service: ChatServiceManager) -> bool:
    return (
        isinstance(chat_service, ChatServiceManager)
        and chat_service.provider == ChatProviderChoices.FUTUREAGI
    )


def _sdk_attempt_scope(locked_call: CallExecution) -> SimpleNamespace:
    # Include started_at in the digest scope so a new attempt on the same row
    # cannot collide even if prior rows were not cleaned up yet.
    run_id = locked_call.started_at.isoformat() if locked_call.started_at else ""
    return SimpleNamespace(claim_token=None, legacy_dispatch=None, run_id=run_id)


def _reserve_keyed_sdk_chat_send(
    call_execution: CallExecution,
    chat_service: ChatServiceManager,
    sdk_send_key: uuid.UUID,
    messages: list[ChatMessage],
    metrics: dict[str, float | int | None] | None,
    *,
    own_start,
    allow_start: bool,
):
    payload_messages = [_chat_message_to_dict(m) for m in messages]
    outcome_is_atomic = _sdk_prompt_outcome_is_atomic(chat_service)
    with transaction.atomic():
        current = (
            CallExecution.all_objects.select_for_update(of=("self",))
            .select_related("test_execution")
            .get(pk=call_execution.pk)
        )
        session_id = _metadata_session_id(current.call_metadata or {})
        if not session_id:
            return None, None
        attempt = _sdk_attempt_scope(current)
        can_start = (
            allow_start
            and not current.deleted
            and current.status == CallExecution.CallStatus.ONGOING
            and current.started_at == own_start
            and current.test_execution.status
            in (
                TestExecution.ExecutionStatus.RUNNING,
                TestExecution.ExecutionStatus.EVALUATING,
            )
        )
        send = reserve_send(
            current,
            attempt,
            session_id,
            sdk_send_key,
            payload_messages,
            metrics,
            can_start=can_start,
            outcome_is_atomic=outcome_is_atomic,
        )
        return send, session_id


def lookup_sdk_chat_send(
    call_execution: CallExecution,
    organization: Organization,
    workspace: Workspace,
    *,
    sdk_send_key: uuid.UUID,
    messages: list[ChatMessage],
    metrics: dict[str, float | int | None] | None = None,
):
    """Look up a completed/conflicting/unknown keyed send without starting one."""
    chat_service = _get_chat_service(organization, workspace)
    send, _ = _reserve_keyed_sdk_chat_send(
        call_execution,
        chat_service,
        sdk_send_key,
        messages,
        metrics,
        own_start=call_execution.started_at,
        allow_start=False,
    )
    if send is not None and send.response is not None:
        return send.response or None
    return None


def send_message_to_chat(
    call_execution: CallExecution,
    organization: Organization,
    workspace: Workspace,
    messages: list[ChatMessage],
    metrics: dict[str, float | int | None] | None = None,
    store_sync: bool = False,
    started_at=_START_AS_READ,
    final_turn: bool = False,
    sdk_send_key: uuid.UUID | None = None,
):
    """Send a turn to the chat.

    ``final_turn`` marks the SDK's last reply (it reached its own turn
    limit). The chat then ends on this send, as if the simulator had ended
    it, unless the simulator already did, so the call completes and is
    scored once instead of waiting for the timeout sweep.

    ``started_at`` is the start of the attempt this send belongs to; by
    default the call's ``started_at`` as the caller read it. The chat-ended
    write and the failure write are fenced on it, so a send that outlived
    its attempt (a rerun reset the call and a new initiate started it again,
    or a retry of the prompt run took the call over) never ends or fails
    the newer attempt's chat. ``chat_end_recorded`` in the result tells
    whether this send's chat-ended write landed."""
    own_start = (
        call_execution.started_at if started_at is _START_AS_READ else started_at
    )
    try:
        chat_service = None
        keyed_send = None
        if sdk_send_key is not None:
            chat_service = _get_chat_service(organization, workspace)
            keyed_send, _ = _reserve_keyed_sdk_chat_send(
                call_execution,
                chat_service,
                sdk_send_key,
                messages,
                metrics,
                own_start=own_start,
                allow_start=True,
            )
            if keyed_send is None:
                return None
            if keyed_send.response is not None:
                return keyed_send.response or None

        if call_execution.status != CallExecution.CallStatus.ONGOING:
            raise Exception("Call execution is not ongoing")

        # Get chat service (provider is determined from metadata or env)
        if chat_service is None:
            chat_service = _get_chat_service(organization, workspace)

        # Get session ID (support both new and legacy keys)
        chat_session_id = _get_session_id_from_metadata(call_execution)

        # Get current session state
        session_result = chat_service.get_session(chat_session_id)
        if not session_result.success:
            raise Exception(f"Chat session not found: {session_result.error}")

        chat_session_messages = session_result.messages or []

        # Lazy import to avoid circular dependency
        from simulate.tasks.chat_sim import chat_store_metrics, store_chat_messages

        def _to_dict(msg):
            if hasattr(msg, "model_dump"):
                return msg.model_dump()
            if hasattr(msg, "dict"):
                return msg.dict()
            return msg

        # For DB-local providers (FutureAGI), keep provider session write +
        # complete_send in one atomic transaction so an interrupted worker
        # rolls back both cleanly. Remote providers (Vapi) run outside the lock.
        outcome_is_atomic = keyed_send is not None and _sdk_prompt_outcome_is_atomic(
            chat_service
        )
        outer_tx = transaction.atomic() if outcome_is_atomic else nullcontext()
        with outer_tx:
            send_result = chat_service.send_message(
                session_id=chat_session_id,
                messages=messages,
            )

            if not send_result.success:
                raise Exception(f"Failed to send message: {send_result.error}")

            # Always preserve measured simulator usage when available, merging
            # caller-supplied metrics only for latency so caller latency dicts
            # never discard provider token counts.
            if send_result.usage:
                usage = send_result.usage
                caller_metrics = metrics if isinstance(metrics, dict) else {}
                caller_latency = caller_metrics.get(
                    "latency_ms", caller_metrics.get("latency")
                )
                metrics = {
                    **caller_metrics,
                    "input_tokens": usage.input_tokens or 0,
                    "output_tokens": usage.output_tokens or 0,
                    "total_tokens": usage.total_tokens or 0,
                    "latency_ms": caller_latency,
                }

            # Serialize Pydantic ChatMessage objects to plain dicts before dispatch.
            # `apply_async` -> Temporal round-trips args through
            # `json.loads(json.dumps(..., default=str))` (see
            # `tfc/temporal/drop_in/runner.py::_make_serializable`). `default=str`
            # stringifies Pydantic models into `"role='user' content='...'"` — not
            # valid JSON objects — so `store_chat_messages` then sees a list of
            # strings and blows up at `msg.get("content")` with
            # `'str' object has no attribute 'get'`, swallowing the exception and
            # leaving the chat stuck in ANALYZING forever.
            input_messages_serialized = [
                _to_dict(m) for m in (send_result.input_messages or [])
            ]
            output_messages_serialized = [
                _to_dict(m) for m in (send_result.output_messages or [])
            ]

            has_chat_ended = send_result.has_chat_ended
            ended_reason = send_result.ended_reason
            if final_turn and not has_chat_ended:
                has_chat_ended = True
                ended_reason = SDK_TURN_LIMIT_ENDED_REASON

            chat_ended = False
            inner_tx = nullcontext() if outcome_is_atomic else transaction.atomic()
            with inner_tx:
                # Set ANALYZING *before* persisting messages so that eval tasks
                # dispatched inside store_chat_messages see the correct status. Only
                # a call still ONGOING, open and under this send's own start, as this
                # send read it, is ended: a call cancelled or closed by a sweep
                # meanwhile, or started again by another attempt, keeps its outcome,
                # and its messages are stored without the chat-ended completion,
                # charge and evals.
                if has_chat_ended:
                    ended_fields = {
                        "status": CallExecution.CallStatus.ANALYZING,
                        "completed_at": timezone.now(),
                    }
                    if ended_reason:
                        ended_fields["ended_reason"] = ended_reason
                    chat_ended = bool(
                        CallExecution.objects.filter(
                            id=call_execution.id,
                            status=CallExecution.CallStatus.ONGOING,
                            started_at=own_start,
                            completed_at=call_execution.completed_at,
                        ).update(**ended_fields)
                    )
                    if chat_ended:
                        for name, value in ended_fields.items():
                            setattr(call_execution, name, value)
                    else:
                        logger.info(
                            "chat_ended_on_a_finished_call",
                            call_execution_id=str(call_execution.id),
                        )
                if keyed_send is not None:
                    json_input = [
                        _chat_message_to_dict(m)
                        for m in (send_result.input_messages or [])
                    ]
                    json_output = [
                        _chat_message_to_dict(m)
                        for m in (send_result.output_messages or [])
                    ]
                    full_history_json = (
                        [_chat_message_to_dict(m) for m in chat_session_messages]
                        + json_input
                        + json_output
                    )
                    replay_payload = {
                        "input_message": (
                            json_input
                            if send_result.input_messages is not None
                            else None
                        ),
                        "output_message": (
                            json_output
                            if send_result.output_messages is not None
                            else None
                        ),
                        "message_history": full_history_json,
                        "chat_ended": has_chat_ended,
                        "ended_reason": ended_reason,
                        "chat_end_recorded": chat_ended,
                    }
                    complete_send(keyed_send, replay_payload)

        # Store chat messages — synchronously when called from the prompt-based
        # conversation loop so that all messages are in the DB before aggregation.
        # A chat-ended store carries this send's own start inside ``metrics``
        # (not as a new argument, so workers of either version run either
        # payload): it completes, charges and evaluates the call only while
        # the call is still this attempt's ANALYZING call.
        store_args = (
            str(call_execution.id),
            str(organization.id),
            str(workspace.id),
            input_messages_serialized,
            output_messages_serialized,
            chat_ended,
            chat_session_id,
            timezone.now(),
            chat_store_metrics(metrics, own_start) if chat_ended else metrics,
        )

        if store_sync:
            result = store_chat_messages(*store_args)
            if result is None:
                logger.error(
                    "store_chat_messages_failed_sync",
                    call_execution_id=str(call_execution.id),
                )
        else:
            try:
                store_chat_messages.apply_async(args=store_args)
            except Exception as dispatch_error:
                logger.exception(
                    "store_chat_messages_dispatch_failed_falling_back_sync",
                    call_execution_id=str(call_execution.id),
                    error=str(dispatch_error),
                )
                sync_store = getattr(
                    store_chat_messages, "_original_func", store_chat_messages
                )
                result = sync_store(*store_args)
                if result is None:
                    logger.error(
                        "store_chat_messages_failed_after_dispatch_fallback",
                        call_execution_id=str(call_execution.id),
                    )

        if has_chat_ended:
            notify_simulation_update(
                organization_id=str(organization.id),
                run_test_id=str(call_execution.test_execution.run_test_id),
                test_execution_id=str(call_execution.test_execution_id),
                workspace_id=call_execution.test_execution.run_test.workspace_id,
                call_execution_id=str(call_execution.id),
                status=str(call_execution.status),
                publish_environment=True,
            )

        # Build the full post-turn message history for the SDK.
        # The SDK (cloud.py) rebuilds its local conversation_history from
        # message_history after every turn.  We must include the full updated
        # history (pre-send snapshot + agent input + new simulator output) so
        # the SDK sees the complete conversation and doesn't loop on stale data.
        full_message_history = list(chat_session_messages)
        if send_result.input_messages:
            full_message_history.extend(send_result.input_messages)
        if send_result.output_messages:
            full_message_history.extend(send_result.output_messages)

        return {
            "input_message": send_result.input_messages,
            "output_message": send_result.output_messages,
            "message_history": full_message_history,
            "chat_ended": has_chat_ended,
            "ended_reason": ended_reason,
            # Whether this send's chat-ended write landed (chat_ended is the
            # simulator's flag, whatever happened to the call meanwhile).
            "chat_end_recorded": chat_ended,
        }

    except (SDKPromptChatSendConflict, SDKPromptChatSendOutcomeUnknown):
        raise
    except Exception as e:
        logger.exception(f"Error sending message to chat: {str(e)}")
        _fail_unless_finished(call_execution, str(e), started_at=own_start)
        raise Exception(f"Error sending message to chat: {str(e)}") from e


def finalize_chat_execution(
    call_execution: CallExecution, started_at=_START_AS_READ
) -> bool:
    """
    Finalize a chat execution that ended without explicit endCall.

    This can be used for:
    - Prompt-based conversations that hit max turns
    - SDK/test scripts that exit without calling endCall
    - Timeout scenarios where chat is abandoned

    Sets status to ANALYZING, aggregates metrics, deducts cost, and dispatches evaluations.

    ``started_at`` is the start of the attempt being finalized; by default
    the call's ``started_at`` as the caller read it. ANALYZING is written in
    one UPDATE, only while the call still holds that start, is not finished,
    and is still open (``completed_at`` as read): a call cancelled, closed
    by a sweep, or started again by another attempt meanwhile keeps its
    outcome, and is not charged or evaluated here. Returns whether the call
    was finalized.
    """
    from simulate.services.test_executor import _run_simulate_evaluations_task
    from simulate.utils.chat_simulation import _aggregate_chat_metrics

    own_start = (
        call_execution.started_at if started_at is _START_AS_READ else started_at
    )
    finalized_at = timezone.now()
    finalized_fields = {
        "status": CallExecution.CallStatus.ANALYZING,
        "completed_at": finalized_at,
        "ended_at": finalized_at,
    }
    if own_start:
        finalized_fields["duration_seconds"] = int(
            (finalized_at - own_start).total_seconds()
        )
    finalized = (
        CallExecution.objects.filter(
            id=call_execution.id,
            started_at=own_start,
            completed_at=call_execution.completed_at,
        )
        .exclude(status__in=_FINISHED_CALL_STATUSES)
        .update(**finalized_fields)
    )
    if not finalized:
        logger.info(
            "finalize_on_a_finished_call",
            call_execution_id=str(call_execution.id),
        )
        return False
    for name, value in finalized_fields.items():
        setattr(call_execution, name, value)

    notify_simulation_update(
        organization_id=str(call_execution.test_execution.run_test.organization_id),
        run_test_id=str(call_execution.test_execution.run_test_id),
        test_execution_id=str(call_execution.test_execution_id),
        workspace_id=call_execution.test_execution.run_test.workspace_id,
        call_execution_id=str(call_execution.id),
        status=str(call_execution.status),
        publish_environment=True,
    )

    try:
        _aggregate_chat_metrics(call_execution)
        TestExecutor._deduct_call_cost(call_execution, attempt_messages_only=True)
    except Exception:
        logger.exception(
            "finalize_chat_execution_metrics_error",
            call_execution_id=str(call_execution.id),
        )

    if not call_execution.call_metadata:
        call_execution.call_metadata = {}

    eval_patch: dict = {}
    if not call_execution.call_metadata.get("eval_started"):
        eval_patch["eval_started"] = True
        _run_simulate_evaluations_task.apply_async(args=(str(call_execution.id),))

    merge_call_metadata_preserving_watermark(
        call_execution,
        eval_patch,
        extra_fields={
            "conversation_metrics_data": call_execution.conversation_metrics_data,
            "overall_score": call_execution.overall_score,
        },
    )
    return True


def _finalize_prompt_conversation(
    call_execution: CallExecution, started_at=_START_AS_READ
) -> bool:
    """
    Finalize a prompt-based conversation that exited via max turns or empty
    agent response. Wrapper around finalize_chat_execution for backward compatibility.
    """
    return finalize_chat_execution(call_execution, started_at=started_at)
