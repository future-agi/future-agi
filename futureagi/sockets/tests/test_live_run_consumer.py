"""Tests for LiveRunConsumer WebSocket push, real ingestion hooks, browser-visible close codes, revalidation, and T6/T17."""

from __future__ import annotations

import asyncio
import json
import types
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from django.db import OperationalError, transaction

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.saml_credential import SamlCredentialInvalid
from accounts.services.token_service import issue_tokens
from conftest import WorkspaceAwareAPIClient
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from simulate.constants.live_view import (
    AlkV14EventType,
    CallMonitorProvider,
    LiveTurnRole,
    LiveViewEventType,
    LiveWsFrameType,
)
from simulate.models import (
    HostedHarnessEvent,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
)
from simulate.models import TestExecution as SimulationTestExecution
from simulate.serializers.live_view import (
    LiveWsEventFrameSerializer,
    LiveWsResyncFrameSerializer,
)
from simulate.services.hosted_harness import (
    begin_scenarios,
    canonical_digest,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.services.live_run_realtime import (
    LiveRunChannelMessageType,
    build_live_run_event_frame,
    live_run_group_name,
    publish_live_run_event,
    publish_live_run_resync,
)
from sockets.consumers.live_run import LiveRunCloseCode, LiveRunConsumer
from sockets.membership import MEMBERSHIP_CHANGED_EVENT, user_socket_group
from sockets.routing import websocket_urlpatterns
from tfc.constants.levels import Level
from tfc.middleware.jwt_auth import (
    LIVE_RUN_INVALID_TOKEN_CLOSE_CODE,
    JWTAuthMiddleware,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "Synthetic-live-run-ws-password"
APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


@pytest.fixture(autouse=True)
def live_run_test_settings(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()


def _create_tenant():
    suffix = uuid4().hex
    organization = Organization.objects.create(name=f"Synthetic live tenant {suffix}")
    set_workspace_context(organization=organization)
    try:
        owner = User.objects.create_user(
            email=f"owner-{suffix}@example.invalid",
            password=PASSWORD,
            name="Synthetic Owner",
            organization=organization,
            organization_role="Owner",
        )
        default_workspace = Workspace.no_workspace_objects.create(
            name="Default Workspace",
            organization=organization,
            created_by=owner,
            is_active=True,
            is_default=True,
        )
        _add_membership(
            owner,
            organization,
            default_workspace,
            role="Owner",
            level=Level.OWNER,
        )
        return organization, owner, default_workspace
    finally:
        clear_workspace_context()


def _add_membership(
    user,
    organization,
    workspace=None,
    *,
    role: str = "Member",
    level: int = Level.MEMBER,
):
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    if workspace is not None:
        workspace_role = (
            "Workspace Admin"
            if level >= Level.OWNER
            else "Workspace Viewer"
            if level == Level.VIEWER
            else "Workspace Member"
        )
        workspace_level = (
            Level.WORKSPACE_ADMIN
            if level >= Level.OWNER
            else Level.WORKSPACE_VIEWER
            if level == Level.VIEWER
            else Level.WORKSPACE_MEMBER
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            organization_membership=membership,
            role=workspace_role,
            level=workspace_level,
            is_active=True,
        )
    return membership


def _create_user(
    organization,
    workspace=None,
    *,
    role: str = "Member",
    level: int = Level.MEMBER,
):
    suffix = uuid4().hex
    set_workspace_context(organization=organization)
    try:
        user = User.objects.create_user(
            email=f"user-{suffix}@example.invalid",
            password=PASSWORD,
            name=f"Synthetic {role}",
            organization=organization,
            organization_role=role,
        )
        _add_membership(user, organization, workspace, role=role, level=level)
        return user
    finally:
        clear_workspace_context()


def _create_execution(organization, workspace=None):
    run_test = RunTest.no_workspace_objects.create(
        name=f"Live run {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    return SimulationTestExecution.no_workspace_objects.create(run_test=run_test)


def _setup_ingestable_attempt(
    organization,
    workspace,
    *,
    scenario_keys: tuple[str, ...] = ("billing-refund__t1",),
):
    payload: dict[str, Any] = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": len(scenario_keys),
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }
    set_workspace_context(organization=organization, workspace=workspace)
    try:
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"live-ws-ingest-{uuid4().hex}",
        )
        capability = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sandbox-live-ws-1",
        )
        provisioned = provision_scenarios(
            capability.attempt,
            {
                "operation": "provision",
                "name": "Live WS ingestion suite",
                "modality": "voice",
                "personas": [
                    {
                        "scenario_key": key,
                        "name": f"Caller {index}",
                        "situation": "Needs refund",
                        "outcome": "Resolved",
                    }
                    for index, key in enumerate(scenario_keys, start=1)
                ],
            },
        )["result"]
        capability.attempt.job.refresh_from_db()
        capability.attempt.refresh_from_db()
        begin_scenarios(
            capability.attempt,
            {
                "operation": "begin",
                "run_test_id": provisioned["run_test_id"],
                "scenario_keys": list(scenario_keys),
            },
        )
        job.refresh_from_db()
        capability.attempt.refresh_from_db()
        return job, capability
    finally:
        clear_workspace_context()


def _signed_guest_event(
    capability,
    *,
    sequence: int,
    event_type: str,
    payload: dict[str, Any],
    stage: str = "running",
    emitted_at: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id
        or f"evt_{capability.attempt.id.hex[:8]}_{sequence:04d}_{uuid4().hex[:6]}",
        "job_id": str(capability.attempt.job_id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": emitted_at or f"2026-12-04T10:15:{sequence:02d}.000Z",
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _signed_receipt_body(
    capability, registration, *, scenario_key: str
) -> dict[str, Any]:
    receipt_body: dict[str, Any] = {
        "job_id": str(capability.attempt.job_id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "scenario_key": scenario_key,
        "scenario_id": str(registration.scenario_id),
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": {
            "started_at": "2026-12-04T10:12:00.000Z",
            "ended_at": "2026-12-04T10:12:30.000Z",
            "duration_ms": 30000,
            "turns": 2,
            "transcript_artifact": None,
            "recording_artifacts": [],
        },
        "failure": None,
    }
    receipt_body["digest"] = canonical_digest(receipt_body)
    return receipt_body


def _sample_turn_payload(
    *, scenario_key: str = "billing-refund__t1", turn: int = 0, text: str = "Hello"
) -> dict[str, Any]:
    return {
        "scenario_key": scenario_key,
        "turn": turn,
        "role": LiveTurnRole.CALLER.value,
        "participant": "Caller",
        "start_ms": turn * 1000,
        "end_ms": turn * 1000 + 800,
        "text": text,
        "truncated": False,
        "interrupted": False,
        "tool_calls": [],
        "handoff": None,
    }


def _sample_turn_event(seq: int, text: str = "Hello there") -> dict[str, Any]:
    return {
        "seq": seq,
        "type": LiveViewEventType.SCENARIO_TURN.value,
        "at": datetime(2026, 12, 4, 10, 15, seq, tzinfo=UTC),
        "scenario_key": "billing-refund__t1",
        "payload": _sample_turn_payload(turn=seq - 1, text=text),
    }


async def _connect_live_socket(
    user,
    execution_id,
    *,
    organization_id=None,
    workspace_id=None,
    token: str | None = None,
):
    resolved_token = (
        token
        if token is not None
        else await sync_to_async(lambda: issue_tokens(user)["access"])()
    )
    query_parts = []
    if organization_id is not None:
        query_parts.append(f"organization_id={organization_id}")
    if workspace_id is not None:
        query_parts.append(f"workspace_id={workspace_id}")
    query = "&".join(query_parts)
    path = f"/ws/simulate/runs/{execution_id}/"
    if query:
        path = f"{path}?{query}"
    subprotocols = (
        ["fi.auth.v1", f"bearer.{quote(resolved_token, safe='')}"]
        if resolved_token
        else []
    )
    socket = WebsocketCommunicator(APPLICATION, path, subprotocols=subprotocols)
    connected, close_code = await socket.connect(timeout=10)
    return socket, connected, close_code


async def _drain_outputs(socket, *, settle: float = 0.4):
    events = []
    while not await socket.receive_nothing(timeout=settle):
        events.append(await socket.receive_output(timeout=5))
    return events


def _frames(events):
    return [
        json.loads(event["text"])
        for event in events
        if event["type"] == "websocket.send"
    ]


def _close_codes(events):
    return [event.get("code") for event in events if event["type"] == "websocket.close"]


async def _assert_browser_visible_refusal(socket, connected: bool, expected_code: int):
    """Assert handshake accepted only to deliver a browser-visible close code with zero frames."""
    assert connected is True
    events = await _drain_outputs(socket)
    assert _frames(events) == []
    assert _close_codes(events) == [expected_code]


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start
        self.module = types.SimpleNamespace(monotonic=lambda: self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds


# --- Real ingestion -> WebSocket push, dedup, rollback, resync, and fail-open ---


def test_real_event_and_receipt_ingestion_pushes_on_commit_dedups_and_respects_rollback():
    organization, owner, workspace = _create_tenant()
    job, capability = _setup_ingestable_attempt(organization, workspace)
    scenario_key = "billing-refund__t1"
    secret_url = "wss://monitor.vapi.example/listen/real-ingest-secret-token"
    registration = HostedHarnessScenario.no_workspace_objects.get(
        job=job, scenario_key=scenario_key
    )

    batch_one = [
        _signed_guest_event(
            capability,
            sequence=1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": scenario_key},
        ),
        _signed_guest_event(
            capability,
            sequence=2,
            event_type="log",
            payload={"level": "info", "message": "noisy guest stdout"},
        ),
        _signed_guest_event(
            capability,
            sequence=3,
            event_type=AlkV14EventType.CALL_MONITOR.value,
            payload={
                "scenario_key": scenario_key,
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": secret_url,
                "expires_at": None,
            },
        ),
        _signed_guest_event(
            capability,
            sequence=4,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_sample_turn_payload(
                scenario_key=scenario_key, turn=0, text="Hello from real ingest"
            ),
        ),
    ]
    rollback_batch = [
        _signed_guest_event(
            capability,
            sequence=5,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_sample_turn_payload(
                scenario_key=scenario_key, turn=1, text="must-not-push-on-rollback"
            ),
        )
    ]
    receipt_body = _signed_receipt_body(
        capability, registration, scenario_key=scenario_key
    )

    def ingest_and_rollback_events():
        try:
            with transaction.atomic():
                ingest_event_batch(capability.attempt, rollback_batch)
                raise RuntimeError("abort outer ingest transaction")
        except RuntimeError:
            pass

    def ingest_and_rollback_receipt():
        try:
            with transaction.atomic():
                ingest_result_receipt(
                    capability.attempt, receipt_body, replay_usage=False
                )
                raise RuntimeError("abort outer receipt transaction")
        except RuntimeError:
            pass

    async def run():
        socket, connected, code = await _connect_live_socket(
            owner, job.test_execution_id
        )
        assert connected, code
        try:
            response = await sync_to_async(ingest_event_batch)(
                capability.attempt, batch_one
            )
            assert response["rejected"] == []

            # Log event (sequence=2) is excluded; platform assigns contiguous live_seq 1..3.
            frame_1 = await socket.receive_json_from(timeout=5)
            frame_2 = await socket.receive_json_from(timeout=5)
            frame_3 = await socket.receive_json_from(timeout=5)
            for frame, expected_seq, expected_type in (
                (frame_1, 1, LiveViewEventType.SCENARIO_STARTED.value),
                (frame_2, 2, LiveViewEventType.CALL_MONITOR.value),
                (frame_3, 3, LiveViewEventType.SCENARIO_TURN.value),
            ):
                serializer = LiveWsEventFrameSerializer(data=frame)
                assert serializer.is_valid(), serializer.errors
                assert frame["type"] == LiveWsFrameType.EVENT.value
                assert frame["seq"] == expected_seq
                assert frame["event"]["seq"] == expected_seq
                assert frame["event"]["type"] == expected_type
                assert frame["event"]["scenario_key"] == scenario_key
            assert secret_url not in json.dumps(frame_2)
            assert "listen_url" not in json.dumps(frame_2).lower()
            assert frame_2["event"]["payload"]["redacted"] is True
            assert frame_3["event"]["payload"]["text"] == "Hello from real ingest"
            assert await socket.receive_nothing(timeout=0.3)

            # Duplicate event_id batch must not emit duplicate WebSocket frames.
            dup_response = await sync_to_async(ingest_event_batch)(
                capability.attempt, batch_one
            )
            assert dup_response["rejected"] == []
            assert await socket.receive_nothing(timeout=0.3)

            # Rolled-back ingestion transaction must never emit WebSocket frames.
            await sync_to_async(ingest_and_rollback_events)()
            assert await socket.receive_nothing(timeout=0.3)

            # Rolled-back receipt must not emit resync; committed receipt emits resync once.
            await sync_to_async(ingest_and_rollback_receipt)()
            assert await socket.receive_nothing(timeout=0.3)

            await sync_to_async(ingest_result_receipt)(
                capability.attempt, receipt_body, replay_usage=False
            )
            resync_frame = await socket.receive_json_from(timeout=5)
            resync_serializer = LiveWsResyncFrameSerializer(data=resync_frame)
            assert resync_serializer.is_valid(), resync_serializer.errors
            assert resync_frame == {"type": LiveWsFrameType.RESYNC.value}

            # Duplicate receipt delivery must not emit a second resync.
            await sync_to_async(ingest_result_receipt)(
                capability.attempt, receipt_body, replay_usage=False
            )
            assert await socket.receive_nothing(timeout=0.3)
        finally:
            await socket.disconnect()

    asyncio.run(run())
    job.refresh_from_db()
    assert job.live_event_seq == 3
    assert (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=capability.attempt, live_seq__isnull=False
        ).count()
        == 3
    )


def test_t6_dropped_ws_seq_and_reconnect_catch_up_via_live_events_endpoint_without_duplicates():
    """T6: Dropped WS seq and disconnect/reconnect both recover cleanly via /live/events/?after=."""
    organization, owner, workspace = _create_tenant()
    job, capability = _setup_ingestable_attempt(organization, workspace)
    scenario_key = "billing-refund__t1"
    execution_id = job.test_execution_id
    assert execution_id is not None

    def fetch_events_after(cursor: str) -> dict[str, Any]:
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=owner)
        client.set_workspace(workspace)
        try:
            response = client.get(
                f"/simulate/v3/test-executions/{execution_id}/live/events/",
                {"after": cursor},
            )
            assert response.status_code == 200, response.content
            return response.json()
        finally:
            clear_workspace_context()

    batch_initial = [
        _signed_guest_event(
            capability,
            sequence=1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": scenario_key},
        ),
        _signed_guest_event(
            capability,
            sequence=2,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_sample_turn_payload(
                scenario_key=scenario_key, turn=0, text="turn-0-dropped-over-ws"
            ),
        ),
        _signed_guest_event(
            capability,
            sequence=3,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_sample_turn_payload(
                scenario_key=scenario_key, turn=1, text="turn-1-after-gap"
            ),
        ),
        _signed_guest_event(
            capability,
            sequence=4,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_sample_turn_payload(
                scenario_key=scenario_key, turn=2, text="turn-2-after-gap"
            ),
        ),
    ]
    batch_while_disconnected = [
        _signed_guest_event(
            capability,
            sequence=5,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_sample_turn_payload(
                scenario_key=scenario_key, turn=3, text="turn-3-while-offline"
            ),
        ),
        _signed_guest_event(
            capability,
            sequence=6,
            event_type=AlkV14EventType.SCENARIO_GRADING.value,
            payload={"scenario_key": scenario_key},
        ),
    ]
    batch_after_reconnect = [
        _signed_guest_event(
            capability,
            sequence=7,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_sample_turn_payload(
                scenario_key=scenario_key, turn=4, text="turn-4-after-reconnect"
            ),
        ),
    ]

    async def run():
        channel_layer = get_channel_layer()
        assert channel_layer is not None
        original_group_send = channel_layer.group_send

        # Simulate network/transport drop of seq=2 while Postgres persists all 4 events.
        async def drop_seq_two(group, message):
            frame = message.get("frame")
            if isinstance(frame, dict) and frame.get("seq") == 2:
                return None
            frames = message.get("frames")
            if isinstance(frames, list):
                kept = [
                    item
                    for item in frames
                    if not (isinstance(item, dict) and item.get("seq") == 2)
                ]
                if not kept:
                    return None
                return await original_group_send(group, {**message, "frames": kept})
            return await original_group_send(group, message)

        events_by_seq: dict[int, dict[str, Any]] = {}
        socket_one, connected, code = await _connect_live_socket(owner, execution_id)
        assert connected, code
        try:
            with patch.object(channel_layer, "group_send", side_effect=drop_seq_two):
                result = await sync_to_async(ingest_event_batch)(
                    capability.attempt, batch_initial
                )
                assert result["rejected"] == []

            ws_seq_1 = await socket_one.receive_json_from(timeout=5)
            ws_seq_3 = await socket_one.receive_json_from(timeout=5)
            ws_seq_4 = await socket_one.receive_json_from(timeout=5)
            assert [ws_seq_1["seq"], ws_seq_3["seq"], ws_seq_4["seq"]] == [1, 3, 4]

            # Gap detected between seq=1 and seq=3; record seq=1, then catch up via REST.
            events_by_seq[ws_seq_1["seq"]] = ws_seq_1["event"]
            events_by_seq[ws_seq_3["seq"]] = ws_seq_3["event"]
            events_by_seq[ws_seq_4["seq"]] = ws_seq_4["event"]

            catchup_page = await sync_to_async(fetch_events_after)("1")
            assert catchup_page["cursor"] == "4"
            assert catchup_page["has_more"] is False
            assert [item["seq"] for item in catchup_page["events"]] == [2, 3, 4]

            # WS-pushed event representation must match REST /live/events/ item-for-item.
            rest_by_seq = {item["seq"]: item for item in catchup_page["events"]}
            assert ws_seq_3["event"] == rest_by_seq[3]
            assert ws_seq_4["event"] == rest_by_seq[4]

            for item in catchup_page["events"]:
                events_by_seq[item["seq"]] = item
        finally:
            await socket_one.disconnect()

        # Ingest events while client is disconnected, then reconnect and catch up.
        offline_result = await sync_to_async(ingest_event_batch)(
            capability.attempt, batch_while_disconnected
        )
        assert offline_result["rejected"] == []

        socket_two, connected, code = await _connect_live_socket(owner, execution_id)
        assert connected, code
        try:
            reconnect_page = await sync_to_async(fetch_events_after)("4")
            assert reconnect_page["cursor"] == "6"
            assert reconnect_page["has_more"] is False
            assert [item["seq"] for item in reconnect_page["events"]] == [5, 6]
            for item in reconnect_page["events"]:
                events_by_seq[item["seq"]] = item

            live_result = await sync_to_async(ingest_event_batch)(
                capability.attempt, batch_after_reconnect
            )
            assert live_result["rejected"] == []
            ws_seq_7 = await socket_two.receive_json_from(timeout=5)
            assert ws_seq_7["seq"] == 7
            events_by_seq[ws_seq_7["seq"]] = ws_seq_7["event"]
        finally:
            await socket_two.disconnect()

        ordered_seqs = sorted(events_by_seq.keys())
        assert ordered_seqs == [1, 2, 3, 4, 5, 6, 7]
        ordered_turns = [
            events_by_seq[seq]["payload"]["turn"]
            for seq in ordered_seqs
            if events_by_seq[seq]["type"] == LiveViewEventType.SCENARIO_TURN.value
        ]
        assert ordered_turns == [0, 1, 2, 3, 4]

    asyncio.run(run())


def test_pushes_monotonic_events_and_resync_frames_matching_contract():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)
    other_execution = _create_execution(organization, workspace)

    async def run():
        socket, connected, code = await _connect_live_socket(owner, execution.id)
        assert connected, code
        try:
            for seq in (1, 2, 3):
                scheduled = await sync_to_async(publish_live_run_event)(
                    execution.id, seq, _sample_turn_event(seq, f"turn-{seq}")
                )
                assert scheduled is True

            # Unrelated run event must not leak onto this run's channel group.
            await sync_to_async(publish_live_run_event)(
                other_execution.id, 1, _sample_turn_event(1, "other-run")
            )

            received_seqs = []
            for expected_seq in (1, 2, 3):
                frame = await socket.receive_json_from(timeout=5)
                serializer = LiveWsEventFrameSerializer(data=frame)
                assert serializer.is_valid(), serializer.errors
                assert frame["type"] == LiveWsFrameType.EVENT.value
                assert frame["seq"] == expected_seq
                assert frame["event"]["seq"] == expected_seq
                assert frame["event"]["payload"]["text"] == f"turn-{expected_seq}"
                received_seqs.append(frame["seq"])
            assert received_seqs == [1, 2, 3]

            resync_scheduled = await sync_to_async(publish_live_run_resync)(
                execution.id
            )
            assert resync_scheduled is True
            resync_frame = await socket.receive_json_from(timeout=5)
            resync_serializer = LiveWsResyncFrameSerializer(data=resync_frame)
            assert resync_serializer.is_valid(), resync_serializer.errors
            assert resync_frame == {"type": LiveWsFrameType.RESYNC.value}

            assert await socket.receive_nothing(timeout=0.3)
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_on_commit_defers_until_commit_and_skips_rolled_back_transactions():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)

    def publish_and_rollback():
        try:
            with transaction.atomic():
                publish_live_run_event(
                    execution.id, 1, _sample_turn_event(1, "rolled-back")
                )
                publish_live_run_resync(execution.id)
                raise RuntimeError("abort ingest transaction")
        except RuntimeError:
            pass

    def publish_and_commit():
        with transaction.atomic():
            publish_live_run_event(execution.id, 2, _sample_turn_event(2, "committed"))

    async def run():
        socket, connected, code = await _connect_live_socket(owner, execution.id)
        assert connected, code
        try:
            await sync_to_async(publish_and_rollback)()
            assert await socket.receive_nothing(timeout=0.4)

            await sync_to_async(publish_and_commit)()
            frame = await socket.receive_json_from(timeout=5)
            assert frame["type"] == LiveWsFrameType.EVENT.value
            assert frame["seq"] == 2
            assert frame["event"]["payload"]["text"] == "committed"
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_log_and_unknown_event_types_are_excluded():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)

    async def run():
        socket, connected, code = await _connect_live_socket(owner, execution.id)
        assert connected, code
        try:
            log_result = await sync_to_async(publish_live_run_event)(
                execution.id,
                1,
                {
                    "type": "log",
                    "at": "2026-12-04T10:15:00Z",
                    "scenario_key": None,
                    "payload": {"message": "noisy"},
                },
            )
            unknown_result = await sync_to_async(publish_live_run_event)(
                execution.id,
                2,
                {
                    "type": "future_unknown_type",
                    "at": "2026-12-04T10:15:01Z",
                    "scenario_key": None,
                    "payload": {},
                },
            )
            invalid_seq_result = await sync_to_async(publish_live_run_event)(
                execution.id, 0, _sample_turn_event(1)
            )
            assert log_result is False
            assert unknown_result is False
            assert invalid_seq_result is False
            assert await socket.receive_nothing(timeout=0.3)
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_publisher_fails_open_and_logs_when_channel_layer_is_down():
    organization, _, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)
    failing_layer = MagicMock()
    failing_layer.group_send = AsyncMock(side_effect=ConnectionError("redis down"))

    with (
        patch(
            "simulate.services.live_run_realtime.get_channel_layer",
            return_value=failing_layer,
        ),
        patch("simulate.services.live_run_realtime.logger") as mock_logger,
    ):
        with transaction.atomic():
            assert (
                publish_live_run_event(execution.id, 1, _sample_turn_event(1)) is True
            )
            assert publish_live_run_resync(execution.id) is True
        assert mock_logger.warning.call_count == 2

    with (
        patch(
            "simulate.services.live_run_realtime.get_channel_layer",
            return_value=None,
        ),
        patch("simulate.services.live_run_realtime.logger") as mock_logger,
    ):
        assert publish_live_run_resync(execution.id) is True
        mock_logger.warning.assert_called_once()


