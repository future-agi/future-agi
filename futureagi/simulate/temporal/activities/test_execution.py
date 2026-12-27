"""
Test execution activities for TestExecutionWorkflow.

Activities for setup, call record creation, and finalization of test executions.
These run on tasks_l queue with moderate timeouts.

IMPORTANT: Each activity calls _close_old_connections() at the start to prevent
connection pool exhaustion when using PgBouncer. Without this, connections
accumulate and hit PgBouncer's pool limit (~20 by default).
"""

import ast
import json
import os
import uuid
from collections import defaultdict
from typing import Any

from asgiref.sync import sync_to_async
from django.db import DatabaseError, close_old_connections, transaction
from temporalio import activity

from simulate.services.call_rerun import has_active_eval_only_claim
from simulate.temporal.activities.rerun import _current_activity_context
from simulate.temporal.constants import RERUN_COORDINATOR_WORKFLOW_ID_PREFIX
from simulate.temporal.types.activities import (
    CancelPendingCallsInput,
    CancelPendingCallsOutput,
    CreateCallRecordsInput,
    CreateCallRecordsOutput,
    FinalizeInput,
    GetUnlaunchedCallsInput,
    GetUnlaunchedCallsOutput,
    SetupTestInput,
    SetupTestOutput,
)


@activity.defn(name="setup_test_execution")
async def setup_test_execution(input: SetupTestInput) -> SetupTestOutput:
    """
    Setup and validate test execution configuration.

    Loads scenarios from database, validates configuration.
    Uses agent_version.configuration_snapshot for all config (not agent_definition).

    Timeout: 2 minutes
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(
            f"Setting up test execution: test_execution_id={input.test_execution_id}, "
            f"scenarios={len(input.scenario_ids)}"
        )

        from simulate.models import Scenarios
        from simulate.models.scenarios import run_test_scenario_scope
        from simulate.models.test_execution import TestExecution

        # Fetch test execution with agent_version
        test_execution = await TestExecution.objects.select_related(
            "run_test__organization",
            "run_test__workspace",
            "agent_version",
            "simulator_agent",
        ).aget(id=input.test_execution_id)

        # Mark as picked up (status remains PENDING until first slot is granted)
        test_execution.picked_up_by_executor = True
        await test_execution.asave(update_fields=["picked_up_by_executor"])

        # Load scenarios of the run test's organization and workspace only
        scenarios_data = []
        scenarios = Scenarios.objects.filter(
            run_test_scenario_scope(test_execution.run_test),
            id__in=input.scenario_ids,
            deleted=False,
        ).select_related("dataset", "simulator_agent")

        async for scenario in scenarios:
            scenario_dict: dict[str, Any] = {
                "id": str(scenario.id),
                "name": scenario.name,
                "dataset_id": str(scenario.dataset_id) if scenario.dataset_id else None,
                "simulator_agent_id": (
                    str(scenario.simulator_agent_id)
                    if scenario.simulator_agent_id
                    else None
                ),
            }

            # Get row IDs (or count-only when bounded payloads are requested)
            if scenario.dataset_id:
                from model_hub.models.develop_dataset import Row

                if input.include_row_ids:
                    row_ids = []
                    async for row in Row.objects.filter(
                        dataset_id=scenario.dataset_id,
                        deleted=False,
                    ).values_list("id", flat=True):
                        row_ids.append(str(row))
                    scenario_dict["row_ids"] = row_ids
                else:
                    scenario_dict["row_ids"] = []
                    scenario_dict["row_count"] = await Row.objects.filter(
                        dataset_id=scenario.dataset_id,
                        deleted=False,
                    ).acount()
            else:
                scenario_dict["row_ids"] = []

            scenarios_data.append(scenario_dict)

        # Load simulator agent
        simulator_agent_data = None
        if test_execution.simulator_agent:
            simulator_agent_data = {
                "id": str(test_execution.simulator_agent.id),
                "name": test_execution.simulator_agent.name,
                "prompt": test_execution.simulator_agent.prompt,
            }

        # Load agent version with configuration snapshot
        # If agent_version not set on test_execution, get latest from agent_definition
        agent_version_data = None
        agent_version = test_execution.agent_version

        if not agent_version and test_execution.agent_definition_id:
            from simulate.models.agent_version import AgentVersion

            # Prefer active version, fall back to latest
            agent_version = (
                await AgentVersion.objects.filter(
                    agent_definition_id=test_execution.agent_definition_id,
                    status=AgentVersion.StatusChoices.ACTIVE,
                )
                .order_by("-version_number")
                .afirst()
            )
            if not agent_version:
                agent_version = (
                    await AgentVersion.objects.filter(
                        agent_definition_id=test_execution.agent_definition_id,
                    )
                    .order_by("-version_number")
                    .afirst()
                )

            # Save the resolved agent_version back to TestExecution so
            # create_call_execution_records can read it from DB
            if agent_version:
                test_execution.agent_version = agent_version
                await test_execution.asave(update_fields=["agent_version_id"])

        if agent_version:
            snapshot = agent_version.configuration_snapshot
            if isinstance(snapshot, dict):
                # Workflow history keeps this copy. It goes without the endpoint
                # URL, which no later step reads from here.
                snapshot = {
                    key: value
                    for key, value in snapshot.items()
                    if key != "websocket_url"
                }
            agent_version_data = {
                "id": str(agent_version.id),
                "version_number": agent_version.version_number,
                "version_name": agent_version.version_name,
                "configuration_snapshot": snapshot,
            }

        # Get workspace_id from run_test
        workspace_id = (
            str(test_execution.run_test.workspace_id)
            if test_execution.run_test.workspace_id
            else None
        )

        activity.logger.info(
            f"Setup complete: {len(scenarios_data)} scenarios, "
            f"total_rows={sum(len(s.get('row_ids', [])) for s in scenarios_data)}, "
            f"workspace_id={workspace_id}"
        )

        return SetupTestOutput(
            success=True,
            scenarios=scenarios_data,
            simulator_agent=simulator_agent_data,
            agent_version=agent_version_data,
            workspace_id=workspace_id,
        )

    except TestExecution.DoesNotExist:
        error_msg = f"Test execution not found: {input.test_execution_id}"
        activity.logger.error(error_msg)
        activity.logger.exception(error_msg)
        return SetupTestOutput(success=False, error=error_msg)

    except Exception as e:
        error_msg = f"Failed to setup test execution: {str(e)}"
        activity.logger.error(error_msg)
        activity.logger.exception(error_msg)
        return SetupTestOutput(success=False, error=error_msg)


def _parse_persona(persona_value: Any) -> dict[str, Any]:
    """Parse persona from string or dict."""
    if isinstance(persona_value, dict):
        return persona_value
    if isinstance(persona_value, str):
        try:
            return ast.literal_eval(persona_value)
        except (ValueError, SyntaxError):
            return {}
    return {}


def _build_voice_settings(
    persona_data: dict[str, Any],
    simulator_agent,
) -> dict[str, Any]:
    """Build voice settings from persona data and simulator agent defaults."""
    import os

    try:
        from ee.voice.constants.voice_catalog import resolve_voice_id
        from ee.voice.constants.voice_mapper import select_voice_id
    except ImportError:
        return {}
    from tracer.models.observability_provider import ProviderChoices

    # Voice_id format is determined by the system voice provider (the
    # infrastructure hosting the simulator assistant), not by the user's
    # agent provider.
    system_provider = os.getenv("SYSTEM_VOICE_PROVIDER", ProviderChoices.LIVEKIT)

    # Select voice name based on persona attributes (rule-based scoring)
    selected_voice_name = select_voice_id(persona_data, provider=system_provider)

    # Build a provider-agnostic voice descriptor for future use
    voice_descriptor = {
        "name": selected_voice_name,
        "gender": persona_data.get("gender", "male"),
        "accent": persona_data.get("accent", ""),
        "language": persona_data.get("language", "en"),
        "age_group": persona_data.get("age_group", ""),
    }

    # Resolve the voice name to a provider-specific ID.
    # VAPI uses 11Labs voice names directly (e.g. "marissa", "phillip"),
    # so no resolution is needed. LiveKit uses Cartesia UUIDs, resolved
    # via the voice catalog adapter.
    if system_provider == ProviderChoices.VAPI or system_provider == "vapi":
        provider_voice_id = selected_voice_name
    else:
        provider_voice_id = resolve_voice_id(
            selected_voice_name,
            voice_descriptor=voice_descriptor,
        )

    # Handle background sound
    bg_sound = persona_data.get("background_sound") or persona_data.get(
        "backgroundSound"
    )
    bg_enabled = (
        isinstance(bg_sound, bool)
        and bg_sound
        or (isinstance(bg_sound, str) and bg_sound.strip().lower() == "true")
    )
    bg_value = "on" if bg_enabled else "off"
    bg_reason = "background enabled" if bg_enabled else "background disabled by persona"

    # LLM config for the simulated caller agent.
    sim_llm_model = "gpt-4.1"
    sim_llm_temperature = 0.2

    return {
        "voice_id": provider_voice_id,
        "voice_descriptor": voice_descriptor,
        "llm_model": sim_llm_model,
        "llm_temperature": sim_llm_temperature,
        "speed": persona_data.get(
            "conversation_speed", simulator_agent.conversation_speed
        ),
        "interrupt_sensitivity": (
            persona_data.get("interrupt_sensitivity")
            or persona_data.get("interruptSensitivity")
            or 5  # Default to middle of 1-10 range
        ),
        "finished_speaking_sensitivity": (
            persona_data.get("finished_speaking_sensitivity")
            or persona_data.get("finishedSpeakingSensitivity")
            or 5  # Default to middle of 1-10 range
        ),
        "max_call_duration_in_minutes": simulator_agent.max_call_duration_in_minutes,
        "initial_message_delay": (
            persona_data.get("initial_message_delay")
            or persona_data.get("initialMessageDelay")
            or simulator_agent.initial_message_delay
        ),
        "language": persona_data.get("language", "en"),
        "initial_message": simulator_agent.initial_message,
        "background_sound": bg_value,
        "background_sound_reason": bg_reason,
        "conversation_speed": (
            persona_data.get("conversation_speed")
            or persona_data.get("conversationSpeed")
            or simulator_agent.conversation_speed
        ),
        "min_endpointing_delay": persona_data.get("min_endpointing_delay", 0.5),
        "silence_timeout_seconds": persona_data.get("silence_timeout_seconds", 30),
    }


class _ChunkPersistenceError(RuntimeError):
    """Raised when a call-record chunk fails to persist so Temporal retries the activity."""


_CALL_RECORD_BATCH_SIZE = 500
_ROW_PREFETCH_CHUNK_SIZE = 500


def _parse_persona_cell_value(value: str, row_id: Any) -> Any:
    """Parse a string persona cell as JSON or Python literal, falling back to str."""
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        try:
            return ast.literal_eval(value)
        except (ValueError, SyntaxError):
            # Not valid JSON or Python dict — store as-is. Downstream consumers
            # already handle both str and dict types.
            activity.logger.debug(
                "persona_parse_fallback_to_str",
                row_id=str(row_id),
                value_preview=str(value)[:100],
            )
            return value


async def _prefetch_row_data(
    row_model: Any,
    cell_model: Any,
    row_ids: list[Any],
    *,
    chunk_size: int = _ROW_PREFETCH_CHUNK_SIZE,
) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Batch-load existing Row IDs and their Cell values in bounded chunks."""
    unique_ids = list(dict.fromkeys(r for r in row_ids if r is not None))
    existing_row_ids: set[str] = set()
    row_data_by_id: dict[str, dict[str, Any]] = defaultdict(dict)

    for start in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[start : start + chunk_size]
        chunk_existing: list[Any] = []
        async for existing_id in row_model.objects.filter(id__in=chunk).values_list(
            "id", flat=True
        ):
            chunk_existing.append(existing_id)
            existing_row_ids.add(str(existing_id))

        if not chunk_existing:
            continue

        async for cell_row_id, col_name, value in cell_model.objects.filter(
            row_id__in=chunk_existing
        ).values_list("row_id", "column__name", "value"):
            if not col_name:
                continue
            if col_name == "persona" and isinstance(value, str):
                value = _parse_persona_cell_value(value, cell_row_id)
            row_data_by_id[str(cell_row_id)][col_name] = value

    return existing_row_ids, dict(row_data_by_id)


