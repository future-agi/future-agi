"""Tests for LiveRunConsumer WebSocket push, auth/org/workspace scoping, revalidation, and T6/T17."""

from __future__ import annotations

import asyncio
import json
import types
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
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
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from simulate.constants.live_view import LiveViewEventType, LiveWsFrameType
from simulate.models import HostedHarnessJob, RunTest
from simulate.models import TestExecution as SimulationTestExecution
from simulate.serializers.live_view import (
    LiveWsEventFrameSerializer,
    LiveWsResyncFrameSerializer,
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
from tfc.middleware.jwt_auth import INVALID_TOKEN_CLOSE_CODE, JWTAuthMiddleware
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


def _sample_turn_event(seq: int, text: str = "Hello there") -> dict:
    return {
        "seq": seq,
        "type": LiveViewEventType.SCENARIO_TURN.value,
        "at": datetime(2026, 12, 4, 10, 15, seq, tzinfo=UTC),
        "scenario_key": "billing-refund__t1",
        "payload": {
            "scenario_key": "billing-refund__t1",
            "turn": seq - 1,
            "role": "caller",
            "participant": "Caller",
            "start_ms": 0,
            "end_ms": 1200,
            "text": text,
            "truncated": False,
            "interrupted": False,
            "tool_calls": [],
            "handoff": None,
        },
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
    if resolved_token:
        query_parts.append(f"token={resolved_token}")
    if organization_id is not None:
        query_parts.append(f"organization_id={organization_id}")
    if workspace_id is not None:
        query_parts.append(f"workspace_id={workspace_id}")
    query = "&".join(query_parts)
    path = f"/ws/simulate/runs/{execution_id}/"
    if query:
        path = f"{path}?{query}"
    socket = WebsocketCommunicator(APPLICATION, path)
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


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start
        self.module = types.SimpleNamespace(monotonic=lambda: self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds


# --- T6: Event push, monotonic seq, resync, on_commit, isolation & fail-open ---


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


# --- Auth, feature flag, org/workspace scoping, and client frame rules ---


@pytest.mark.asyncio
async def test_rejects_unauthenticated_consumer_with_4401():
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
        consumer.close.assert_awaited_once_with(code=LiveRunCloseCode.UNAUTHORIZED)
        consumer.accept.assert_not_awaited()


def test_rejects_missing_or_invalid_jwt_token_via_middleware():
    organization, owner, workspace = _create_tenant()
    execution = _create_execution(organization, workspace)

    async def run():
        for token in ("", "not-a-valid-jwt"):
            socket, connected, _ = await _connect_live_socket(
                owner, execution.id, token=token
            )
            try:
                assert connected is True
                closed_event = await socket.receive_output(timeout=5)
                assert closed_event["type"] == "websocket.close"
                assert closed_event["code"] == INVALID_TOKEN_CLOSE_CODE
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
        socket, connected, close_code = await _connect_live_socket(
            owner_allowed, exec_allowed.id
        )
        assert (connected, close_code) == (False, LiveRunCloseCode.POLICY_VIOLATION)
        await socket.disconnect()

    asyncio.run(run_disabled())

    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset({str(org_allowed.id)})

    async def run_allowlist():
        ok_socket, ok_connected, ok_code = await _connect_live_socket(
            owner_allowed, exec_allowed.id
        )
        assert ok_connected, ok_code
        blocked_socket, blocked_connected, blocked_code = await _connect_live_socket(
            owner_blocked, exec_blocked.id
        )
        try:
            assert (blocked_connected, blocked_code) == (
                False,
                LiveRunCloseCode.POLICY_VIOLATION,
            )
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
        bad_uuid_socket, connected, code = await _connect_live_socket(
            owner, "not-a-uuid"
        )
        assert (connected, code) == (False, LiveRunCloseCode.POLICY_VIOLATION)
        await bad_uuid_socket.disconnect()

        bad_ws_socket, connected, code = await _connect_live_socket(
            owner, uuid4(), workspace_id="not-a-uuid"
        )
        assert (connected, code) == (False, LiveRunCloseCode.POLICY_VIOLATION)
        await bad_ws_socket.disconnect()

        for target_id in (uuid4(), deleted_execution.id, deleted_run_execution.id):
            socket, connected, code = await _connect_live_socket(owner, target_id)
            assert (connected, code) == (False, LiveRunCloseCode.FORBIDDEN)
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
        cross_org, connected, code = await _connect_live_socket(owner_b, exec_a1.id)
        assert (connected, code) == (False, LiveRunCloseCode.FORBIDDEN)
        await cross_org.disconnect()

        # Cross-workspace: Member of ws_a1 cannot connect to ws_a2 run.
        cross_ws, connected, code = await _connect_live_socket(member_ws1, exec_a2.id)
        assert (connected, code) == (False, LiveRunCloseCode.FORBIDDEN)
        await cross_ws.disconnect()

        # Explicit workspace_id mismatch rejected even for Owner.
        mismatched_ws, connected, code = await _connect_live_socket(
            owner_a, exec_a2.id, workspace_id=ws_a1.id
        )
        assert (connected, code) == (False, LiveRunCloseCode.FORBIDDEN)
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

    async def run():
        with patch(
            "sockets.membership.organization_membership_is_active",
            side_effect=flaky_membership_check,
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
                await asyncio.sleep(0.1)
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

    # Unit check on frame builder: never mutates caller input, strips all variants, sets redacted=True.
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
                # Ensure the secret URL itself was never passed to any log call.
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
        denied, connected, code = await _connect_live_socket(
            default_member, execution.id
        )
        assert (connected, code) == (False, LiveRunCloseCode.FORBIDDEN)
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