# --- Auth, browser-visible refusal close codes, feature flag, org/workspace scoping ---


@pytest.mark.asyncio
async def test_rejects_unauthenticated_consumer_with_browser_visible_4401():
    for user in (None, MagicMock(is_authenticated=False)):
        consumer = LiveRunConsumer()
        consumer.scope = {
            "type": "websocket",
            "query_string": b"",
            "user": user,
            "url_route": {"kwargs": {"test_execution_id": str(uuid4())}},
        }
        consumer.accept = AsyncMock()
        consumer.close = AsyncMock()
        consumer.channel_layer = AsyncMock()
        consumer.channel_name = "synthetic-channel"

        await consumer.connect()
        consumer.accept.assert_awaited_once()
        consumer.close.assert_awaited_once_with(code=LiveRunCloseCode.UNAUTHORIZED)
        consumer.channel_layer.group_add.assert_not_awaited()


def test_rejects_missing_or_invalid_jwt_token_with_browser_visible_4401():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)

    async def run():
        for token in ("", "not-a-valid-jwt"):
            socket, connected, _ = await _connect_live_socket(
                owner, execution.id, token=token
            )
            try:
                await _assert_browser_visible_refusal(
                    socket, connected, LIVE_RUN_INVALID_TOKEN_CLOSE_CODE
                )
            finally:
                await socket.disconnect()

    asyncio.run(run())


