"""WebSocket consumers enforce the same workspace access rules as HTTP requests.

Exercises the real ASGI stack (``JWTAuthMiddleware(URLRouter(websocket_urlpatterns))``)
with real JWT access tokens, real PostgreSQL models, Redis pub/sub, and the
thread-safe in-memory channel layer across all three paths:

1. ``/ws/graphs/`` when a project has no workspace and the organization has no
   default workspace (plus optional connect-time ``workspace_id`` gating).
2. ``/ws/simulation-updates/?test_id=<uuid>`` scoped to the run's workspace,
   including null-workspace runs and mid-session workspace seat revocation.
3. Annotation-queue discussion broadcasts over ``/ws/connect/`` scoped to the
   queue's workspace (and default/global rules when the queue has no workspace).
"""

import asyncio
import json
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from django.db import transaction
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    QueueItem,
    QueueItemReviewComment,
    QueueItemReviewThread,
    QueueItemSourceType,
)
from model_hub.views.annotation_queues import _broadcast_annotation_discussion_update
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from simulate.models.run_test import RunTest
from simulate.utils.websocket_notifications import notify_simulation_update
from sockets.routing import websocket_urlpatterns
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.jwt_auth import AUTH_PROTOCOL, JWTAuthMiddleware
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.project import Project
from tracer.socket import GraphDataConsumer

pytestmark = pytest.mark.django_db(transaction=True)

APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))
PASSWORD = "Synthetic-ws-workspace-password-1"
GRAPH_REFUSED_CODE = 4003
WORKSPACE_DENIED_CODE = 4403


@pytest.fixture(autouse=True)
def process_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


def _access_token(user) -> str:
    return issue_tokens(user)["access"]


def _offer(token: str) -> list[str]:
    return [AUTH_PROTOCOL, "bearer." + quote(token, safe="")]


def _create_tenant(*, with_default_workspace: bool):
    """Create an org, owner, primary workspace, and optionally a second workspace."""
    suffix = uuid4().hex[:10]
    org = Organization.objects.create(name=f"Synthetic WS Tenant {suffix}")
    set_workspace_context(organization=org)
    try:
        owner = User.objects.create_user(
            email=f"owner-{suffix}@futureagi.com",
            password=PASSWORD,
            name="Synthetic Owner",
            organization=org,
            organization_role=OrganizationRoles.OWNER,
        )
        owner_org_mem = OrganizationMembership.no_workspace_objects.create(
            user=owner,
            organization=org,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=True,
        )
        ws_a = Workspace.no_workspace_objects.create(
            name=f"Workspace A {suffix}",
            organization=org,
            created_by=owner,
            is_active=True,
            is_default=with_default_workspace,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=owner,
            workspace=ws_a,
            organization_membership=owner_org_mem,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )
        ws_b = Workspace.no_workspace_objects.create(
            name=f"Workspace B {suffix}",
            organization=org,
            created_by=owner,
            is_active=True,
            is_default=False,
        )
        return org, owner, ws_a, ws_b
    finally:
        clear_workspace_context()


def _create_member(org, workspace, *, label="member"):
    """Create a non-admin org member seated only in ``workspace``."""
    suffix = uuid4().hex[:10]
    set_workspace_context(organization=org)
    try:
        member = User.objects.create_user(
            email=f"{label}-{suffix}@futureagi.com",
            password=PASSWORD,
            name=f"Synthetic {label}",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
        )
        org_mem = OrganizationMembership.no_workspace_objects.create(
            user=member,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        ws_mem = WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=workspace,
            organization_membership=org_mem,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
        return member, ws_mem
    finally:
        clear_workspace_context()


async def _collect_events(socket, *, settle: float = 0.5) -> list[dict]:
    events = []
    while not await socket.receive_nothing(timeout=settle):
        events.append(await socket.receive_output(timeout=5))
    return events


def _frames(events: list[dict]) -> list[dict]:
    return [json.loads(e["text"]) for e in events if e["type"] == "websocket.send"]


def _close_codes(events: list[dict]) -> list[int | None]:
    return [e.get("code") for e in events if e["type"] == "websocket.close"]


async def _wait_for_simulation_subscribers(org_id, test_id, expected: int) -> None:
    import redis.asyncio as aioredis
    from django.conf import settings

    channel = f"simulation_updates:{org_id}:{test_id}"
    client = aioredis.from_url(settings.REDIS_URL)
    try:
        for _ in range(200):
            [(_, listening)] = await client.pubsub_numsub(channel)
            if listening >= expected:
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"Expected {expected} subscriber(s) on {channel}")
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 1. /ws/graphs/ workspace rule (including no-default-workspace organizations)
# ---------------------------------------------------------------------------


