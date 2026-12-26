from datetime import timedelta
from typing import Any
from uuid import UUID

import structlog
from django.db import DatabaseError, transaction
from django.db.models import Exists, OuterRef
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from pydantic import ValidationError
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.utils import get_request_organization
from simulate.constants.installation_guide import CHAT_SDK_CODE, INSTALLATION_GUIDE
from simulate.models import (
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.run_test import CreateCallExecution
from simulate.pydantic_schemas.chat import ChatSendMessageViewResponse, SendChatRequest
from simulate.serializers.chat_simulation import (
    ChatSDKCodeResponseSerializer,
    ChatSendMessageResponseSerializer,
    RunTestChatExecutionResponseSerializer,
    RunTestNameResponseSerializer,
    SendChatRequestSerializer,
    TestExecutionChatBatchResponseSerializer,
)
from simulate.services.alk_simulate_ingestion import (
    FINISHED_CALL_WRITE_REFUSAL,
    PLATFORM_RESULT_SINKS,
    RESULT_SINK_KEY,
    is_terminal_call,
)
from simulate.services.chat_sim import (
    ChatStartClaimLost,
    initiate_chat,
    lookup_sdk_chat_send,
    send_message_to_chat,
)
from simulate.services.harness_provider import call_usage_response
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)
from simulate.services.sdk_prompt_chat_send import (
    SDKPromptChatSendConflict,
    SDKPromptChatSendOutcomeUnknown,
)
from simulate.services.test_executor import TestExecutor
from simulate.utils.scenario_completeness import check_scenarios_incomplete
from simulate.utils.test_execution_utils import generate_simulator_agent_prompt
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.general_methods import GeneralMethods
from tracer.utils.sdk_urls import sdk_base_url_export

logger = structlog.get_logger(__name__)

# How long a start claim may stand with no message stored under it before it
# is taken as abandoned (the process holding it died or could not release it)
# and a new initiate may claim the call. Only a liveness bound: initiate_chat
# fences every write on the start it holds, so a slow live initiate whose claim
# was taken over writes nothing. Below the 30-minute chat-timeout sweep, so an
# abandoned claim can be reclaimed before the sweep fails the call. On a FAILED
# call that holds only while its run is open: the run monitor fails a run whose
# calls are all final with none completed.
CHAT_START_CLAIM_TIMEOUT = timedelta(minutes=15)


def _messages_since(start):
    """Chat messages of the outer call stored at or after `start`."""
    return ChatMessageModel.objects.filter(
        call_execution_id=OuterRef("id"), created_at__gte=start
    )


def _has_messages_since(call_execution_id, start):
    """Whether the call has a chat message stored at or after `start`."""
    return ChatMessageModel.objects.filter(
        call_execution_id=call_execution_id, created_at__gte=start
    ).exists()


def _is_abandoned_claim(call_execution_id, start):
    """Whether `start` is a start claim left behind by an initiate that never
    finished (its process died, or its release failed): no message stored
    since it and older than any initiate takes. Nothing is charged under it,
    so the call may be claimed again."""
    if start > timezone.now() - CHAT_START_CLAIM_TIMEOUT:
        return False
    return not _has_messages_since(call_execution_id, start)


def _is_retryable_failed_start(call_execution) -> bool:
    """Whether a FAILED call is a start that failed, which may be initiated
    again, and not a chat that ran. A call the abandoned-chat sweep closed
    (completed_at set) is not one. Otherwise the failed initiate either
    released its start (no started_at: the release clears it only when no
    message was stored since the claim; messages an attempt before a rerun
    left do not count, as for the claim), or its release failed and left an
    abandoned claim. A chat that ran keeps its start, with messages since.

    The retry is possible only while the run is still open: the chat run
    monitor counts every FAILED call as final, so once all of a run's calls
    are final with none completed it fails the run, and an initiate is then
    refused because the run is not running (see
    monitor_test_execution_for_chat)."""
    if (
        call_execution.status != CallExecution.CallStatus.FAILED
        or call_execution.completed_at is not None
    ):
        return False
    start = call_execution.started_at
    return start is None or _is_abandoned_claim(call_execution.id, start)


def _is_moved_retry_claim(call_execution) -> bool:
    """A claim that moved a failed start to PENDING: it keeps the failure's
    ended_at, which a rerun reset clears."""
    pending = call_execution.status == CallExecution.CallStatus.PENDING
    return pending and None not in (call_execution.started_at, call_execution.ended_at)