def test_connect_time_saml_revocation_delivers_browser_visible_4001():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)
    saml_scope = types.SimpleNamespace(org_id=organization.id, token_id=str(uuid4()))

    async def run():
        socket = WebsocketCommunicator(
            URLRouter(websocket_urlpatterns), f"/ws/simulate/runs/{execution.id}/"
        )
        socket.scope["user"] = owner
        socket.scope["auth_scope"] = saml_scope
        socket.scope["auth_token_id"] = saml_scope.token_id
        with patch(
            "sockets.saml_guard.SamlSocketGuard._validate",
            AsyncMock(side_effect=SamlCredentialInvalid("token_revoked")),
        ):
            connected, _ = await socket.connect(timeout=10)
            try:
                await _assert_browser_visible_refusal(socket, connected, 4001)
            finally:
                await socket.disconnect()

    asyncio.run(run())


def test_rejects_when_live_view_feature_flag_is_off_and_respects_org_allowlist(
    settings,
):
    org_allowed, owner_allowed, ws_allowed = _create_tenant()
    org_blocked, owner_blocked, ws_blocked = _create_tenant()
    exec_allowed = _create_execution(org_allowed, ws_allowed)
    exec_blocked = _create_execution(org_blocked, ws_blocked)

    settings.SIMULATE_LIVE_VIEW_ENABLED = False
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()

    async def run_disabled():
        socket, connected, _ = await _connect_live_socket(
            owner_allowed, exec_allowed.id
        )
        try:
            await _assert_browser_visible_refusal(
                socket, connected, LiveRunCloseCode.POLICY_VIOLATION
            )
            # Refused socket must never have joined run group.
            await sync_to_async(publish_live_run_event)(
                exec_allowed.id, 1, _sample_turn_event(1, "must-not-deliver")
            )
            assert await socket.receive_nothing(timeout=0.3)
        finally:
            await socket.disconnect()

    asyncio.run(run_disabled())

    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset({str(org_allowed.id)})

    async def run_allowlist():
        ok_socket, ok_connected, ok_code = await _connect_live_socket(
            owner_allowed, exec_allowed.id
        )
        assert ok_connected, ok_code
        blocked_socket, blocked_connected, _ = await _connect_live_socket(
            owner_blocked, exec_blocked.id
        )
        try:
            await _assert_browser_visible_refusal(
                blocked_socket, blocked_connected, LiveRunCloseCode.POLICY_VIOLATION
            )
            assert await ok_socket.receive_nothing(timeout=0.2)
        finally:
            await ok_socket.disconnect()
            await blocked_socket.disconnect()

    asyncio.run(run_allowlist())


