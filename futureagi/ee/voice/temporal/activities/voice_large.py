"""
Large queue activities (tasks_l).

Standard operations for call lifecycle management, provider interactions,
and result persistence. These activities run on the tasks_l queue with
moderate timeouts (5-10 minutes).

All activities use async functions with Django's async ORM for non-blocking operations.

Uses VoiceServiceManager for all voice provider operations:
- initiate_call: Creates assistant and initiates calls (inbound/outbound)
- monitor_call_until_complete: Polls call status until completion
- fetch_and_persist_call_result: Retrieves transcript via get_call() and  Saves results to database

IMPORTANT: Each activity calls _close_old_connections() at the start to prevent
connection pool exhaustion when using PgBouncer. Without this, connections
accumulate and hit PgBouncer's pool limit (~20 by default).
"""

# Pre-import transformers at module level (worker startup) to avoid race conditions.
# The import chain VoiceServiceManager -> VapiService -> ConversationGraphGenerator
# -> SyntheticDataAgent uses AutoTokenizer. When imported lazily in thread pool
# workers (thread_sensitive=False), concurrent imports can fail due to Python's
# import system not being fully thread-safe for complex packages.
try:
    import transformers  # noqa: F401
except ImportError:
    pass

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from asgiref.sync import sync_to_async
from django.db import close_old_connections, transaction
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ee.voice.exceptions import (
    CallDataFetchError,
    CallNotPlacedError,
    PermanentCallDataFetchError,
    VapiCallDataFetchError,
    VapiPermanentCallDataFetchError,
)
from ee.voice.services.types.voice import CostBreakdown, RecordingUrls
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.semantics import CallType
from simulate.temporal.retry_policies import RESULT_READ_RETRY_POLICY
from simulate.temporal.types.activities import (
    CalculateConversationMetricsInput,
    DeductCostInput,
    FetchAndPersistCallResultInput,
    FetchAndPersistCallResultOutput,
    FetchTranscriptInput,
    FetchTranscriptOutput,
    InitiateCallInput,
    InitiateCallOutput,
    MonitorCallInput,
    MonitorCallOutput,
    PersistResultInput,
)

_OUTBOUND_DIAL_MARKER_KEY = "outbound_dial_trigger"
_DIAL_STATE_IN_FLIGHT = "dialing"
_DIAL_STATE_DIALED = "dialed"


def _outbound_dial_run_key(input: InitiateCallInput) -> str:
    """Identify the workflow run owning this outbound dial attempt.

    Activity retries within one workflow run share the same key, whereas a
    rerun that reuses the CallExecution row starts a fresh workflow run and
    gets its own key.
    """
    try:
        info: object = activity.info()
    except RuntimeError:
        info = None
    run_id: object = getattr(info, "workflow_run_id", None)
    if isinstance(run_id, str) and run_id:
        return run_id
    workflow_id: object = (input.metadata or {}).get("workflow_id")
    if isinstance(workflow_id, str) and workflow_id:
        return workflow_id
    return str(input.call_id)


def _extract_active_outbound_marker(
    raw_metadata: object, run_key: str
) -> dict[str, Any] | None:
    if not isinstance(raw_metadata, dict):
        return None
    marker = raw_metadata.get(_OUTBOUND_DIAL_MARKER_KEY)
    if (
        isinstance(marker, dict)
        and marker.get("run_key") == run_key
        and marker.get("state") in (_DIAL_STATE_IN_FLIGHT, _DIAL_STATE_DIALED)
    ):
        return {str(k): v for k, v in marker.items()}
    return None


def _parse_call_uuid(call_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(call_id))
    except (ValueError, TypeError, AttributeError):
        return None


def _read_outbound_dial_marker(call_id: str, run_key: str) -> dict[str, Any] | None:
    """Read an active outbound dial marker for this call and workflow run."""
    parsed_id = _parse_call_uuid(call_id)
    if parsed_id is None:
        return None
    close_old_connections()
    try:
        call = CallExecution.objects.only("call_metadata").get(id=parsed_id)
    except CallExecution.DoesNotExist:
        return None
    return _extract_active_outbound_marker(call.call_metadata, run_key)


def _claim_outbound_dial(
    *,
    call_id: str,
    run_key: str,
    client_provider: str,
    assistant_id: str | None,
    phone_number: str | None,
) -> dict[str, Any] | None:
    """Atomically claim the outbound dial slot before calling the provider.

    Returns None when the claim succeeds and the caller may trigger the
    provider POST. Returns the existing active marker dict when another
    attempt in the same workflow run has already claimed or placed the call.
    """
    parsed_id = _parse_call_uuid(call_id)
    if parsed_id is None:
        return None
    close_old_connections()
    with transaction.atomic():
        try:
            call = CallExecution.objects.select_for_update().get(id=parsed_id)
        except CallExecution.DoesNotExist:
            return None
        existing = _extract_active_outbound_marker(call.call_metadata, run_key)
        if existing is not None:
            return existing
        raw_metadata: object = call.call_metadata
        metadata: dict[str, Any] = (
            dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
        )
        metadata[_OUTBOUND_DIAL_MARKER_KEY] = {
            "state": _DIAL_STATE_IN_FLIGHT,
            "run_key": run_key,
            "client_provider": client_provider,
            "assistant_id": assistant_id,
            "phone_number": phone_number,
        }
        call.call_metadata = metadata
        call.save(update_fields=["call_metadata"])
    return None


def _record_outbound_dial_result(
    *,
    call_id: str,
    run_key: str,
    client_provider: str,
    provider_call_id: str,
    assistant_id: str | None,
    phone_number: str | None,
) -> None:
    """Persist the provider call ID once the outbound trigger succeeds."""
    parsed_id = _parse_call_uuid(call_id)
    if parsed_id is None:
        return
    close_old_connections()
    with transaction.atomic():
        try:
            call = CallExecution.objects.select_for_update().get(id=parsed_id)
        except CallExecution.DoesNotExist:
            return
        raw_metadata: object = call.call_metadata
        metadata: dict[str, Any] = (
            dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
        )
        existing = metadata.get(_OUTBOUND_DIAL_MARKER_KEY)
        if isinstance(existing, dict):
            existing_run_key = existing.get("run_key")
            if existing_run_key not in (None, run_key):
                return
        metadata[_OUTBOUND_DIAL_MARKER_KEY] = {
            "state": _DIAL_STATE_DIALED,
            "run_key": run_key,
            "client_provider": client_provider,
            "provider_call_id": provider_call_id,
            "assistant_id": assistant_id,
            "phone_number": phone_number,
        }
        call.call_metadata = metadata
        call.customer_call_id = provider_call_id
        call.save(update_fields=["call_metadata", "customer_call_id"])


def _clear_outbound_dial_claim(call_id: str, run_key: str) -> None:
    """Remove an in-flight claim after a confirmed pre-dial rejection."""
    parsed_id = _parse_call_uuid(call_id)
    if parsed_id is None:
        return
    close_old_connections()
    with transaction.atomic():
        try:
            call = CallExecution.objects.select_for_update().get(id=parsed_id)
        except CallExecution.DoesNotExist:
            return
        raw_metadata: object = call.call_metadata
        metadata: dict[str, Any] = (
            dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
        )
        marker = metadata.get(_OUTBOUND_DIAL_MARKER_KEY)
        if (
            isinstance(marker, dict)
            and marker.get("run_key") == run_key
            and marker.get("state") == _DIAL_STATE_IN_FLIGHT
        ):
            metadata.pop(_OUTBOUND_DIAL_MARKER_KEY, None)
            call.call_metadata = metadata
            call.save(update_fields=["call_metadata"])


def _is_confirmed_pre_dial_rejection(exc: BaseException) -> bool:
    """Return True only when the error proves the provider did not dial.

    HTTP 4xx responses other than 408 (request timeout) confirm the provider
    rejected the trigger without placing a call, and CallNotPlacedError says so
    itself. Network timeouts, 5xx responses, missing call IDs, and unknown
    errors are ambiguous and keep the marker so Temporal retries cannot
    double-dial.
    """
    if isinstance(exc, CallNotPlacedError):
        return True
    status_code: object = getattr(exc, "status_code", None)
    if status_code is None:
        response: object = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
    if not isinstance(status_code, int):
        return False
    return 400 <= status_code < 500 and status_code != 408


