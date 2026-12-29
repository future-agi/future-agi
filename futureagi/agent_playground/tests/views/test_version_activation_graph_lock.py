"""Concurrency tests for version activation on the owner graph lock."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from agent_playground.models.choices import GraphVersionStatus, NodeType, PortDirection
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.port import Port
from agent_playground.services import dataset_bridge
from agent_playground.services.dataset_bridge import activate_version_and_sync
from agent_playground.services.node_crud import create_node
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db(transaction=True)


def _version_detail_url(graph, version):
    return reverse(
        "graph-version-detail",
        kwargs={"pk": str(graph.id), "version_id": str(version.id)},
    )


def _version_activate_url(graph, version):
    return reverse(
        "graph-version-activate",
        kwargs={"pk": str(graph.id), "version_id": str(version.id)},
    )


def _node_create_url(graph, version):
    return reverse(
        "graph-version-node-create",
        kwargs={"pk": str(graph.id), "version_id": str(version.id)},
    )


def _strict_template_ports_payload() -> list[dict]:
    return [
        {
            "id": str(uuid.uuid4()),
            "key": "input1",
            "display_name": "Input 1",
            "direction": PortDirection.INPUT,
            "data_schema": {"type": "string"},
        },
        {
            "id": str(uuid.uuid4()),
            "key": "output1",
            "display_name": "Output 1",
            "direction": PortDirection.OUTPUT,
            "data_schema": {"type": "string"},
        },
    ]


def _create_strict_node(version, node_template, name: str) -> Node:
    node = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=node_template,
        type=NodeType.ATOMIC,
        name=name,
        config={},
        position={"x": 0, "y": 0},
    )
    Port.no_workspace_objects.create(
        node=node,
        key="input1",
        display_name="Input 1",
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )
    Port.no_workspace_objects.create(
        node=node,
        key="output1",
        display_name="Output 1",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )
    return node


def _lock_graph(graph_id):
    return (
        Graph.no_workspace_objects.using("default").select_for_update().get(pk=graph_id)
    )


def _worker_client(user, workspace) -> APIClient:
    """Create an isolated authenticated DRF client for a worker thread."""
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
    )
    return client


def _wait_for_blocked_waiter(pending) -> None:
    """Wait until a competing DB connection blocks on a lock held by this backend."""
    deadline = monotonic() + 15
    with connection.cursor() as cursor:
        while not pending.done():
            cursor.execute(
                "SELECT 1 FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
            if cursor.fetchone():
                return
            assert monotonic() < deadline, "competing connection did not reach lock"
            sleep(0.02)
    pytest.fail("competing connection finished without blocking on the owner lock")


def _run_while_holding_lock(first, second):
    """Hold the first transaction until the second connection blocks on its lock."""

    def competing():
        try:
            return second()
        finally:
            clear_workspace_context()
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            first_result = first()
            pending = pool.submit(competing)
            _wait_for_blocked_waiter(pending)
        return first_result, pending.result(timeout=15)


def test_update_version_activation_blocks_on_owner_graph_lock_for_node_write(
    authenticated_client,
    user,
    organization,
    workspace,
    graph,
    graph_version,
    node_template,
):
    """Activation via PATCH waits for a graph-locked draft node write to commit."""
    assert authenticated_client is not None
    node_id = uuid.uuid4()
    url = _version_detail_url(graph, graph_version)

    def locked_node_write():
        _lock_graph(graph.pk)
        node, _ = create_node(
            version=graph_version,
            data={
                "id": node_id,
                "type": NodeType.ATOMIC,
                "name": "Pre-Activation Node",
                "node_template_id": node_template.id,
                "ports": _strict_template_ports_payload(),
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )
        return node.id

    def activate_via_patch():
        client = _worker_client(user, workspace)
        return client.patch(
            url,
            data={
                "status": GraphVersionStatus.ACTIVE,
                "commit_message": "Release after node write",
            },
            format="json",
        )

    created_node_id, response = _run_while_holding_lock(
        locked_node_write, activate_via_patch
    )

    assert created_node_id == node_id
    assert response.status_code == status.HTTP_200_OK
    graph_version.refresh_from_db()
    assert graph_version.status == GraphVersionStatus.ACTIVE
    assert Node.no_workspace_objects.filter(
        pk=node_id, graph_version=graph_version
    ).exists()


def test_activation_holds_owner_graph_lock_and_refuses_racing_node_write(
    authenticated_client,
    user,
    workspace,
    graph,
    graph_version,
    node_template,
):
    """Node write lands while draft, blocks on activation, and fails once active."""
    node_url = _node_create_url(graph, graph_version)
    before_id = str(uuid.uuid4())
    before_resp = authenticated_client.post(
        node_url,
        data={
            "id": before_id,
            "type": NodeType.ATOMIC,
            "name": "Before Activation",
            "node_template_id": str(node_template.id),
            "ports": _strict_template_ports_payload(),
        },
        format="json",
    )
    assert before_resp.status_code == status.HTTP_201_CREATED
    assert Node.no_workspace_objects.filter(
        pk=before_id, graph_version=graph_version
    ).exists()

    racing_id = str(uuid.uuid4())

    def racing_node_write():
        try:
            with transaction.atomic():
                _lock_graph(graph.pk)
                locked_version = (
                    GraphVersion.no_workspace_objects.using("default")
                    .select_for_update()
                    .get(pk=graph_version.pk)
                )
                observed_status = locked_version.status
            client = _worker_client(user, workspace)
            http_resp = client.post(
                node_url,
                data={
                    "id": racing_id,
                    "type": NodeType.ATOMIC,
                    "name": "Racing Node",
                    "node_template_id": str(node_template.id),
                },
                format="json",
            )
            return observed_status, http_resp
        finally:
            clear_workspace_context()
            connections.close_all()

    real_validate = dataset_bridge.validate_version_for_activation
    pending_holder = []

    with ThreadPoolExecutor(max_workers=1) as pool:

        def _validate_while_racing(version):
            if not pending_holder:
                pending = pool.submit(racing_node_write)
                pending_holder.append(pending)
                _wait_for_blocked_waiter(pending)
            return real_validate(version)

        with patch.object(
            dataset_bridge,
            "validate_version_for_activation",
            side_effect=_validate_while_racing,
        ):
            activate_resp = authenticated_client.patch(
                _version_detail_url(graph, graph_version),
                data={"status": GraphVersionStatus.ACTIVE},
                format="json",
            )

        assert len(pending_holder) == 1
        observed_status, racing_resp = pending_holder[0].result(timeout=15)

    assert activate_resp.status_code == status.HTTP_200_OK
    assert observed_status == GraphVersionStatus.ACTIVE
    assert racing_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE") in str(racing_resp.data)
    assert not Node.no_workspace_objects.filter(pk=racing_id).exists()


@pytest.mark.parametrize("mode", ["endpoint", "service"])
def test_activate_version_endpoint_and_service_block_on_owner_graph_lock(
    mode,
    authenticated_client,
    user,
    workspace,
    graph,
    node_template,
):
    """POST activate_version and activate_version_and_sync both take the graph lock."""
    assert authenticated_client is not None
    initial_status = (
        GraphVersionStatus.INACTIVE if mode == "endpoint" else GraphVersionStatus.DRAFT
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph,
        version_number=3,
        status=initial_status,
        tags=[],
    )
    _create_strict_node(version, node_template, "Valid Node")

    def hold_graph_lock():
        return _lock_graph(graph.pk).pk

    def run_activation():
        if mode == "endpoint":
            client = _worker_client(user, workspace)
            return client.post(_version_activate_url(graph, version))
        activate_version_and_sync(graph, version)
        return None

    locked_id, second_result = _run_while_holding_lock(hold_graph_lock, run_activation)

    assert locked_id == graph.pk
    if mode == "endpoint":
        assert second_result.status_code == status.HTTP_200_OK
    version.refresh_from_db()
    assert version.status == GraphVersionStatus.ACTIVE


@pytest.mark.parametrize("mode", ["update_version", "activate_version"])
def test_concurrent_activations_serialize_and_refuse_second_caller(
    mode,
    authenticated_client,
    user,
    workspace,
    graph,
    node_template,
):
    """Two concurrent activations serialize on the graph lock; the second is refused."""
    initial_status = (
        GraphVersionStatus.DRAFT
        if mode == "update_version"
        else GraphVersionStatus.INACTIVE
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph,
        version_number=4,
        status=initial_status,
        tags=[],
    )
    _create_strict_node(version, node_template, "Concurrent Node")

    def call_endpoint(client):
        if mode == "update_version":
            return client.patch(
                _version_detail_url(graph, version),
                data={"status": GraphVersionStatus.ACTIVE},
                format="json",
            )
        return client.post(_version_activate_url(graph, version))

    def second_caller():
        try:
            return call_endpoint(_worker_client(user, workspace))
        finally:
            clear_workspace_context()
            connections.close_all()

    real_validate = dataset_bridge.validate_version_for_activation
    pending_holder = []

    with ThreadPoolExecutor(max_workers=1) as pool:

        def _validate_while_racing(v):
            if not pending_holder:
                pending = pool.submit(second_caller)
                pending_holder.append(pending)
                _wait_for_blocked_waiter(pending)
            return real_validate(v)

        with patch.object(
            dataset_bridge,
            "validate_version_for_activation",
            side_effect=_validate_while_racing,
        ):
            first_resp = call_endpoint(authenticated_client)

        assert len(pending_holder) == 1
        second_resp = pending_holder[0].result(timeout=15)

    assert first_resp.status_code == status.HTTP_200_OK
    assert second_resp.status_code == status.HTTP_400_BAD_REQUEST
    expected_code = (
        "ONLY_DRAFT_VERSIONS_UPDATABLE"
        if mode == "update_version"
        else "ONLY_INACTIVE_VERSIONS_ACTIVATABLE"
    )
    assert get_error_message(expected_code) in str(second_resp.data)
    version.refresh_from_db()
    assert version.status == GraphVersionStatus.ACTIVE
