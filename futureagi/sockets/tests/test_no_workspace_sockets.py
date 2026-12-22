"""A socket of a member with no workspace seat is refused at connect.

Each consumer marks its socket where it resolves the organization, as HTTP
authentication marks a request: the user is below organization Admin with no
seat in an active workspace of that organization. A marked socket on a route
off the allowlist in accounts.no_workspace_access, which is every socket
route, is accepted only to be closed with the no-reconnect code and the
reason ``no_workspace_access``; no group is joined and no frame is sent. A
seated member connects as before. All data here is synthetic.
"""

import asyncio
from uuid import uuid4

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import (
    NO_WORKSPACE_ACCESS_CODE,
    NO_WORKSPACE_ALLOWED_URL_NAMES,
    SOCKET_ROUTE_NAMES,
    socket_route_name,
)
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.consumer import DataConsumer
from sockets.consumers.live_run import LiveRunConsumer
from sockets.no_workspace import NO_WORKSPACE_ACCESS_CLOSE_CODE
from sockets.prompt_stream_consumer import PromptStreamConsumer
from sockets.routing import websocket_urlpatterns
from sockets.simulation_consumer import SimulationUpdateConsumer
from sockets.tests.test_membership_revalidation import (  # noqa: F401 - fixture
    create_member,
    create_organization,
    process_channel_layer,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.socket import GraphDataConsumer

pytestmark = pytest.mark.django_db(transaction=True)

REFUSAL = {
    "type": "websocket.close",
    "code": NO_WORKSPACE_ACCESS_CLOSE_CODE,
    "reason": NO_WORKSPACE_ACCESS_CODE,
}

SEATLESS = [
    pytest.param(Level.MEMBER, OrganizationRoles.MEMBER, id="member"),
    pytest.param(Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY, id="viewer"),
    # The older stored organization row ("workspace_admin", 8), which reads
    # as Member: below organization Admin.
    pytest.param(Level.ADMIN, OrganizationRoles.WORKSPACE_ADMIN, id="sub_admin"),
]


def create_seatless_member(org, level=Level.MEMBER, role=OrganizationRoles.MEMBER):
    """An organization member with no workspace seat."""
    suffix = uuid4().hex
    set_workspace_context(organization=org)
    try:
        member = User.objects.create_user(
            email=f"seatless-{suffix}@example.invalid",
            password="Synthetic-seatless-socket-password",
            name="Synthetic Seatless Member",
            organization=org,
            organization_role=role,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=member, organization=org, role=role, level=level, is_active=True
        )
        return member
    finally:
        clear_workspace_context()


def handshake(consumer, path, user, first_frame=None):
    """Connect ``user`` to ``consumer`` at ``path``; return whether the
    handshake was accepted and every event the socket sent after it."""

    async def run():
        socket = WebsocketCommunicator(consumer.as_asgi(), path)
        socket.scope["user"] = user
        try:
            connected, _ = await socket.connect(timeout=10)
            if first_frame is not None:
                await socket.send_json_to(first_frame)
            events = []
            while not await socket.receive_nothing(timeout=0.5):
                events.append(await socket.receive_output(timeout=5))
            return connected, events
        finally:
            await socket.disconnect()

    return asyncio.run(run())


def _socket_routes():
    """Every socket route regex but the final catch-all."""
    return [
        route.pattern.regex
        for route in websocket_urlpatterns
        if route.pattern.regex.pattern != "^"
    ]


def test_every_socket_route_is_named_and_none_is_allowlisted():
    routes = _socket_routes()
    for path, name in SOCKET_ROUTE_NAMES.items():
        assert name not in NO_WORKSPACE_ALLOWED_URL_NAMES, name
        assert any(regex.match(path.lstrip("/")) for regex in routes), path
    for regex in routes:
        named = [path for path in SOCKET_ROUTE_NAMES if regex.match(path.lstrip("/"))]
        assert named, regex.pattern


@pytest.mark.parametrize("level, role", SEATLESS)
def test_a_seatless_members_relay_socket_is_refused(level, role):
    org, _, _, _ = create_organization()
    member = create_seatless_member(org, level, role)

    connected, events = handshake(
        DataConsumer, f"/ws/connect/?organization_id={org.pk}", member
    )

    assert connected
    assert events == [REFUSAL]


def test_a_seatless_members_graph_socket_is_refused():
    org, _, _, _ = create_organization()
    member = create_seatless_member(org)

    connected, events = handshake(
        GraphDataConsumer, f"/ws/graphs/?organization_id={org.pk}", member
    )

    assert connected
    assert events == [REFUSAL]


def test_a_seatless_members_simulation_socket_is_refused():
    org, _, _, _ = create_organization()
    member = create_seatless_member(org)

    connected, events = handshake(
        SimulationUpdateConsumer,
        f"/ws/simulation-updates/?organization_id={org.pk}&test_id={uuid4()}",
        member,
    )

    assert connected
    assert events == [REFUSAL]


def test_a_seatless_members_prompt_stream_socket_is_refused():
    org, _, workspace, _ = create_organization()
    member = create_seatless_member(org)

    connected, events = handshake(
        PromptStreamConsumer, f"/ws/prompt-stream/?workspace_id={workspace.pk}", member
    )

    assert connected
    assert events == [REFUSAL]


def test_socket_route_name_resolves_parameterized_live_run_paths():
    execution_id = uuid4()
    assert (
        socket_route_name({"path": f"/ws/simulate/runs/{execution_id}/"})
        == "socket-simulate-run-live"
    )
    assert (
        socket_route_name(
            {
                "path": f"/api/ws/simulate/runs/{execution_id}/",
                "root_path": "/api",
            }
        )
        == "socket-simulate-run-live"
    )
    assert socket_route_name({"path": "/ws/simulate/runs/"}) is None
    assert (
        socket_route_name({"path": f"/ws/simulate/runs/{execution_id}/extra/"}) is None
    )
    assert socket_route_name({"path": f"/ws/simulate/runs/{execution_id}"}) is None


def test_a_seatless_members_live_run_socket_is_refused():
    org, _, _, _ = create_organization()
    member = create_seatless_member(org)

    connected, events = handshake(
        LiveRunConsumer,
        f"/ws/simulate/runs/{uuid4()}/?organization_id={org.pk}",
        member,
    )

    assert connected
    assert events == [REFUSAL]


def test_a_seated_members_relay_socket_connects_as_before():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    connected, events = handshake(
        DataConsumer,
        f"/ws/connect/?organization_id={org.pk}",
        member,
        first_frame={"type": "ping"},
    )

    assert connected
    assert [event["type"] for event in events] == ["websocket.send"]
    assert '"pong"' in events[0]["text"]


def test_an_owners_relay_socket_connects_as_before():
    org, owner, _, _ = create_organization()

    connected, events = handshake(
        DataConsumer,
        f"/ws/connect/?organization_id={org.pk}",
        owner,
        first_frame={"type": "ping"},
    )

    assert connected
    assert [event["type"] for event in events] == ["websocket.send"]


def test_a_seat_in_a_deleted_workspace_reads_as_no_seat_on_the_relay_socket():
    """A member whose only seat is in a deleted workspace is refused like a
    member with no seat."""
    org, owner, _, _ = create_organization()
    member = create_seatless_member(org)
    set_workspace_context(organization=org)
    try:
        seated_in = Workspace.no_workspace_objects.create(
            name=f"Synthetic deleted seat {uuid4().hex[:8]}",
            organization=org,
            is_default=False,
            is_active=True,
            created_by=owner,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=seated_in,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=OrganizationMembership.no_workspace_objects.get(
                user=member, organization=org
            ),
            is_active=True,
        )
        seated_in.delete()
    finally:
        clear_workspace_context()

    connected, events = handshake(
        DataConsumer, f"/ws/connect/?organization_id={org.pk}", member
    )

    assert connected
    assert events == [REFUSAL]