def test_graph_socket_null_workspace_project_without_default_workspace():
    org, owner, ws_a, _ = _create_tenant(with_default_workspace=False)
    member_a, _ = _create_member(org, ws_a, label="graph-member")
    project = Project.no_workspace_objects.create(
        organization=org,
        workspace=None,
        model_type="GenerativeLLM",
        name=f"Synthetic Unscoped Project {uuid4().hex[:8]}",
        trace_type="observe",
        user=owner,
    )
    served: list[str] = []

    async def fake_metrics(self):
        served.append(self.project_id)
        await self.send_json({"type": "metrics", "project": self.project_id})

    member_token = _access_token(member_a)
    owner_token = _access_token(owner)

    async def run():
        member_ws = WebsocketCommunicator(
            APPLICATION,
            f"/ws/graphs/?organization_id={org.pk}",
            subprotocols=["fi.auth.v1", f"bearer.{quote(member_token, safe='')}"],
        )
        owner_ws = WebsocketCommunicator(
            APPLICATION,
            f"/ws/graphs/?organization_id={org.pk}",
            subprotocols=["fi.auth.v1", f"bearer.{quote(owner_token, safe='')}"],
        )
        try:
            assert (await member_ws.connect(timeout=10))[0] is True
            await member_ws.send_json_to(
                {"projectId": str(project.id), "graph": "charts"}
            )
            member_events = await _collect_events(member_ws)
            assert _frames(member_events) == []
            assert _close_codes(member_events) == [GRAPH_REFUSED_CODE]

            assert (await owner_ws.connect(timeout=10))[0] is True
            await owner_ws.send_json_to(
                {"projectId": str(project.id), "graph": "charts"}
            )
            owner_events = await _collect_events(owner_ws)
            assert _close_codes(owner_events) == []
            assert _frames(owner_events) == [
                {"type": "metrics", "project": str(project.id)}
            ]
        finally:
            await member_ws.disconnect()
            await owner_ws.disconnect()

    with patch.object(GraphDataConsumer, "send_metrics_data", fake_metrics):
        asyncio.run(run())

    assert served == [str(project.id)]


def test_graph_socket_explicit_workspace_id_gated_at_connect_and_frame():
    org, owner, ws_a, ws_b = _create_tenant(with_default_workspace=True)
    member_a, _ = _create_member(org, ws_a, label="graph-a")
    member_b, _ = _create_member(org, ws_b, label="graph-b")
    project_a = Project.no_workspace_objects.create(
        organization=org,
        workspace=ws_a,
        model_type="GenerativeLLM",
        name=f"Synthetic WS A Project {uuid4().hex[:8]}",
        trace_type="observe",
        user=owner,
    )
    project_b = Project.no_workspace_objects.create(
        organization=org,
        workspace=ws_b,
        model_type="GenerativeLLM",
        name=f"Synthetic WS B Project {uuid4().hex[:8]}",
        trace_type="observe",
        user=owner,
    )

    async def fake_metrics(self):
        await self.send_json({"type": "metrics", "project": self.project_id})

    token_a = _access_token(member_a)
    token_b = _access_token(member_b)

    async def run():
        # Member of workspace A asking to connect with workspace B is closed 4403.
        denied_ws = WebsocketCommunicator(
            APPLICATION,
            f"/ws/graphs/?organization_id={org.pk}&workspace_id={ws_b.pk}",
            subprotocols=["fi.auth.v1", f"bearer.{quote(token_a, safe='')}"],
        )
        # Member of workspace B connects cleanly with workspace B and reads project B.
        allowed_ws = WebsocketCommunicator(
            APPLICATION,
            f"/ws/graphs/?organization_id={org.pk}&workspace_id={ws_b.pk}",
            subprotocols=["fi.auth.v1", f"bearer.{quote(token_b, safe='')}"],
        )
        try:
            connected, _ = await denied_ws.connect(timeout=10)
            assert connected is True
            denied_events = await _collect_events(denied_ws)
            assert _frames(denied_events) == []
            assert _close_codes(denied_events) == [WORKSPACE_DENIED_CODE]

            assert (await allowed_ws.connect(timeout=10))[0] is True
            await allowed_ws.send_json_to(
                {"projectId": str(project_b.id), "graph": "charts"}
            )
            allowed_events = await _collect_events(allowed_ws)
            assert _close_codes(allowed_events) == []
            assert _frames(allowed_events) == [
                {"type": "metrics", "project": str(project_b.id)}
            ]

            # A ws_b-bound socket cannot request project_a from another workspace.
            await allowed_ws.send_json_to(
                {"projectId": str(project_a.id), "graph": "charts"}
            )
            cross_events = await _collect_events(allowed_ws)
            assert _frames(cross_events) == []
            assert _close_codes(cross_events) == [GRAPH_REFUSED_CODE]
        finally:
            await denied_ws.disconnect()
            await allowed_ws.disconnect()

    with patch.object(GraphDataConsumer, "send_metrics_data", fake_metrics):
        asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. /ws/simulation-updates/ workspace scoping & live revocation