def _resolve_existing_outbound_dial_marker(
    call_id: str,
    fallback_phone_number: str | None,
    marker: dict[str, Any],
) -> InitiateCallOutput:
    """Short-circuit on a recorded call or block a duplicate in-flight dial."""
    raw_call_id = marker.get("provider_call_id")
    if (
        marker.get("state") == _DIAL_STATE_DIALED
        and isinstance(raw_call_id, str)
        and raw_call_id
    ):
        raw_assistant_id = marker.get("assistant_id")
        assistant_id = raw_assistant_id if isinstance(raw_assistant_id, str) else None
        raw_phone = marker.get("phone_number")
        phone_number = (
            raw_phone
            if isinstance(raw_phone, str) and raw_phone
            else fallback_phone_number
        )
        activity.logger.info(
            "Outbound call %s already initiated (provider_call_id=%s); "
            "reusing recorded call on retry",
            call_id,
            raw_call_id,
        )
        return InitiateCallOutput(
            success=True,
            provider_call_id=raw_call_id,
            provider_data={
                "assistant_id": assistant_id,
                "phone_number": phone_number,
                "trigger_response": {"id": raw_call_id},
            },
        )

    activity.logger.warning(
        "Outbound call %s already has an in-flight dial attempt; "
        "skipping duplicate provider trigger",
        call_id,
    )
    raise RuntimeError(
        f"Outbound call initiation already in progress for call {call_id}; "
        "skipping duplicate dial"
    )


async def _dispatch_credentials(input: InitiateCallInput) -> dict[str, str]:
    """The customer's provider credentials the simulator dispatch carries.

    Values the input carries are used as they are; otherwise they are read by
    call id. The LiveKit key and secret go only with a LiveKit bridge call.
    """
    from ee.voice.temporal.activities.customer_credentials import (
        read_customer_credentials,
    )

    carried = input.metadata or {}
    api_key = input.user_api_key or ""
    livekit_api_key = carried.get("customer_livekit_api_key") or ""
    livekit_api_secret = carried.get("customer_livekit_api_secret") or ""
    if not (api_key or livekit_api_key or livekit_api_secret):
        credentials = await read_customer_credentials(input.call_id)
        api_key = credentials.api_key
        livekit_api_key = credentials.livekit_api_key
        livekit_api_secret = credentials.livekit_api_secret

    values = {"customer_api_key": api_key}
    if input.connection_type == "web_livekit_bridge":
        values["customer_livekit_api_key"] = livekit_api_key
        values["customer_livekit_api_secret"] = livekit_api_secret
    return values