def exclude_platform_owned_calls(queryset, *, exclude_prompt: bool = True):
    """Narrow ``queryset`` to calls not owned or placed by the platform.

    Platform-owned calls include calls queued through ``CreateCallExecution``,
    executions linked to a ``HostedHarnessJob``, prompt-sourced executions,
    older hosted-harness executions carrying ``environment_job_id`` or
    ``harness_executions`` metadata, and calls or executions carrying a
    platform ``result_sink`` marker.
    """
    placed_by_platform = Exists(
        CreateCallExecution._base_manager.filter(call_execution_id=OuterRef("pk"))
    )
    owned_by_harness = Exists(
        HostedHarnessJob._base_manager.filter(
            test_execution_id=OuterRef("test_execution_id")
        )
    )
    queryset = queryset.filter(~placed_by_platform, ~owned_by_harness)
    if exclude_prompt:
        queryset = queryset.exclude(
            test_execution__run_test__source_type=RunTest.SourceTypes.PROMPT
        )
    queryset = queryset.exclude(
        test_execution__execution_metadata__has_key="environment_job_id"
    )
    queryset = queryset.exclude(
        test_execution__execution_metadata__has_key="harness_executions"
    )
    for sink in PLATFORM_RESULT_SINKS:
        platform_sink = {RESULT_SINK_KEY: sink}
        queryset = queryset.exclude(call_metadata__contains=platform_sink)
        queryset = queryset.exclude(
            test_execution__execution_metadata__contains=platform_sink
        )
    return queryset


def _is_platform_owned_execution(test_execution: TestExecution) -> bool:
    """Return True if ``test_execution`` is owned/run by the platform."""
    metadata = test_execution.execution_metadata or {}
    if metadata.get(RESULT_SINK_KEY) in PLATFORM_RESULT_SINKS:
        return True
    if test_execution.run_test.source_type == RunTest.SourceTypes.PROMPT:
        return True
    if metadata.get("environment_job_id") or metadata.get("harness_executions"):
        return True
    if HostedHarnessJob._base_manager.filter(
        test_execution_id=test_execution.id
    ).exists():
        return True
    return CreateCallExecution._base_manager.filter(
        call_execution__test_execution_id=test_execution.id
    ).exists()


def _is_hosted_call(call_execution) -> bool:
    """Whether a hosted runner drives this call. Its turns and tool calls come
    only from the runner's sealed receipt, never from a client, so the chat
    endpoints refuse it. The test the chat timeout sweep uses (the runner
    marker on the call, or any hosted job on its run, soft-deleted or not),
    plus the call's own hosted trial and scenario links."""
    metadata = call_execution.call_metadata
    if isinstance(metadata, dict) and metadata.get("external_runner") == "alk":
        return True
    return (
        HostedHarnessJob._base_manager.filter(
            test_execution_id=call_execution.test_execution_id
        ).exists()
        or HostedHarnessExecution._base_manager.filter(
            call_execution_id=call_execution.id
        ).exists()
        or HostedHarnessScenario._base_manager.filter(
            call_execution_id=call_execution.id
        ).exists()
    )


class RunTestNameView(APIView):
    """
    API View to get the id of a run test by name
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: RunTestNameResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_name, *args, **kwargs):
        try:
            # Get the organization from the authenticated user
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            # Same workspace scope as chat-execute, so the id returned here is
            # one the caller can run; another workspace's run test of the same
            # name is not a match.
            qs = RunTest.no_workspace_objects.filter(
                run_test_workspace_filter(request),
                name=run_test_name,
                organization=organization,
            ).order_by("-created_at")
            count = qs.count()
            if count > 1:
                logger.warning(
                    "duplicate_run_test_names_found",
                    run_test_name=run_test_name,
                    organization_id=str(organization.id),
                    count=count,
                )
                # With no workspace selected, an Admin or Owner reads every
                # workspace of the organization (run_test_workspace_filter).
                scope = (
                    "workspace"
                    if getattr(request, "workspace", None) is not None
                    else "organization"
                )
                return self.gm.bad_request(
                    f"{count} run tests are named '{run_test_name}' in your "
                    f"{scope}. Rename one or run it by id."
                )
            run_test = qs.first()
            if not run_test:
                return self.gm.bad_request("Run test not found")
            return self.gm.success_response(
                {
                    "run_test_id": str(run_test.id),
                    "run_test_name": str(run_test.name),
                }
            )
        except Exception as e:
            logger.exception(f"Error getting run test id by name: {str(e)}")
            return self.gm.internal_server_error_response(
                "Failed to get run test id by name"
            )


class RunTestChatExecutionView(APIView):
    """
    API View to execute a test run with all its scenarios
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: RunTestChatExecutionResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            402: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, run_test_id, *args, **kwargs):
        """Execute a test run"""
        try:
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )
            # Each chat here is metered as text, whatever the agent.
            refusal = call_usage_response(run_test, action="text_call")
            if refusal is not None:
                return refusal

            scenarios = list(
                run_test.scenarios.filter(deleted=False).values_list("id", flat=True)
            )

            gate_response = check_scenarios_incomplete(scenarios, run_test)
            if gate_response is not None:
                return gate_response

            logger.info(f"Run test used here is.... {run_test_id}")

            logger.info(f"Total final scenario ids are.... {scenarios}")

            parsed_scenarios = []
            for scenario_id in scenarios:
                parsed_scenarios.append(str(scenario_id))

            simulator_agent = run_test.simulator_agent

            test_execution_record = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                started_at=timezone.now(),
                total_scenarios=len(scenarios),
                scenario_ids=parsed_scenarios,
                picked_up_by_executor=False,
                simulator_agent=simulator_agent,
                agent_definition=run_test.agent_definition,
                agent_version=run_test.agent_version,
                execution_metadata={
                    GRADING_SNAPSHOT_KEY: build_grading_snapshot(run_test),
                },
            )

            return self.gm.success_response(
                {
                    "message": "Test execution started successfully",
                    "execution_id": str(test_execution_record.id),
                    "run_test_id": str(run_test.id),
                    "status": str(test_execution_record.status),
                    "total_scenarios": parsed_scenarios,
                }
            )

        except Http404:
            return self.gm.not_found("Run test not found.")
        except Exception as e:
            logger.exception(f"Error executing test: {str(e)}")
            return self.gm.internal_server_error_response("Failed to execute test")