def _persist_call_record_chunk(
    call_execution_model: Any,
    create_call_execution_model: Any,
    call_executions: list[Any],
    create_call_executions: list[Any],
    batch_size: int = _CALL_RECORD_BATCH_SIZE,
) -> None:
    """Atomically bulk-insert a chunk of CallExecution and CreateCallExecution rows."""
    with transaction.atomic():
        if call_executions:
            call_execution_model.objects.bulk_create(
                call_executions, batch_size=batch_size
            )
        if create_call_executions:
            create_call_execution_model.objects.bulk_create(
                create_call_executions, batch_size=batch_size
            )


def _emit_chunk_heartbeat(processed: int, total: int) -> None:
    """Send an explicit Temporal heartbeat when running inside an active worker."""
    in_activity = getattr(activity, "in_activity", None)
    if callable(in_activity) and not in_activity():
        return
    try:
        activity.heartbeat("creating_records", processed, total)
    except RuntimeError:
        pass


@activity.defn(name="create_call_execution_records")
async def create_call_execution_records(
    input: CreateCallRecordsInput,
) -> CreateCallRecordsOutput:
    """
    Create CallExecution and CreateCallExecution records in database.

    Creates records in batches for efficiency and checks existing records first
    so Temporal activity retries are idempotent and never create duplicates.
    Each CallExecution is created with PENDING status, and a corresponding
    CreateCallExecution is created with ONGOING status for UI display.

    Uses heartbeat for progress tracking since this can be long-running
    when creating thousands of records.

    Timeout: 5 minutes
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(
            f"Creating call records: test_execution_id={input.test_execution_id}, "
            f"scenarios={len(input.scenarios)}"
        )

        from model_hub.models.develop_dataset import Cell, Row
        from simulate.models import Scenarios
        from simulate.models.run_test import CreateCallExecution
        from simulate.models.scenarios import run_test_scenario_scope
        from simulate.models.test_execution import CallExecution, TestExecution
        from tfc.settings.settings import VAPI_INDIAN_PHONE_NUMBER_ID
        from tfc.temporal.common.heartbeat import Heartbeater

        try:
            from ee.voice.utils.prompt_builder import generate_dynamic_prompt
        except ImportError:
            generate_dynamic_prompt = None

        test_execution = await TestExecution.objects.select_related(
            "run_test__workspace",
            "run_test__organization",
            "agent_version",
        ).aget(id=input.test_execution_id)

        # Use agent_version from test_execution directly
        agent_version = test_execution.agent_version
        snapshot = agent_version.configuration_snapshot if agent_version else {}

        call_ids: list[str] = []
        created_count = 0
        newly_created = 0
        return_call_ids = bool(getattr(input, "return_call_ids", True))
        total_to_create = sum(
            (len(s.get("row_ids", [])) or int(s.get("row_count") or 0) or 1)
            for s in input.scenarios
        )
        scenario_scope = run_test_scenario_scope(test_execution.run_test)

        # Load already-created calls for this test execution so retries are idempotent.
        existing_calls_by_key: dict[tuple[str, str | None], str] = {}
        async for (
            existing_id,
            existing_scenario_id,
            existing_row_id,
        ) in CallExecution.objects.filter(
            test_execution_id=test_execution.id,
        ).values_list("id", "scenario_id", "row_id"):
            key = (
                str(existing_scenario_id),
                str(existing_row_id) if existing_row_id is not None else None,
            )
            existing_calls_by_key.setdefault(key, str(existing_id))

        existing_create_call_ids: set[str] = set()
        if existing_calls_by_key:
            async for existing_ce_id in CreateCallExecution.objects.filter(
                call_execution__test_execution_id=test_execution.id,
            ).values_list("call_execution_id", flat=True):
                existing_create_call_ids.add(str(existing_ce_id))

        # Prefetch all referenced scenarios in one scoped query.
        scenario_ids = [s["id"] for s in input.scenarios if s.get("id") is not None]
        scenarios_by_id: dict[str, Any] = {}
        if scenario_ids:
            async for prefetched_scenario in Scenarios.objects.filter(
                scenario_scope,
                id__in=scenario_ids,
            ).select_related("simulator_agent", "dataset"):
                scenarios_by_id[str(prefetched_scenario.id)] = prefetched_scenario

        # Determine phone number and call direction from config once for the run.
        call_execution_phone_number = snapshot.get("contact_number", "")
        is_inbound = snapshot.get("inbound", True)
        call_direction = "inbound" if is_inbound else "outbound"
        phone_number_id = ""
        if call_execution_phone_number and call_execution_phone_number.startswith(
            "+91"
        ):
            phone_number_id = VAPI_INDIAN_PHONE_NUMBER_ID or os.getenv(
                "VAPI_PHONE_NUMBER_ID", ""
            )

        seen_keys: set[tuple[str, str | None]] = set()
        pending_call_executions: list[Any] = []
        pending_create_calls: list[Any] = []
        pending_flush_call_ids: list[str] = []
        persist_chunk = sync_to_async(_persist_call_record_chunk)

        async def _flush_pending(heartbeater: Any) -> None:
            nonlocal created_count, newly_created
            if not pending_call_executions and not pending_create_calls:
                return
            chunk_calls = pending_call_executions[:]
            chunk_creates = pending_create_calls[:]
            chunk_ids = pending_flush_call_ids[:]
            pending_call_executions.clear()
            pending_create_calls.clear()
            pending_flush_call_ids.clear()
            try:
                await persist_chunk(
                    CallExecution,
                    CreateCallExecution,
                    chunk_calls,
                    chunk_creates,
                    _CALL_RECORD_BATCH_SIZE,
                )
            except Exception as exc:
                raise _ChunkPersistenceError(
                    f"Failed to persist call record chunk: {exc}"
                ) from exc
            created_count += len(chunk_ids)
            if return_call_ids:
                call_ids.extend(chunk_ids)
            newly_created += len(chunk_calls)
            heartbeater.details = (
                "creating_records",
                created_count,
                total_to_create,
            )
            _emit_chunk_heartbeat(created_count, total_to_create)

        # Use heartbeat for long-running record creation
        async with Heartbeater() as heartbeater:
            heartbeater.details = ("creating_records", 0, total_to_create)

            for scenario_data in input.scenarios:
                scenario_id_str = str(scenario_data["id"])
                scenario = scenarios_by_id.get(scenario_id_str)
                if scenario is None:
                    await _flush_pending(heartbeater)
                    scenario = await Scenarios.objects.select_related(
                        "simulator_agent",
                        "dataset",
                    ).aget(scenario_scope, id=scenario_data["id"])

                simulator_agent = scenario.simulator_agent
                base_prompt = simulator_agent.prompt if simulator_agent else ""

                explicit_row_ids = scenario_data.get("row_ids", [])

                async def _iter_row_ids(row_id_list: list[Any], dataset_id: Any):
                    if row_id_list:
                        for rid in row_id_list:
                            yield rid
                        return
                    if dataset_id:
                        yielded = False
                        # Newest row first: the run lists its newest call
                        # first, so it shows the calls in the rows' own order.
                        async for rid in (
                            Row.objects.filter(
                                dataset_id=dataset_id,
                                deleted=False,
                            )
                            .order_by("-created_at", "id")
                            .values_list("id", flat=True)
                            .aiterator()
                        ):
                            yielded = True
                            yield str(rid)
                        if yielded:
                            return
                    yield None

                async def _iter_row_id_pages(
                    row_id_list: list[Any],
                    dataset_id: Any,
                    page_size: int = _ROW_PREFETCH_CHUNK_SIZE,
                ):
                    page: list[Any] = []
                    async for rid in _iter_row_ids(row_id_list, dataset_id):
                        page.append(rid)
                        if len(page) >= page_size:
                            yield page
                            page = []
                    if page:
                        yield page

                # Create CallExecution and CreateCallExecution records per streamed page.
                async for row_id_page in _iter_row_id_pages(
                    explicit_row_ids, scenario.dataset_id
                ):
                    # Only prefetch Row/Cell data for rows in this page that still need writes.
                    missing_row_ids = [
                        r
                        for r in row_id_page
                        if r is not None
                        and (
                            (scenario_id_str, str(r)) not in existing_calls_by_key
                            or existing_calls_by_key[(scenario_id_str, str(r))]
                            not in existing_create_call_ids
                        )
                        and (scenario_id_str, str(r)) not in seen_keys
                    ]
                    existing_row_ids, row_data_by_id = await _prefetch_row_data(
                        Row, Cell, missing_row_ids
                    )

                    for row_id in row_id_page:
                        row_key = str(row_id) if row_id is not None else None
                        dedup_key = (scenario_id_str, row_key)
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)

                        existing_call_id = existing_calls_by_key.get(dedup_key)
                        if (
                            existing_call_id is not None
                            and existing_call_id in existing_create_call_ids
                        ):
                            created_count += 1
                            if return_call_ids:
                                call_ids.append(existing_call_id)
                            heartbeater.details = (
                                "creating_records",
                                created_count,
                                total_to_create,
                            )
                            continue

                        try:
                            row_data: dict[str, Any] = {}
                            if row_id is not None and row_key is not None:
                                if row_key not in existing_row_ids:
                                    activity.logger.warning(f"Row not found: {row_id}")
                                else:
                                    row_data = row_data_by_id.get(row_key, {})

                            # Parse persona from row data
                            persona_data = _parse_persona(row_data.get("persona", {}))

                            # Build voice settings
                            voice_settings = (
                                _build_voice_settings(persona_data, simulator_agent)
                                if simulator_agent
                                else {}
                            )

                            # Build metadata
                            metadata = {
                                "run_test_id": str(test_execution.run_test_id),
                                "scenario_id": str(scenario.id),
                                "scenario_name": scenario.name,
                                "agent_definition_id": (
                                    str(test_execution.agent_definition_id)
                                    if test_execution.agent_definition_id
                                    else None
                                ),
                                "organization_id": str(
                                    test_execution.run_test.organization_id
                                ),
                                "row_id": row_id,
                                "row_data": row_data,
                                "dataset_id": (
                                    str(scenario.dataset_id)
                                    if scenario.dataset_id
                                    else None
                                ),
                                "call_direction": call_direction,
                                "user_assistant_id": snapshot.get("assistant_id"),
                                "user_phone_number": call_execution_phone_number,
                            }

                            # Build call_metadata for CallExecution
                            call_metadata = {
                                "call_direction": call_direction,
                                "scenario_id": str(scenario.id),
                                "scenario_name": scenario.name,
                                "voice_settings": voice_settings,
                            }
                            if row_id:
                                call_metadata["row_id"] = row_id
                                call_metadata["row_data"] = row_data

                            call_execution = (
                                None
                                if existing_call_id is not None
                                else CallExecution(
                                    id=uuid.uuid4(),
                                    test_execution=test_execution,
                                    scenario=scenario,
                                    phone_number=call_execution_phone_number,
                                    status=CallExecution.CallStatus.PENDING,
                                    row_id=row_id,
                                    call_metadata=call_metadata,
                                    agent_version=agent_version,
                                )
                            )

                            # Generate system prompt using dynamic prompt builder
                            system_prompt = base_prompt
                            if (
                                generate_dynamic_prompt
                                and row_data
                                and simulator_agent
                                and agent_version
                            ):
                                try:
                                    system_prompt = generate_dynamic_prompt(
                                        prompt_template=base_prompt,
                                        row_data=row_data,
                                        agent_version=agent_version,
                                        call_type=call_direction,
                                    )
                                except Exception as e:
                                    activity.logger.warning(
                                        f"Failed to generate dynamic prompt: {e}"
                                    )
                                    system_prompt = base_prompt

                            # Create CreateCallExecution record for UI display (call logs).
                            #
                            # Status lifecycle for Temporal-managed calls:
                            # 1. Created here with ONGOING - prevents test_monitor from picking up
                            #    (test_monitor only processes REGISTERED status)
                            # 2. Stays ONGOING during entire call execution
                            # 3. Updated to COMPLETED/FAILED/CANCELLED by persist_call_result activity
                            if call_execution is not None:
                                create_call_execution = CreateCallExecution(
                                    call_execution=call_execution,
                                    phone_number_id=phone_number_id,
                                    to_number=call_execution_phone_number,
                                    system_prompt=system_prompt,
                                    metadata=metadata,
                                    voice_settings=voice_settings,
                                    status=CreateCallExecution.CallStatus.ONGOING,
                                )
                                pending_call_executions.append(call_execution)
                                pending_create_calls.append(create_call_execution)
                                pending_flush_call_ids.append(str(call_execution.id))
                            elif existing_call_id is not None:
                                create_call_execution = CreateCallExecution(
                                    call_execution_id=existing_call_id,
                                    phone_number_id=phone_number_id,
                                    to_number=call_execution_phone_number,
                                    system_prompt=system_prompt,
                                    metadata=metadata,
                                    voice_settings=voice_settings,
                                    status=CreateCallExecution.CallStatus.ONGOING,
                                )
                                pending_create_calls.append(create_call_execution)
                                pending_flush_call_ids.append(existing_call_id)

                        except Exception as e:
                            activity.logger.error(
                                f"Failed to create call record for row {row_id}: {str(e)}"
                            )
                            # Continue with other records

                        if (
                            max(len(pending_call_executions), len(pending_create_calls))
                            >= _CALL_RECORD_BATCH_SIZE
                        ):
                            await _flush_pending(heartbeater)

            await _flush_pending(heartbeater)

        # Update test execution with total calls
        test_execution.total_calls = created_count
        await test_execution.asave(update_fields=["total_calls"])

        activity.logger.info(
            f"Prepared {created_count} call records ({newly_created} newly created) "
            f"for test_execution={input.test_execution_id}"
        )

        return CreateCallRecordsOutput(
            call_ids=call_ids,
            total_created=created_count,
        )

    except (_ChunkPersistenceError, DatabaseError) as e:
        error_msg = f"Retryable persistence failure while creating call records: {e}"
        activity.logger.exception(error_msg)
        raise
    except Exception as e:
        error_msg = f"Failed to create call records: {str(e)}"
        activity.logger.error(error_msg)
        activity.logger.exception(error_msg)
        return CreateCallRecordsOutput(error=error_msg)


@activity.defn(name="create_call_execution_records_bounded")
async def create_call_execution_records_bounded(
    input: CreateCallRecordsInput,
) -> CreateCallRecordsOutput:
    """Bounded-payload alias for ``create_call_execution_records``.

    Using a distinct activity name ensures that during a rolling deployment an
    older worker on ``QUEUE_L`` cannot pick up a count-only setup payload and
    fall back to creating a single row-less call.
    """
    return await create_call_execution_records(input)


@activity.defn(name="get_unlaunched_call_ids")
async def get_unlaunched_call_ids(
    input: GetUnlaunchedCallsInput,
) -> GetUnlaunchedCallsOutput:
    """
    Get call IDs that haven't been launched yet.

    Used after continue-as-new to resume launching calls.
    Queries for calls with PENDING status.

    Timeout: 1 minute
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(
            f"Getting unlaunched calls: test_execution_id={input.test_execution_id}"
        )

        from simulate.models.test_execution import CallExecution
        from simulate.temporal.constants import MAX_CALLS_PER_ORCHESTRATOR

        qs = CallExecution.objects.filter(
            test_execution_id=input.test_execution_id,
            status=CallExecution.CallStatus.PENDING,
        ).order_by("id")
        if input.after_call_id is not None:
            qs = qs.filter(id__gt=input.after_call_id)

        has_more = False
        if input.limit is not None:
            effective_limit = max(1, min(int(input.limit), MAX_CALLS_PER_ORCHESTRATOR))
            qs = qs[: effective_limit + 1]
        else:
            effective_limit = None

        call_ids: list[str] = []
        async for call_id in qs.values_list("id", flat=True):
            call_ids.append(str(call_id))

        if effective_limit is not None and len(call_ids) > effective_limit:
            has_more = True
            call_ids = call_ids[:effective_limit]

        next_after = call_ids[-1] if call_ids else input.after_call_id
        activity.logger.info(
            f"Found {len(call_ids)} unlaunched calls (has_more={has_more})"
        )

        return GetUnlaunchedCallsOutput(
            call_ids=call_ids,
            has_more=has_more,
            next_after_call_id=next_after,
        )

    except Exception as e:
        activity.logger.error(f"Failed to get unlaunched calls: {str(e)}")
        activity.logger.exception(f"Failed to get unlaunched calls: {str(e)}")
        return GetUnlaunchedCallsOutput(call_ids=[])