def test_rejects_malformed_ids_unknown_execution_and_deleted_run():
    organization, owner, workspace = _create_tenant()
    deleted_execution = _create_execution(organization, workspace)
    deleted_execution.delete()
    deleted_run_execution = _create_execution(organization, workspace)
    deleted_run_execution.run_test.delete()

    async def run():
        bad_uuid_socket, connected, _ = await _connect_live_socket(owner, "not-a-uuid")
        try:
            await _assert_browser_visible_refusal(
                bad_uuid_socket, connected, LiveRunCloseCode.POLICY_VIOLATION
            )
        finally:
            await bad_uuid_socket.disconnect()

        bad_ws_socket, connected, _ = await _connect_live_socket(
            owner, uuid4(), workspace_id="not-a-uuid"
        )
        try:
            await _assert_browser_visible_refusal(
                bad_ws_socket, connected, LiveRunCloseCode.POLICY_VIOLATION
            )
        finally:
            await bad_ws_socket.disconnect()

        for target_id in (uuid4(), deleted_execution.id, deleted_run_execution.id):
            socket, connected, _ = await _connect_live_socket(owner, target_id)
            try:
                await _assert_browser_visible_refusal(
                    socket, connected, LiveRunCloseCode.FORBIDDEN
                )
            finally:
                await socket.disconnect()

    asyncio.run(run())