# ---------------------------------------------------------------------------


def test_simulation_socket_scopes_run_test_by_workspace():
    org, owner, ws_a, ws_b = _create_tenant(with_default_workspace=True)
    member_a, _ = _create_member(org, ws_a, label="sim-a")
    member_b, _ = _create_member(org, ws_b, label="sim-b")
    run_test_b = RunTest.no_workspace_objects.create(
        name=f"Synthetic WS B Run {uuid4().hex[:8]}",
        organization=org,
        workspace=ws_b,
    )
    token_a = _access_token(member_a)
    token_b = _access_token(member_b)
    token_owner = _access_token(owner)

    async def run():
        path = (
            f"/ws/simulation-updates/?test_id={run_test_b.pk}&organization_id={org.pk}"
        )
        denied = WebsocketCommunicator(APPLICATION, path, subprotocols=_offer(token_a))
        spoofed = WebsocketCommunicator(
            APPLICATION,
            f"{path}&workspace_id={ws_a.pk}",
            subprotocols=_offer(token_a),
        )
        allowed_member = WebsocketCommunicator(
            APPLICATION, path, subprotocols=_offer(token_b)
        )
        allowed_owner = WebsocketCommunicator(
            APPLICATION, path, subprotocols=_offer(token_owner)
        )
        try:
            assert await denied.connect(timeout=10) == (True, AUTH_PROTOCOL)
            denied_events = await _collect_events(denied)
            assert _frames(denied_events) == []
            assert _close_codes(denied_events) == [WORKSPACE_DENIED_CODE]

            assert await spoofed.connect(timeout=10) == (True, AUTH_PROTOCOL)
            spoofed_events = await _collect_events(spoofed)
            assert _frames(spoofed_events) == []
            assert _close_codes(spoofed_events) == [WORKSPACE_DENIED_CODE]

            assert await allowed_member.connect(timeout=10) == (True, AUTH_PROTOCOL)
            assert await allowed_owner.connect(timeout=10) == (True, AUTH_PROTOCOL)
            await _wait_for_simulation_subscribers(org.pk, run_test_b.pk, 2)

            exec_id = uuid4()
            await sync_to_async(notify_simulation_update)(
                org.pk, run_test_b.pk, exec_id
            )
            expected = {
                "type": "simulation_update",
                "data": {
                    "run_test_id": str(run_test_b.pk),
                    "test_execution_id": str(exec_id),
                },
            }
            assert await allowed_member.receive_json_from(timeout=10) == expected
            assert await allowed_owner.receive_json_from(timeout=10) == expected
        finally:
            await denied.disconnect()
            await spoofed.disconnect()
            await allowed_member.disconnect()
            await allowed_owner.disconnect()

    asyncio.run(run())