@activity.defn(name="initiate_call")
async def initiate_call(input: InitiateCallInput) -> InitiateCallOutput:
    """
    Initiate a call with the voice provider.

    For INBOUND calls (FutureAGI calls user's agent):
    - Creates simulator assistant with the persona
    - Initiates call to user's phone number using initiate_inbound_call()

    For OUTBOUND calls (User's agent calls FutureAGI):
    - Creates simulator assistant with SYSTEM credentials
    - Assigns assistant to acquired phone number
    - Creates outbound call using USER's credentials to call the acquired phone

    Timeout: 2 minutes (with background heartbeats via Heartbeater)
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    from tfc.temporal.common.heartbeat import Heartbeater

    # Use Heartbeater to send background heartbeats during external API calls
    # factor=4 with 1-minute heartbeat_timeout = heartbeat every 15 seconds
    async with Heartbeater(factor=4) as heartbeater:
        heartbeater.details = (f"initiating call {input.call_id}",)

        try:
            from ee.voice.services.voice_service_manager import VoiceServiceManager
            from ee.voice.temporal.activities.customer_credentials import (
                read_customer_credentials,
                strip_customer_secrets,
            )

            call_data = input.call_data
            call_type = call_data.get("call_type")
            is_inbound = call_type in ["inbound", "INBOUND"]

            activity.logger.info(
                f"Initiating call: call_id={input.call_id}, "
                f"type={call_type}, is_inbound={is_inbound}"
            )

            # Common variables for both inbound and outbound
            system_prompt = input.system_prompt
            voice_settings = input.voice_settings
            metadata = strip_customer_secrets(input.metadata)
            background_sound = voice_settings.get("background_sound")
            language = voice_settings.get("language", "en-US")

            # Create system VoiceServiceManager with provider from input
            from tracer.models.observability_provider import ProviderChoices

            provider_enum = ProviderChoices(input.provider)
            system_vsm = VoiceServiceManager(system_voice_provider=provider_enum)

            connection_type = input.connection_type

            # Web bridge calls use the same setup regardless of direction
            _is_web_bridge = (connection_type or "").startswith("web_")

            if is_inbound or _is_web_bridge:
                # INBOUND (or web bridge): Creates simulator assistant + calls
                # user's phone (SIP) or starts WebRTC bridge (web call).

                user_phone_number = call_data.get("customer_phone_number")

                # Only require phone for SIP calls
                if not connection_type and not user_phone_number:
                    raise ValueError(
                        "No customer phone number provided for inbound SIP call"
                    )

                from ee.voice.services.types.voice import InboundCallInput

                dispatch_credentials = await _dispatch_credentials(input)
                result = await sync_to_async(
                    system_vsm.initiate_inbound_call, thread_sensitive=False
                )(
                    InboundCallInput(
                        call_id=input.call_id,
                        user_phone_number=user_phone_number,
                        system_prompt=system_prompt,
                        voice_settings=voice_settings,
                        metadata={
                            **metadata,
                            **dispatch_credentials,
                            "customer_assistant_id": input.user_assistant_id or "",
                        },
                        connection_type=connection_type,
                    )
                )

                if not result.success:
                    raise ValueError(
                        f"Inbound call initiation failed: {result.error or 'Unknown error'}"
                    )

                activity.logger.info(
                    f"Successfully initiated inbound call {input.call_id}, "
                    f"provider_call_id={result.provider_call_id}"
                )

                return InitiateCallOutput(
                    success=True,
                    provider_call_id=result.provider_call_id,
                    provider_data=result.provider_data or {},
                )

            else:
                # OUTBOUND: User's agent calls FutureAGI to test their outbound agents
                # 1. System-side setup (provider-agnostic via initiate_outbound_call)
                # 2. Trigger outbound call using USER's credentials

                # Validate required outbound parameters
                user_api_key = input.user_api_key or None
                if not user_api_key:
                    credentials = await read_customer_credentials(input.call_id)
                    user_api_key = credentials.api_key or None
                user_assistant_id = input.user_assistant_id or None
                user_phone = input.user_phone_number or None
                system_phone_number = input.phone_number

                missing_fields = []
                if not system_phone_number:
                    missing_fields.append("phone_number (from phone acquisition)")
                if not user_api_key:
                    missing_fields.append(
                        "user_api_key (from configuration_snapshot.api_key)"
                    )
                if not user_assistant_id:
                    missing_fields.append(
                        "user_assistant_id (from configuration_snapshot.assistant_id)"
                    )
                if not user_phone:
                    missing_fields.append(
                        "user_phone_number (from configuration_snapshot.contact_number)"
                    )

                if missing_fields:
                    raise ValueError(
                        f"Missing required fields for outbound call: {', '.join(missing_fields)}"
                    )

                run_key = _outbound_dial_run_key(input)
                existing_marker = await sync_to_async(_read_outbound_dial_marker)(
                    input.call_id, run_key
                )
                if existing_marker is not None:
                    return _resolve_existing_outbound_dial_marker(
                        input.call_id, system_phone_number, existing_marker
                    )

                # Step 1: System-side setup (polymorphic — VAPI or LiveKit)
                from ee.voice.services.types.voice import OutboundCallInput

                setup_result = await sync_to_async(
                    system_vsm.initiate_outbound_call, thread_sensitive=False
                )(
                    OutboundCallInput(
                        call_execution_id=input.call_id,
                        system_prompt=system_prompt,
                        voice_settings=voice_settings,
                        phone_number=system_phone_number,
                        provider_phone_id=input.provider_phone_id,
                        metadata=metadata,
                    )
                )

                if not setup_result.success:
                    raise ValueError(
                        f"Outbound call setup failed: {setup_result.error or 'System-side setup failed'}"
                    )

                dial_phone_number = setup_result.phone_number or system_phone_number

                # Step 2: Trigger the customer's agent to dial from their own
                # provider account — the data plane for SIP outbound. The engine
                # is selected from the registry by client_provider (prepare_call
                # already restricts SIP outbound to supported providers), so VAPI,
                # Bland, and Retell dispatch through one call. Each engine's
                # create_outbound_call returns a payload with an "id" key.
                from tracer.services.simulation_mark import (
                    simulation_provider_metadata,
                )

                user_vsm = VoiceServiceManager(
                    api_key=user_api_key,
                    system_voice_provider=ProviderChoices(input.client_provider),
                )
                trigger_metadata = {
                    **metadata,
                    "test_type": "outbound_simulation",
                    "call_id": input.call_id,
                    **simulation_provider_metadata(
                        call_execution_id=str(input.call_id)
                    ),
                }

                # Persist an in-flight dial claim atomically before the provider
                # POST so a worker crash or overlapping retry never double-dials.
                claimed_existing = await sync_to_async(_claim_outbound_dial)(
                    call_id=input.call_id,
                    run_key=run_key,
                    client_provider=input.client_provider,
                    assistant_id=setup_result.assistant_id,
                    phone_number=dial_phone_number,
                )
                if claimed_existing is not None:
                    return _resolve_existing_outbound_dial_marker(
                        input.call_id,
                        dial_phone_number,
                        claimed_existing,
                    )

                try:
                    trigger_response = await sync_to_async(
                        user_vsm.engine.create_outbound_call,
                        thread_sensitive=False,
                    )(
                        assistant_id=user_assistant_id,
                        from_phone_number=user_phone,
                        to_phone_number=setup_result.phone_number,
                        metadata=trigger_metadata,
                    )
                    provider_call_id = trigger_response.get("id")

                    if not provider_call_id:
                        raise ValueError(
                            "No call ID returned from customer's provider account"
                        )

                    provider_call_id_str = str(provider_call_id)
                    try:
                        await sync_to_async(_record_outbound_dial_result)(
                            call_id=input.call_id,
                            run_key=run_key,
                            client_provider=input.client_provider,
                            provider_call_id=provider_call_id_str,
                            assistant_id=setup_result.assistant_id,
                            phone_number=dial_phone_number,
                        )
                    except Exception as persist_err:  # noqa: BLE001 - post-dial save
                        # The pre-dial claim is already persisted so retries
                        # still cannot double-dial; return the live call ID.
                        activity.logger.exception(
                            "Failed to record outbound dial result for %s: %s",
                            input.call_id,
                            persist_err,
                        )

                    activity.logger.info(
                        "Successfully initiated outbound call %s, "
                        "provider_call_id=%s, acquired_phone=%s",
                        input.call_id,
                        provider_call_id_str,
                        setup_result.phone_number,
                    )

                    return InitiateCallOutput(
                        success=True,
                        provider_call_id=provider_call_id_str,
                        provider_data={
                            "assistant_id": setup_result.assistant_id,
                            "phone_number": setup_result.phone_number,
                            "trigger_response": {
                                "id": provider_call_id,
                                "status": trigger_response.get("status"),
                            },
                        },
                    )

                except Exception as e:  # noqa: BLE001 - provider trigger boundary
                    if _is_confirmed_pre_dial_rejection(e):
                        try:
                            await sync_to_async(_clear_outbound_dial_claim)(
                                input.call_id, run_key
                            )
                        except Exception as clear_err:  # noqa: BLE001 - best-effort
                            activity.logger.warning(
                                "Failed to clear outbound dial claim for %s: %s",
                                input.call_id,
                                clear_err,
                            )
                    activity.logger.exception("Failed to create outbound call: %s", e)
                    raise

        except Exception as e:
            activity.logger.error(f"Failed to initiate call {input.call_id}: {str(e)}")
            activity.logger.exception(
                f"Failed to initiate call {input.call_id}: {str(e)}"
            )
            # Re-raise so Temporal's retry policy can retry on transient errors
            raise


@activity.defn(name="monitor_call_until_complete")
async def monitor_call_until_complete(input: MonitorCallInput) -> MonitorCallOutput:
    """
    Monitor call status with provider until completion.

    Polls the voice provider at regular intervals to check call status.
    Uses Heartbeater to send background heartbeats during blocking API calls.
    Returns final call status when call completes.

    Uses VoiceServiceManager.get_call() which returns normalized FAGICallData.

    This is a long-running activity that can take up to 4 hours for voice calls.

    Timeout: Relies on heartbeat_timeout (not start_to_close_timeout)
    Queue: tasks_l
    """
    import asyncio
    import time

    from simulate.semantics import CallExecutionStatus
    from tfc.temporal.common.heartbeat import Heartbeater

    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(
            f"Monitoring call: call_id={input.call_id}, "
            f"provider_call_id={input.provider_call_id}, "
            f"poll_interval={input.poll_interval_seconds}s, "
            f"max_duration={input.max_duration_seconds}s"
        )

        from ee.voice.services.vapi_service import is_permanent_call_rejection
        from ee.voice.services.voice_service_manager import VoiceServiceManager
        from ee.voice.temporal.activities.customer_credentials import (
            read_customer_credentials,
        )
        from tracer.models.observability_provider import ProviderChoices

        # Only OUTBOUND calls poll the customer's provider account: the
        # provider_call_id belongs there and we poll with the customer's API key
        # (from provider_config, or else read by call id). Inbound flows through
        # the VAPI simulator, so its call id lives in our VAPI account — poll
        # with the system engine. An unknown/unregistered client_provider
        # (web_<provider>, livekit_bridge) falls back to VAPI, preserving
        # today's behavior; polling Bland with a VAPI call-id would throw every
        # iteration and spin the monitor to its 4h cap.
        api_key = (
            input.provider_config.get("api_key") if input.provider_config else None
        )
        if not api_key and input.call_type == CallType.OUTBOUND.value:
            api_key = (await read_customer_credentials(input.call_id)).api_key or None
        try:
            client_enum = ProviderChoices(input.client_provider)
        except ValueError:
            client_enum = None
        poll_provider = (
            client_enum
            if input.call_type == CallType.OUTBOUND.value
            and client_enum in VoiceServiceManager.ENGINE_REGISTRY
            else ProviderChoices.VAPI
        )
        voice_manager = VoiceServiceManager(
            api_key=api_key or "", system_voice_provider=poll_provider
        )
        terminal_statuses = {
            CallExecutionStatus.ANALYZING,
            CallExecutionStatus.FAILED,
            CallExecutionStatus.CANCELLED,
        }
        start_time = time.time()
        # A Vapi poll reads the initiated call by its id. A permanent refusal
        # (wrong call, redirect, 4xx) ends monitoring with the last duration a
        # poll of that call reported, 0 when none did.
        vapi_poll = poll_provider == ProviderChoices.VAPI
        last_verified_duration = 0

        # Use Heartbeater to send background heartbeats during blocking API calls
        # This prevents heartbeat timeout when get_call() is slow
        # factor=4 with 1-minute heartbeat_timeout = heartbeat every 15 seconds
        async with Heartbeater(factor=4) as heartbeater:
            while True:
                # Check timeout
                elapsed = time.time() - start_time
                if elapsed > input.max_duration_seconds:
                    activity.logger.error(
                        f"Call monitoring timeout after {elapsed:.0f}s: {input.call_id}"
                    )
                    return MonitorCallOutput(
                        success=False,
                        error=f"Monitoring timeout after {input.max_duration_seconds}s",
                    )

                # Update heartbeat details for debugging (must be a tuple, not string)
                heartbeater.details = (
                    f"monitoring {input.call_id}, elapsed={elapsed:.0f}s",
                )

                # Poll provider for call status using VoiceServiceManager.get_call_async()
                # Returns FAGICallData with normalized status
                # Heartbeater sends heartbeats in background while this runs
                try:
                    # Async version avoids thread-pool exhaustion. Returns
                    # FAGICallData with normalized status/duration/ended_reason.
                    # Bound Vapi poll requests to the remaining activity budget.
                    if vapi_poll:
                        from ee.voice.services.vapi_service import (
                            CALL_RESULT_READ_BUDGET_SECONDS,
                        )

                        remaining = max(1.0, input.max_duration_seconds - elapsed)
                        poll_timeout = min(CALL_RESULT_READ_BUDGET_SECONDS, remaining)
                        fagi_call_data = await asyncio.wait_for(
                            voice_manager.get_call_async(
                                call_id=input.provider_call_id,
                                call_data_stored=False,
                            ),
                            timeout=poll_timeout,
                        )
                    else:
                        fagi_call_data = await voice_manager.get_call_async(
                            call_id=input.provider_call_id,
                            call_data_stored=False,
                        )
                    call_status = fagi_call_data.status
                    duration_seconds = fagi_call_data.duration_seconds
                    ended_reason = fagi_call_data.ended_reason
                except Exception as e:
                    if vapi_poll and is_permanent_call_rejection(e):
                        return await _stop_unreadable_monitoring(
                            input.call_id, last_verified_duration, e
                        )
                    activity.logger.warning(
                        f"Error fetching call status: {str(e)}, retrying..."
                    )
                    await asyncio.sleep(input.poll_interval_seconds)
                    continue

                if vapi_poll and duration_seconds is not None:
                    last_verified_duration = int(duration_seconds)

                activity.logger.debug(
                    f"Call {input.call_id} status: {call_status} (elapsed: {elapsed:.0f}s)"
                )

                # Check if call reached terminal state
                if call_status in terminal_statuses:
                    activity.logger.info(
                        f"Call monitoring complete: call_id={input.call_id}, "
                        f"status={call_status}, duration={duration_seconds}s, "
                        f"ended_reason={ended_reason}"
                    )

                    # Return monitoring result
                    return MonitorCallOutput(
                        success=True,
                        status=call_status.value,
                        duration_seconds=(
                            int(duration_seconds)
                            if duration_seconds is not None
                            else None
                        ),
                        end_reason=ended_reason,
                    )

                # Wait before next poll
                await asyncio.sleep(input.poll_interval_seconds)

    except Exception as e:
        activity.logger.error(f"Failed to monitor call {input.call_id}: {str(e)}")
        activity.logger.exception(f"Failed to monitor call {input.call_id}: {str(e)}")
        return MonitorCallOutput(
            success=False,
            error=str(e),
        )


async def _stop_unreadable_monitoring(
    call_id: str, duration_seconds: int, error: Exception
) -> MonitorCallOutput:
    """End monitoring after a permanent refusal of the initiated call's poll.

    The duration is written first, 0 included, so billing uses what a poll of
    this call reported and a reused row never keeps an earlier run's value.
    """
    activity.logger.warning(
        "Call poll refused for good: call_id=%s, duration=%ss",
        call_id,
        duration_seconds,
    )
    await CallExecution.objects.filter(id=call_id).aupdate(
        duration_seconds=duration_seconds
    )
    return MonitorCallOutput(
        success=False,
        duration_seconds=duration_seconds,
        error=str(error),
        unreadable=True,
    )


def _activity_write_deadline() -> datetime | None:
    """The last moment this attempt may write a call result.

    The earlier of the attempt deadline (its start plus start-to-close) and the
    read's deadline (the first attempt's schedule plus schedule-to-close). A
    timeout that is not set is left out.
    """
    info = activity.info()
    deadlines: list[datetime] = []
    attempt_timeout = info.start_to_close_timeout
    if isinstance(attempt_timeout, timedelta) and attempt_timeout:
        deadlines.append(info.started_time + attempt_timeout)
    window = info.schedule_to_close_timeout
    if isinstance(window, timedelta) and window:
        deadlines.append(info.scheduled_time + window)
    return min(deadlines) if deadlines else None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _cleanup_attempts_remain() -> bool:
    """True while a later attempt of this cleanup read can still read and write.

    An attempt cap in the retry policy counts. With a schedule-to-close window,
    the next attempt must fit before the window closes: its backoff, its own
    read budget and the write margin, with the window measured from the first
    attempt's schedule. Without a window the cap is the only rule.
    """
    from ee.voice.services.vapi_service import (
        CALL_RESULT_READ_BUDGET_SECONDS,
        CALL_RESULT_WRITE_MARGIN_SECONDS,
    )

    info = activity.info()
    # A Vapi result read always runs under the result-read policy.
    policy = info.retry_policy or RESULT_READ_RETRY_POLICY
    if policy.maximum_attempts and info.attempt >= policy.maximum_attempts:
        return False
    window = info.schedule_to_close_timeout
    if not isinstance(window, timedelta) or not window:
        return True
    backoff = policy.initial_interval.total_seconds() * (
        policy.backoff_coefficient ** (info.attempt - 1)
    )
    if policy.maximum_interval is not None:
        backoff = min(backoff, policy.maximum_interval.total_seconds())
    read_and_write = CALL_RESULT_READ_BUDGET_SECONDS + CALL_RESULT_WRITE_MARGIN_SECONDS
    next_attempt_ends = _utc_now() + timedelta(seconds=backoff + read_and_write)
    return next_attempt_ends <= info.scheduled_time + window


def _can_replace_livekit_breakdown(usage: dict, existing: dict) -> bool:
    """A retry can add measurements, but must not drop a previously priced quantity."""
    measured = False
    for stage, quantities in (
        ("stt", {"duration"}),
        ("llm", {"prompt_tokens", "completion_tokens"}),
        ("tts", {"characters"}),
    ):
        previous = existing.get(stage, {})
        current = usage.get(stage, {})
        if not previous and not current:
            continue
        observed = quantities.intersection(current)
        if not observed or not quantities.intersection(previous).issubset(observed):
            return False
        measured = True
    return measured


@activity.defn(name="fetch_and_persist_call_result")
async def fetch_and_persist_call_result(
    input: FetchAndPersistCallResultInput,
) -> FetchAndPersistCallResultOutput:
    """
    Fetch call data from provider and persist all results to database.

    Delegates provider-specific logic to engine methods via VoiceServiceManager:
    - fetch_and_store_call_data: Fetches/stores provider data + transcripts
    - extract_and_persist_recordings: Extracts recordings and persists to S3
    - extract_costs: Extracts cost breakdown from provider data

    Generic orchestration (provider-agnostic):
    - Perspective swap on ended_reason for inbound tests
    - Recording URL + cost fields on CallExecution
    - CreateCallExecution status update
    - TestExecution completion check

    Timeout: 5 minutes (with background heartbeats via Heartbeater)
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    # Eval-only reruns never own the underlying voice call or LiveKit room; a
    # cancelled eval-only child must not delete rooms or overwrite call rows.
    try:
        info: object = activity.info()
    except RuntimeError:
        info = None
    raw_workflow_id: object = getattr(info, "workflow_id", None)
    if isinstance(raw_workflow_id, str) and raw_workflow_id:
        from simulate.services.call_rerun import extract_eval_only_child_rerun_id

        if extract_eval_only_child_rerun_id(raw_workflow_id) is not None:
            activity.logger.info(
                "Skipping fetch_and_persist_call_result for eval-only child %s",
                input.call_id,
            )
            return FetchAndPersistCallResultOutput(success=True, result_id_checked=True)

    from tfc.temporal.common.heartbeat import Heartbeater

    try:
        activity.logger.info(
            f"Fetching and persisting call result: call_id={input.call_id}, "
            f"status={input.status}, provider_call_id={input.provider_call_id}, "
            f"call_type={input.call_type}, provider={input.provider}"
        )

        from ee.voice.services.voice_service_manager import VoiceServiceManager
        from ee.voice.temporal.activities.customer_credentials import (
            read_customer_credentials,
        )
        from simulate.models.run_test import CreateCallExecution
        from tracer.models.observability_provider import ProviderChoices

        async with Heartbeater(factor=4) as heartbeater:
            heartbeater.details = (f"starting fetch_and_persist for {input.call_id}",)

            # Initialize provider-aware voice manager.
            provider_enum = ProviderChoices(input.provider)
            is_outbound = input.call_type == CallType.OUTBOUND.value
            is_web_bridge = bool(
                input.provider_data and input.provider_data.get("bridge_type")
            )
            # SIP outbound: the customer's own account holds the call data, so
            # fetch from their provider engine (selected from the registry by
            # client_provider) with their API key (from provider_config, or
            # else read by call id when there is a provider call to fetch).
            # Inbound / web bridge / LiveKit keep the system engine —
            # transcripts and recordings live on our server. Every engine
            # exposes the same fetch/recordings/costs methods the steps below
            # call, so the rest of the activity is provider-agnostic.
            use_customer_account = is_outbound and not is_web_bridge

            if use_customer_account:
                api_key = (
                    input.provider_config.get("api_key")
                    if input.provider_config
                    else None
                )
                if not api_key and input.provider_call_id:
                    credentials = await read_customer_credentials(input.call_id)
                    api_key = credentials.api_key
                voice_manager = VoiceServiceManager(
                    api_key=api_key or "",
                    system_voice_provider=ProviderChoices(input.client_provider),
                )
            else:
                voice_manager = VoiceServiceManager(system_voice_provider=provider_enum)

            # ----------------------------------------------------------
            # Step 1: Fetch + store call data and transcripts (engine)
            # ----------------------------------------------------------
            heartbeater.details = (
                f"fetching and storing call data for {input.call_id}",
            )

            from ee.voice.services.bland_service import BlandService
            from ee.voice.services.livekit.service import LivekitService
            from ee.voice.services.result_verification import (
                provider_payload_matches_call_id,
            )
            from ee.voice.services.retell_service import RetellService
            from ee.voice.services.vapi_service import (
                VapiService,
                write_deadline_reached,
            )

            # Every voice engine verifies its stored result against the
            # initiated provider_call_id before recordings, costs or metrics
            # are derived from it.
            vapi_engine = (
                voice_manager.engine
                if isinstance(voice_manager.engine, VapiService)
                else None
            )
            bland_engine = (
                voice_manager.engine
                if isinstance(voice_manager.engine, BlandService)
                else None
            )
            retell_engine = (
                voice_manager.engine
                if isinstance(voice_manager.engine, RetellService)
                else None
            )
            livekit_engine = (
                voice_manager.engine
                if isinstance(voice_manager.engine, LivekitService)
                else None
            )
            known_engine = (
                vapi_engine or bland_engine or retell_engine or livekit_engine
            )
            write_deadline = (
                _activity_write_deadline() if vapi_engine is not None else None
            )
            verified_provider_call_id: str | None = None
            cleanup_fallback = False
            if (
                vapi_engine is not None
                and not input.provider_call_id
                and not input.allow_missing_provider_data
            ):
                raise VapiPermanentCallDataFetchError("VAPI call data unavailable.")

            async def store_call_data(
                provider_call_id: str,
                deadline: datetime | None = None,
                *,
                require_verified: bool = False,
            ) -> tuple[int, bool, bool]:
                if vapi_engine is not None:
                    return await vapi_engine.fetch_and_store_call_data(
                        call_execution_id=input.call_id,
                        provider_call_id=provider_call_id,
                        status=input.status,
                        duration_seconds=input.duration_seconds,
                        end_reason=input.end_reason,
                        provider_data=input.provider_data,
                        cleanup=input.allow_missing_provider_data,
                        write_deadline=deadline,
                    )
                if bland_engine is not None:
                    return await bland_engine.fetch_and_store_call_data(
                        call_execution_id=input.call_id,
                        provider_call_id=provider_call_id,
                        status=input.status,
                        duration_seconds=input.duration_seconds,
                        end_reason=input.end_reason,
                        provider_data=input.provider_data,
                        require_verified=require_verified,
                    )
                if retell_engine is not None:
                    return await retell_engine.fetch_and_store_call_data(
                        call_execution_id=input.call_id,
                        provider_call_id=provider_call_id,
                        status=input.status,
                        duration_seconds=input.duration_seconds,
                        end_reason=input.end_reason,
                        provider_data=input.provider_data,
                        require_verified=require_verified,
                    )
                return await voice_manager.fetch_and_store_call_data(
                    call_execution_id=input.call_id,
                    provider_call_id=provider_call_id,
                    status=input.status,
                    duration_seconds=input.duration_seconds,
                    end_reason=input.end_reason,
                    provider_data=input.provider_data,
                )

            try:
                stored = await store_call_data(
                    input.provider_call_id,
                    write_deadline,
                    require_verified=not input.allow_missing_provider_data,
                )
                if vapi_engine is not None and input.provider_call_id:
                    # This attempt read the initiated call by its id and stored it.
                    verified_provider_call_id = input.provider_call_id
            except CallDataFetchError as exc:
                if not input.allow_missing_provider_data:
                    raise
                if (
                    vapi_engine is not None
                    and not isinstance(exc, PermanentCallDataFetchError)
                    and _cleanup_attempts_remain()
                ):
                    # A later attempt can still read the call.
                    raise
                # Failed/cancelled call cleanup must still persist its terminal status.
                cleanup_fallback = True
                stored = await store_call_data("", require_verified=False)
            message_count, has_agent_message, has_customer_message = stored

            activity.logger.info(
                f"Stored call data for {input.call_id}: "
                f"{message_count} messages, agent={has_agent_message}, "
                f"customer={has_customer_message}"
            )

            activity.heartbeat(f"call data stored for {input.call_id}")

            # ----------------------------------------------------------
            # Step 2: Perspective swap on ended_reason (VAPI inbound only).
            # LiveKit end reasons are already normalised at source by the
            # agent worker. VAPI outbound comes from the tested agent's
            # own account, so its raw labels already match the platform
            # perspective. Kept as a plain string swap so writes stay
            # byte-identical to what production has been persisting.
            # ----------------------------------------------------------
            is_outbound = input.call_type == CallType.OUTBOUND
            call = await CallExecution.objects.select_related("test_execution").aget(
                id=input.call_id
            )
            update_fields: list[str] = []

            if call.ended_reason:
                provider_enum = ProviderChoices(input.provider)
                if provider_enum == ProviderChoices.VAPI and not is_outbound:
                    swapped = (
                        call.ended_reason.replace("assistant", "\x00")
                        .replace("customer", "assistant")
                        .replace("\x00", "customer")
                    )
                    if swapped != call.ended_reason:
                        call.ended_reason = swapped
                        update_fields.append("ended_reason")
            # For outbound calls, customer_call_id = provider call ID
            if is_outbound:
                call.customer_call_id = input.provider_call_id
                update_fields.append("customer_call_id")

            # For non-Vapi engines, confirm the stored payload belongs to the
            # initiated provider_call_id before deriving recordings or costs.
            if (
                verified_provider_call_id is None
                and not cleanup_fallback
                and input.provider_call_id
            ):
                stored_provider_data = call.provider_call_data or {}
                if bland_engine is not None and provider_payload_matches_call_id(
                    ProviderChoices.BLAND.value,
                    stored_provider_data.get(ProviderChoices.BLAND.value),
                    input.provider_call_id,
                ):
                    verified_provider_call_id = input.provider_call_id
                elif retell_engine is not None and provider_payload_matches_call_id(
                    ProviderChoices.RETELL.value,
                    stored_provider_data.get(ProviderChoices.RETELL.value),
                    input.provider_call_id,
                ):
                    verified_provider_call_id = input.provider_call_id
                elif livekit_engine is not None and provider_payload_matches_call_id(
                    ProviderChoices.LIVEKIT.value,
                    stored_provider_data.get(ProviderChoices.LIVEKIT.value),
                    input.provider_call_id,
                ):
                    verified_provider_call_id = input.provider_call_id

            # ----------------------------------------------------------
            # Step 3: Extract and persist recordings (engine)
            # ----------------------------------------------------------
            heartbeater.details = (f"extracting recordings for {input.call_id}",)

            # Recordings come only from the initiated call's stored payload;
            # without that call id there is nothing to copy.
            expected_id = input.provider_call_id or ""
            if known_engine is None:
                recording_urls = await voice_manager.extract_and_persist_recordings(
                    input.call_id
                )
            elif expected_id:
                recording_urls = await known_engine.extract_and_persist_recordings(
                    input.call_id,
                    expected_provider_call_id=expected_id,
                )
            else:
                recording_urls = RecordingUrls()

            recording_error = getattr(recording_urls, "error", None)
            if not isinstance(recording_error, dict):
                recording_error = None
            if recording_error:
                # Not raised: the transcript, costs and status below still
                # persist, and a retry cannot install a missing ffmpeg.
                activity.logger.warning(
                    f"Recordings incomplete for call_id={input.call_id}: "
                    f"code={recording_error.get('code')}, "
                    f"tracks={recording_error.get('tracks')}: "
                    f"{recording_error.get('message')}"
                )

            pending_provider_merges: list[tuple[str, dict[str, object]]] = []
            if getattr(recording_urls, "recording_fields_persisted", False) is True:
                # Use the engine's fresh snapshot for costs, not for a second
                # recording write after another egress may have arrived.
                if recording_urls.provider_call_data is not None:
                    call.provider_call_data = recording_urls.provider_call_data
            else:
                if recording_urls.recording_url:
                    call.recording_url = recording_urls.recording_url
                    update_fields.append("recording_url")
                if recording_urls.stereo_recording_url:
                    call.stereo_recording_url = recording_urls.stereo_recording_url
                    update_fields.append("stereo_recording_url")
                if recording_urls.recording_url or recording_urls.stereo_recording_url:
                    call.recording_available = True
                    update_fields.append("recording_available")

                # Store provider payload updates with the other CallExecution fields.
                rec = {}
                if recording_urls.customer_recording_url:
                    rec["customer"] = recording_urls.customer_recording_url
                if recording_urls.assistant_recording_url:
                    rec["assistant"] = recording_urls.assistant_recording_url
                if recording_urls.stereo_recording_url:
                    rec["stereo"] = recording_urls.stereo_recording_url
                if recording_urls.recording_url:
                    rec["combined"] = recording_urls.recording_url
                if recording_urls.provider_call_data is not None:
                    for pkey, pval in recording_urls.provider_call_data.items():
                        if isinstance(pval, dict):
                            pending_provider_merges.append((pkey, dict(pval)))
                elif rec:
                    # Store under the account that actually holds the call data. For
                    # SIP outbound that is the customer's provider key (already
                    # written by fetch_and_store — "bland" for Bland); using the
                    # system provider here would create a stray "vapi" key that flips
                    # the drawer's provider chip depending on whether the rehost
                    # succeeded.
                    recording_provider = (
                        input.client_provider
                        if use_customer_account
                        else input.provider
                    )
                    pending_provider_merges.append(
                        (recording_provider, {"recording": rec})
                    )

            activity.heartbeat(f"recordings persisted for {input.call_id}")

            # ----------------------------------------------------------
            # Step 4: Extract and store costs (engine)
            # ----------------------------------------------------------
            heartbeater.details = (f"extracting costs for {input.call_id}",)

            # Costs come only from the initiated call's stored payload.
            costs: CostBreakdown | None
            if known_engine is None:
                costs = await voice_manager.extract_costs(input.call_id)
            elif expected_id:
                costs = await known_engine.extract_verified_costs(
                    input.call_id, expected_id
                )
            else:
                costs = None

            wrote_cost_columns = False
            if costs is not None and costs.total is not None:
                call.cost_cents = int(round(costs.total * 100))
                update_fields.append("cost_cents")
                wrote_cost_columns = True
            if costs is not None and costs.stt is not None:
                call.stt_cost_cents = int(round(costs.stt * 100))
                update_fields.append("stt_cost_cents")
                wrote_cost_columns = True
            if costs is not None and costs.llm is not None:
                call.llm_cost_cents = int(round(costs.llm * 100))
                update_fields.append("llm_cost_cents")
                wrote_cost_columns = True
            if costs is not None and costs.tts is not None:
                call.tts_cost_cents = int(round(costs.tts * 100))
                update_fields.append("tts_cost_cents")
                wrote_cost_columns = True
            if costs is not None and costs.transport is not None:
                call.vapi_cost_cents = int(round(costs.transport * 100))
                update_fields.append("vapi_cost_cents")
            if costs is not None and costs.storage is not None:
                call.storage_cost_cents = round(costs.storage * 100, 4)
                update_fields.append("storage_cost_cents")

            # Build customer_cost_breakdown JSON from usage data + computed costs.
            # The serializer reads this field for the API cost_breakdown response.
            if costs is not None and costs.total is not None:
                provider_data = call.provider_call_data or {}
                cost_breakdown = {}

                if costs.usage_snapshot is not None:
                    for category in ("stt", "llm", "tts"):
                        raw_cat = costs.usage_snapshot.get(category)
                        cat_data = raw_cat if isinstance(raw_cat, dict) else {}
                        cost_value = getattr(costs, category, 0.0)
                        if cat_data or cost_value:
                            cost_breakdown[category] = {
                                **cat_data,
                                "cost": float(cost_value),
                            }
                elif "vapi" in provider_data and hasattr(
                    voice_manager.engine, "build_customer_metrics_from_provider_data"
                ):
                    # Per-stage cost breakdown is a VAPI-only capability. Bland
                    # exposes no per-stage cost, so it degrades to total-only.
                    vapi_metrics = (
                        voice_manager.engine.build_customer_metrics_from_provider_data(
                            provider_data["vapi"]
                        )
                    )
                    cost_breakdown = vapi_metrics.cost_breakdown or {}

                if cost_breakdown and (
                    costs.usage_snapshot is None
                    or _can_replace_livekit_breakdown(
                        costs.usage_snapshot, call.customer_cost_breakdown or {}
                    )
                ):
                    call.customer_cost_breakdown = cost_breakdown
                    update_fields.append("customer_cost_breakdown")

                call.customer_cost_cents = int(round(costs.total * 100))
                update_fields.append("customer_cost_cents")

            # ----------------------------------------------------------
            # Step 5: Save updates + generic bookkeeping
            # ----------------------------------------------------------
            if not input.allow_missing_provider_data and write_deadline_reached(
                write_deadline
            ):
                # Too close to the deadline: the workflow may already have
                # failed the call, so this attempt writes nothing further.
                raise VapiCallDataFetchError("VAPI call data unavailable.")
            if pending_provider_merges:
                from simulate.repositories.call_execution import CallExecutionRepository

                for pkey, pval in pending_provider_merges:
                    await CallExecutionRepository.merge_provider_call_data(
                        input.call_id, pkey, pval
                    )
            if update_fields:
                await call.asave(update_fields=update_fields)

            from simulate.services.scoring_status import locked_call_metadata_update
            from simulate.services.voice_billing import (
                clear_system_engine_costs,
                mark_system_engine_costs,
            )

            if costs is not None and wrote_cost_columns and not use_customer_account:

                def _mark_system_engine_costs(meta: dict[str, Any]) -> None:
                    mark_system_engine_costs(
                        meta,
                        stt=costs.stt,
                        llm=costs.llm,
                        tts=costs.tts,
                        total=costs.total,
                    )

                await sync_to_async(locked_call_metadata_update)(
                    input.call_id, _mark_system_engine_costs
                )
            else:
                await sync_to_async(locked_call_metadata_update)(
                    input.call_id, clear_system_engine_costs
                )

            heartbeater.details = (
                f"updating CreateCallExecution status for {input.call_id}",
            )

            # Update CreateCallExecution status to match CallExecution final status
            status_value = (
                input.status.value if hasattr(input.status, "value") else input.status
            )
            create_call_status = CreateCallExecution.CallStatus.COMPLETED
            if status_value in [
                CallExecution.CallStatus.FAILED,
                CallExecution.CallStatus.FAILED.value,
                "FAILED",
                "failed",
            ]:
                create_call_status = CreateCallExecution.CallStatus.FAILED
            elif status_value in [
                CallExecution.CallStatus.CANCELLED,
                CallExecution.CallStatus.CANCELLED.value,
                "CANCELLED",
                "cancelled",
            ]:
                create_call_status = CreateCallExecution.CallStatus.CANCELLED

            await CreateCallExecution.objects.filter(
                call_execution_id=input.call_id
            ).aupdate(status=create_call_status)

            activity.logger.info(
                f"Persisted call result: call_id={input.call_id}, "
                f"CreateCallExecution status={create_call_status}, "
                f"transcript_messages={message_count}"
            )

            heartbeater.details = (
                f"checking test execution status for {input.call_id}",
            )

            # Check if all calls in TestExecution have completed and all failed
            test_execution = call.test_execution
            if test_execution:
                from django.db.models import Count, Q

                terminal_statuses = [
                    CallExecution.CallStatus.COMPLETED,
                    CallExecution.CallStatus.FAILED,
                    CallExecution.CallStatus.CANCELLED,
                ]

                stats = await sync_to_async(
                    lambda: CallExecution.objects.filter(
                        test_execution_id=test_execution.id
                    ).aggregate(
                        total=Count("id"),
                        completed=Count("id", filter=Q(status__in=terminal_statuses)),
                        failed=Count(
                            "id", filter=Q(status=CallExecution.CallStatus.FAILED)
                        ),
                    )
                )()

                total_calls = stats["total"]
                completed_calls = stats["completed"]
                failed_calls = stats["failed"]

                # If all calls are done and all are failed, mark TestExecution as FAILED
                if (
                    total_calls > 0
                    and completed_calls == total_calls
                    and failed_calls == total_calls
                ):
                    await TestExecution.objects.filter(id=test_execution.id).aupdate(
                        status=TestExecution.ExecutionStatus.FAILED
                    )
                    activity.logger.info(
                        f"Marked TestExecution {test_execution.id} as FAILED "
                        f"(all {total_calls} calls failed)"
                    )

        return FetchAndPersistCallResultOutput(
            success=True,
            message_count=message_count,
            has_agent_message=has_agent_message,
            has_customer_message=has_customer_message,
            verified_provider_call_id=verified_provider_call_id,
            result_id_checked=True,
            recording_error=recording_error,
        )

    except CallExecution.DoesNotExist:
        activity.logger.error(f"Call not found: {input.call_id}")
        return FetchAndPersistCallResultOutput(
            success=False,
            error=f"Call not found: {input.call_id}",
        )

    except VapiPermanentCallDataFetchError as exc:
        raise ApplicationError(
            str(exc),
            type=VapiCallDataFetchError.__name__,
            non_retryable=True,
        ) from None

    except PermanentCallDataFetchError as exc:
        raise ApplicationError(
            str(exc),
            type=CallDataFetchError.__name__,
            non_retryable=True,
        ) from None

    except CallDataFetchError:
        # Temporal retries the provider read. Step 1 stores one transcript set
        # per call execution and run, so a retry never adds a second.
        raise

    except Exception as e:
        activity.logger.error(f"Failed to fetch and persist call result: {str(e)}")
        activity.logger.exception(f"Failed to fetch and persist call result: {str(e)}")
        return FetchAndPersistCallResultOutput(
            success=False,
            error=str(e),
        )