def test_rejects_cross_org_and_cross_workspace_and_allows_viewer_and_owner():
    org_a, owner_a, ws_a1 = _create_tenant()
    org_b, owner_b, ws_b1 = _create_tenant()

    ws_a2 = Workspace.no_workspace_objects.create(
        name="Restricted Workspace",
        organization=org_a,
        created_by=owner_a,
        is_active=True,
        is_default=False,
    )
    member_ws1 = _create_user(org_a, ws_a1, role="Member", level=Level.MEMBER)
    viewer_ws1 = _create_user(org_a, ws_a1, role="Viewer", level=Level.VIEWER)

    exec_a1 = _create_execution(org_a, ws_a1)
    exec_a2 = _create_execution(org_a, ws_a2)
    exec_b1 = _create_execution(org_b, ws_b1)

    async def run():
        # Cross-org: Org B owner cannot connect to Org A run.
        cross_org, connected, _ = await _connect_live_socket(owner_b, exec_a1.id)
        try:
            await _assert_browser_visible_refusal(
                cross_org, connected, LiveRunCloseCode.FORBIDDEN
            )
        finally:
            await cross_org.disconnect()

        # Cross-workspace: Member of ws_a1 cannot connect to ws_a2 run.
        cross_ws, connected, _ = await _connect_live_socket(member_ws1, exec_a2.id)
        try:
            await _assert_browser_visible_refusal(
                cross_ws, connected, LiveRunCloseCode.FORBIDDEN
            )
        finally:
            await cross_ws.disconnect()

        # Explicit workspace_id mismatch rejected even for Owner.
        mismatched_ws, connected, _ = await _connect_live_socket(
            owner_a, exec_a2.id, workspace_id=ws_a1.id
        )
        try:
            await _assert_browser_visible_refusal(
                mismatched_ws, connected, LiveRunCloseCode.FORBIDDEN
            )
        finally:
            await mismatched_ws.disconnect()

        # Viewer with workspace access CAN connect and receive events.
        viewer_socket, connected, code = await _connect_live_socket(
            viewer_ws1, exec_a1.id
        )
        assert connected, code

        # Owner has global workspace access across ws_a2 without explicit grant.
        owner_ws2_socket, connected, code = await _connect_live_socket(
            owner_a, exec_a2.id
        )
        assert connected, code

        # Sanity: Org B owner connects to Org B run.
        owner_b_socket, connected, code = await _connect_live_socket(
            owner_b, exec_b1.id
        )
        assert connected, code

        try:
            await sync_to_async(publish_live_run_event)(
                exec_a1.id, 1, _sample_turn_event(1, "for-viewer")
            )
            frame = await viewer_socket.receive_json_from(timeout=5)
            assert frame["event"]["payload"]["text"] == "for-viewer"
            assert await owner_ws2_socket.receive_nothing(timeout=0.3)
            assert await owner_b_socket.receive_nothing(timeout=0.3)
        finally:
            await viewer_socket.disconnect()
            await owner_ws2_socket.disconnect()
            await owner_b_socket.disconnect()

    asyncio.run(run())


