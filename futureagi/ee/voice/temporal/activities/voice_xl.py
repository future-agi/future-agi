"""
Voice-specific XL queue activities (tasks_xl).

Extracted from simulate.temporal.activities.xl — contains voice provider
interactions and voice CSAT evaluation. These are resource-intensive
operations that run on the tasks_xl queue with long timeouts.
"""

import asyncio

import structlog
from asgiref.sync import sync_to_async
from django.db import close_old_connections
from temporalio import activity

from simulate.models.test_execution import CallExecution
from simulate.services.customer_call_claim import (
    DUPLICATE_CUSTOMER_CALL_ID_ERROR,
    claimed_customer_call_ids,
    is_customer_call_id_claimed,
    persist_claimed_customer_call,
)
from simulate.temporal.types.activities import (
    CalculateVoiceCSATInput,
    CalculateVoiceCSATOutput,
    FetchClientCallInput,
    FetchClientCallOutput,
)
from simulate.utils.ended_reason import EndedReasonSource, set_ended_reason

logger = structlog.get_logger(__name__)

_GENERIC_HANGUP_REASONS = frozenset({"assistant-ended-call", "customer-ended-call"})


def _should_override_ended_reason(
    existing: str | None, client_reason: str | None
) -> bool:
    """Return True when the client provider's end reason should replace ``existing``.

    On inbound simulations, the simulator's Vapi leg only sees a generic remote
    hangup (``customer-ended-call``, perspective-swapped to
    ``assistant-ended-call``) when the tested agent ends due to a specific
    provider reason such as ``exceeded-max-duration``. Prefer the client's
    specific reason over a generic hangup without overwriting an already
    specific reason.
    """
    client_clean = (client_reason or "").strip().lower()
    if not client_clean:
        return False
    existing_clean = (existing or "").strip().lower()
    if not existing_clean:
        return True
    return (
        existing_clean in _GENERIC_HANGUP_REASONS
        and client_clean not in _GENERIC_HANGUP_REASONS
    )


def _apply_client_ended_reason(
    locked_call: CallExecution,
    client_reason: str | None,
    update_fields: list[str],
    *,
    allow_fill_empty: bool = True,
) -> bool:
    """Apply ``client_reason`` to ``locked_call`` through ``set_ended_reason`` when it
    should supersede the stored end reason.

    When ``allow_fill_empty`` is False (a time-window-matched customer leg on the
    verified path), an empty primary ``ended_reason`` stays empty, while a generic
    hangup (``assistant-ended-call`` / ``customer-ended-call``) is still superseded
    by a specific provider reason such as ``exceeded-max-duration``.
    """
    if not allow_fill_empty and not (locked_call.ended_reason or "").strip():
        return False
    if not _should_override_ended_reason(locked_call.ended_reason, client_reason):
        return False
    for field in set_ended_reason(
        locked_call, client_reason, EndedReasonSource.PROVIDER
    ):
        if field not in update_fields:
            update_fields.append(field)
    return True


