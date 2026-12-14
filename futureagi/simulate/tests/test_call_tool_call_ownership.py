"""Regression tests for per-call tool-call ownership on concurrent chat calls (TH-14924)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.services import hosted_harness_ingestion as ingestion
from simulate.services.call_provider import (
    HOSTED_TARGET_PROVIDER,
    call_agent_provider,
    call_agent_provider_expression,
)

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


def test_concurrent_chat_calls_keep_only_their_own_tool_calls_by_identifier(
    auth_client, organization, workspace, storage
):
    _, test_execution, job, _, scenario = _make_chat_run(organization, workspace)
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
        as_scenario_registration=True,
    )

    # Overlapping timing: both calls run simultaneously during 1700000000..1700000022.
    alpha_start = 1700000000.0
    beta_start = 1700000002.0
    alpha_tag = {"call_execution_id": str(call_alpha.id), "trace_id": "unrelated"}
    beta_tag = {"call_execution_id": str(call_beta.id)}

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
            ),
        )
        ingestion._apply_receipt_to_call(
            alloc_beta,
            _receipt_body(
                started_at="2023-11-14T22:13:22Z",
                ended_at="2023-11-14T22:13:42Z",
                transcript_sha256=beta_transcript.sha256,
            ),
        )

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
    assert not alpha_data["transcript"][1].get("tool_calls")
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


@pytest.mark.parametrize("newer_mode", ["empty", "foreign_only", "missing"])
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

    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=2,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=timezone.now() + timedelta(hours=1),
    )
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
    newer_trace = (
        None
        if newer_mode == "missing"
        else _put_artifact(
            storage,
            job,
            scenario_key="rerun-chat",
            kind="tool_trace",
            payload_bytes=newer_bytes,
            content_type="application/x-ndjson",
        )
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
            {"attempt_id": str(attempt.id)}
            | _receipt_body(
                started_at="2023-11-14T23:03:20Z",
                ended_at="2023-11-14T23:03:30Z",
                transcript_sha256=rerun_transcript.sha256,
            ),
        )

    call_rerun.refresh_from_db()
    assert call_rerun.provider_call_data["livekit"]["tool_calls"] == []
    if newer_trace is None:
        assert "tool_trace" not in call_rerun.call_metadata["hosted_harness_artifacts"]
    else:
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