def test_ignores_client_data_frames_and_answers_pings():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)

    async def run():
        socket, connected, code = await _connect_live_socket(owner, execution.id)
        assert connected, code
        try:
            await socket.send_json_to({"type": "subscribe", "uuid": str(uuid4())})
            await socket.send_to(text_data="not valid json")
            await socket.send_to(bytes_data=b"")
            assert await socket.receive_nothing(timeout=0.3)

            await socket.send_json_to({"type": "ping"})
            assert await socket.receive_json_from(timeout=5) == {"type": "pong"}

            await sync_to_async(publish_live_run_event)(
                execution.id, 1, _sample_turn_event(1, "still-live")
            )
            frame = await socket.receive_json_from(timeout=5)
            assert frame["seq"] == 1
        finally:
            await socket.disconnect()

    asyncio.run(run())


# --- Membership, workspace, feature-flag, SAML, and DB-outage revalidation ---


def test_open_socket_closes_immediately_when_org_membership_is_revoked():
    organization, owner, workspace = _create_tenant()
    member = _create_user(organization, workspace, role="Member", level=Level.MEMBER)
    execution = _create_execution(organization, workspace)

    def revoke_member():
        membership = OrganizationMembership.no_workspace_objects.get(
            user=member, organization=organization
        )
        membership.is_active = False
        membership.save(update_fields=["is_active"])

    async def run():
        owner_socket, ok, code = await _connect_live_socket(owner, execution.id)
        assert ok, code
        member_socket, ok, code = await _connect_live_socket(member, execution.id)
        assert ok, code
        try:
            await sync_to_async(publish_live_run_event)(
                execution.id, 1, _sample_turn_event(1, "before-revoke")
            )
            assert (await owner_socket.receive_json_from(timeout=5))["seq"] == 1
            assert (await member_socket.receive_json_from(timeout=5))["seq"] == 1

            await sync_to_async(revoke_member)()
            await sync_to_async(publish_live_run_event)(
                execution.id, 2, _sample_turn_event(2, "after-revoke")
            )

            assert (await owner_socket.receive_json_from(timeout=5))["seq"] == 2
            member_events = await _drain_outputs(member_socket)
            assert _frames(member_events) == []
            assert _close_codes(member_events) == [LiveRunCloseCode.FORBIDDEN]
        finally:
            await owner_socket.disconnect()
            await member_socket.disconnect()

    asyncio.run(run())