@activity.defn(name="fetch_client_call_data")
async def fetch_client_call_data(input: FetchClientCallInput) -> FetchClientCallOutput:
    """
    Fetch and persist client's call data from their provider account.

    For calls where the client is using their own provider account,
    we need to fetch their call data to get their side of the conversation,
    performance metrics, and cost breakdown.

    This activity both fetches AND persists the data directly to avoid
    passing large payloads through Temporal (2MB limit).

    Timeout: 10 minutes (with heartbeats every 30 seconds)
    Queue: tasks_xl
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    from tracer.models.observability_provider import ProviderChoices

    try:
        activity.logger.info(
            f"Fetching client call data for call_id={input.call_id}, "
            f"client_provider={input.client_provider}"
        )

        # livekit_bridge calls are handled entirely on our side; there is no
        # external provider account to query, so return an empty result and
        # let the workflow continue with simulator-side transcript for CSAT.
        if input.client_provider == "livekit_bridge":
            activity.logger.info(
                f"Skipping client call data fetch for livekit_bridge provider "
                f"(call_id={input.call_id})"
            )
            return FetchClientCallOutput(
                success=True,
            )

        # Bland's and Retell's transcript/recording/cost are already fetched and
        # persisted by the main fetch_and_persist path via their engines, so
        # there is nothing extra to pull here. Neither exposes client-side
        # latency metrics through this path, and both engines'
        # get_customer_metrics/find_client_call raise by design — so this skip
        # is correctness-required, not just an optimization: removing it would
        # fail closed on the enrichment call.
        if input.client_provider in {
            ProviderChoices.BLAND.value,
            ProviderChoices.RETELL.value,
        }:
            activity.logger.info(
                f"Skipping client call data fetch for {input.client_provider} "
                f"provider (call_id={input.call_id}); data already persisted."
            )
            return FetchClientCallOutput(
                success=True,
            )

        from ee.voice.semantics import FAGICallData
        from ee.voice.services.voice_service_manager import VoiceServiceManager
        from ee.voice.temporal.activities.customer_credentials import (
            read_customer_credentials,
        )
        from tfc.temporal.common.heartbeat import Heartbeater

        # Use heartbeat context manager to prevent timeout
        async with Heartbeater() as heartbeater:
            heartbeater.details = ("fetching_client_data", input.call_id)

            # The customer's key: the input's value, or else read by call id.
            client_api_key = (
                input.client_api_key
                or (await read_customer_credentials(input.call_id)).api_key
            )

            # Fetch our call data
            call = await CallExecution.objects.aget(id=input.call_id)

            from ee.voice.services.result_verification import (
                extract_provider_payload_call_id,
                provider_payload_matches_call_id,
            )

            # Convert CallExecution to FAGICallData format
            # Read provider-keyed data from call.raw_log
            provider_call_data = getattr(call, "provider_call_data", {}) or {}
            if ProviderChoices.LIVEKIT in provider_call_data:
                provider_key = ProviderChoices.LIVEKIT
            else:
                provider_key = ProviderChoices.VAPI

            if input.expected_provider_call_id and not input.read_initiated_call:
                stored_primary = provider_call_data.get(
                    getattr(provider_key, "value", provider_key)
                )
                if not provider_payload_matches_call_id(
                    getattr(provider_key, "value", provider_key),
                    stored_primary,
                    input.expected_provider_call_id,
                ):
                    return FetchClientCallOutput(
                        success=False,
                        error="Stored provider call ID must match the initiated call.",
                    )

            our_call_data = FAGICallData(
                call_id=str(call.id),
                call_type=input.call_type,
                status=call.status,
                assistant_id=input.system_assistant_id or "",
                system_phone_number=input.system_phone_number or "",
                customer_phone_number=input.customer_phone_number or "",
                system_phone_number_id=input.system_phone_number_id or "",
                transcript_available=call.transcript_available,
                recording_available=call.recording_available,
                recording_url=call.recording_url,
                log_url=None,
                created_at=call.created_at.isoformat() if call.created_at else None,
                updated_at=call.updated_at.isoformat() if call.updated_at else None,
                # Use started_at if available, fallback to created_at for matching
                started_at=(
                    (call.started_at or call.created_at).isoformat()
                    if (call.started_at or call.created_at)
                    else None
                ),
                ended_at=call.ended_at.isoformat() if call.ended_at else None,
                duration_seconds=call.duration_seconds or 0.0,
                cost=call.cost_cents / 100.0 if call.cost_cents else 0.0,
                raw_log=call.provider_call_data or {provider_key: {}},
            )

            # Initialize VoiceServiceManager with client's API key
            voice_manager = VoiceServiceManager(
                api_key=client_api_key,
                system_voice_provider=input.client_provider,
            )

            # Use existing customer_call_id if already set (e.g. outbound calls),
            # otherwise find it by matching with our call data (e.g. inbound calls)
            client_call_id = call.customer_call_id
            if client_call_id:
                activity.logger.info(
                    f"Using existing customer_call_id={client_call_id} for call_id={input.call_id}"
                )
            else:
                from ee.voice.services.types.voice import FindClientCallInput

                client_call_id = await sync_to_async(
                    voice_manager.find_client_call, thread_sensitive=False
                )(
                    FindClientCallInput(
                        customer_api_key=client_api_key,
                        customer_assistant_id=input.client_assistant_id,
                        our_call_data=our_call_data,
                        customer_voice_service_provider=input.client_provider,
                        time_window_seconds=10,
                        claimed_call_ids_lookup=lambda ids: claimed_customer_call_ids(
                            ids, exclude_call_execution_id=call.id
                        ),
                    )
                )

            if not client_call_id:
                activity.logger.warning(
                    f"Could not find matching client call for call_id={input.call_id}"
                )
                return FetchClientCallOutput(
                    success=False,
                    error="Could not find matching client call",
                )

            already_claimed = await sync_to_async(
                is_customer_call_id_claimed, thread_sensitive=False
            )(client_call_id, exclude_call_execution_id=call.id)
            if already_claimed:
                activity.logger.warning(
                    "Refusing duplicate customer_call_id=%s for call_id=%s",
                    client_call_id,
                    input.call_id,
                )
                return FetchClientCallOutput(
                    success=False,
                    error=DUPLICATE_CUSTOMER_CALL_ID_ERROR,
                )

            activity.logger.info(
                f"Found client call ID: {client_call_id} for call_id={input.call_id}"
            )

            heartbeater.details = ("fetching_call_details", input.call_id)

            # Fetch full call data from client's account
            client_call_data = await voice_manager.get_call_async(
                call_id=client_call_id,
                call_data_stored=True,
            )

            # Normalize client's metrics and cost breakdown
            customer_metrics_result = await sync_to_async(
                voice_manager.get_customer_metrics, thread_sensitive=False
            )(client_call_data)

            client_metrics = customer_metrics_result.system_metrics
            client_cost_breakdown = customer_metrics_result.cost_breakdown
            client_total_cost = customer_metrics_result.total_cost

            # Extract client's raw data for persistence (needed for provider_call_data storage)
            client_raw_data = client_call_data.raw_log.get(input.client_provider, {})
            client_provider_key = input.client_provider or ""
            returned_client_id = extract_provider_payload_call_id(
                client_provider_key, client_raw_data
            )
            if returned_client_id is not None and not provider_payload_matches_call_id(
                client_provider_key, client_raw_data, client_call_id
            ):
                activity.logger.warning(
                    "Refusing client call data for mismatched call_id=%s (expected %s)",
                    input.call_id,
                    client_call_id,
                )
                return FetchClientCallOutput(
                    success=False,
                    error="Stored provider call ID must match the requested call.",
                )

            # Extract recording URLs using VSM helper method
            recording_urls = voice_manager.get_recording_urls(client_raw_data)

            activity.logger.info(
                f"Fetched client call data: call_id={client_call_id}, "
                f"cost=${client_total_cost:.4f}"
            )

            # ========================================
            # PERSIST DATA DIRECTLY TO DB
            # ========================================
            heartbeater.details = ("persisting_client_data", input.call_id)

            client_log_url = client_call_data.log_url

            def _apply_client_updates(locked_call: CallExecution) -> list[str]:
                update_fields = [
                    "customer_call_id",
                    "customer_cost_breakdown",
                    "customer_latency_metrics",
                    "provider_call_data",
                ]
                if client_cost_breakdown:
                    locked_call.customer_cost_breakdown = client_cost_breakdown

                if client_metrics:
                    turn_latencies = []
                    if client_call_data.performance_metrics:
                        provider_perf_metrics = (
                            client_call_data.performance_metrics.get(
                                input.client_provider, {}
                            )
                        )
                        if isinstance(provider_perf_metrics, dict):
                            turn_latencies = provider_perf_metrics.get(
                                "turnLatencies", []
                            )

                    locked_call.customer_latency_metrics = {
                        "systemMetrics": client_metrics,
                        "turnLatencies": turn_latencies,
                    }

                if client_raw_data:
                    provider_data = dict(locked_call.provider_call_data or {})
                    existing_recording = provider_data.get(
                        input.client_provider, {}
                    ).get("recording")
                    updated_raw = dict(client_raw_data)
                    if existing_recording:
                        updated_raw["recording"] = existing_recording
                    provider_data[input.client_provider] = updated_raw
                    locked_call.provider_call_data = provider_data

                if client_call_data.analysis_data and not locked_call.analysis_data:
                    client_analysis = client_call_data.analysis_data.get(
                        input.client_provider, {}
                    )
                    if client_analysis:
                        locked_call.analysis_data = client_analysis
                        update_fields.append("analysis_data")

                if client_call_data.summary and not locked_call.call_summary:
                    locked_call.call_summary = client_call_data.summary
                    update_fields.append("call_summary")

                if client_call_data.recording_url and not locked_call.recording_url:
                    locked_call.recording_url = client_call_data.recording_url
                    update_fields.append("recording_url")

                stereo_url = recording_urls.get("stereo")
                if stereo_url and not locked_call.stereo_recording_url:
                    locked_call.stereo_recording_url = stereo_url
                    update_fields.append("stereo_recording_url")

                _apply_client_ended_reason(
                    locked_call,
                    client_call_data.ended_reason,
                    update_fields,
                    allow_fill_empty=True,
                )

                if (
                    client_call_data.recording_available
                    and not locked_call.recording_available
                ):
                    locked_call.recording_available = (
                        client_call_data.recording_available
                    )
                    update_fields.append("recording_available")

                if (
                    client_call_data.transcript_available
                    and not locked_call.transcript_available
                ):
                    locked_call.transcript_available = (
                        client_call_data.transcript_available
                    )
                    update_fields.append("transcript_available")

                if client_log_url and not locked_call.customer_log_url:
                    locked_call.customer_log_url = client_log_url
                    update_fields.append("customer_log_url")

                return update_fields

            saved_call = await sync_to_async(
                persist_claimed_customer_call, thread_sensitive=False
            )(call.id, client_call_id, _apply_client_updates)
            if saved_call is None:
                activity.logger.warning(
                    "Refusing duplicate customer_call_id=%s for call_id=%s",
                    client_call_id,
                    input.call_id,
                )
                return FetchClientCallOutput(
                    success=False,
                    error=DUPLICATE_CUSTOMER_CALL_ID_ERROR,
                )
            call = saved_call

            activity.logger.info(
                f"Persisted client call data for call_id={input.call_id} "
                f"with provider key={input.client_provider}"
            )

            # Extract tool call messages from client's provider data
            from simulate.temporal.activities.xl import _inject_client_tool_calls

            await _inject_client_tool_calls(call, client_raw_data)

            # Ingest client-side call logs
            if client_log_url:
                heartbeater.details = ("ingesting_client_logs", input.call_id)
                try:
                    from simulate.models import CallLogEntry
                    from ee.voice.tasks.call_log_tasks import _ingest_call_logs

                    already_ingested = await CallLogEntry.objects.filter(
                        call_execution=call,
                        source=CallLogEntry.LogSource.CUSTOMER,
                    ).aexists()
                    if not already_ingested:
                        await sync_to_async(_ingest_call_logs, thread_sensitive=False)(
                            str(call.id),
                            client_log_url,
                            source=CallLogEntry.LogSource.CUSTOMER,
                            call_id=client_call_id,
                        )
                except Exception as log_err:  # noqa: BLE001
                    activity.logger.warning(
                        f"Failed to ingest client logs for call_id={input.call_id}: "
                        f"{log_err}"
                    )

            return FetchClientCallOutput(
                success=True,
                client_call_id=client_call_id,
                client_metrics=client_metrics,
                client_cost_breakdown=client_cost_breakdown,
                client_total_cost=client_total_cost,
                client_raw_data=None,
            )

    except CallExecution.DoesNotExist:
        activity.logger.error(f"Call not found: {input.call_id}")
        activity.logger.exception(f"Call not found: {input.call_id}")
        return FetchClientCallOutput(
            success=False,
            error=f"Call not found: {input.call_id}",
        )

    except Exception as e:
        activity.logger.error(f"Failed to fetch client call data: {str(e)}")
        activity.logger.exception(f"Failed to fetch client call data: {str(e)}")
        return FetchClientCallOutput(
            success=False,
            error=str(e),
        )


@activity.defn(name="fetch_verified_client_call_data")
async def fetch_verified_client_call_data(
    input: FetchClientCallInput,
) -> FetchClientCallOutput:
    """
    Fetch and persist the customer's leg of a verified Vapi call result.

    SIP outbound (``read_initiated_call``): the customer leg is the initiated
    call itself, read by its id with the customer's key. Inbound and web
    bridge: the leg is discovered in the customer's account, anchored on the
    stored primary payload, which must be the initiated call; the candidate is
    read by its id. A discovered leg writes only customer-side fields and its
    tool calls; it never fills the primary's recording, analysis, summary,
    ended reason or availability columns.

    A transient read error raises so Temporal retries the attempt. A permanent
    answer returns success=False and writes nothing.

    Timeout: 10 minutes (with heartbeats)
    Queue: tasks_xl
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    from tracer.models.observability_provider import ProviderChoices

    activity.logger.info(
        "Fetching verified client call data for call_id=%s, client_provider=%s",
        input.call_id,
        input.client_provider,
    )

    # livekit_bridge has no external customer account; Bland and Retell results
    # are stored by the main fetch.
    if input.client_provider in {
        "livekit_bridge",
        ProviderChoices.BLAND.value,
        ProviderChoices.RETELL.value,
    }:
        return FetchClientCallOutput(success=True)
    if input.client_provider != ProviderChoices.VAPI.value:
        return FetchClientCallOutput(
            success=False,
            error="Client call enrichment reads Vapi customer accounts only.",
        )
    expected_id = input.expected_provider_call_id
    if not expected_id:
        return FetchClientCallOutput(
            success=False, error="The initiated call id is required."
        )
    from ee.voice.temporal.activities.customer_credentials import (
        read_customer_credentials,
    )

    client_api_key = (
        input.client_api_key or (await read_customer_credentials(input.call_id)).api_key
    )
    if not client_api_key:
        return FetchClientCallOutput(
            success=False,
            error="Client call enrichment requires the customer's API key.",
        )

    from ee.voice.exceptions import VapiApiError, VapiCallDataFetchError
    from ee.voice.semantics import FAGICallData
    from ee.voice.services.types.voice import FindClientCallInput, GetCallInput
    from ee.voice.services.vapi_service import (
        CALL_RESULT_READ_BUDGET_SECONDS,
        VapiService,
        is_permanent_call_read_error,
    )
    from ee.voice.services.voice_engine import CALL_RESULT_READ_ATTEMPTS
    from simulate.semantics import CallExecutionStatus, CallType
    from tfc.temporal.common.heartbeat import Heartbeater

    vapi_key = ProviderChoices.VAPI.value
    try:
        async with Heartbeater() as heartbeater:
            heartbeater.details = ("fetching_client_data", input.call_id)
            from ee.voice.services.result_verification import (
                provider_payload_matches_call_id,
            )

            call = await CallExecution.objects.aget(id=input.call_id)
            stored_map = call.provider_call_data or {}
            stored_vapi = stored_map.get(vapi_key)
            stored_livekit = stored_map.get(ProviderChoices.LIVEKIT.value)
            vapi_primary_matches = provider_payload_matches_call_id(
                vapi_key, stored_vapi, expected_id
            )
            livekit_primary_matches = provider_payload_matches_call_id(
                ProviderChoices.LIVEKIT.value, stored_livekit, expected_id
            )
            customer_service = VapiService(api_key=client_api_key)

            if input.read_initiated_call:
                client_call_id: str | None = expected_id
                customer_leg_only = False
            else:
                if vapi_primary_matches and isinstance(stored_vapi, dict):
                    stored_primary: dict[str, object] = stored_vapi
                    started_at = stored_vapi.get("startedAt")
                    primary_raw_log = {vapi_key: stored_vapi}
                elif livekit_primary_matches and isinstance(stored_livekit, dict):
                    stored_primary = stored_livekit
                    started = call.started_at or call.created_at
                    started_at = started.isoformat() if started else None
                    primary_raw_log = {ProviderChoices.LIVEKIT.value: stored_livekit}
                else:
                    return FetchClientCallOutput(
                        success=False,
                        error="Stored provider call ID must match the initiated call.",
                    )
                if not isinstance(started_at, str) or not started_at:
                    return FetchClientCallOutput(
                        success=False,
                        error="Client call discovery requires the verified start time.",
                    )
                raw_ended_at = stored_primary.get("endedAt")
                our_call_data = FAGICallData(
                    call_id=str(call.id),
                    call_type=CallType(input.call_type),
                    status=CallExecutionStatus(call.status),
                    assistant_id=input.system_assistant_id or "",
                    system_phone_number=input.system_phone_number or "",
                    customer_phone_number=input.customer_phone_number or "",
                    system_phone_number_id=input.system_phone_number_id or "",
                    transcript_available=call.transcript_available,
                    recording_available=call.recording_available,
                    recording_url=call.recording_url,
                    log_url=None,
                    ended_reason=None,
                    summary=None,
                    transcript={},
                    recording={},
                    performance_metrics={},
                    cost_breakdown={},
                    analysis_data={},
                    evaluation_data={},
                    metadata={},
                    created_at=(
                        call.created_at.isoformat() if call.created_at else None
                    ),
                    updated_at=(
                        call.updated_at.isoformat() if call.updated_at else None
                    ),
                    started_at=started_at,
                    ended_at=(
                        call.ended_at.isoformat()
                        if call.ended_at
                        else (raw_ended_at if isinstance(raw_ended_at, str) else None)
                    ),
                    duration_seconds=call.duration_seconds or 0.0,
                    cost=call.cost_cents / 100.0 if call.cost_cents else 0.0,
                    raw_log=primary_raw_log,
                )
                client_call_id = await asyncio.wait_for(
                    sync_to_async(
                        customer_service.find_client_call, thread_sensitive=False
                    )(
                        FindClientCallInput(
                            customer_api_key=client_api_key,
                            customer_assistant_id=input.client_assistant_id or "",
                            our_call_data=our_call_data,
                            customer_voice_service_provider=input.client_provider,
                            time_window_seconds=10,
                            claimed_call_ids_lookup=lambda ids: (
                                claimed_customer_call_ids(
                                    ids, exclude_call_execution_id=call.id
                                )
                            ),
                        )
                    ),
                    timeout=CALL_RESULT_READ_BUDGET_SECONDS,
                )
                customer_leg_only = True

            if not client_call_id:
                return FetchClientCallOutput(
                    success=False, error="Could not find matching client call"
                )

            already_claimed = await sync_to_async(
                is_customer_call_id_claimed, thread_sensitive=False
            )(client_call_id, exclude_call_execution_id=call.id)
            if already_claimed:
                activity.logger.warning(
                    "Refusing duplicate customer_call_id=%s for call_id=%s",
                    client_call_id,
                    input.call_id,
                )
                return FetchClientCallOutput(
                    success=False, error=DUPLICATE_CUSTOMER_CALL_ID_ERROR
                )

            heartbeater.details = ("fetching_call_details", input.call_id)
            unavailable = "Client call data unavailable."
            try:
                client_call_data = await asyncio.wait_for(
                    asyncio.to_thread(
                        customer_service.get_call,
                        GetCallInput(call_id=client_call_id, call_data_stored=True),
                        max_attempts=CALL_RESULT_READ_ATTEMPTS,
                    ),
                    timeout=CALL_RESULT_READ_BUDGET_SECONDS,
                )
            except TimeoutError:
                raise VapiCallDataFetchError(unavailable) from None
            except (
                VapiApiError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as exc:
                if is_permanent_call_read_error(exc):
                    activity.logger.warning(
                        "Client call read refused for call_id=%s: %s",
                        input.call_id,
                        type(exc).__name__,
                    )
                    return FetchClientCallOutput(
                        success=False, error="Client call data was refused."
                    )
                raise VapiCallDataFetchError(unavailable) from None

            customer_metrics_result = await sync_to_async(
                customer_service.get_customer_metrics, thread_sensitive=False
            )(client_call_data)
            client_metrics = customer_metrics_result.system_metrics
            client_cost_breakdown = customer_metrics_result.cost_breakdown
            client_total_cost = customer_metrics_result.total_cost
            client_raw_data = client_call_data.raw_log.get(vapi_key, {})
            recording_urls = customer_service.get_recording_urls(client_raw_data)

            heartbeater.details = ("persisting_client_data", input.call_id)
            client_log_url = client_call_data.log_url

            def _apply_verified_updates(locked_call: CallExecution) -> list[str]:
                update_fields = [
                    "customer_call_id",
                    "customer_cost_breakdown",
                    "customer_latency_metrics",
                    "provider_call_data",
                ]
                if client_cost_breakdown:
                    locked_call.customer_cost_breakdown = client_cost_breakdown
                if client_metrics:
                    turn_latencies = []
                    if client_call_data.performance_metrics:
                        provider_perf_metrics = (
                            client_call_data.performance_metrics.get(vapi_key, {})
                        )
                        if isinstance(provider_perf_metrics, dict):
                            turn_latencies = provider_perf_metrics.get(
                                "turnLatencies", []
                            )
                    locked_call.customer_latency_metrics = {
                        "systemMetrics": client_metrics,
                        "turnLatencies": turn_latencies,
                    }
                if client_raw_data:
                    provider_call_data = dict(locked_call.provider_call_data or {})
                    locked_primary = provider_call_data.get(vapi_key)
                    updated_raw = dict(client_raw_data)
                    # The rehosted recording carries over only from the initiated
                    # call's own payload.
                    if (
                        provider_payload_matches_call_id(
                            vapi_key, locked_primary, expected_id
                        )
                        and isinstance(locked_primary, dict)
                        and locked_primary.get("recording")
                    ):
                        updated_raw["recording"] = locked_primary["recording"]
                    provider_call_data[vapi_key] = updated_raw
                    locked_call.provider_call_data = provider_call_data

                if not customer_leg_only:
                    # The initiated call's own fields, filled only where empty.
                    if client_call_data.analysis_data and not locked_call.analysis_data:
                        client_analysis = client_call_data.analysis_data.get(
                            vapi_key, {}
                        )
                        if client_analysis:
                            locked_call.analysis_data = client_analysis
                            update_fields.append("analysis_data")
                    if client_call_data.summary and not locked_call.call_summary:
                        locked_call.call_summary = client_call_data.summary
                        update_fields.append("call_summary")
                    if client_call_data.recording_url and not locked_call.recording_url:
                        locked_call.recording_url = client_call_data.recording_url
                        update_fields.append("recording_url")
                    stereo_url = recording_urls.get("stereo")
                    if stereo_url and not locked_call.stereo_recording_url:
                        locked_call.stereo_recording_url = stereo_url
                        update_fields.append("stereo_recording_url")
                    if (
                        client_call_data.recording_available
                        and not locked_call.recording_available
                    ):
                        locked_call.recording_available = (
                            client_call_data.recording_available
                        )
                        update_fields.append("recording_available")
                    if (
                        client_call_data.transcript_available
                        and not locked_call.transcript_available
                    ):
                        locked_call.transcript_available = (
                            client_call_data.transcript_available
                        )
                        update_fields.append("transcript_available")

                _apply_client_ended_reason(
                    locked_call,
                    client_call_data.ended_reason,
                    update_fields,
                    allow_fill_empty=not customer_leg_only,
                )

                if client_log_url and not locked_call.customer_log_url:
                    locked_call.customer_log_url = client_log_url
                    update_fields.append("customer_log_url")

                return update_fields

            saved_call = await sync_to_async(
                persist_claimed_customer_call, thread_sensitive=False
            )(call.id, client_call_id, _apply_verified_updates)
            if saved_call is None:
                activity.logger.warning(
                    "Refusing duplicate customer_call_id=%s for call_id=%s",
                    client_call_id,
                    input.call_id,
                )
                return FetchClientCallOutput(
                    success=False, error=DUPLICATE_CUSTOMER_CALL_ID_ERROR
                )
            call = saved_call

            # The customer's tool calls join the transcript for tool evaluation.
            from simulate.temporal.activities.xl import _inject_client_tool_calls

            await _inject_client_tool_calls(call, client_raw_data)

            if client_log_url:
                heartbeater.details = ("ingesting_client_logs", input.call_id)
                await _ingest_customer_logs(call, client_log_url, client_call_id)

            return FetchClientCallOutput(
                success=True,
                client_call_id=client_call_id,
                client_metrics=client_metrics,
                client_cost_breakdown=client_cost_breakdown,
                client_total_cost=client_total_cost,
                client_raw_data=None,
            )

    except CallExecution.DoesNotExist:
        activity.logger.error("Call not found: %s", input.call_id)
        return FetchClientCallOutput(
            success=False,
            error=f"Call not found: {input.call_id}",
        )


async def _ingest_customer_logs(
    call: CallExecution, client_log_url: str, client_call_id: str
) -> None:
    """Ingest the customer's call log once; a failed ingest is logged only."""
    from django.db import DatabaseError

    from ee.voice.tasks.call_log_tasks import _ingest_call_logs
    from simulate.models import CallLogEntry

    try:
        already_ingested = await CallLogEntry.objects.filter(
            call_execution=call,
            source=CallLogEntry.LogSource.CUSTOMER,
        ).aexists()
        if not already_ingested:
            await sync_to_async(_ingest_call_logs, thread_sensitive=False)(
                str(call.id),
                client_log_url,
                source=CallLogEntry.LogSource.CUSTOMER,
                call_id=client_call_id,
            )
    except (DatabaseError, OSError, ValueError, KeyError, TypeError) as log_err:
        activity.logger.warning(
            "Failed to ingest client logs for call_id=%s: %s",
            call.id,
            type(log_err).__name__,
        )


@activity.defn(name="calculate_voice_csat_score")
async def calculate_voice_csat_score(
    input: CalculateVoiceCSATInput,
) -> CalculateVoiceCSATOutput:
    """
    Calculate CSAT score (overall_score) for a voice call.

    Priority order:
    1. AgentEvaluator in agent mode with turing_large (1-10 scale based on
       customer satisfaction). Audio input is auto-detected from the
       recording URL and the model auto-upgrades to turing_large_xl for
       audio support.
    2. Fallback to VAPI's successEvaluation from analysis_data

    Timeout: 10 minutes
    Queue: tasks_xl
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    from tfc.temporal.common.heartbeat import Heartbeater
    from tracer.models.observability_provider import ProviderChoices

    activity.logger.info(f"Calculating CSAT score for call_id={input.call_id}")

    async with Heartbeater() as heartbeater:
        heartbeater.details = ("calculating_csat", input.call_id)

        try:
            call = await CallExecution.objects.aget(id=input.call_id)

            if call.overall_score is not None:
                activity.logger.info(
                    f"CSAT score already set for call {input.call_id}: {call.overall_score}, skipping"
                )
                return CalculateVoiceCSATOutput(
                    success=True,
                    csat_score=call.overall_score,
                    skipped=True,
                )

            csat_score = None

            # Priority 1: Try AgentEvaluator with recording
            if call.recording_url:
                try:
                    from ee.evals.llm.agent_evaluator.evaluator import (
                        AgentEvaluator,
                    )

                    csat_choices = [
                        "1",
                        "2",
                        "3",
                        "4",
                        "5",
                        "6",
                        "7",
                        "8",
                        "9",
                        "10",
                    ]
                    csat_rule_prompt = (
                        "Assess the overall satisfaction expressed by the customer during the interaction. "
                        "Consider explicit statements (e.g., 'thank you, this was helpful', 'this is frustrating') "
                        "as well as implicit behavioral cues such as tone, cooperation, politeness, engagement, "
                        "or dissatisfaction. Assign a single CSAT score from 1 to 10, where 1 indicates very "
                        "dissatisfied and 10 indicates very satisfied. Only use evidence present in the "
                        "interaction; do not infer beyond what is clearly communicated.\n\n"
                        "## Inputs\n\n"
                        "<output>{{output}}</output>"
                    )

                    def run_csat_evaluation():
                        evaluator = AgentEvaluator(
                            rule_prompt=csat_rule_prompt,
                            model="turing_large",
                            output_type="choices",
                            choices=csat_choices,
                            agent_mode="agent",
                        )
                        return evaluator.run(
                            output=call.recording_url,
                            required_keys=["output"],
                        )

                    heartbeater.details = ("running_evaluator", input.call_id)
                    batch_result = await sync_to_async(
                        run_csat_evaluation, thread_sensitive=False
                    )()
                    eval_result = batch_result.eval_results[0]
                    csat_score = float(eval_result["data"]["result"])

                    activity.logger.info(
                        f"CSAT score calculated via AgentEvaluator for call {input.call_id}: {csat_score}"
                    )

                except ImportError as e:
                    activity.logger.error(
                        "CSAT AgentEvaluator import failed — CSAT will not run "
                        f"for any call until this is fixed. Error: {e!r}"
                    )
                    raise

                except Exception as e:
                    activity.logger.warning(
                        f"AgentEvaluator failed for call {input.call_id}: {str(e)}, "
                        "falling back to successEvaluation"
                    )

            # Priority 2: Fall back to successEvaluation from analysis_data
            if csat_score is None and call.analysis_data:
                heartbeater.details = ("fallback_success_eval", input.call_id)
                success_eval = call.analysis_data.get("successEvaluation")

                if success_eval is not None:
                    if isinstance(success_eval, str):
                        if success_eval.lower() == "true":
                            csat_score = 1.0
                        elif success_eval.lower() == "false":
                            csat_score = 0.0
                        else:
                            try:
                                csat_score = float(success_eval)
                            except (ValueError, TypeError):
                                pass
                    elif isinstance(success_eval, (int, float)):
                        csat_score = float(success_eval)

                    if csat_score is not None:
                        activity.logger.info(
                            f"CSAT score set from successEvaluation for call {input.call_id}: {csat_score}"
                        )

            if csat_score is not None:
                heartbeater.details = ("saving_score", input.call_id)
                call.overall_score = csat_score
                await call.asave(update_fields=["overall_score"])

                return CalculateVoiceCSATOutput(
                    success=True,
                    csat_score=csat_score,
                    skipped=False,
                )

            activity.logger.warning(
                f"Could not calculate CSAT score for call {input.call_id}: "
                "no recording and no successEvaluation available"
            )
            return CalculateVoiceCSATOutput(
                success=True,
                skipped=True,
                error="No recording URL and no successEvaluation available",
            )

        except CallExecution.DoesNotExist:
            activity.logger.error(
                f"Call not found for CSAT calculation: {input.call_id}"
            )
            return CalculateVoiceCSATOutput(
                success=False,
                error=f"Call not found: {input.call_id}",
            )

        except Exception as e:
            activity.logger.error(f"Failed to calculate CSAT score: {str(e)}")
            activity.logger.exception(f"Failed to calculate CSAT score: {str(e)}")
            return CalculateVoiceCSATOutput(
                success=False,
                error=str(e),
            )