@activity.defn(name="deduct_call_cost")
async def deduct_call_cost(input: DeductCostInput) -> None:
    """
    Emit the voice_call usage event for a finished voice call.

    Chat (text) calls are billed by the chat executor
    (simulate.services.test_executor.emit_text_call_usage) under
    text_call_usage_event_id, so this activity never bills them.

    Replaces the old wallet-deduction model with postpaid usage tracking.
    Emits to the Redis usage stream, consumed by UsageConsumerWorkflow.

    Timeout: 1 minute
    Queue: tasks_l
    """
    from uuid import NAMESPACE_URL, uuid5

    from simulate.services.voice_billing import billable_voice_sim_minutes

    close_old_connections()

    try:
        activity.logger.info(
            f"Processing call usage: call_id={input.call_id}, org_id={input.org_id}"
        )

        call = await CallExecution.objects.select_related(
            "test_execution__run_test__organization",
            "test_execution__run_test__workspace",
        ).aget(id=input.call_id)

        if call.simulation_call_type != CallExecution.SimulationCallType.VOICE:
            activity.logger.info(
                f"Call {input.call_id} is not a voice call, skipping usage emit"
            )
            return

        if not call.duration_seconds:
            activity.logger.warning(
                f"No duration for call {input.call_id}, skipping usage emit"
            )
            return

        # Emit usage event for the new billing pipeline
        try:
            from ee.usage.schemas.event_types import BillingEventType
            from ee.usage.schemas.events import UsageEvent
            from ee.usage.services.emitter import emit
        except ImportError:
            return

        from simulate.services.voice_billing import (
            billable_voice_sim_seconds,
            emit_native_voice_model_usage,
            native_voice_model_usage_event_id,
        )

        org_id = str(call.test_execution.run_test.organization_id)
        workspace_id = getattr(call.test_execution.run_test, "workspace_id", None)

        # One event per call execution and workflow run: activity retries share
        # it, and a rerun that reuses the row gets its own.
        run_id = activity.info().workflow_run_id
        event_id = str(uuid5(NAMESPACE_URL, f"simulate:call-usage:{call.id}:{run_id}"))
        model_event_id = str(
            uuid5(NAMESPACE_URL, f"simulate:call-model-usage:{call.id}:{run_id}")
        )
        billable_secs = billable_voice_sim_seconds(call.duration_seconds)
        billable_mins = billable_voice_sim_minutes(call.duration_seconds)
        if billable_secs <= 0 or billable_mins <= 0:
            return
        from asgiref.sync import sync_to_async

        from simulate.services.test_executor import (
            claim_voice_call_charge,
            voice_call_usage_event_id,
        )

        voice_event_id = event_id
        if call.started_at is not None:
            voice_event_id = voice_call_usage_event_id(call)
            model_event_id = native_voice_model_usage_event_id(call)
            if activity.info().attempt <= 1:
                claimed = await sync_to_async(claim_voice_call_charge)(call)
                if not claimed:
                    activity.logger.info(
                        f"Voice call {input.call_id} already charged for this attempt, skipping usage emit"
                    )
                    return
        emitted_amount = float(billable_mins)
        if emit is not None and UsageEvent is not None and BillingEventType is not None:
            emit(
                UsageEvent(
                    event_id=voice_event_id,
                    org_id=org_id,
                    event_type=BillingEventType.VOICE_CALL,
                    amount=emitted_amount,
                    properties={
                        "source": "simulate",
                        "source_id": str(call.id),
                        "workspace_id": str(workspace_id or ""),
                        "duration_seconds": call.duration_seconds,
                        "billable_seconds": float(billable_secs),
                    },
                )
            )
        model_usage_emitted = await sync_to_async(emit_native_voice_model_usage)(
            call,
            org_id=org_id,
            event_id=model_event_id,
        )
        if not model_usage_emitted:
            activity.logger.warning(
                "Native voice model usage not emitted: "
                f"call_id={input.call_id}, org_id={org_id}"
            )

        activity.logger.info(
            "Emitted voice_call usage: "
            f"call_id={input.call_id}, duration={call.duration_seconds}s, "
            f"amount={emitted_amount}"
        )

    except CallExecution.DoesNotExist:
        activity.logger.error(f"Call not found for usage emit: {input.call_id}")
        raise Exception(f"Call not found: {input.call_id}")

    except Exception as e:
        activity.logger.error(f"Failed to emit call usage: {str(e)}")
        activity.logger.exception(f"Failed to emit call usage: {str(e)}")
        raise


