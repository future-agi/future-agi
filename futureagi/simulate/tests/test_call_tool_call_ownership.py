"""Regression tests for per-call tool-call ownership on concurrent chat calls (TH-14924)."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework import status

from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.services import hosted_harness_ingestion as ingestion
from simulate.services import run_traces_v3
from simulate.services.agent_setup import store_agent
from simulate.services.call_provider import (
    HOSTED_TARGET_PROVIDER,
    call_agent_provider,
    call_agent_provider_expression,
)
from simulate.services.tool_call_ownership import HARNESS_TOOL_TRACE_EXECUTION_KEY
from simulate.tests.test_agent_setup_service import source_agent
from tracer.services.simulation_project import ensure_simulation_project

pytestmark = pytest.mark.django_db

CALL_DETAIL_URL = "/simulate/v3/call-executions/{}/"
RUN_TRACES_URL = "/simulate/v3/test-executions/{}/traces/"


def _put_artifact(
    storage,
    job: HostedHarnessJob,
    *,
    scenario_key: str,
    kind: str,
    payload_bytes: bytes,
    content_type: str = "application/json",
) -> HostedHarnessArtifact:
    digest = hashlib.sha256(payload_bytes).hexdigest()
    object_key = f"alk-harness/{job.id}/{scenario_key}/{kind}-{digest[:12]}"
    storage.objects[object_key] = payload_bytes
    return HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        scenario_key=scenario_key,
        kind=kind,
        sha256=digest,
        size=len(payload_bytes),
        content_type=content_type,
        object_key=object_key,
    )


def _jsonl_bytes(rows: list[dict]) -> bytes:
    return ("\n".join(json.dumps(row) for row in rows) + "\n").encode("utf-8")


def _make_chat_run(
    organization,
    workspace,
    *,
    provider: str | None = None,
    scenario_count: int = 2,
) -> tuple[
    AgentDefinition,
    TestExecution,
    HostedHarnessJob,
    HostedHarnessAttempt,
    Scenarios,
]:
    agent = AgentDefinition.objects.create(
        agent_name=f"Chat Agent {uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider=provider,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    simulator_agent = SimulatorAgent.objects.create(
        name=f"Chat Sim {uuid.uuid4().hex[:6]}",
        prompt="You are a simulated customer.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Concurrent Chat Run",
        agent_definition=agent,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        simulator_agent=simulator_agent,
        agent_definition=agent,
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest="digest",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=scenario_count,
        payload={},
        run_test=run_test,
        test_execution=test_execution,
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    scenario = Scenarios.objects.create(
        name="Concurrent Order Inquiry",
        description="Check order status",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    return agent, test_execution, job, attempt, scenario


def _allocate_chat_call(
    *,
    job: HostedHarnessJob,
    test_execution: TestExecution,
    scenario: Scenarios,
    scenario_key: str,
    trial_index: int = 1,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    as_scenario_registration: bool = False,
) -> tuple[CallExecution, HostedHarnessExecution | HostedHarnessScenario]:
    call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        started_at=started_at,
        ended_at=ended_at,
    )
    source_scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key=scenario_key,
        scenario=scenario,
        call_execution=call,
    )
    if as_scenario_registration:
        return call, source_scenario
    allocation = HostedHarnessExecution.no_workspace_objects.create(
        job=job,
        source_scenario=source_scenario,
        execution_key=scenario_key,
        trial_index=trial_index,
        call_execution=call,
    )
    return call, allocation


def _transcript_payload(
    *,
    customer_text: str,
    agent_text: str,
    customer_at: float,
    agent_at: float,
    agent_attempted: int,
    extra: dict | None = None,
    world_actions: list[dict] | None = None,
    state_changes: list[dict] | None = None,
    agent_tool_calls: list[dict] | None = None,
) -> dict:
    assistant_message: dict = {
        "role": "assistant",
        "content": agent_text,
        "at": agent_at,
    }
    if agent_tool_calls is not None:
        assistant_message["tool_calls"] = agent_tool_calls
    if state_changes is None:
        state_changes = [
            {
                "who": "agent",
                "name": "the agent",
                "attempted": agent_attempted,
                "read": agent_attempted,
                "committed": 0,
                "faulted": 0,
                "refused": 0,
                "duplicate": 0,
                "no_change": agent_attempted == 0,
            }
        ]
    payload: dict = {
        "messages": [
            {"role": "user", "content": customer_text, "at": customer_at},
            assistant_message,
        ],
        "world_actors": {
            "door": True,
            "actions": world_actions or [],
            "state_changes": state_changes,
            "records": {"changes": [], "skipped": [], "truncated": 0},
        },
    }
    if extra:
        payload.update(extra)
    return payload


def _receipt_body(
    *,
    started_at: str,
    ended_at: str,
    transcript_sha256: str,
    target_metrics: dict | None = None,
) -> dict:
    call_block: dict = {
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_ms": 20_000,
        "turns": 2,
        "recording_artifacts": [],
        "transcript_artifact": f"sha256:{transcript_sha256}",
    }
    if target_metrics is not None:
        call_block["target_metrics"] = target_metrics
    return {
        "status": "passed",
        "call": call_block,
        "sub_goals": [],
        "evaluations": [],
    }


@pytest.mark.parametrize(
    "identifier_mode",
    [
        "call_execution_id",
        "binding_token",
        "trace_id",
        "provider_call_id",
        "execution_key",
    ],
)
def test_concurrent_chat_calls_keep_only_their_own_tool_calls_by_identifier(
    auth_client, organization, workspace, storage, identifier_mode
):
    _, test_execution, job, attempt, scenario = _make_chat_run(organization, workspace)
    call_alpha, alloc_alpha = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="scenario-alpha",
    )
    call_beta, alloc_beta = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="scenario-beta",
        as_scenario_registration=identifier_mode == "execution_key",
    )

    # Overlapping timing: both calls run simultaneously during 1700000000..1700000022.
    alpha_start = 1700000000.0
    beta_start = 1700000002.0
    alpha_extra: dict = {}
    beta_extra: dict = {}
    alpha_metrics: dict | None = None
    beta_metrics: dict | None = None

    if identifier_mode == "call_execution_id":
        alpha_tag = {"call_execution_id": str(call_alpha.id)}
        beta_tag = {"call_execution_id": str(call_beta.id)}
    elif identifier_mode == "binding_token":
        alpha_extra = {"binding_token": "bind-alpha-01"}
        beta_extra = {"alk_binding": "bind-beta-02"}
        alpha_tag = {"binding_token": "bind-alpha-01"}
        beta_tag = {"alk_binding": "bind-beta-02"}
    elif identifier_mode == "trace_id":
        alpha_extra = {"trace_id": "trace-alpha-01"}
        beta_extra = {"trace_ids": ["trace-beta-02"]}
        alpha_tag = {"trace_id": "trace-alpha-01"}
        beta_tag = {"trace_id": "trace-beta-02"}
    elif identifier_mode == "provider_call_id":
        alpha_metrics = {"provider_call_id": "prov-alpha-01"}
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"ev-{uuid.uuid4().hex[:12]}",
            attempt=attempt,
            sequence=1,
            stage="running",
            event_type="call_connected",
            payload={
                "scenario_key": "scenario-beta",
                "provider_call_id": "prov-beta-02",
            },
            digest="sha256:" + "1" * 64,
            emitted_at=timezone.now(),
            accepted=True,
        )
        alpha_tag = {"provider_call_id": "prov-alpha-01"}
        beta_tag = {"provider_call_id": "prov-beta-02"}
    else:
        alpha_tag = {"execution_key": "scenario-alpha"}
        beta_tag = {"execution_key": "scenario-beta"}

    interleaved_world_actions = [
        {
            "actor_id": "warehouse",
            "actor_name": "Warehouse",
            "name": "pack_order",
            "outcome": "committed",
            "at": alpha_start + 5.0,
            **alpha_tag,
        },
        {
            "actor_id": "billing",
            "actor_name": "Billing",
            "name": "cancel_invoice",
            "outcome": "committed",
            "at": beta_start + 6.0,
            **beta_tag,
        },
    ]
    interleaved_state_changes = [
        {
            "who": "agent",
            "name": "the agent",
            "attempted": 2,
            "read": 2,
            "committed": 0,
            "faulted": 0,
            "refused": 0,
            "duplicate": 0,
            "no_change": False,
            **alpha_tag,
        },
        {
            "who": "agent",
            "name": "the agent",
            "attempted": 1,
            "read": 1,
            "committed": 0,
            "faulted": 0,
            "refused": 0,
            "duplicate": 0,
            "no_change": False,
            **beta_tag,
        },
    ]
    interleaved_message_tool_calls = [
        {
            "name": "lookup_order",
            "arguments": {"id": "A-100"},
            **alpha_tag,
        },
        {
            "name": "lookup_subscription",
            "arguments": {"id": "B-200"},
            **beta_tag,
        },
    ]

    alpha_transcript = _put_artifact(
        storage,
        job,
        scenario_key="scenario-alpha",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="Check order A-100",
                agent_text="Order A-100 is packed.",
                customer_at=alpha_start,
                agent_at=alpha_start + 12.0,
                agent_attempted=2,
                extra=alpha_extra,
                world_actions=interleaved_world_actions,
                state_changes=interleaved_state_changes,
                agent_tool_calls=interleaved_message_tool_calls,
            )
        ).encode("utf-8"),
    )
    beta_transcript = _put_artifact(
        storage,
        job,
        scenario_key="scenario-beta",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="Cancel subscription B-200",
                agent_text="Subscription B-200 is canceled.",
                customer_at=beta_start,
                agent_at=beta_start + 14.0,
                agent_attempted=1,
                extra=beta_extra,
                world_actions=list(reversed(interleaved_world_actions)),
                state_changes=list(reversed(interleaved_state_changes)),
                agent_tool_calls=list(reversed(interleaved_message_tool_calls)),
            )
        ).encode("utf-8"),
    )

    interleaved_rows = [
        {
            "name": "lookup_order",
            "arguments": {"id": "A-100"},
            "at": alpha_start + 3.0,
            **alpha_tag,
        },
        {
            "name": "lookup_subscription",
            "arguments": {"id": "B-200"},
            "at": beta_start + 4.0,
            **beta_tag,
        },
        {
            "name": "check_shipment",
            "arguments": {"id": "A-100"},
            "at": alpha_start + 7.5,
            **alpha_tag,
        },
    ]
    _put_artifact(
        storage,
        job,
        scenario_key="scenario-alpha",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(interleaved_rows),
        content_type="application/x-ndjson",
    )
    # Distinct byte order for scenario-beta so both artifacts exist independently.
    _put_artifact(
        storage,
        job,
        scenario_key="scenario-beta",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(list(reversed(interleaved_rows))),
        content_type="application/x-ndjson",
    )

    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(
            alloc_alpha,
            _receipt_body(
                started_at="2023-11-14T22:13:20Z",
                ended_at="2023-11-14T22:13:40Z",
                transcript_sha256=alpha_transcript.sha256,
                target_metrics=alpha_metrics,
            ),
        )
        ingestion._apply_receipt_to_call(
            alloc_beta,
            _receipt_body(
                started_at="2023-11-14T22:13:22Z",
                ended_at="2023-11-14T22:13:42Z",
                transcript_sha256=beta_transcript.sha256,
                target_metrics=beta_metrics,
            ),
        )

    call_alpha.refresh_from_db()
    call_beta.refresh_from_db()
    alpha_metadata = call_alpha.call_metadata
    beta_metadata = call_beta.call_metadata
    assert "harness_execution_key" not in alpha_metadata
    assert "harness_execution_key" not in beta_metadata
    assert alpha_metadata[HARNESS_TOOL_TRACE_EXECUTION_KEY] == "scenario-alpha"
    assert beta_metadata[HARNESS_TOOL_TRACE_EXECUTION_KEY] == "scenario-beta"

    alpha_response = auth_client.get(CALL_DETAIL_URL.format(call_alpha.id))
    beta_response = auth_client.get(CALL_DETAIL_URL.format(call_beta.id))
    assert alpha_response.status_code == status.HTTP_200_OK, alpha_response.data
    assert beta_response.status_code == status.HTTP_200_OK, beta_response.data

    alpha_data = alpha_response.json()
    beta_data = beta_response.json()

    alpha_agent_calls = [
        item for item in alpha_data["function_calls"] if item["kind"] == "agent_call"
    ]
    alpha_world_actions = [
        item
        for item in alpha_data["function_calls"]
        if item["kind"] == "world_actor_action"
    ]
    alpha_reply_tools = alpha_data["transcript"][1]["content"][0]["tool_calls"]
    alpha_state_changes = alpha_data["trial_state"]["state_changes"]
    assert [turn["speaker_role"] for turn in alpha_data["transcript"]] == [
        "user",
        "assistant",
    ]
    assert [turn["start_time_ms"] for turn in alpha_data["transcript"]] == [0, 12000]
    assert [item["name"] for item in alpha_reply_tools] == ["lookup_order"]
    assert [item["name"] for item in alpha_agent_calls] == [
        "lookup_order",
        "check_shipment",
    ]
    assert [item["start_time_ms"] for item in alpha_agent_calls] == [3000, 7500]
    assert [item["name"] for item in alpha_world_actions] == ["pack_order"]
    assert [item["start_time_ms"] for item in alpha_world_actions] == [5000]
    assert alpha_data["tool_call_count"] == 2
    assert [item["attempted"] for item in alpha_state_changes] == [2]

    beta_agent_calls = [
        item for item in beta_data["function_calls"] if item["kind"] == "agent_call"
    ]
    beta_world_actions = [
        item
        for item in beta_data["function_calls"]
        if item["kind"] == "world_actor_action"
    ]
    beta_reply_tools = beta_data["transcript"][1]["content"][0]["tool_calls"]
    beta_state_changes = beta_data["trial_state"]["state_changes"]
    assert [turn["speaker_role"] for turn in beta_data["transcript"]] == [
        "user",
        "assistant",
    ]
    assert [turn["start_time_ms"] for turn in beta_data["transcript"]] == [0, 14000]
    assert [item["name"] for item in beta_reply_tools] == ["lookup_subscription"]
    assert [item["name"] for item in beta_agent_calls] == ["lookup_subscription"]
    assert [item["start_time_ms"] for item in beta_agent_calls] == [4000]
    assert [item["name"] for item in beta_world_actions] == ["cancel_invoice"]
    assert [item["start_time_ms"] for item in beta_world_actions] == [6000]
    assert beta_data["tool_call_count"] == 1
    assert [item["attempted"] for item in beta_state_changes] == [1]


def test_deduped_shared_tool_trace_artifact_isolates_concurrent_chat_calls(
    auth_client, organization, workspace, storage
):
    _, test_execution, job, _, scenario = _make_chat_run(organization, workspace)
    call_alpha, alloc_alpha = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="dedup-alpha",
    )
    call_beta, alloc_beta = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="dedup-beta",
    )

    alpha_start = 1700001000.0
    beta_start = 1700001001.0
    alpha_transcript = _put_artifact(
        storage,
        job,
        scenario_key="dedup-alpha",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="Alpha question",
                agent_text="Alpha reply",
                customer_at=alpha_start,
                agent_at=alpha_start + 8.0,
                agent_attempted=1,
            )
        ).encode("utf-8"),
    )
    beta_transcript = _put_artifact(
        storage,
        job,
        scenario_key="dedup-beta",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="Beta question",
                agent_text="Beta reply",
                customer_at=beta_start,
                agent_at=beta_start + 9.0,
                agent_attempted=1,
            )
        ).encode("utf-8"),
    )

    # Identical bytes stored once under dedup-alpha due to (job, sha256) dedup.
    _put_artifact(
        storage,
        job,
        scenario_key="dedup-alpha",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(
            [
                {
                    "name": "alpha_only_tool",
                    "at": alpha_start + 2.0,
                    "call_execution_id": str(call_alpha.id),
                },
                {
                    "name": "beta_only_tool",
                    "at": beta_start + 3.0,
                    "call_execution_id": str(call_beta.id),
                },
            ]
        ),
        content_type="application/x-ndjson",
    )

    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(
            alloc_alpha,
            _receipt_body(
                started_at="2023-11-14T22:30:00Z",
                ended_at="2023-11-14T22:30:10Z",
                transcript_sha256=alpha_transcript.sha256,
            ),
        )
        ingestion._apply_receipt_to_call(
            alloc_beta,
            _receipt_body(
                started_at="2023-11-14T22:30:01Z",
                ended_at="2023-11-14T22:30:11Z",
                transcript_sha256=beta_transcript.sha256,
            ),
        )

    alpha_data = auth_client.get(CALL_DETAIL_URL.format(call_alpha.id)).json()
    beta_data = auth_client.get(CALL_DETAIL_URL.format(call_beta.id)).json()

    assert [item["name"] for item in alpha_data["function_calls"]] == [
        "alpha_only_tool"
    ]
    assert alpha_data["tool_call_count"] == 1
    assert [item["name"] for item in beta_data["function_calls"]] == ["beta_only_tool"]
    assert beta_data["tool_call_count"] == 1


def test_concurrent_zero_tool_call_chat_ignores_foreign_rows_and_preserves_world_state(
    auth_client, organization, workspace, storage
):
    _, test_execution, job, _, scenario = _make_chat_run(organization, workspace)
    call_quiet, alloc_quiet = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="quiet-chat",
    )
    call_busy, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="busy-chat",
    )

    quiet_start = 1700002000.0
    quiet_transcript = _put_artifact(
        storage,
        job,
        scenario_key="quiet-chat",
        kind="transcript",
        payload_bytes=json.dumps(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "What are your hours?",
                        "at": quiet_start,
                    },
                    {
                        "role": "assistant",
                        "content": "We are open 9 to 5.",
                        "at": quiet_start + 4.0,
                    },
                ],
                "world_actors": {
                    "actions": [],
                    "state_changes": [
                        {
                            "who": "agent",
                            "name": "the agent",
                            "attempted": 0,
                            "read": 0,
                            "committed": 0,
                            "faulted": 0,
                            "refused": 0,
                            "duplicate": 0,
                            "no_change": True,
                        }
                    ],
                    "records": {"changes": [], "skipped": [], "truncated": 0},
                },
            }
        ).encode("utf-8"),
    )
    _put_artifact(
        storage,
        job,
        scenario_key="quiet-chat",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(
            [
                {
                    "name": "busy_tool_one",
                    "at": quiet_start + 1.5,
                    "call_execution_id": str(call_busy.id),
                },
                {
                    "name": "busy_tool_two",
                    "at": quiet_start + 2.5,
                    "call_execution_id": str(call_busy.id),
                },
            ]
        ),
        content_type="application/x-ndjson",
    )

    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(
            alloc_quiet,
            _receipt_body(
                started_at="2023-11-14T22:46:40Z",
                ended_at="2023-11-14T22:46:50Z",
                transcript_sha256=quiet_transcript.sha256,
            ),
        )

    quiet_data = auth_client.get(CALL_DETAIL_URL.format(call_quiet.id)).json()
    assert quiet_data["function_calls"] == []
    assert quiet_data["tool_call_count"] == 0
    assert quiet_data["trial_state"].get("recorded") is not False
    assert quiet_data["trial_state"]["state_changes"][0]["attempted"] == 0


def test_read_path_filters_foreign_tagged_rows_and_keeps_legacy_untagged_rows(
    auth_client, organization, workspace
):
    _, test_execution, job, _, scenario = _make_chat_run(organization, workspace)
    call_tagged, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="tagged-read",
    )
    call_legacy, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="legacy-read",
    )
    foreign_id = str(uuid.uuid4())

    call_tagged.status = CallExecution.CallStatus.COMPLETED
    call_tagged.provider_call_data = {
        "livekit": {
            "tool_calls": [
                {
                    "name": "own_read_tool",
                    "call_execution_id": str(call_tagged.id),
                    "start_time_ms": 1200,
                },
                {
                    "name": "foreign_read_tool",
                    "call_execution_id": foreign_id,
                    "start_time_ms": 1500,
                },
            ]
        }
    }
    call_tagged.save(update_fields=["status", "provider_call_data"])
    ChatMessageModel.objects.create(
        call_execution=call_tagged,
        organization=organization,
        workspace=workspace,
        session_id=f"sess-{call_tagged.id}",
        role=ChatMessageModel.RoleChoices.ASSISTANT,
        messages=["Checked."],
        content=[{"role": "assistant", "content": "Checked."}],
        tool_calls=[
            {"name": "own_embedded_tool", "call_execution_id": str(call_tagged.id)},
            {"name": "foreign_embedded_tool", "call_execution_id": foreign_id},
        ],
    )

    call_legacy.status = CallExecution.CallStatus.COMPLETED
    call_legacy.provider_call_data = {
        "livekit": {
            "tool_calls": [
                {"name": "legacy_untagged_tool", "start_time_ms": 500},
            ]
        }
    }
    call_legacy.save(update_fields=["status", "provider_call_data"])

    tagged_data = auth_client.get(CALL_DETAIL_URL.format(call_tagged.id)).json()
    legacy_data = auth_client.get(CALL_DETAIL_URL.format(call_legacy.id)).json()

    assert [item["name"] for item in tagged_data["function_calls"]] == ["own_read_tool"]
    assert [item["name"] for item in tagged_data["transcript"][0]["tool_calls"]] == [
        "own_embedded_tool"
    ]
    assert tagged_data["tool_call_count"] == 1
    assert [item["name"] for item in legacy_data["function_calls"]] == [
        "legacy_untagged_tool"
    ]
    assert legacy_data["tool_call_count"] == 1


@pytest.mark.parametrize(
    ("configured_provider", "call_metadata", "expected_provider"),
    [
        ("retell", {HOSTED_TARGET_PROVIDER: "retell"}, "retell"),
        (None, {HOSTED_TARGET_PROVIDER: ""}, None),
        (None, {"hosted_harness_receipt": {"status": "passed"}}, None),
        ("vapi", {"hosted_harness_receipt": {"status": "passed"}}, "vapi"),
    ],
)
def test_provider_shows_configured_target_or_none_for_hosted_chat_calls(
    auth_client,
    organization,
    workspace,
    configured_provider,
    call_metadata,
    expected_provider,
):
    _, test_execution, job, _, scenario = _make_chat_run(
        organization, workspace, provider=configured_provider
    )
    call, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="provider-chat",
    )
    call.status = CallExecution.CallStatus.COMPLETED
    call.provider_call_data = {"livekit": {"tool_calls": [{"name": "lookup_order"}]}}
    call.call_metadata = dict(call_metadata)
    call.save(update_fields=["status", "provider_call_data", "call_metadata"])
    call.refresh_from_db()

    assert call_agent_provider(call) == expected_provider
    assert (
        test_execution.calls.annotate(result_provider=call_agent_provider_expression())
        .values_list("result_provider", flat=True)
        .get(pk=call.pk)
        == expected_provider
    )
    response = auth_client.get(CALL_DETAIL_URL.format(call.id))
    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.json()["provider"] == expected_provider


def test_traces_endpoint_returns_only_spans_marked_with_that_call_id(
    auth_client, organization, workspace, monkeypatch
):
    agent, test_execution, job, _, scenario = _make_chat_run(organization, workspace)
    version = agent.create_version(
        description="", commit_message="initial", status="active"
    )
    test_execution.agent_version = version
    test_execution.save(update_fields=["agent_version"])
    store_agent(
        agent_version_id=version.id,
        agent=source_agent(kind="source"),
        sdk_version="0.2.3",
    )
    hidden_project = ensure_simulation_project(agent)

    call_alpha, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="trace-alpha",
    )
    call_beta, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="trace-beta",
    )

    overlap_time = timezone.now().replace(microsecond=0)

    class LeakyFakeClickHouse:
        """Simulates ClickHouse returning concurrent/untagged rows to test both SQL params and defense-in-depth."""

        def __init__(self, rows):
            self.rows = rows
            self.calls = []

        def execute_read(self, query, params=None, timeout_ms=None, settings=None):
            self.calls.append(SimpleNamespace(query=query, params=params))
            return list(self.rows), [], 1.0

    fake_ch = LeakyFakeClickHouse(
        rows=[
            (
                "trace-alpha-1",
                True,
                "alpha_turn",
                overlap_time,
                "OK",
                110,
                str(call_alpha.id),
            ),
            (
                "trace-beta-1",
                True,
                "beta_turn",
                overlap_time,
                "OK",
                120,
                str(call_beta.id),
            ),
            ("trace-untagged", True, "orphan_turn", overlap_time, "OK", 90, ""),
        ]
    )
    monkeypatch.setattr(run_traces_v3, "get_clickhouse_client", lambda: fake_ch)

    alpha_res = auth_client.get(
        RUN_TRACES_URL.format(test_execution.id),
        {"call_execution_id": str(call_alpha.id)},
    )
    beta_res = auth_client.get(
        RUN_TRACES_URL.format(test_execution.id),
        {"call_execution_id": str(call_beta.id)},
    )
    assert alpha_res.status_code == status.HTTP_200_OK, alpha_res.data
    assert beta_res.status_code == status.HTTP_200_OK, beta_res.data
    assert alpha_res.json()["project_id"] == str(hidden_project.id)
    assert [item["trace_id"] for item in alpha_res.json()["traces"]] == [
        "trace-alpha-1"
    ]
    assert [item["trace_id"] for item in beta_res.json()["traces"]] == ["trace-beta-1"]
    assert fake_ch.calls[0].params["call_execution_id"] == str(call_alpha.id)
    assert fake_ch.calls[1].params["call_execution_id"] == str(call_beta.id)


def test_backfill_call_tool_calls_dry_run_default_and_apply_identifiable_only(
    organization, workspace, storage
):
    _, test_execution, job, attempt, scenario = _make_chat_run(
        organization, workspace, scenario_count=4
    )
    base_dt = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
    base_epoch = base_dt.timestamp()
    foreign_id = str(uuid.uuid4())

    call_mixed, alloc_mixed = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="bf-mixed",
        started_at=base_dt,
    )
    call_zero, alloc_zero = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="bf-zero",
        started_at=base_dt,
    )
    call_legacy, alloc_legacy = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="bf-legacy",
        started_at=base_dt,
    )
    call_partial, alloc_partial = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="bf-partial",
        started_at=base_dt,
    )

    mixed_transcript = _put_artifact(
        storage,
        job,
        scenario_key="bf-mixed",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="Hi",
                agent_text="Done",
                customer_at=base_epoch,
                agent_at=base_epoch + 5.0,
                agent_attempted=1,
            )
        ).encode("utf-8"),
    )

    mixed_initial = [
        {
            "name": "own_tool",
            "at": base_epoch + 2.0,
            "call_execution_id": str(call_mixed.id),
        },
        {
            "name": "leaked_tool",
            "at": base_epoch + 3.0,
            "call_execution_id": foreign_id,
        },
    ]
    zero_initial = [
        {
            "name": "leaked_only_tool",
            "at": base_epoch + 1.0,
            "call_execution_id": foreign_id,
        },
    ]
    legacy_initial = [
        {"name": "legacy_tool", "at": base_epoch + 2.0, "start_time_ms": 2000},
    ]
    partial_initial = [
        {
            "name": "tagged_tool",
            "at": base_epoch + 2.0,
            "call_execution_id": str(call_partial.id),
        },
        {"name": "untagged_tool", "at": base_epoch + 3.0},
    ]

    for call_row, initial_calls, extra_meta in [
        (
            call_mixed,
            mixed_initial,
            {
                "hosted_harness_artifacts": {
                    "transcript": {"sha256": mixed_transcript.sha256}
                }
            },
        ),
        (call_zero, zero_initial, {}),
        (call_legacy, legacy_initial, {}),
        (call_partial, partial_initial, {}),
    ]:
        call_row.status = CallExecution.CallStatus.COMPLETED
        call_row.provider_call_data = {"livekit": {"tool_calls": list(initial_calls)}}
        call_row.call_metadata = extra_meta
        call_row.save(update_fields=["status", "provider_call_data", "call_metadata"])

    _put_artifact(
        storage,
        job,
        scenario_key="bf-mixed",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(mixed_initial),
        content_type="application/x-ndjson",
    )
    _put_artifact(
        storage,
        job,
        scenario_key="bf-zero",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(zero_initial),
        content_type="application/x-ndjson",
    )
    _put_artifact(
        storage,
        job,
        scenario_key="bf-legacy",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes([{"name": "legacy_tool", "at": base_epoch + 2.0}]),
        content_type="application/x-ndjson",
    )
    _put_artifact(
        storage,
        job,
        scenario_key="bf-partial",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(partial_initial),
        content_type="application/x-ndjson",
    )

    for alloc in (alloc_mixed, alloc_zero, alloc_legacy, alloc_partial):
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=alloc.source_scenario,
            execution=alloc,
            attempt_number=1,
            digest="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
            status="passed",
            body={"status": "passed", "call": {}},
        )

    with pytest.raises(CommandError):
        call_command("backfill_call_tool_calls", "--dry-run", "--apply")

    dry_stdout = io.StringIO()
    call_command("backfill_call_tool_calls", "--job", str(job.id), stdout=dry_stdout)
    dry_output = dry_stdout.getvalue()
    assert "DRY RUN:" in dry_output
    assert "would_change=2" in dry_output
    assert "unfixable=2" in dry_output

    # Dry-run must change nothing in the database.
    call_mixed.refresh_from_db()
    call_zero.refresh_from_db()
    call_legacy.refresh_from_db()
    call_partial.refresh_from_db()
    assert call_mixed.provider_call_data["livekit"]["tool_calls"] == mixed_initial
    assert call_zero.provider_call_data["livekit"]["tool_calls"] == zero_initial
    assert call_legacy.provider_call_data["livekit"]["tool_calls"] == legacy_initial
    assert call_partial.provider_call_data["livekit"]["tool_calls"] == partial_initial

    apply_stdout = io.StringIO()
    call_command(
        "backfill_call_tool_calls", "--job", str(job.id), "--apply", stdout=apply_stdout
    )
    apply_output = apply_stdout.getvalue()
    assert "APPLIED:" in apply_output
    assert "updated=2" in apply_output
    assert "unfixable=2" in apply_output

    call_mixed.refresh_from_db()
    call_zero.refresh_from_db()
    call_legacy.refresh_from_db()
    call_partial.refresh_from_db()
    assert call_mixed.provider_call_data["livekit"]["tool_calls"] == [
        {
            "name": "own_tool",
            "at": base_epoch + 2.0,
            "call_execution_id": str(call_mixed.id),
            "start_time_ms": 2000,
        }
    ]
    assert call_zero.provider_call_data["livekit"]["tool_calls"] == []
    assert call_legacy.provider_call_data["livekit"]["tool_calls"] == legacy_initial
    assert call_partial.provider_call_data["livekit"]["tool_calls"] == partial_initial

    rerun_stdout = io.StringIO()
    call_command(
        "backfill_call_tool_calls", "--job", str(job.id), "--apply", stdout=rerun_stdout
    )
    rerun_output = rerun_stdout.getvalue()
    assert "updated=0" in rerun_output
    assert "unchanged=2" in rerun_output
    assert "unfixable=2" in rerun_output


def test_backfill_call_tool_calls_never_reads_artifacts_from_another_job(
    organization, workspace, storage
):
    _, exec_a, job_a, _, scenario_a = _make_chat_run(
        organization, workspace, scenario_count=1
    )
    _, _, job_b, _, _ = _make_chat_run(organization, workspace, scenario_count=1)
    call_a, _ = _allocate_chat_call(
        job=job_a,
        test_execution=exec_a,
        scenario=scenario_a,
        scenario_key="isolated-a",
    )
    call_a.status = CallExecution.CallStatus.COMPLETED
    call_a.provider_call_data = {"livekit": {"tool_calls": [{"name": "existing"}]}}
    call_a.save(update_fields=["status", "provider_call_data"])

    _put_artifact(
        storage,
        job_b,
        scenario_key="isolated-a",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(
            [{"name": "cross_job_tool", "call_execution_id": str(call_a.id)}]
        ),
        content_type="application/x-ndjson",
    )

    out = io.StringIO()
    call_command(
        "backfill_call_tool_calls", "--job", str(job_a.id), "--apply", stdout=out
    )
    assert "updated=0" in out.getvalue()
    assert "unfixable=1" in out.getvalue()
    call_a.refresh_from_db()
    assert call_a.provider_call_data["livekit"]["tool_calls"] == [{"name": "existing"}]


@pytest.mark.parametrize("newer_mode", ["empty", "foreign_only"])
def test_rerun_newer_empty_or_foreign_tool_trace_never_falls_back_to_older_attempt(
    auth_client, organization, workspace, storage, newer_mode
):
    _, test_execution, job, _, scenario = _make_chat_run(organization, workspace)
    call_rerun, alloc_rerun = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="rerun-chat",
    )
    call_other, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="other-chat",
    )

    start_epoch = 1700003000.0
    older_trace = _put_artifact(
        storage,
        job,
        scenario_key="rerun-chat",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(
            [
                {
                    "name": "old_attempt",
                    "at": start_epoch + 1.0,
                    "call_execution_id": str(call_rerun.id),
                }
            ]
        ),
        content_type="application/x-ndjson",
    )
    HostedHarnessArtifact.no_workspace_objects.filter(id=older_trace.id).update(
        created_at=timezone.now() - timedelta(minutes=5)
    )
    call_rerun.provider_call_data = {
        "livekit": {
            "tool_calls": [
                {
                    "name": "old_attempt",
                    "at": start_epoch + 1.0,
                    "call_execution_id": str(call_rerun.id),
                }
            ]
        }
    }
    call_rerun.save(update_fields=["provider_call_data"])

    newer_bytes = (
        b""
        if newer_mode == "empty"
        else _jsonl_bytes(
            [
                {
                    "name": "foreign_tool",
                    "at": start_epoch + 2.0,
                    "call_execution_id": str(call_other.id),
                }
            ]
        )
    )
    newer_trace = _put_artifact(
        storage,
        job,
        scenario_key="rerun-chat",
        kind="tool_trace",
        payload_bytes=newer_bytes,
        content_type="application/x-ndjson",
    )
    rerun_transcript = _put_artifact(
        storage,
        job,
        scenario_key="rerun-chat",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="What are your hours?",
                agent_text="Open daily from 9 to 5.",
                customer_at=start_epoch,
                agent_at=start_epoch + 5.0,
                agent_attempted=0,
            )
        ).encode("utf-8"),
    )

    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(
            alloc_rerun,
            _receipt_body(
                started_at="2023-11-14T23:03:20Z",
                ended_at="2023-11-14T23:03:30Z",
                transcript_sha256=rerun_transcript.sha256,
            ),
        )

    call_rerun.refresh_from_db()
    assert call_rerun.provider_call_data["livekit"]["tool_calls"] == []
    assert (
        call_rerun.call_metadata["hosted_harness_artifacts"]["tool_trace"]["sha256"]
        == newer_trace.sha256
    )

    detail = auth_client.get(CALL_DETAIL_URL.format(call_rerun.id)).json()
    assert detail["function_calls"] == []
    assert detail["tool_call_count"] == 0
    assert detail["trial_state"]["state_changes"][0]["attempted"] == 0


def test_untagged_tool_trace_receipt_reads_only_its_own_trace(
    organization, workspace, storage, monkeypatch
):
    scenario_total = 25
    _, test_execution, job, _, scenario = _make_chat_run(
        organization, workspace, scenario_count=scenario_total
    )
    call_target, alloc_target = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="untagged-0",
    )
    start_epoch = 1700004000.0
    transcript = _put_artifact(
        storage,
        job,
        scenario_key="untagged-0",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="Hello",
                agent_text="Hi there",
                customer_at=start_epoch,
                agent_at=start_epoch + 4.0,
                agent_attempted=1,
            )
        ).encode("utf-8"),
    )
    own_trace: HostedHarnessArtifact | None = None
    for index in range(scenario_total):
        artifact = _put_artifact(
            storage,
            job,
            scenario_key=f"untagged-{index}",
            kind="tool_trace",
            payload_bytes=_jsonl_bytes(
                [{"name": f"untagged_tool_{index}", "at": start_epoch + 1.0 + index}]
            ),
            content_type="application/x-ndjson",
        )
        if index == 0:
            own_trace = artifact
    assert own_trace is not None

    requested_keys: list[str] = []
    original_get_object = storage.get_object

    def _recording_get_object(bucket, object_name):
        requested_keys.append(object_name)
        return original_get_object(bucket, object_name)

    monkeypatch.setattr(storage, "get_object", _recording_get_object)

    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(
            alloc_target,
            _receipt_body(
                started_at="2023-11-14T23:20:00Z",
                ended_at="2023-11-14T23:20:10Z",
                transcript_sha256=transcript.sha256,
            ),
        )

    tool_trace_reads = [key for key in requested_keys if "/tool_trace-" in key]
    assert tool_trace_reads == [own_trace.object_key]
    call_target.refresh_from_db()
    assert [
        item["name"] for item in call_target.provider_call_data["livekit"]["tool_calls"]
    ] == ["untagged_tool_0"]


def test_deduped_tool_trace_uses_upload_manifest_in_single_read_and_bounds_sibling_scan(
    organization, workspace, storage, monkeypatch
):
    extra_traces = ingestion.MAX_DEDUP_SIBLING_TOOL_TRACE_SCANS + 9
    _, test_execution, job, attempt, scenario = _make_chat_run(
        organization, workspace, scenario_count=extra_traces + 2
    )
    call_alpha, _ = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="manifest-alpha",
    )
    call_beta, alloc_beta = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="manifest-beta",
    )
    start_epoch = 1700005000.0
    shared_trace = _put_artifact(
        storage,
        job,
        scenario_key="manifest-alpha",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(
            [
                {
                    "name": "alpha_manifest_tool",
                    "at": start_epoch + 1.0,
                    "call_execution_id": str(call_alpha.id),
                },
                {
                    "name": "beta_manifest_tool",
                    "at": start_epoch + 2.0,
                    "call_execution_id": str(call_beta.id),
                },
            ]
        ),
        content_type="application/x-ndjson",
    )
    HostedHarnessArtifact.no_workspace_objects.filter(id=shared_trace.id).update(
        created_at=timezone.now() - timedelta(minutes=10)
    )
    for index in range(extra_traces):
        _put_artifact(
            storage,
            job,
            scenario_key=f"noise-{index}",
            kind="tool_trace",
            payload_bytes=_jsonl_bytes(
                [{"name": f"noise_tool_{index}", "at": start_epoch + 10.0 + index}]
            ),
            content_type="application/x-ndjson",
        )
    HostedHarnessManifest.no_workspace_objects.create(
        attempt=attempt,
        digest="sha256:" + "a" * 64,
        complete=True,
        body={
            "entries": [
                {
                    "artifact_id": f"sha256:{shared_trace.sha256}",
                    "kind": "tool_trace",
                    "size": shared_trace.size,
                    "scenario_key": "manifest-beta",
                }
            ]
        },
    )
    beta_transcript = _put_artifact(
        storage,
        job,
        scenario_key="manifest-beta",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="Check beta",
                agent_text="Done beta",
                customer_at=start_epoch,
                agent_at=start_epoch + 6.0,
                agent_attempted=1,
            )
        ).encode("utf-8"),
    )

    requested_keys: list[str] = []
    original_get_object = storage.get_object

    def _recording_get_object(bucket, object_name):
        requested_keys.append(object_name)
        return original_get_object(bucket, object_name)

    monkeypatch.setattr(storage, "get_object", _recording_get_object)

    receipt_with_attempt = _receipt_body(
        started_at="2023-11-14T23:36:40Z",
        ended_at="2023-11-14T23:36:50Z",
        transcript_sha256=beta_transcript.sha256,
    )
    receipt_with_attempt["attempt_id"] = str(attempt.id)
    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(alloc_beta, receipt_with_attempt)

    manifest_trace_reads = [key for key in requested_keys if "/tool_trace-" in key]
    assert manifest_trace_reads == [shared_trace.object_key]
    call_beta.refresh_from_db()
    assert [
        item["name"] for item in call_beta.provider_call_data["livekit"]["tool_calls"]
    ] == ["beta_manifest_tool"]

    _, exec_bounded, job_bounded, _, scenario_bounded = _make_chat_run(
        organization, workspace, scenario_count=extra_traces + 1
    )
    call_missing, alloc_missing = _allocate_chat_call(
        job=job_bounded,
        test_execution=exec_bounded,
        scenario=scenario_bounded,
        scenario_key="missing-own-trace",
    )
    for index in range(extra_traces):
        _put_artifact(
            storage,
            job_bounded,
            scenario_key=f"sibling-{index}",
            kind="tool_trace",
            payload_bytes=_jsonl_bytes(
                [{"name": f"sibling_tool_{index}", "at": start_epoch + 10.0 + index}]
            ),
            content_type="application/x-ndjson",
        )
    missing_transcript = _put_artifact(
        storage,
        job_bounded,
        scenario_key="missing-own-trace",
        kind="transcript",
        payload_bytes=json.dumps(
            _transcript_payload(
                customer_text="No trace",
                agent_text="Ok",
                customer_at=start_epoch,
                agent_at=start_epoch + 5.0,
                agent_attempted=0,
            )
        ).encode("utf-8"),
    )
    requested_keys.clear()
    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(
            alloc_missing,
            _receipt_body(
                started_at="2023-11-14T23:36:40Z",
                ended_at="2023-11-14T23:36:50Z",
                transcript_sha256=missing_transcript.sha256,
            ),
        )
    bounded_trace_reads = [key for key in requested_keys if "/tool_trace-" in key]
    assert len(bounded_trace_reads) == ingestion.MAX_DEDUP_SIBLING_TOOL_TRACE_SCANS
    call_missing.refresh_from_db()
    assert (call_missing.provider_call_data or {}).get("livekit", {}).get(
        "tool_calls"
    ) is None


def test_backfill_call_tool_calls_respects_empty_recorded_trace_on_rerun(
    organization, workspace, storage
):
    _, test_execution, job, attempt, scenario = _make_chat_run(
        organization, workspace, scenario_count=2
    )
    base_dt = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
    base_epoch = base_dt.timestamp()

    call_recorded, alloc_recorded = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="bf-rerun-recorded",
        started_at=base_dt,
    )
    call_newest, alloc_newest = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="bf-rerun-newest",
        started_at=base_dt,
    )

    older_recorded = _put_artifact(
        storage,
        job,
        scenario_key="bf-rerun-recorded",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(
            [
                {
                    "name": "old_attempt",
                    "at": base_epoch + 2.0,
                    "call_execution_id": str(call_recorded.id),
                }
            ]
        ),
        content_type="application/x-ndjson",
    )
    older_newest = _put_artifact(
        storage,
        job,
        scenario_key="bf-rerun-newest",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(
            [
                {
                    "name": "old_attempt_newest",
                    "at": base_epoch + 2.0,
                    "call_execution_id": str(call_newest.id),
                }
            ]
        ),
        content_type="application/x-ndjson",
    )
    HostedHarnessArtifact.no_workspace_objects.filter(
        id__in=[older_recorded.id, older_newest.id]
    ).update(created_at=timezone.now() - timedelta(minutes=5))

    newer_recorded_empty = _put_artifact(
        storage,
        job,
        scenario_key="bf-rerun-recorded",
        kind="tool_trace",
        payload_bytes=b"",
        content_type="application/x-ndjson",
    )
    _put_artifact(
        storage,
        job,
        scenario_key="bf-rerun-newest",
        kind="tool_trace",
        payload_bytes=b"\n",
        content_type="application/x-ndjson",
    )

    call_recorded.status = CallExecution.CallStatus.COMPLETED
    call_recorded.provider_call_data = {"livekit": {"tool_calls": []}}
    call_recorded.call_metadata = {
        "hosted_harness_artifacts": {
            "tool_trace": {"sha256": newer_recorded_empty.sha256}
        }
    }
    call_recorded.save(update_fields=["status", "provider_call_data", "call_metadata"])

    call_newest.status = CallExecution.CallStatus.COMPLETED
    call_newest.provider_call_data = {"livekit": {"tool_calls": []}}
    call_newest.call_metadata = {}
    call_newest.save(update_fields=["status", "provider_call_data", "call_metadata"])

    for alloc in (alloc_recorded, alloc_newest):
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=alloc.source_scenario,
            execution=alloc,
            attempt_number=1,
            digest="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
            status="passed",
            body={"status": "passed", "call": {}},
        )

    dry_stdout = io.StringIO()
    call_command("backfill_call_tool_calls", "--job", str(job.id), stdout=dry_stdout)
    dry_output = dry_stdout.getvalue()
    assert "DRY RUN:" in dry_output
    assert "would_change=0" in dry_output
    assert "unchanged=2" in dry_output
    assert "unfixable=0" in dry_output

    apply_stdout = io.StringIO()
    call_command(
        "backfill_call_tool_calls", "--job", str(job.id), "--apply", stdout=apply_stdout
    )
    apply_output = apply_stdout.getvalue()
    assert "APPLIED:" in apply_output
    assert "updated=0" in apply_output
    assert "unchanged=2" in apply_output
    assert "unfixable=0" in apply_output

    call_recorded.refresh_from_db()
    call_newest.refresh_from_db()
    assert call_recorded.provider_call_data["livekit"]["tool_calls"] == []
    assert call_newest.provider_call_data["livekit"]["tool_calls"] == []


def test_backfill_persists_dedicated_execution_key_for_scenario_registration_read(
    auth_client, organization, workspace, storage
):
    _, test_execution, job, attempt, scenario = _make_chat_run(
        organization, workspace, scenario_count=1
    )
    base_dt = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
    base_epoch = base_dt.timestamp()
    call, registration = _allocate_chat_call(
        job=job,
        test_execution=test_execution,
        scenario=scenario,
        scenario_key="bf-scenario-only",
        started_at=base_dt,
        as_scenario_registration=True,
    )
    mixed_rows = [
        {
            "name": "own_exec_tool",
            "at": base_epoch + 2.0,
            "execution_key": "bf-scenario-only",
        },
        {
            "name": "foreign_exec_tool",
            "at": base_epoch + 3.0,
            "execution_key": "other-scenario",
        },
    ]
    call.status = CallExecution.CallStatus.COMPLETED
    call.provider_call_data = {"livekit": {"tool_calls": list(mixed_rows)}}
    call.call_metadata = {}
    call.save(update_fields=["status", "provider_call_data", "call_metadata"])

    _put_artifact(
        storage,
        job,
        scenario_key="bf-scenario-only",
        kind="tool_trace",
        payload_bytes=_jsonl_bytes(mixed_rows),
        content_type="application/x-ndjson",
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scenario=registration,
        execution=None,
        attempt_number=1,
        digest="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
        status="passed",
        body={"status": "passed", "call": {}},
    )

    apply_stdout = io.StringIO()
    call_command(
        "backfill_call_tool_calls", "--job", str(job.id), "--apply", stdout=apply_stdout
    )
    assert "updated=1" in apply_stdout.getvalue()

    call.refresh_from_db()
    assert "harness_execution_key" not in call.call_metadata
    assert call.call_metadata[HARNESS_TOOL_TRACE_EXECUTION_KEY] == "bf-scenario-only"

    response = auth_client.get(CALL_DETAIL_URL.format(call.id))
    assert response.status_code == status.HTTP_200_OK, response.data
    detail = response.json()
    assert [item["name"] for item in detail["function_calls"]] == ["own_exec_tool"]
    assert detail["tool_call_count"] == 1