def test_bulk_org_deactivation_and_workspace_revocation_close_after_interval(
    monkeypatch,
):
    clock = _FakeClock(start=200.0)
    monkeypatch.setattr("sockets.consumers.live_run.time", clock.module)
    monkeypatch.setattr("sockets.membership.time", clock.module)

    organization, owner, workspace = _create_tenant()
    org_member = _create_user(
        organization, workspace, role="Member", level=Level.MEMBER
    )
    ws_member = _create_user(organization, workspace, role="Member", level=Level.MEMBER)
    execution = _create_execution(organization, workspace)

    def bulk_deactivate():
        OrganizationMembership.no_workspace_objects.filter(
            user=org_member, organization=organization
        ).update(is_active=False)
        WorkspaceMembership.no_workspace_objects.filter(
            user=ws_member, workspace=workspace
        ).update(is_active=False)

    async def run():
        owner_sock, ok, code = await _connect_live_socket(owner, execution.id)
        assert ok, code
        org_sock, ok, code = await _connect_live_socket(org_member, execution.id)
        assert ok, code
        ws_sock, ok, code = await _connect_live_socket(ws_member, execution.id)
        assert ok, code
        try:
            await sync_to_async(bulk_deactivate)()
            clock.advance(10.0)

            await sync_to_async(publish_live_run_event)(
                execution.id, 1, _sample_turn_event(1, "after-interval")
            )
            assert (await owner_sock.receive_json_from(timeout=5))["seq"] == 1

            org_events = await _drain_outputs(org_sock)
            ws_events = await _drain_outputs(ws_sock)
            assert (_frames(org_events), _close_codes(org_events)) == (
                [],
                [LiveRunCloseCode.FORBIDDEN],
            )
            assert (_frames(ws_events), _close_codes(ws_events)) == (
                [],
                [LiveRunCloseCode.FORBIDDEN],
            )
        finally:
            await owner_sock.disconnect()
            await org_sock.disconnect()
            await ws_sock.disconnect()

    asyncio.run(run())


def test_mid_session_feature_flag_disable_closes_with_1008(settings):
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)

    async def run():
        socket, ok, code = await _connect_live_socket(owner, execution.id)
        assert ok, code
        try:
            settings.SIMULATE_LIVE_VIEW_ENABLED = False
            await sync_to_async(publish_live_run_event)(
                execution.id, 1, _sample_turn_event(1, "flag-off")
            )
            events = await _drain_outputs(socket)
            assert (_frames(events), _close_codes(events)) == (
                [],
                [LiveRunCloseCode.POLICY_VIOLATION],
            )
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_saml_revocation_closes_open_live_run_socket():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)
    saml_scope = types.SimpleNamespace(org_id=organization.id, token_id=str(uuid4()))
    validate_mock = AsyncMock(
        side_effect=[None, SamlCredentialInvalid("token_revoked")]
    )

    async def run():
        socket = WebsocketCommunicator(
            URLRouter(websocket_urlpatterns), f"/ws/simulate/runs/{execution.id}/"
        )
        socket.scope["user"] = owner
        socket.scope["auth_scope"] = saml_scope
        socket.scope["auth_token_id"] = saml_scope.token_id
        with (
            patch(
                "sockets.saml_guard.SamlSocketGuard._validate",
                validate_mock,
            ),
            patch("sockets.saml_guard.settings.SAML_SOCKET_REVALIDATE_SECONDS", 0),
        ):
            connected, code = await socket.connect(timeout=10)
            assert connected, code
            try:
                await sync_to_async(publish_live_run_event)(
                    execution.id, 1, _sample_turn_event(1, "after-saml-revoke")
                )
                events = await _drain_outputs(socket)
                assert (_frames(events), _close_codes(events)) == ([], [4001])
            finally:
                await socket.disconnect()

    asyncio.run(run())


def test_transient_db_outage_pauses_delivery_then_recovers():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)
    db_state = {"available": True}
    from sockets.org_scope import organization_membership_is_active

    def flaky_membership_check(user_id, organization_id):
        if not db_state["available"]:
            raise OperationalError("synthetic outage")
        return organization_membership_is_active(user_id, organization_id)

    original_membership_changed = LiveRunConsumer.membership_changed

    async def run():
        membership_changed_done = asyncio.Event()

        async def tracked_membership_changed(self, event):
            try:
                await original_membership_changed(self, event)
            finally:
                membership_changed_done.set()

        with (
            patch(
                "sockets.membership.organization_membership_is_active",
                side_effect=flaky_membership_check,
            ),
            patch.object(
                LiveRunConsumer, "membership_changed", tracked_membership_changed
            ),
        ):
            socket, ok, code = await _connect_live_socket(owner, execution.id)
            assert ok, code
            try:
                db_state["available"] = False
                layer = get_channel_layer()
                assert layer is not None
                await layer.group_send(
                    user_socket_group(owner.id),
                    {
                        "type": MEMBERSHIP_CHANGED_EVENT,
                        "organization_id": str(organization.id),
                    },
                )
                await asyncio.wait_for(membership_changed_done.wait(), timeout=5)
                await sync_to_async(publish_live_run_event)(
                    execution.id, 1, _sample_turn_event(1, "during-outage")
                )
                assert await socket.receive_nothing(timeout=0.4)

                db_state["available"] = True
                await sync_to_async(publish_live_run_event)(
                    execution.id, 2, _sample_turn_event(2, "after-recovery")
                )
                frame = await socket.receive_json_from(timeout=5)
                assert frame["seq"] == 2
                assert frame["event"]["payload"]["text"] == "after-recovery"
            finally:
                await socket.disconnect()

    asyncio.run(run())