class TestExecutionChatBatchView(APIView):
    """
    Create a batch of CallExecution records for chat execution.

    This endpoint has side effects (creates CallExecution rows), so it is POST-only.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: TestExecutionChatBatchResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, test_execution_id, *args, **kwargs):
        """
        Create a batch of CallExecution records for chat execution (exactly 10 per API call).

        This follows the same flow as inbound/outbound calls:
        1. Resolve SimulatorAgent (scenario > run_test > fallback)
        2. Extract base_prompt from SimulatorAgent
        3. Handle dataset scenarios (create one CallExecution per row)
        4. Enhance prompt with row data if applicable
        5. Store proper metadata in CallExecution

        Returns exactly 10 CallExecution objects per API call.
        hasMore is true until ALL row_ids of ALL scenarios have CallExecution objects created.
        """
        try:
            # Scoped to the caller's organization and workspace, as send-message
            # is: another workspace's run reads exactly like a missing one, and
            # nothing below (the hosted-run refusal included) sees it.
            try:
                test_execution = TestExecution.objects.select_related(
                    "run_test", "run_test__agent_definition", "agent_version"
                ).get(
                    run_test_workspace_filter(request, "run_test"),
                    id=test_execution_id,
                    deleted=False,
                    run_test__organization=get_request_organization(request),
                    run_test__deleted=False,
                )
            except TestExecution.DoesNotExist:
                return self.gm.bad_request("Test execution not found")

            is_internal_runner = getattr(request.user, "is_internal_service", False)
            if not is_internal_runner and _is_platform_owned_execution(test_execution):
                return self.gm.bad_request("Test execution not found")

            run_test = test_execution.run_test
            agent_definition = run_test.agent_definition
            selected_version = test_execution.agent_version
            if not selected_version:
                selected_version = agent_definition.latest_version

            snapshot = selected_version.configuration_snapshot or {}
            raw_inbound = snapshot.get("inbound", True)
            if isinstance(raw_inbound, str):
                is_inbound = raw_inbound.strip().lower() == "true"
            else:
                is_inbound = bool(raw_inbound)

            interaction_direction = "inbound" if is_inbound else "outbound"

            total_scenarios = test_execution.scenario_ids

            # Get already processed row_ids (for dataset scenarios) and scenario_ids (for non-dataset scenarios)
            existing_chat_calls = test_execution.calls.filter(
                simulation_call_type=CallExecution.SimulationCallType.TEXT
            )

            # Track processed row_ids per scenario
            processed_row_ids_by_scenario = {}
            processed_scenario_ids = set()

            for call in existing_chat_calls:
                scenario_id = str(call.scenario_id)
                if call.row_id:
                    # Dataset scenario - track row_ids
                    if scenario_id not in processed_row_ids_by_scenario:
                        processed_row_ids_by_scenario[scenario_id] = set()
                    processed_row_ids_by_scenario[scenario_id].add(str(call.row_id))
                else:
                    # Non-dataset scenario - track scenario_id
                    processed_scenario_ids.add(scenario_id)

            logger.info(
                f"Processed scenarios: {processed_scenario_ids}, "
                f"Processed row_ids by scenario: {processed_row_ids_by_scenario}"
            )

            # Only helper methods are needed here; avoid requiring voice-provider config.
            test_executor = TestExecutor(initialize_voice_service=False)

            # Cache for SimulatorAgent per scenario (to avoid repeated lookups)
            simulator_agent_cache = {}

            batched_call_executions = []
            processed_scenarios_in_batch = set()
            BATCH_SIZE = 9
            has_more = False

            # Process scenarios until we have 10 CallExecutions
            for scenario_id in total_scenarios:
                if len(batched_call_executions) > BATCH_SIZE:
                    has_more = True
                    break

                try:
                    scenario = Scenarios.objects.select_related(
                        "simulator_agent", "dataset", "agent_definition"
                    ).get(
                        id=scenario_id,
                        organization=run_test.organization,
                        deleted=False,
                    )

                    # Step 1: Resolve SimulatorAgent (cache it per scenario)
                    if scenario_id not in simulator_agent_cache:
                        simulator_agent = (
                            scenario.simulator_agent
                            if scenario.simulator_agent
                            else run_test.simulator_agent
                        )

                        # Create fallback SimulatorAgent if needed
                        if not simulator_agent:
                            fallback_prompt = generate_simulator_agent_prompt(
                                agent_version=selected_version
                            )
                            simulator_agent = SimulatorAgent.objects.create(
                                name=scenario.name,
                                prompt=fallback_prompt,
                                voice_provider="vapi",
                                voice_name="marissa",
                                model="gpt-4",
                                llm_temperature=0.7,
                                initial_message="Hi!",
                                max_call_duration_in_minutes=30,
                                interrupt_sensitivity=0.5,
                                conversation_speed=1.0,
                                finished_speaking_sensitivity=0.5,
                                initial_message_delay=0,
                                organization=scenario.organization,
                                workspace=scenario.workspace,
                            )
                            scenario.simulator_agent = simulator_agent
                            scenario.save(update_fields=["simulator_agent"])

                        simulator_agent_cache[scenario_id] = simulator_agent
                    else:
                        simulator_agent = simulator_agent_cache[scenario_id]

                    base_prompt = simulator_agent.prompt

                    # Step 2: Handle dataset scenario - process rows until batch is full
                    if scenario.dataset:
                        # Parse dataset to get all row IDs
                        all_row_ids = test_executor._parse_dataset_scenario(scenario)

                        # Get unprocessed row_ids for this scenario
                        processed_rows = processed_row_ids_by_scenario.get(
                            scenario_id, set()
                        )
                        remaining_row_ids = [
                            row_id
                            for row_id in all_row_ids
                            if str(row_id) not in processed_rows
                        ]

                        # Process remaining rows until batch is full
                        for row_id in remaining_row_ids:
                            if len(batched_call_executions) > BATCH_SIZE:
                                has_more = True
                                break

                            # Get row data and generate dynamic prompt
                            row_data_info = (
                                test_executor._get_row_data_and_generate_prompt(
                                    row_id=row_id,
                                    base_prompt=base_prompt,
                                    agent_version=selected_version,
                                )
                            )

                            system_prompt = row_data_info.get(
                                "dynamic_prompt", base_prompt
                            )

                            # Create CallExecution with proper metadata
                            call_execution = CallExecution(
                                test_execution=test_execution,
                                scenario=scenario,
                                phone_number="",  # Not applicable for chat
                                status=CallExecution.CallStatus.PENDING,
                                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                                agent_version=selected_version,
                                row_id=row_id,
                                call_metadata={
                                    "call_direction": interaction_direction,
                                    "call_channel": "chat",
                                    "row_id": row_id,
                                    "row_data": row_data_info.get("row_data", {}),
                                    "dataset_id": row_data_info.get("dataset_id"),
                                    "base_prompt": base_prompt,
                                    "agent_description": agent_definition.description,
                                    "dynamic_prompt": row_data_info.get(
                                        "dynamic_prompt"
                                    ),
                                    "language": "en",
                                    "initial_message": simulator_agent.initial_message,
                                    "voice_name": simulator_agent.voice_name,
                                    "conversation_speed": simulator_agent.conversation_speed,
                                    "interrupt_sensitivity": simulator_agent.interrupt_sensitivity,
                                    "finished_speaking_sensitivity": simulator_agent.finished_speaking_sensitivity,
                                    "max_call_duration_in_minutes": simulator_agent.max_call_duration_in_minutes,
                                    "initial_message_delay": simulator_agent.initial_message_delay,
                                    "system_prompt": system_prompt,  # Store enhanced prompt
                                },
                            )
                            batched_call_executions.append(call_execution)
                            processed_scenarios_in_batch.add(scenario_id)

                    else:
                        # No dataset - create single CallExecution for scenario (if not already processed)
                        if scenario_id not in processed_scenario_ids:
                            if len(batched_call_executions) >= BATCH_SIZE:
                                # This scenario still waits for the next page.
                                has_more = True
                                break

                            call_execution = CallExecution(
                                test_execution=test_execution,
                                scenario=scenario,
                                phone_number="",  # Not applicable for chat
                                status=CallExecution.CallStatus.PENDING,
                                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                                agent_version=selected_version,
                                call_metadata={
                                    "call_direction": interaction_direction,
                                    "call_channel": "chat",
                                    "base_prompt": base_prompt,
                                    "agent_description": agent_definition.description,
                                    "dynamic_prompt": base_prompt,  # No enhancement
                                    "language": "en",
                                    "initial_message": simulator_agent.initial_message,
                                    "voice_name": simulator_agent.voice_name,
                                    "conversation_speed": simulator_agent.conversation_speed,
                                    "interrupt_sensitivity": simulator_agent.interrupt_sensitivity,
                                    "finished_speaking_sensitivity": simulator_agent.finished_speaking_sensitivity,
                                    "max_call_duration_in_minutes": simulator_agent.max_call_duration_in_minutes,
                                    "initial_message_delay": simulator_agent.initial_message_delay,
                                    "system_prompt": base_prompt,  # Use base prompt
                                },
                            )
                            batched_call_executions.append(call_execution)
                            processed_scenarios_in_batch.add(scenario_id)

                except Scenarios.DoesNotExist:
                    logger.warning(f"Scenario {scenario_id} not found, skipping")
                    continue
                except Exception as e:
                    logger.exception(
                        f"Error processing scenario {scenario_id}: {str(e)}"
                    )
                    continue

            if not batched_call_executions:
                return self.gm.bad_request(
                    "No remaining call executions to create. All scenarios and rows have been processed."
                )

            # Bulk create CallExecution records
            bulk_call_executions_created = CallExecution.objects.bulk_create(
                batched_call_executions, batch_size=BATCH_SIZE + 1
            )

            call_execution_ids = [str(ce.id) for ce in bulk_call_executions_created]

            # An SDK pages its chats, so an earlier page may already have
            # settled the run, or failed it with every chat on that page. These
            # chats could then not start: back in transport, they can, and the
            # roll-up counts them too. Its earlier end and the reason for it go,
            # or the finished run would still show them. A stopped run stays
            # stopped.
            TestExecution.objects.filter(
                id=test_execution.id,
                status__in=[
                    TestExecution.ExecutionStatus.EVALUATING,
                    TestExecution.ExecutionStatus.COMPLETED,
                    TestExecution.ExecutionStatus.FAILED,
                ],
            ).update(
                status=TestExecution.ExecutionStatus.RUNNING,
                completed_at=None,
                error_reason=None,
            )

            logger.info(
                f"Bulk created {len(bulk_call_executions_created)} call executions for chat. "
                f"hasMore: {has_more}"
            )

            return self.gm.success_response(
                {
                    "call_execution_ids": call_execution_ids,
                    "has_more": has_more,
                    "batched_scenarios": list(processed_scenarios_in_batch),
                }
            )

        except Exception as e:
            logger.exception(f"Error getting test execution: {str(e)}")
            return self.gm.internal_server_error_response(
                "Failed to fetch scenarios batch for chat execution"
            )


class ChatSendMessageView(APIView):
    """
    API View to send a message to a chat execution
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @staticmethod
    def _release_start_claim(call_execution_id, claimed_at, own_start, moved=False):
        """Clear a start this initiate wrote (its claim, or initiate_chat's
        own start, `own_start`) when it stored no message, so the call can
        be initiated again. Only those two values are cleared, never a start
        another initiate wrote. Runs for any failure, including one after
        initiate_chat wrote its own start. If the release itself fails, the
        claim is taken as abandoned once CHAT_START_CLAIM_TIMEOUT passes,
        also on a call the failed initiate left FAILED, provided its run is
        still open then (see _is_retryable_failed_start). A claim that
        `moved` a failed start to PENDING puts FAILED back, only while the
        row is still PENDING on this claim: any other write since wins."""
        if moved:
            try:
                CallExecution.objects.filter(
                    ~Exists(_messages_since(claimed_at)),
                    id=call_execution_id,
                    started_at=claimed_at,
                    status=CallExecution.CallStatus.PENDING,
                    completed_at__isnull=True,
                ).update(status=CallExecution.CallStatus.FAILED, started_at=None)
            except DatabaseError:
                logger.exception(
                    "chat_start_claim_restore_failed",
                    call_execution_id=str(call_execution_id),
                )
        try:
            CallExecution.objects.filter(
                ~Exists(_messages_since(claimed_at)),
                id=call_execution_id,
                started_at__in=[claimed_at, own_start],
            ).update(started_at=None)
        except DatabaseError:
            logger.exception(
                "chat_start_claim_release_failed",
                call_execution_id=str(call_execution_id),
            )

    @validated_request(
        request_serializer=SendChatRequestSerializer,
        responses={
            200: ChatSendMessageResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, call_execution_id, *args, **kwargs):
        """Send a message to a chat execution.

        Pass a fresh canonical UUIDv4 in ``Idempotency-Key`` for each new send
        to make retries within the same chat session idempotent.
        """
        try:
            user_organization = get_request_organization(request)
            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            is_internal_runner = getattr(request.user, "is_internal_service", False)
            asks_initiate = (request.validated_data or {}).get("initiate_chat") is True
            calls_qs = (
                CallExecution.objects.all()
                if is_internal_runner
                else exclude_platform_owned_calls(
                    CallExecution.objects.all(),
                    exclude_prompt=not asks_initiate,
                )
            )
            call_execution = get_object_or_404(
                calls_qs,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                deleted=False,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            if (
                call_execution.simulation_call_type
                != CallExecution.SimulationCallType.TEXT
            ):
                return self.gm.bad_request("Call execution is not a chat execution")

            # A hosted call's transcript is the runner's alone: refused in
            # every status and before any write, so no client turn or tool
            # call is stored as the agent's, or graded.
            if _is_hosted_call(call_execution):
                return self.gm.custom_error_response(
                    409,
                    "This chat is run by the hosted runner and cannot be "
                    "started or sent to here.",
                )

            send_options: dict[str, Any] = {}
            raw_send_key = request.headers.get("Idempotency-Key")
            if raw_send_key is not None:
                try:
                    if len(raw_send_key) != 36:
                        raise ValueError
                    send_key = UUID(raw_send_key)
                    if str(send_key) != raw_send_key or send_key.version != 4:
                        raise ValueError
                except ValueError:
                    return self.gm.bad_request(
                        "Idempotency-Key must be a canonical UUIDv4"
                    )
                send_options["sdk_send_key"] = send_key

            request_data = request.validated_data

            if (
                request_data is None
                or (isinstance(request_data, dict) and not request_data)
                or len(request_data) == 0
            ):
                return self.gm.bad_request(
                    "Request data is required and must be of type SendChatRequest"
                )

            try:
                chat_request = SendChatRequest(**request_data)
            except ValidationError as e:
                logger.error(f"Invalid SendChatRequest data: {str(e)}")

                error_messages = []
                for error in e.errors():
                    field = " -> ".join(str(loc) for loc in error.get("loc", []))
                    msg = error.get("msg", "Validation error")
                    error_type = error.get("type", "unknown")
                    error_messages.append(f"{field}: {msg} (type: {error_type})")
                error_details = "; ".join(error_messages) if error_messages else str(e)
                return self.gm.bad_request(
                    f"Invalid request data format. Expected SendChatRequest schema. Errors: {error_details}"
                )

            asks_initiate = bool(chat_request.initiate_chat)
            retries_failed_start = asks_initiate and _is_retryable_failed_start(
                call_execution
            )
            # A finished call takes no further messages, whether the request
            # starts the chat or continues it. Refused before anything is
            # written. The trusted internal runner is not refused, and neither
            # is an initiate of a start that failed (see
            # _is_retryable_failed_start): it may be initiated again.
            # A retry's claim holds its failed start PENDING: a send is refused.
            in_retry_claim = not asks_initiate and _is_moved_retry_claim(call_execution)
            terminal_refusal = (
                not is_internal_runner
                and not retries_failed_start
                and (is_terminal_call(call_execution) or in_retry_claim)
            )
            if terminal_refusal:
                if "sdk_send_key" in send_options and not asks_initiate:
                    replay = lookup_sdk_chat_send(
                        call_execution=call_execution,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                        workspace=request.workspace,
                        sdk_send_key=send_options["sdk_send_key"],
                        messages=chat_request.messages or [],
                        metrics=chat_request.metrics,
                    )
                    if replay is not None:
                        response_data = ChatSendMessageViewResponse(
                            input_message=replay["input_message"],
                            output_message=replay["output_message"],
                            message_history=replay["message_history"],
                            chat_ended=replay["chat_ended"],
                        )
                        return self.gm.success_response(
                            response_data.model_dump(exclude_none=True)
                        )
                return self.gm.custom_error_response(409, FINISHED_CALL_WRITE_REFUSAL)

            if chat_request.initiate_chat:
                # A started chat is not initiated again: that would move
                # started_at past the turns already stored, and the charge
                # counts only messages stored since started_at. Checked before
                # any write. Prompt chats start only through
                # run_single_prompt_chat, which calls initiate_chat itself, so
                # they are refused here in every status: a rerun resets a
                # running prompt call to PENDING with no started_at while its
                # attempt still runs. A rerun of an SDK chat resets the call
                # to PENDING with no started_at, so it can start again.
                started_statuses = (
                    CallExecution.CallStatus.ONGOING,
                    CallExecution.CallStatus.ANALYZING,
                    CallExecution.CallStatus.COMPLETED,
                    CallExecution.CallStatus.CANCELLED,
                )
                source_type = call_execution.test_execution.run_test.source_type
                # A start claim left behind by an initiate that never finished
                # may be claimed again (see _is_abandoned_claim).
                started_at = call_execution.started_at
                abandoned_claim = started_at is not None and _is_abandoned_claim(
                    call_execution.id, started_at
                )
                if (
                    (started_at is not None and not abandoned_claim)
                    or call_execution.status in started_statuses
                    or source_type == RunTest.SourceTypes.PROMPT
                ):
                    return self.gm.custom_error_response(
                        409, "This chat has already started."
                    )

                run_statuses = [
                    TestExecution.ExecutionStatus.RUNNING,
                    TestExecution.ExecutionStatus.EVALUATING,
                    TestExecution.ExecutionStatus.PENDING,
                ]
                if call_execution.test_execution.status not in run_statuses:
                    return self.gm.bad_request(
                        "Test execution is not running, evaluating, or pending so no call to be made"
                    )

                # The check above reads an unlocked row: claim the first start
                # in one UPDATE, so two first initiates cannot both start the
                # chat (the later one would move started_at past turns stored
                # under the earlier one). The claim matches the start that was
                # read (none, or an abandoned claim) and holds only while no
                # message is stored since it. initiate_chat then writes its own
                # start before its first message, as on the prompt path. The
                # claim also matches the completed_at that was read, so a call
                # a sweep closed after the read is not claimed. A retried failed
                # start, or a stranded claim of one, is claimed PENDING: an outside
                # FAILED breaks initiate_chat's fence; the release restores it.
                claimed_at = timezone.now()
                moved = _is_moved_retry_claim(call_execution) or (
                    call_execution.status == CallExecution.CallStatus.FAILED
                    and call_execution.completed_at is None
                )
                claim: dict[str, Any] = {"started_at": claimed_at}
                if moved:
                    claim["status"] = CallExecution.CallStatus.PENDING
                claim_qs = CallExecution.objects.filter(
                    ~Exists(_messages_since(OuterRef("started_at"))),
                    id=call_execution.id,
                    status=call_execution.status,
                    started_at=started_at,
                    completed_at=call_execution.completed_at,
                )
                if not is_internal_runner:
                    claim_qs = exclude_platform_owned_calls(claim_qs)
                claimed = claim_qs.update(**claim)
                if not claimed and _is_moved_retry_claim(call_execution):
                    # The chat timeout sweep may have put this stranded claim
                    # back to its failed start since the read: claim that, only
                    # while the run is open (its roll-up may have failed it).
                    run_open = TestExecution.all_objects.filter(
                        id=OuterRef("test_execution_id"), status__in=run_statuses
                    )
                    retry_claim_qs = CallExecution.objects.filter(
                        Exists(run_open),
                        id=call_execution.id,
                        status=CallExecution.CallStatus.FAILED,
                        started_at__isnull=True,
                        completed_at__isnull=True,
                    )
                    if not is_internal_runner:
                        retry_claim_qs = exclude_platform_owned_calls(retry_claim_qs)
                    claimed = retry_claim_qs.update(**claim)
                if not claimed:
                    if (
                        not is_internal_runner
                        and not exclude_platform_owned_calls(
                            CallExecution.objects.filter(
                                id=call_execution.id, deleted=False
                            )
                        ).exists()
                    ):
                        return self.gm.not_found("Call execution not found")
                    return self.gm.custom_error_response(
                        409, "This chat has already started."
                    )
                for name, value in claim.items():
                    setattr(call_execution, name, value)

                message = None
                try:
                    message = initiate_chat(
                        call_execution=call_execution,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                        workspace=request.workspace,
                        claimed_at=claimed_at,
                    )
                except ChatStartClaimLost:
                    # Another initiate took over the claim and owns the start.
                    return self.gm.custom_error_response(
                        409, "This chat has already started."
                    )
                finally:
                    if message is None:
                        self._release_start_claim(
                            call_execution.id,
                            claimed_at,
                            call_execution.started_at,
                            moved,
                        )
                if message is None:
                    return self.gm.bad_request("Failed to initiate chat")

                # Convert Pydantic model to dict for JSON serialization
                response_data = ChatSendMessageViewResponse(
                    output_message=message, message_history=message
                )
                return self.gm.success_response(
                    response_data.model_dump(exclude_none=True)
                )

            if call_execution.test_execution.status not in [
                TestExecution.ExecutionStatus.RUNNING,
                TestExecution.ExecutionStatus.EVALUATING,
            ]:
                if "sdk_send_key" in send_options:
                    replay = lookup_sdk_chat_send(
                        call_execution=call_execution,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                        workspace=request.workspace,
                        sdk_send_key=send_options["sdk_send_key"],
                        messages=chat_request.messages or [],
                        metrics=chat_request.metrics,
                    )
                    if replay is not None:
                        response_data = ChatSendMessageViewResponse(
                            input_message=replay["input_message"],
                            output_message=replay["output_message"],
                            message_history=replay["message_history"],
                            chat_ended=replay["chat_ended"],
                        )
                        return self.gm.success_response(
                            response_data.model_dump(exclude_none=True)
                        )
                return self.gm.bad_request(
                    "Test execution is not running or evaluating so no call to be made"
                )

            if not chat_request.messages:
                return self.gm.bad_request("Messages are required")

            # Validate that messages are not empty
            for msg in chat_request.messages:
                if not msg.content or (
                    isinstance(msg.content, str) and not msg.content.strip()
                ):
                    logger.warning(
                        "empty_message_rejected",
                        call_execution_id=str(call_execution.id),
                        role=msg.role if hasattr(msg, "role") else "unknown",
                    )
                    return self.gm.bad_request("Empty messages are not allowed")

            if not is_internal_runner:
                # Recheck platform ownership and terminal status under a lock on
                # the call row only, so a send never waits on run-level work.
                with transaction.atomic():
                    locked_call = (
                        exclude_platform_owned_calls(
                            CallExecution.objects.select_for_update(of=("self",))
                        )
                        .filter(
                            id=call_execution.id,
                            deleted=False,
                            test_execution__run_test__organization=user_organization,
                            test_execution__run_test__deleted=False,
                        )
                        .first()
                    )
                    if locked_call is None:
                        return self.gm.not_found("Call execution not found")
                    if is_terminal_call(locked_call) or _is_moved_retry_claim(
                        locked_call
                    ):
                        if "sdk_send_key" in send_options:
                            replay = lookup_sdk_chat_send(
                                call_execution=call_execution,
                                organization=getattr(request, "organization", None)
                                or request.user.organization,
                                workspace=request.workspace,
                                sdk_send_key=send_options["sdk_send_key"],
                                messages=chat_request.messages,
                                metrics=chat_request.metrics,
                            )
                            if replay is not None:
                                response_data = ChatSendMessageViewResponse(
                                    input_message=replay["input_message"],
                                    output_message=replay["output_message"],
                                    message_history=replay["message_history"],
                                    chat_ended=replay["chat_ended"],
                                )
                                return self.gm.success_response(
                                    response_data.model_dump(exclude_none=True)
                                )
                        return self.gm.custom_error_response(
                            409, FINISHED_CALL_WRITE_REFUSAL
                        )

            response = send_message_to_chat(
                call_execution=call_execution,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                workspace=request.workspace,
                messages=chat_request.messages,
                metrics=chat_request.metrics,
                final_turn=bool(chat_request.final_turn),
                **send_options,
            )
            if response is None:
                return self.gm.bad_request("Failed to send message")

            # Convert Pydantic model to dict for JSON serialization
            response_data = ChatSendMessageViewResponse(
                input_message=response["input_message"],
                output_message=response["output_message"],
                message_history=response["message_history"],
                chat_ended=response["chat_ended"],
            )
            return self.gm.success_response(response_data.model_dump(exclude_none=True))

        except (CallExecution.DoesNotExist, Http404):
            return self.gm.not_found("Call execution not found")
        except SDKPromptChatSendOutcomeUnknown as e:
            return self.gm.custom_error_response(
                status.HTTP_409_CONFLICT, str(e), code=e.code
            )
        except SDKPromptChatSendConflict as e:
            return self.gm.bad_request(str(e))
        except ValidationError as e:
            return self.gm.bad_request(
                f"Invalid request data format. Expected SendChatRequest schema. Errors: {str(e)}"
            )
        except Exception as e:
            logger.exception(f"Error sending message to chat execution: {str(e)}")
            return self.gm.internal_server_error_response(
                f"Failed to send message: {str(e)}"
            )


class ChatSDKCodeView(APIView):
    """
    API View to get the SDK code template with placeholders filled in
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: ChatSDKCodeResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_id, *args, **kwargs):
        """Get the SDK code with placeholders filled"""
        try:
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.bad_request("Organization not found for the user")

            # Get run_test by ID (scoped by workspace + org)
            try:
                run_test = RunTest.objects.get(
                    run_test_workspace_filter(request),
                    id=run_test_id,
                    organization=user_organization,
                    deleted=False,
                )
            except RunTest.DoesNotExist:
                return self.gm.not_found("Run test not found")

            # The SDK defaults to Future AGI Cloud: off it, name this install's
            # API next to the keys.
            rendered_code = CHAT_SDK_CODE.format(
                run_id=run_test.id, base_url_export=sdk_base_url_export()
            )

            return self.gm.success_response(
                {
                    "installation_guide": INSTALLATION_GUIDE,
                    "sdk_code": rendered_code,
                    "run_test_id": str(run_test.id),
                    "run_test_name": run_test.name,
                }
            )

        except Exception as e:
            logger.exception(f"Error generating SDK code: {str(e)}")
            return self.gm.bad_request(f"Failed to generate SDK code: {str(e)}")