@activity.defn(name="calculate_conversation_metrics")
async def calculate_conversation_metrics(
    input: CalculateConversationMetricsInput,
) -> None:
    """
    Calculate conversation metrics for both inbound and outbound calls.

    Uses engine's get_normalized_transcript_data() to fetch provider-agnostic
    transcript data, then ConversationMetricsCalculator.calculate_metrics_from_normalized()
    to compute metrics. The is_outbound flag controls role normalization.

    Timeout: 2 minutes
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        call_type = "outbound" if input.is_outbound else "inbound"
        activity.logger.info(
            f"Calculating conversation metrics for call_id={input.call_id}, "
            f"is_outbound={input.is_outbound}, provider={input.provider}"
        )

        from ee.voice.services.conversation_metrics import ConversationMetricsCalculator
        from ee.voice.services.voice_service_manager import VoiceServiceManager
        from tracer.models.observability_provider import ProviderChoices

        # Initialize a provider-aware voice manager. When the customer's own
        # account holds the call data (SIP outbound), transcript reads must
        # dispatch to the customer's engine; otherwise the system provider owns
        # the data. The workflow sets client_provider only in that first case.
        engine_provider = (
            ProviderChoices(input.client_provider)
            if input.client_provider
            else ProviderChoices(input.provider)
        )
        voice_manager = VoiceServiceManager(system_voice_provider=engine_provider)

        verified_provider_call_data: dict[str, object] | None = None
        if input.expected_provider_call_id is not None:
            from ee.voice.services.bland_service import BlandService
            from ee.voice.services.livekit.service import LivekitService
            from ee.voice.services.result_verification import (
                provider_payload_matches_call_id,
            )
            from ee.voice.services.retell_service import RetellService
            from ee.voice.services.vapi_service import VapiService

            # Only the initiated call's stored payload feeds the metrics, and
            # that one snapshot serves transcript, tokens and provider latency.
            stored = await CallExecution.objects.aget(id=input.call_id)
            stored_data = stored.provider_call_data or {}
            if isinstance(voice_manager.engine, VapiService):
                vapi_payload = stored_data.get(ProviderChoices.VAPI.value)
                if not isinstance(
                    vapi_payload, dict
                ) or not provider_payload_matches_call_id(
                    ProviderChoices.VAPI.value,
                    vapi_payload,
                    input.expected_provider_call_id,
                ):
                    activity.logger.warning(
                        "Skipping metrics: stored result is not the initiated call %s",
                        input.call_id,
                    )
                    return
                verified_provider_call_data = {ProviderChoices.VAPI.value: vapi_payload}
                normalized_data = VapiService.normalize_transcript_data(vapi_payload)
            elif isinstance(voice_manager.engine, BlandService):
                bland_payload = stored_data.get(ProviderChoices.BLAND.value)
                if not isinstance(
                    bland_payload, dict
                ) or not provider_payload_matches_call_id(
                    ProviderChoices.BLAND.value,
                    bland_payload,
                    input.expected_provider_call_id,
                ):
                    activity.logger.warning(
                        "Skipping metrics: stored result is not the initiated call %s",
                        input.call_id,
                    )
                    return
                verified_provider_call_data = {
                    ProviderChoices.BLAND.value: bland_payload
                }
                normalized_data = BlandService.normalize_transcript_data(bland_payload)
            elif isinstance(voice_manager.engine, RetellService):
                retell_payload = stored_data.get(ProviderChoices.RETELL.value)
                if not isinstance(
                    retell_payload, dict
                ) or not provider_payload_matches_call_id(
                    ProviderChoices.RETELL.value,
                    retell_payload,
                    input.expected_provider_call_id,
                ):
                    activity.logger.warning(
                        "Skipping metrics: stored result is not the initiated call %s",
                        input.call_id,
                    )
                    return
                verified_provider_call_data = {
                    ProviderChoices.RETELL.value: retell_payload
                }
                normalized_data = RetellService.normalize_transcript_data(
                    retell_payload
                )
            elif isinstance(voice_manager.engine, LivekitService):
                lk_payload = stored_data.get(ProviderChoices.LIVEKIT.value)
                if not isinstance(
                    lk_payload, dict
                ) or not provider_payload_matches_call_id(
                    ProviderChoices.LIVEKIT.value,
                    lk_payload,
                    input.expected_provider_call_id,
                ):
                    activity.logger.warning(
                        "Skipping metrics: stored result is not the initiated call %s",
                        input.call_id,
                    )
                    return
                verified_provider_call_data = {
                    ProviderChoices.LIVEKIT.value: lk_payload
                }
                normalized_data = await voice_manager.get_normalized_transcript_data(
                    input.call_id
                )
            else:
                activity.logger.warning(
                    "Skipping metrics: stored result is not the initiated call %s",
                    input.call_id,
                )
                return
        else:
            # Fetch provider-agnostic transcript + usage data via engine
            normalized_data = await voice_manager.get_normalized_transcript_data(
                input.call_id
            )

        if not normalized_data.messages:
            activity.logger.warning(
                f"No transcript data available for {call_type} call {input.call_id}, "
                "skipping metrics calculation"
            )
            return

        # Calculate metrics using provider-agnostic calculator
        calculator = ConversationMetricsCalculator(
            voice_service_provider=engine_provider
        )
        metrics = calculator.calculate_metrics_from_normalized(
            normalized_data, input.is_outbound
        )

        # Extract token counts from normalized transcript data
        token_usage = normalized_data.token_usage
        llm_usage = token_usage.get("llm", {})
        prompt_tokens = llm_usage.get("prompt_tokens", 0)
        completion_tokens = llm_usage.get("completion_tokens", 0)
        total_tokens = prompt_tokens + completion_tokens

        # Build detailed_data with token information for frontend
        detailed_data = metrics.detailed_data or {}
        detailed_data["total_tokens"] = total_tokens
        detailed_data["input_tokens"] = prompt_tokens
        detailed_data["output_tokens"] = completion_tokens

        # Convert ConversationMetrics dataclass to dict for storage
        metrics_dict = {
            "avg_agent_latency_ms": metrics.avg_agent_latency_ms,
            "user_interruption_count": metrics.user_interruption_count,
            "user_interruption_rate": metrics.user_interruption_rate,
            "ai_interruption_count": metrics.ai_interruption_count,
            "ai_interruption_rate": metrics.ai_interruption_rate,
            "user_wpm": metrics.user_wpm,
            "bot_wpm": metrics.bot_wpm,
            "talk_ratio": metrics.talk_ratio,
            "avg_stop_time_after_interruption_ms": metrics.avg_stop_time_after_interruption_ms,
            "detailed_data": detailed_data,
        }

        # Fetch call and store metrics
        call = await CallExecution.objects.aget(id=input.call_id)

        # Merge provider-native pipeline latency metrics (endpointing,
        # transcriber, model, voice, turn) so the frontend System Metrics
        # panel is populated.
        provider_call_data = (
            verified_provider_call_data
            if verified_provider_call_data is not None
            else call.provider_call_data or {}
        )

        # VAPI: extract from performanceMetrics in provider data. Guard on the
        # engine capability — a Bland-outbound manager's engine has no
        # build_customer_metrics_from_provider_data (and no "vapi" key anyway).
        vapi_data = provider_call_data.get("vapi")
        if vapi_data and hasattr(
            voice_manager.engine, "build_customer_metrics_from_provider_data"
        ):
            vapi_metrics = (
                voice_manager.engine.build_customer_metrics_from_provider_data(
                    vapi_data
                )
            )
            if vapi_metrics.system_metrics:
                metrics_dict.update(vapi_metrics.system_metrics)

        # LiveKit: adjust avg_agent_latency_ms for bridge overhead.
        # The raw latency includes our simulator's STT pipeline delay
        # (endpointing + transcription). Subtract it so the metric
        # reflects the customer agent's actual response time.
        sim_metrics = _extract_livekit_simulator_metrics(provider_call_data)
        if sim_metrics:
            raw_latency = metrics_dict.get("avg_agent_latency_ms")
            if isinstance(raw_latency, int | float) and not isinstance(
                raw_latency, bool
            ):
                bridge_overhead_ms = _livekit_bridge_overhead_ms(sim_metrics)
                adjusted = int(raw_latency - bridge_overhead_ms)
                if adjusted > 0:
                    metrics_dict["avg_agent_latency_ms"] = adjusted

        # Store metrics in customer_latency_metrics JSON field.
        # Keep the same nested payload shape used by test_executor/xl paths:
        # {"systemMetrics": {...}, "turnLatencies": [...]}
        call.customer_latency_metrics = {
            "systemMetrics": metrics_dict,
            "turnLatencies": [],
        }

        # Also store in individual model fields (for frontend compatibility)
        # Use metrics_dict value which may have been adjusted for bridge overhead
        call.avg_agent_latency_ms = metrics_dict.get("avg_agent_latency_ms")
        call.user_interruption_count = metrics.user_interruption_count
        call.user_interruption_rate = metrics.user_interruption_rate
        call.user_wpm = metrics.user_wpm
        call.bot_wpm = metrics.bot_wpm
        call.talk_ratio = metrics.talk_ratio
        call.ai_interruption_count = metrics.ai_interruption_count
        call.ai_interruption_rate = metrics.ai_interruption_rate
        call.avg_stop_time_after_interruption_ms = (
            metrics.avg_stop_time_after_interruption_ms
        )
        call.conversation_metrics_data = detailed_data

        await call.asave(
            update_fields=[
                "customer_latency_metrics",
                "avg_agent_latency_ms",
                "user_interruption_count",
                "user_interruption_rate",
                "user_wpm",
                "bot_wpm",
                "talk_ratio",
                "ai_interruption_count",
                "ai_interruption_rate",
                "avg_stop_time_after_interruption_ms",
                "conversation_metrics_data",
            ]
        )

        activity.logger.info(
            f"Calculated and stored {call_type} metrics for call_id={input.call_id}: "
            f"latency={metrics.avg_agent_latency_ms}ms, "
            f"interruptions={metrics.user_interruption_count}/{metrics.ai_interruption_count}"
        )

    except CallExecution.DoesNotExist:
        activity.logger.error(
            f"Call not found for conversation metrics: {input.call_id}"
        )
        activity.logger.exception(f"Call not found: {input.call_id}")
        raise Exception(f"Call not found: {input.call_id}")

    except Exception as e:
        activity.logger.error(f"Failed to calculate conversation metrics: {str(e)}")
        activity.logger.exception(f"Failed to calculate conversation metrics: {str(e)}")
        raise


def _extract_livekit_simulator_metrics(
    provider_call_data: object,
) -> dict[str, object] | None:
    """Read LiveKit simulator_metrics from provider_call_data.livekit.simulator_metrics
    (the path written by the agent worker), falling back to legacy usage.simulator_metrics."""
    if not isinstance(provider_call_data, dict):
        return None
    raw_livekit = provider_call_data.get("livekit")
    if not isinstance(raw_livekit, dict):
        return None
    top_level = raw_livekit.get("simulator_metrics")
    if isinstance(top_level, dict):
        return top_level
    raw_usage = raw_livekit.get("usage")
    if isinstance(raw_usage, dict):
        nested = raw_usage.get("simulator_metrics")
        if isinstance(nested, dict):
            return nested
    return None


def _livekit_bridge_overhead_ms(sim_metrics: dict[str, object]) -> float:
    endpointing = sim_metrics.get("endpointing", 0)
    transcriber = sim_metrics.get("transcriber", 0)
    ep_val = (
        max(0.0, float(endpointing))
        if isinstance(endpointing, int | float) and not isinstance(endpointing, bool)
        else 0.0
    )
    tr_val = (
        max(0.0, float(transcriber))
        if isinstance(transcriber, int | float) and not isinstance(transcriber, bool)
        else 0.0
    )
    return ep_val + tr_val