# --- T17: listen_url containment at publisher and consumer boundaries ---


def test_t17_listen_url_never_transmitted_or_logged_via_publisher_or_raw_group_send():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)
    secret_url = "wss://monitor.vapi.example/listen/super-secret-capability-token"

    raw_call_monitor = {
        "seq": 1,
        "type": LiveViewEventType.CALL_MONITOR.value,
        "at": "2026-12-04T10:15:32.000Z",
        "scenario_key": "billing-refund__t1",
        "listen_url": secret_url,
        "payload": {
            "scenario_key": "billing-refund__t1",
            "provider": "vapi",
            "listen_url": secret_url,
            "listenUrl": secret_url,
            "monitor_url": secret_url,
            "url": secret_url,
            "nested": {"listen_url": secret_url, "keep": "ok"},
            "expires_at": None,
        },
    }

    built_frame = build_live_run_event_frame(1, raw_call_monitor)
    assert built_frame is not None
    assert secret_url not in json.dumps(built_frame)
    assert "listen_url" not in json.dumps(built_frame).lower()
    assert "listenurl" not in json.dumps(built_frame).lower()
    assert built_frame["event"]["payload"]["redacted"] is True
    assert raw_call_monitor["payload"]["listen_url"] == secret_url

    async def run():
        socket, ok, code = await _connect_live_socket(owner, execution.id)
        assert ok, code
        try:
            with patch("simulate.services.live_run_realtime.logger") as mock_logger:
                await sync_to_async(publish_live_run_event)(
                    execution.id, 1, raw_call_monitor
                )
                for call in mock_logger.warning.call_args_list:
                    assert secret_url not in repr(call)

            published_frame = await socket.receive_json_from(timeout=5)
            serializer = LiveWsEventFrameSerializer(data=published_frame)
            assert serializer.is_valid(), serializer.errors
            assert secret_url not in json.dumps(published_frame)
            assert "listen_url" not in json.dumps(published_frame).lower()
            assert published_frame["event"]["payload"]["redacted"] is True

            # Defense-in-depth: bypass publisher and inject listen_url directly on the channel group.
            layer = get_channel_layer()
            assert layer is not None
            await layer.group_send(
                live_run_group_name(execution.id),
                {
                    "type": LiveRunChannelMessageType.EVENT.value,
                    "frame": {
                        "type": LiveWsFrameType.EVENT.value,
                        "seq": 2,
                        "event": {
                            "seq": 2,
                            "type": LiveViewEventType.CALL_MONITOR.value,
                            "at": "2026-12-04T10:15:33.000Z",
                            "scenario_key": "billing-refund__t1",
                            "payload": {
                                "scenario_key": "billing-refund__t1",
                                "provider": "vapi",
                                "listen_url": secret_url,
                                "expires_at": None,
                            },
                        },
                    },
                },
            )
            consumer_frame = await socket.receive_json_from(timeout=5)
            assert consumer_frame["seq"] == 2
            assert secret_url not in json.dumps(consumer_frame)
            assert "listen_url" not in json.dumps(consumer_frame).lower()
            assert consumer_frame["event"]["payload"]["redacted"] is True
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_hosted_harness_job_workspace_is_enforced_when_run_test_workspace_is_null():
    organization, owner, default_workspace = _create_tenant()
    restricted_workspace = Workspace.no_workspace_objects.create(
        name="Harness Restricted Workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    default_member = _create_user(
        organization, default_workspace, role="Member", level=Level.MEMBER
    )
    restricted_member = _create_user(
        organization, restricted_workspace, role="Member", level=Level.MEMBER
    )

    execution = _create_execution(organization, workspace=None)
    HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=restricted_workspace,
        run_test=execution.run_test,
        test_execution=execution,
        run_id=uuid4(),
        idempotency_key=f"live-ws-scope-{uuid4().hex}",
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
    )

    async def run():
        denied, connected, _ = await _connect_live_socket(default_member, execution.id)
        try:
            await _assert_browser_visible_refusal(
                denied, connected, LiveRunCloseCode.FORBIDDEN
            )
        finally:
            await denied.disconnect()

        allowed, connected, code = await _connect_live_socket(
            restricted_member, execution.id
        )
        assert connected, code
        await allowed.disconnect()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_connect_cleans_up_and_closes_1011_when_channel_layer_join_fails():
    organization, owner, workspace = await sync_to_async(_create_tenant)()
    execution = await sync_to_async(_create_execution)(organization, workspace)

    consumer = LiveRunConsumer()
    consumer.scope = {
        "type": "websocket",
        "query_string": b"",
        "user": owner,
        "url_route": {"kwargs": {"test_execution_id": str(execution.id)}},
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    consumer.channel_layer = MagicMock()
    consumer.channel_layer.group_add = AsyncMock(
        side_effect=[None, ConnectionError("redis down")]
    )
    consumer.channel_layer.group_discard = AsyncMock()

    await consumer.connect()
    consumer.accept.assert_not_awaited()
    consumer.close.assert_awaited_once_with(code=LiveRunCloseCode.INTERNAL_ERROR)
    consumer.channel_layer.group_discard.assert_awaited_once_with(
        user_socket_group(owner.id), "synthetic-channel"
    )