def test_simulation_socket_null_workspace_run_without_default_workspace():
    org, owner, ws_a, _ = _create_tenant(with_default_workspace=False)
    member_a, _ = _create_member(org, ws_a, label="sim-null")
    run_test_null = RunTest.no_workspace_objects.create(
        name=f"Synthetic Unscoped Run {uuid4().hex[:8]}",
        organization=org,
        workspace=None,
    )
    token_a = _access_token(member_a)
    token_owner = _access_token(owner)

    async def run():
        path = (
            f"/ws/simulation-updates/?test_id={run_test_null.pk}"
            f"&organization_id={org.pk}"
        )
        denied = WebsocketCommunicator(APPLICATION, path, subprotocols=_offer(token_a))
        allowed = WebsocketCommunicator(
            APPLICATION, path, subprotocols=_offer(token_owner)
        )
        try:
            assert await denied.connect(timeout=10) == (True, AUTH_PROTOCOL)
            denied_events = await _collect_events(denied)
            assert _frames(denied_events) == []
            assert _close_codes(denied_events) == [WORKSPACE_DENIED_CODE]

            assert await allowed.connect(timeout=10) == (True, AUTH_PROTOCOL)
            await _wait_for_simulation_subscribers(org.pk, run_test_null.pk, 1)

            exec_id = uuid4()
            await sync_to_async(notify_simulation_update)(
                org.pk, run_test_null.pk, exec_id
            )
            assert await allowed.receive_json_from(timeout=10) == {
                "type": "simulation_update",
                "data": {
                    "run_test_id": str(run_test_null.pk),
                    "test_execution_id": str(exec_id),
                },
            }
        finally:
            await denied.disconnect()
            await allowed.disconnect()

    asyncio.run(run())


def test_simulation_socket_closes_when_workspace_seat_revoked(settings):
    settings.SOCKET_MEMBERSHIP_REVALIDATE_SECONDS = 0
    org, owner, _, ws_b = _create_tenant(with_default_workspace=True)
    member_b, ws_mem_b = _create_member(org, ws_b, label="sim-revoke")
    run_test_b = RunTest.no_workspace_objects.create(
        name=f"Synthetic Revoke Run {uuid4().hex[:8]}",
        organization=org,
        workspace=ws_b,
    )
    token_b = _access_token(member_b)
    token_owner = _access_token(owner)

    async def run():
        path = (
            f"/ws/simulation-updates/?test_id={run_test_b.pk}&organization_id={org.pk}"
        )
        member_ws = WebsocketCommunicator(
            APPLICATION, path, subprotocols=_offer(token_b)
        )
        owner_ws = WebsocketCommunicator(
            APPLICATION, path, subprotocols=_offer(token_owner)
        )
        try:
            assert await member_ws.connect(timeout=10) == (True, AUTH_PROTOCOL)
            assert await owner_ws.connect(timeout=10) == (True, AUTH_PROTOCOL)
            await _wait_for_simulation_subscribers(org.pk, run_test_b.pk, 2)

            first_exec = uuid4()
            await sync_to_async(notify_simulation_update)(
                org.pk, run_test_b.pk, first_exec
            )
            first_frame = await member_ws.receive_json_from(timeout=10)
            assert first_frame["data"]["test_execution_id"] == str(first_exec)
            assert await owner_ws.receive_json_from(timeout=10) == first_frame

            # Revoke only workspace B seat while keeping organization membership active.
            await sync_to_async(
                lambda: WorkspaceMembership.no_workspace_objects.filter(
                    pk=ws_mem_b.pk
                ).update(is_active=False)
            )()

            second_exec = uuid4()
            await sync_to_async(notify_simulation_update)(
                org.pk, run_test_b.pk, second_exec
            )
            owner_second = await owner_ws.receive_json_from(timeout=10)
            assert owner_second["data"]["test_execution_id"] == str(second_exec)

            member_events = await _collect_events(member_ws)
            assert _frames(member_events) == []
            assert _close_codes(member_events) == [WORKSPACE_DENIED_CODE]
        finally:
            await member_ws.disconnect()
            await owner_ws.disconnect()

    asyncio.run(run())