@activity.defn(name="finalize_test_execution")
async def finalize_test_execution(input: FinalizeInput) -> None:
    """
    Finalize test execution with final status and counts.

    Updates TestExecution record with completion status, call counts,
    and triggers post-execution tasks (eval summary).

    Timeout: 2 minutes
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(
            f"Finalizing test execution: test_execution_id={input.test_execution_id}, "
            f"status={input.status}, completed={input.completed_calls}, failed={input.failed_calls}"
        )

        from django.utils import timezone

        from simulate.models.test_execution import TestExecution
        from tfc.logging.temporal import get_logger

        rerun_logger = get_logger(__name__)
        current_wf_id, _ = _current_activity_context()

        if current_wf_id and current_wf_id.startswith(
            RERUN_COORDINATOR_WORKFLOW_ID_PREFIX
        ):

            def _finalize_rerun_owned() -> tuple[bool, Any, bool]:
                with transaction.atomic():
                    locked = (
                        TestExecution.objects.select_for_update()
                        .filter(id=input.test_execution_id)
                        .first()
                    )
                    if locked is None:
                        raise TestExecution.DoesNotExist(
                            f"TestExecution {input.test_execution_id} not found"
                        )
                    now = timezone.now()
                    raw_meta = locked.execution_metadata
                    metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                    active_wf = metadata.get("active_rerun_workflow_id")
                    claim_active = has_active_eval_only_claim(metadata, now=now)
                    owned = not claim_active and (
                        active_wf == current_wf_id
                        or (
                            active_wf is None
                            and locked.status == TestExecution.ExecutionStatus.CANCELLED
                        )
                    )
                    if not owned:
                        return False, active_wf, claim_active

                    update_fields = [
                        "status",
                        "completed_calls",
                        "failed_calls",
                        "completed_at",
                        "picked_up_by_executor",
                    ]
                    locked.status = input.status
                    locked.completed_calls = input.completed_calls
                    locked.failed_calls = input.failed_calls
                    locked.completed_at = now
                    locked.picked_up_by_executor = False
                    if active_wf == current_wf_id:
                        metadata.pop("active_rerun_workflow_id", None)
                        locked.execution_metadata = metadata
                        update_fields.append("execution_metadata")
                    locked.save(update_fields=update_fields)
                    from simulate.utils.websocket_notifications import (
                        schedule_test_execution_update,
                    )

                    schedule_test_execution_update(locked.id, state=locked.status)
                    return True, active_wf, claim_active

            owned, active_wf, claim_active = await sync_to_async(
                _finalize_rerun_owned
            )()
            if not owned:
                rerun_logger.info(
                    "finalize_test_execution_skipped_stale_rerun_owner",
                    test_execution_id=input.test_execution_id,
                    workflow_id=current_wf_id,
                    active_workflow_id=active_wf,
                    claim_active=claim_active,
                )
                return
        else:
            # Handle both string and enum values for status comparison
            status_value = (
                input.status.value if hasattr(input.status, "value") else input.status
            )
            is_completed = status_value in [
                TestExecution.ExecutionStatus.COMPLETED,
                TestExecution.ExecutionStatus.COMPLETED.value,
                "COMPLETED",
                "completed",
            ]

            test_execution = await TestExecution.objects.aget(
                id=input.test_execution_id
            )

            # Update final status and counts
            test_execution.status = input.status
            test_execution.completed_calls = input.completed_calls
            test_execution.failed_calls = input.failed_calls
            test_execution.completed_at = timezone.now()
            test_execution.picked_up_by_executor = False

            # Trigger eval summary if completed
            if is_completed:
                from simulate.services.scoring_status import (
                    SETTLE_FROM_STATUSES,
                    summary_status_once_graded,
                )

                # The scoring sweeper's settle may have completed this run in the
                # seconds before this activity, and a stop or a failure may have
                # ended it. Only a run still open is completed here, so a finished
                # run is not stamped again. A summary a person is waiting for keeps
                # running; any other is marked pending (not current).
                moved = await TestExecution.objects.filter(
                    id=test_execution.id, status__in=SETTLE_FROM_STATUSES
                ).aupdate(
                    status=test_execution.status,
                    completed_calls=test_execution.completed_calls,
                    failed_calls=test_execution.failed_calls,
                    completed_at=test_execution.completed_at,
                    picked_up_by_executor=False,
                    eval_explanation_summary_status=summary_status_once_graded(),
                )
                if not moved:
                    # Whoever ended the run owns its status, counts and summary;
                    # the workflow still gives up its claim on the run.
                    await TestExecution.objects.filter(id=test_execution.id).aupdate(
                        picked_up_by_executor=False
                    )
                else:
                    from simulate.utils.websocket_notifications import (
                        schedule_test_execution_update,
                    )

                    await sync_to_async(schedule_test_execution_update)(
                        test_execution.id,
                        state=test_execution.status,
                    )
            else:
                await test_execution.asave(
                    update_fields=[
                        "status",
                        "completed_calls",
                        "failed_calls",
                        "completed_at",
                        "picked_up_by_executor",
                    ]
                )
                from simulate.utils.websocket_notifications import (
                    schedule_test_execution_update,
                )

                await sync_to_async(schedule_test_execution_update)(
                    test_execution.id,
                    state=test_execution.status,
                )

        try:
            from simulate.services.harness_usage import finalize_native_run_cost

            await sync_to_async(finalize_native_run_cost)(input.test_execution_id)
        except Exception as e:
            activity.logger.warning(f"Failed to finalize native run cost: {str(e)}")

        activity.logger.info(f"Finalized test execution: {input.test_execution_id}")

    except TestExecution.DoesNotExist:
        activity.logger.error(f"Test execution not found: {input.test_execution_id}")
        activity.logger.exception(
            f"Test execution not found: {input.test_execution_id}"
        )
        raise

    except Exception as e:
        activity.logger.error(f"Failed to finalize test execution: {str(e)}")
        activity.logger.exception(f"Failed to finalize test execution: {str(e)}")
        raise


@activity.defn(name="update_test_execution_counts")
async def update_test_execution_counts(
    test_execution_id: str,
    completed_calls: int,
    failed_calls: int,
) -> None:
    """
    Update test execution progress counts.

    Called periodically to sync workflow state with database.

    Timeout: 30 seconds
    Queue: tasks_s
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        from simulate.models.test_execution import TestExecution

        rows = TestExecution.objects.filter(id=test_execution_id).exclude(
            completed_calls=completed_calls,
            failed_calls=failed_calls,
        )
        updated = await rows.aupdate(
            completed_calls=completed_calls,
            failed_calls=failed_calls,
        )
        if updated:
            from simulate.utils.websocket_notifications import (
                schedule_test_execution_update,
            )

            await sync_to_async(schedule_test_execution_update)(test_execution_id)

    except Exception as e:
        activity.logger.error(f"Failed to update test execution counts: {str(e)}")
        activity.logger.exception(f"Failed to update test execution counts: {str(e)}")
        # Don't fail - this is just a progress update


