"""Real-connection PostgreSQL concurrency tests for node update and cascade delete."""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, transaction

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agent_playground.models import (
    Edge,
    Graph,
    GraphVersion,
    Node,
    NodeConnection,
    NodeType,
    Port,
    PortDirection,
)
from agent_playground.services.node_crud import cascade_soft_delete_node, update_node


def _create_graph_version():
    org = Organization.objects.create(name=f"Org {uuid4().hex[:8]}")
    ws = Workspace.objects.create(name=f"WS {uuid4().hex[:8]}", organization=org)
    user = User.objects.create(
        email=f"playground-{uuid4().hex[:8]}@example.test",
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={"is_active": True},
    )
    graph = Graph.no_workspace_objects.create(
        name=f"Graph {uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
        created_by=user,
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph,
        version_number=1,
    )
    return org, ws, graph, version


def _make_node(version, name: str, position: dict):
    node = Node(
        graph_version=version,
        name=name,
        type=NodeType.ATOMIC,
        config={},
        position=position,
    )
    node.save(skip_validation=True)
    return node


@pytest.mark.django_db(transaction=True)
def test_position_only_update_node_does_not_clobber_concurrent_rename():
    org, ws, _graph, version = _create_graph_version()
    node = _make_node(version, "Original Name", {"x": 0, "y": 0})

    # Simulate two requests loading the same stale instance before patching
    stale_for_position = Node.no_workspace_objects.get(pk=node.pk)
    stale_for_rename = Node.no_workspace_objects.get(pk=node.pk)

    with transaction.atomic():
        update_node(
            node=stale_for_rename,
            data={"name": "Renamed Node"},
            user=None,
            organization=org,
            workspace=ws,
        )

    with transaction.atomic():
        update_node(
            node=stale_for_position,
            data={"position": {"x": 250, "y": 400}},
            user=None,
            organization=org,
            workspace=ws,
        )

    refreshed = Node.no_workspace_objects.get(pk=node.pk)
    assert refreshed.name == "Renamed Node"
    assert refreshed.position == {"x": 250, "y": 400}


@pytest.mark.django_db(transaction=True)
def test_position_only_update_node_does_not_resurrect_concurrently_deleted_node():
    org, ws, _graph, version = _create_graph_version()
    node = _make_node(version, "To Delete", {"x": 10, "y": 20})
    stale_for_position = Node.no_workspace_objects.get(pk=node.pk)

    with transaction.atomic():
        cascade_soft_delete_node(node)

    with pytest.raises(Node.DoesNotExist):
        with transaction.atomic():
            update_node(
                node=stale_for_position,
                data={"position": {"x": 99, "y": 100}},
                user=None,
                organization=org,
                workspace=ws,
            )

    deleted_row = Node.all_objects.get(pk=node.pk)
    assert deleted_row.deleted is True


@pytest.mark.django_db(transaction=True)
def test_concurrent_cascade_soft_delete_serializes_via_graph_version_lock():
    _org, _ws, _graph, version = _create_graph_version()
    node_a = _make_node(version, "Node A", {"x": 0, "y": 0})
    node_b = _make_node(version, "Node B", {"x": 100, "y": 0})
    node_c = _make_node(version, "Node C", {"x": 200, "y": 0})
    port_a_out = Port.no_workspace_objects.create(
        node=node_a,
        key="out",
        display_name="out",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )
    port_b_in = Port.no_workspace_objects.create(
        node=node_b,
        key="in",
        display_name="in",
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )
    port_b_out = Port.no_workspace_objects.create(
        node=node_b,
        key="out",
        display_name="out",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )
    port_c_in = Port.no_workspace_objects.create(
        node=node_c,
        key="in",
        display_name="in",
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )
    NodeConnection.no_workspace_objects.create(
        graph_version=version,
        source_node=node_a,
        target_node=node_b,
    )
    NodeConnection.no_workspace_objects.create(
        graph_version=version,
        source_node=node_b,
        target_node=node_c,
    )
    Edge.no_workspace_objects.create(
        graph_version=version,
        source_port=port_a_out,
        target_port=port_b_in,
    )
    Edge.no_workspace_objects.create(
        graph_version=version,
        source_port=port_b_out,
        target_port=port_c_in,
    )

    # 1. Prove cascade_soft_delete_node acquires the GraphVersion row lock first
    lock_acquired = threading.Event()
    timings: dict[str, float] = {}
    errors: list[BaseException] = []

    def hold_version_lock():
        close_old_connections()
        try:
            with transaction.atomic():
                GraphVersion.no_workspace_objects.select_for_update().get(pk=version.pk)
                lock_acquired.set()
                time.sleep(0.35)
                timings["lock_released"] = time.monotonic()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    def delete_node_c():
        close_old_connections()
        try:
            assert lock_acquired.wait(timeout=5)
            target = Node.no_workspace_objects.get(pk=node_c.pk)
            cascade_soft_delete_node(target)
            timings["delete_finished"] = time.monotonic()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    t_hold = threading.Thread(target=hold_version_lock)
    t_del_c = threading.Thread(target=delete_node_c)
    t_hold.start()
    t_del_c.start()
    t_hold.join(timeout=15)
    t_del_c.join(timeout=15)

    assert not t_hold.is_alive() and not t_del_c.is_alive()
    assert errors == []
    assert timings["delete_finished"] >= timings["lock_released"]

    # 2. Concurrent cascade soft deletes of connected nodes A and B complete with zero deadlock
    barrier = threading.Barrier(2)

    def delete_worker(target_id):
        close_old_connections()
        try:
            target = Node.no_workspace_objects.get(pk=target_id)
            barrier.wait(timeout=5)
            cascade_soft_delete_node(target)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    t1 = threading.Thread(target=delete_worker, args=(node_a.pk,))
    t2 = threading.Thread(target=delete_worker, args=(node_b.pk,))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert Node.no_workspace_objects.filter(graph_version=version).count() == 0
    assert Port.no_workspace_objects.filter(node__graph_version=version).count() == 0
    assert (
        NodeConnection.no_workspace_objects.filter(graph_version=version).count() == 0
    )
    assert Edge.no_workspace_objects.filter(graph_version=version).count() == 0