def test_simulation_socket_denies_other_org_and_deleted_run_test():
    org, owner, _, ws_b = _create_tenant(with_default_workspace=True)
    other_org, _, other_ws, _ = _create_tenant(with_default_workspace=True)
    member_b, _ = _create_member(org, ws_b, label="sim-deleted")

    other_run = RunTest.no_workspace_objects.create(
        name=f"Synthetic Other Org Run {uuid4().hex[:8]}",
        organization=other_org,
        workspace=other_ws,
    )
    deleted_run = RunTest.no_workspace_objects.create(
        name=f"Synthetic Deleted Run {uuid4().hex[:8]}",
        organization=org,
        workspace=ws_b,
    )
    RunTest._base_manager.filter(pk=deleted_run.pk).update(deleted=True)

    token_owner = _access_token(owner)
    token_member = _access_token(member_b)

    async def run():
        other_ws_conn = WebsocketCommunicator(
            APPLICATION,
            f"/ws/simulation-updates/?test_id={other_run.pk}&organization_id={org.pk}",
            subprotocols=_offer(token_owner),
        )
        deleted_ws_conn = WebsocketCommunicator(
            APPLICATION,
            f"/ws/simulation-updates/?test_id={deleted_run.pk}"
            f"&organization_id={org.pk}",
            subprotocols=_offer(token_member),
        )
        try:
            assert await other_ws_conn.connect(timeout=10) == (True, AUTH_PROTOCOL)
            other_events = await _collect_events(other_ws_conn)
            assert _frames(other_events) == []
            assert _close_codes(other_events) == [WORKSPACE_DENIED_CODE]

            assert await deleted_ws_conn.connect(timeout=10) == (True, AUTH_PROTOCOL)
            deleted_events = await _collect_events(deleted_ws_conn)
            assert _frames(deleted_events) == []
            assert _close_codes(deleted_events) == [WORKSPACE_DENIED_CODE]
        finally:
            await other_ws_conn.disconnect()
            await deleted_ws_conn.disconnect()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Annotation-queue discussion broadcast workspace scoping on /ws/connect/
# ---------------------------------------------------------------------------


def test_annotation_discussion_broadcast_scoped_to_queue_workspace(settings):
    settings.ANNOTATION_DISCUSSION_NOTIFICATIONS_ASYNC = True
    org, owner, ws_a, ws_b = _create_tenant(with_default_workspace=True)
    member_a, _ = _create_member(org, ws_a, label="anno-a")
    member_b, _ = _create_member(org, ws_b, label="anno-b")

    set_workspace_context(organization=org, workspace=ws_b)
    try:
        queue_b = AnnotationQueue.no_workspace_objects.create(
            name=f"Synthetic WS B Queue {uuid4().hex[:8]}",
            organization=org,
            workspace=ws_b,
            created_by=owner,
        )
        item_b = QueueItem.no_workspace_objects.create(
            queue=queue_b,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            organization=org,
            workspace=ws_b,
        )
    finally:
        clear_workspace_context()

    token_a = _access_token(member_a)
    token_b = _access_token(member_b)
    token_owner = _access_token(owner)

    def _post_discussion_comment():
        clear_workspace_context()
        try:
            client = APIClient()
            discussion_url = (
                f"/model-hub/annotation-queues/{queue_b.id}/"
                f"items/{item_b.id}/discussion/"
            )
            resp = client.post(
                discussion_url,
                {"comment": "Workspace B live discussion update"},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {token_owner}",
                HTTP_X_ORGANIZATION_ID=str(org.id),
                HTTP_X_WORKSPACE_ID=str(ws_b.id),
            )
            return resp.status_code
        finally:
            clear_workspace_context()

    async def run():
        base_path = f"/ws/connect/?organization_id={org.pk}"
        # Explicit unauthorized workspace_id on /ws/connect/ is refused at connect.
        denied_ws_connect = WebsocketCommunicator(
            APPLICATION,
            f"{base_path}&workspace_id={ws_b.pk}",
            subprotocols=_offer(token_a),
        )
        sock_a = WebsocketCommunicator(
            APPLICATION, base_path, subprotocols=_offer(token_a)
        )
        sock_b = WebsocketCommunicator(
            APPLICATION, base_path, subprotocols=_offer(token_b)
        )
        sock_owner = WebsocketCommunicator(
            APPLICATION, base_path, subprotocols=_offer(token_owner)
        )
        try:
            assert await denied_ws_connect.connect(timeout=10) == (True, AUTH_PROTOCOL)
            connect_events = await _collect_events(denied_ws_connect)
            assert _frames(connect_events) == []
            assert _close_codes(connect_events) == [WORKSPACE_DENIED_CODE]

            assert await sock_a.connect(timeout=10) == (True, AUTH_PROTOCOL)
            assert await sock_b.connect(timeout=10) == (True, AUTH_PROTOCOL)
            assert await sock_owner.connect(timeout=10) == (True, AUTH_PROTOCOL)

            status_code = await sync_to_async(_post_discussion_comment)()
            assert status_code == status.HTTP_200_OK

            frame_b = await sock_b.receive_json_from(timeout=10)
            frame_owner = await sock_owner.receive_json_from(timeout=10)
            assert frame_b["type"] == "annotation_discussion_updated"
            assert frame_b["data"]["queue_id"] == str(queue_b.id)
            assert frame_b["data"]["item_id"] == str(item_b.id)
            assert frame_owner == frame_b

            # Member seated only in workspace A must receive no broadcast.
            assert await sock_a.receive_nothing(timeout=0.5)
        finally:
            await denied_ws_connect.disconnect()
            await sock_a.disconnect()
            await sock_b.disconnect()
            await sock_owner.disconnect()

    with patch("model_hub.views.annotation_queues.email_helper"):
        asyncio.run(run())