@activity.defn(name="cancel_pending_calls")
async def cancel_pending_calls(
    input: "CancelPendingCallsInput",
) -> "CancelPendingCallsOutput":
    """
    Cancel all pending/ongoing CallExecution records for a test execution.

    Called when a test execution is cancelled by the user. Updates all
    CallExecution records that are not in a final state (COMPLETED, FAILED,
    CANCELLED) to CANCELLED status with the provided reason.

    Also updates corresponding CreateCallExecution records to CANCELLED.

    Timeout: 2 minutes
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(
            f"Cancelling pending calls for test_execution={input.test_execution_id}, "
            f"reason={input.reason}"
        )

        from simulate.models.run_test import CreateCallExecution
        from simulate.models.test_execution import CallExecution

        # Find all calls that are not in a final state
        # Include ANALYZING: calls that finished voice but are still running evals
        non_final_statuses = [
            CallExecution.CallStatus.PENDING,
            CallExecution.CallStatus.REGISTERED,
            CallExecution.CallStatus.ONGOING,
            CallExecution.CallStatus.ANALYZING,
        ]

        # Get call IDs that need to be cancelled
        call_ids_to_cancel = []
        async for call_id in CallExecution.objects.filter(
            test_execution_id=input.test_execution_id,
            status__in=non_final_statuses,
        ).values_list("id", flat=True):
            call_ids_to_cancel.append(call_id)

        if not call_ids_to_cancel:
            activity.logger.info(
                f"No pending calls to cancel for test_execution={input.test_execution_id}"
            )
            # Still update TestExecution status to CANCELLED
            from simulate.models.test_execution import TestExecution

            updated = await TestExecution.objects.filter(
                id=input.test_execution_id,
            ).aupdate(status=TestExecution.ExecutionStatus.CANCELLED)
            if updated:
                from simulate.utils.websocket_notifications import (
                    schedule_test_execution_update,
                )

                await sync_to_async(schedule_test_execution_update)(
                    input.test_execution_id,
                    state=TestExecution.ExecutionStatus.CANCELLED,
                )
            return CancelPendingCallsOutput(cancelled_count=0)

        # Bulk update CallExecution records
        cancelled_count = await CallExecution.objects.filter(
            id__in=call_ids_to_cancel,
        ).aupdate(
            status=CallExecution.CallStatus.CANCELLED,
            ended_reason=input.reason,
        )

        # Bulk update corresponding CreateCallExecution records
        await CreateCallExecution.objects.filter(
            call_execution_id__in=call_ids_to_cancel,
        ).aupdate(
            status=CreateCallExecution.CallStatus.CANCELLED,
        )

        # Cancel child CallExecutionWorkflows
        # Child's _handle_cancellation will release slot (handles both active and pending queue)
        try:
            from simulate.temporal.constants import CALL_EXECUTION_WORKFLOW_ID_PREFIX
            from tfc.temporal.common.client import get_client

            client = await get_client()
            cancelled_workflows = 0

            for call_id in call_ids_to_cancel:
                call_id_str = str(call_id)
                workflow_id = f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id_str}"

                try:
                    handle = client.get_workflow_handle(workflow_id)
                    # TODO: Re-evaluate cooperative signal for outbound call flow.
                    # Previously sent handle.signal(SIGNAL_CANCEL_CALL) here to
                    # set _cancelled=True and unblock wait_condition, but sending
                    # both signal + handle.cancel() caused a double-CancelledError
                    # that aborted _handle_cancellation cleanup (room not deleted,
                    # DB status not updated).  Using handle.cancel() alone for now.
                    await handle.cancel()
                    cancelled_workflows += 1
                    activity.logger.info(f"Cancelled child workflow: {workflow_id}")
                except Exception as e:
                    # Workflow already completed/failed - slot already released
                    activity.logger.info(
                        f"Could not cancel workflow {workflow_id}: {e}"
                    )

            activity.logger.info(
                f"Cancellation complete: cancelled {cancelled_workflows}/{len(call_ids_to_cancel)} workflows"
            )
        except Exception as e:
            activity.logger.error(f"Failed to cancel child workflows: {e}")
            activity.logger.exception(f"Failed to cancel child workflows: {e}")

        # Update TestExecution status to CANCELLED
        from simulate.models.test_execution import TestExecution

        updated = await TestExecution.objects.filter(
            id=input.test_execution_id,
        ).aupdate(status=TestExecution.ExecutionStatus.CANCELLED)
        if updated:
            from simulate.utils.websocket_notifications import (
                schedule_test_execution_update,
            )

            await sync_to_async(schedule_test_execution_update)(
                input.test_execution_id,
                state=TestExecution.ExecutionStatus.CANCELLED,
            )

        activity.logger.info(
            f"Cancelled {cancelled_count} calls for test_execution={input.test_execution_id}"
        )

        return CancelPendingCallsOutput(cancelled_count=cancelled_count)

    except Exception as e:
        activity.logger.error(f"Failed to cancel pending calls: {str(e)}")
        activity.logger.exception(f"Failed to cancel pending calls: {str(e)}")
        raise