def test_annotation_discussion_broadcast_null_workspace_without_default(settings):
    settings.ANNOTATION_DISCUSSION_NOTIFICATIONS_ASYNC = True
    org, owner, ws_a, _ = _create_tenant(with_default_workspace=False)
    member_a, _ = _create_member(org, ws_a, label="anno-null")

    set_workspace_context(organization=org)
    try:
        queue_null = AnnotationQueue.no_workspace_objects.create(
            name=f"Synthetic Unscoped Queue {uuid4().hex[:8]}",
            organization=org,
            workspace=None,
            created_by=owner,
        )
        item_null = QueueItem.no_workspace_objects.create(
            queue=queue_null,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            organization=org,
            workspace=None,
        )
        thread = QueueItemReviewThread.no_workspace_objects.create(
            queue_item=item_null,
            created_by=owner,
            organization=org,
            workspace=None,
        )
        comment = QueueItemReviewComment.no_workspace_objects.create(
            thread=thread,
            queue_item=item_null,
            reviewer=owner,
            comment="Unscoped queue update",
            organization=org,
            workspace=None,
        )
    finally:
        clear_workspace_context()

    token_a = _access_token(member_a)
    token_owner = _access_token(owner)

    def _trigger_broadcast():
        with transaction.atomic():
            _broadcast_annotation_discussion_update(item_null, comment, thread)

    async def run():
        path = f"/ws/connect/?organization_id={org.pk}"
        sock_a = WebsocketCommunicator(APPLICATION, path, subprotocols=_offer(token_a))
        sock_owner = WebsocketCommunicator(
            APPLICATION, path, subprotocols=_offer(token_owner)
        )
        try:
            assert await sock_a.connect(timeout=10) == (True, AUTH_PROTOCOL)
            assert await sock_owner.connect(timeout=10) == (True, AUTH_PROTOCOL)

            await sync_to_async(_trigger_broadcast)()

            owner_frame = await sock_owner.receive_json_from(timeout=10)
            assert owner_frame["type"] == "annotation_discussion_updated"
            assert owner_frame["data"]["queue_id"] == str(queue_null.id)
            assert owner_frame["data"]["item_id"] == str(item_null.id)
            assert owner_frame["data"]["comment_id"] == str(comment.id)

            # Without a default workspace, a non-admin member must receive no broadcast.
            assert await sock_a.receive_nothing(timeout=0.5)
        finally:
            await sock_a.disconnect()
            await sock_owner.disconnect()

    asyncio.run(run())
