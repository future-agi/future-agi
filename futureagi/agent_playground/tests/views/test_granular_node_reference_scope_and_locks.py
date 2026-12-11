"""Granular node writes re-authorize under lock and enforce port-reference scope."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.urls import reverse
from rest_framework import status

from accounts.models.workspace import Workspace
from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.port import Port
from agent_playground.services.node_crud import create_node, update_node
from agent_playground.utils.reference_locks import lock_reference_graphs
from agent_playground.utils.version_content import create_port


def _node_create_url(graph, version):
    return reverse(
        "graph-version-node-create",
        kwargs={"pk": graph.id, "version_id": version.id},
    )


def _node_detail_url(graph, version, node_id):
    return reverse(
        "graph-version-node-detail",
        kwargs={"pk": graph.id, "version_id": version.id, "node_id": node_id},
    )


def _fe_port(ref_port_id, *, display_name="summary"):
    return {
        "id": str(uuid.uuid4()),
        "key": "custom",
        "display_name": display_name,
        "direction": PortDirection.OUTPUT,
        "ref_port_id": str(ref_port_id),
    }


def _make_port(version, node_template, *, direction=PortDirection.OUTPUT, name="out"):
    ref_node = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=node_template,
        type=NodeType.ATOMIC,
        name=f"RefNode-{uuid.uuid4().hex[:6]}",
        config={},
    )
    return Port.no_workspace_objects.create(
        node=ref_node,
        key=f"{direction}1",
        display_name=name,
        direction=direction,
        data_schema={"type": "string"},
    )


def _race_writes(first, second):
    """Hold the first commit until the second connection blocks on its row lock."""

    def competing_write():
        try:
            return second()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            result = first()
            pending = pool.submit(competing_write)
            deadline = monotonic() + 15
            with connection.cursor() as cursor:
                while not pending.done():
                    cursor.execute(
                        "SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if cursor.fetchone():
                        break
                    assert monotonic() < deadline, "second write did not reach lock"
                    sleep(0.02)
                else:
                    pytest.fail("second write finished before the first committed")
        return result, pending.result(timeout=15)


@pytest.fixture
def separate_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Separate Node Scope Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("target_kind", ["atomic", "template_subgraph", "own_subgraph"])
def test_granular_node_create_reauthorizes_after_workspace_move(
    authenticated_client,
    graph,
    graph_version,
    node_template,
    active_referenced_graph_version,
    active_template_graph_version,
    separate_workspace,
    target_kind,
):
    node_id = str(uuid.uuid4())
    if target_kind == "atomic":
        payload = {
            "id": node_id,
            "type": NodeType.ATOMIC,
            "name": "Atomic After Move",
            "node_template_id": str(node_template.id),
        }
    elif target_kind == "template_subgraph":
        payload = {
            "id": node_id,
            "type": NodeType.SUBGRAPH,
            "name": "Template Subgraph After Move",
            "ref_graph_version_id": str(active_template_graph_version.id),
        }
    else:
        payload = {
            "id": node_id,
            "type": NodeType.SUBGRAPH,
            "name": "Own Subgraph After Move",
            "ref_graph_version_id": str(active_referenced_graph_version.id),
        }

    def move_owner_workspace():
        locked = (
            Graph.no_workspace_objects.using("default")
            .select_for_update()
            .get(pk=graph.pk)
        )
        locked.workspace = separate_workspace
        locked.save(update_fields=["workspace"])

    def send_create():
        return authenticated_client.post(
            _node_create_url(graph, graph_version), payload, format="json"
        )

    _, response = _race_writes(move_owner_workspace, send_create)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not Node.all_objects.using("default").filter(pk=node_id).exists()
    graph.refresh_from_db(using="default")
    assert graph.workspace_id == separate_workspace.id


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "edit_kind", ["name", "set_template_ref", "clear_ref", "replace_ports"]
)
def test_granular_node_patch_reauthorizes_after_workspace_move(
    authenticated_client,
    graph,
    graph_version,
    node_template,
    active_template_graph_version,
    separate_workspace,
    edit_kind,
):
    template_port = _make_port(active_template_graph_version, node_template)
    target_node = Node.no_workspace_objects.create(
        graph_version=graph_version,
        type=NodeType.SUBGRAPH,
        name="Original Subgraph",
        ref_graph_version=active_template_graph_version,
        config={},
    )
    existing_port = Port.no_workspace_objects.create(
        node=target_node,
        key="custom",
        display_name="existing_out",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
        ref_port=template_port,
    )

    if edit_kind == "name":
        payload = {"name": "Renamed After Move"}
    elif edit_kind == "set_template_ref":
        payload = {"ref_graph_version_id": str(active_template_graph_version.id)}
    elif edit_kind == "clear_ref":
        payload = {"ref_graph_version_id": None}
    else:
        payload = {"ports": [_fe_port(template_port.id, display_name="replaced_out")]}

    def move_owner_workspace():
        locked = (
            Graph.no_workspace_objects.using("default")
            .select_for_update()
            .get(pk=graph.pk)
        )
        locked.workspace = separate_workspace
        locked.save(update_fields=["workspace"])

    def send_patch():
        return authenticated_client.patch(
            _node_detail_url(graph, graph_version, target_node.pk),
            payload,
            format="json",
        )

    _, response = _race_writes(move_owner_workspace, send_patch)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    target_node.refresh_from_db(using="default")
    assert target_node.name == "Original Subgraph"
    assert target_node.ref_graph_version_id == active_template_graph_version.id
    live_ports = list(
        Port.no_workspace_objects.using("default")
        .filter(node=target_node, direction=PortDirection.OUTPUT)
        .values_list("id", flat=True)
    )
    assert live_ports == [existing_port.id]


@pytest.mark.django_db(transaction=True)
def test_granular_node_delete_reauthorizes_after_workspace_move(
    authenticated_client, graph, graph_version, node, separate_workspace
):
    def move_owner_workspace():
        locked = (
            Graph.no_workspace_objects.using("default")
            .select_for_update()
            .get(pk=graph.pk)
        )
        locked.workspace = separate_workspace
        locked.save(update_fields=["workspace"])

    def send_delete():
        return authenticated_client.delete(
            _node_detail_url(graph, graph_version, node.pk)
        )

    _, response = _race_writes(move_owner_workspace, send_delete)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    node.refresh_from_db(using="default")
    assert not node.deleted


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["node-create", "node-patch"])
def test_granular_node_reference_rejects_target_moved_to_other_workspace_under_lock(
    authenticated_client,
    graph,
    graph_version,
    referenced_graph,
    active_referenced_graph_version,
    separate_workspace,
    route,
):
    existing_node = None
    if route == "node-patch":
        existing_node = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.SUBGRAPH,
            name="Target Move Patch Node",
            config={},
        )

    def move_target_workspace():
        locked = (
            Graph.no_workspace_objects.using("default")
            .select_for_update()
            .get(pk=referenced_graph.pk)
        )
        locked.workspace = separate_workspace
        locked.save(update_fields=["workspace"])

    def send_write():
        if route == "node-create":
            return authenticated_client.post(
                _node_create_url(graph, graph_version),
                {
                    "id": str(uuid.uuid4()),
                    "type": NodeType.SUBGRAPH,
                    "name": "Target Moved Subgraph",
                    "ref_graph_version_id": str(active_referenced_graph_version.id),
                },
                format="json",
            )
        assert existing_node is not None
        return authenticated_client.patch(
            _node_detail_url(graph, graph_version, existing_node.pk),
            {"ref_graph_version_id": str(active_referenced_graph_version.id)},
            format="json",
        )

    _, response = _race_writes(move_target_workspace, send_write)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    nodes = Node.no_workspace_objects.using("default")
    assert not nodes.filter(ref_graph_version=active_referenced_graph_version).exists()


@pytest.mark.django_db(transaction=True)
def test_lock_reference_graphs_rejects_owner_workspace_change_under_lock(
    graph,
    graph_version,
    active_template_graph_version,
    organization,
    workspace,
    separate_workspace,
):
    def move_owner_workspace():
        locked = (
            Graph.no_workspace_objects.using("default")
            .select_for_update()
            .get(pk=graph.pk)
        )
        locked.workspace = separate_workspace
        locked.save(update_fields=["workspace"])

    def acquire_lock():
        with transaction.atomic():
            with pytest.raises(Graph.DoesNotExist):
                lock_reference_graphs(
                    graph,
                    [active_template_graph_version.pk],
                    owner_version_id=graph_version.pk,
                    organization_id=organization.id,
                    workspace_id=workspace.id,
                    allow_template_owner=False,
                )
        return "rejected"

    _, outcome = _race_writes(move_owner_workspace, acquire_lock)
    assert outcome == "rejected"


@pytest.mark.unit
def test_service_granular_writes_reject_stale_owner_after_workspace_move(
    graph,
    graph_version,
    node_template,
    active_template_graph_version,
    user,
    organization,
    workspace,
    separate_workspace,
):
    template_port = _make_port(active_template_graph_version, node_template)
    existing = Node.no_workspace_objects.create(
        graph_version=graph_version,
        type=NodeType.SUBGRAPH,
        name="Stale Owner Node",
        ref_graph_version=active_template_graph_version,
        config={},
    )

    graph.workspace = separate_workspace
    graph.save(update_fields=["workspace"])

    created_id = uuid.uuid4()
    with pytest.raises(Graph.DoesNotExist):
        create_node(
            graph_version,
            {
                "id": created_id,
                "type": NodeType.SUBGRAPH,
                "name": "Template After Move",
                "ref_graph_version_id": active_template_graph_version.id,
            },
            user,
            organization,
            workspace,
        )
    assert not Node.all_objects.filter(pk=created_id).exists()

    with pytest.raises(Graph.DoesNotExist):
        update_node(
            existing,
            {"ports": [_fe_port(template_port.id)]},
            user,
            organization,
            workspace,
        )
    assert not Port.all_objects.filter(node=existing).exists()


@pytest.mark.unit
def test_create_port_enforces_owner_scope_like_granular_writes(
    graph_version,
    node_template,
    organization,
    user,
    separate_workspace,
):
    other_graph = Graph.no_workspace_objects.create(
        organization=organization,
        workspace=separate_workspace,
        name="Other Workspace Graph",
        created_by=user,
    )
    other_version = GraphVersion.no_workspace_objects.create(
        graph=other_graph,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
    )
    other_port = _make_port(other_version, node_template)

    parent = Node(
        graph_version=graph_version,
        type=NodeType.SUBGRAPH,
        name="Parent Node",
    )
    parent.save(skip_validation=True)
    Node.no_workspace_objects.filter(pk=parent.pk).update(
        ref_graph_version_id=other_version.id
    )
    parent = Node.no_workspace_objects.select_related("graph_version__graph").get(
        pk=parent.pk
    )

    with pytest.raises(
        ValidationError, match=f"Referenced port '{other_port.id}' not found"
    ):
        create_port(parent, _fe_port(other_port.id), skip_validation=True)

    assert not Port.all_objects.filter(ref_port=other_port).exists()


@pytest.mark.unit
@pytest.mark.parametrize("route", ["node-create", "node-patch"])
def test_granular_node_port_reference_scope_rejects_sibling_workspace_port(
    authenticated_client,
    graph,
    graph_version,
    active_referenced_graph_version,
    node_template,
    organization,
    user,
    separate_workspace,
    route,
):
    own_port = _make_port(active_referenced_graph_version, node_template, name="own")
    sibling_graph = Graph.no_workspace_objects.create(
        organization=organization,
        workspace=separate_workspace,
        name="Sibling Port Graph",
        created_by=user,
    )
    sibling_version = GraphVersion.no_workspace_objects.create(
        graph=sibling_graph,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
    )
    sibling_port = _make_port(sibling_version, node_template, name="sibling")

    if route == "node-create":
        bad_id = str(uuid.uuid4())
        bad_resp = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": bad_id,
                "type": NodeType.SUBGRAPH,
                "name": "Bad Port Ref",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [_fe_port(sibling_port.id)],
            },
            format="json",
        )
        assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert f"Referenced port '{sibling_port.id}' not found" in str(bad_resp.data)
        assert not Node.all_objects.filter(pk=bad_id).exists()
        assert not Port.all_objects.filter(ref_port=sibling_port).exists()

        ok_id = str(uuid.uuid4())
        ok_resp = authenticated_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": ok_id,
                "type": NodeType.SUBGRAPH,
                "name": "Good Port Ref",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [_fe_port(own_port.id)],
            },
            format="json",
        )
        assert ok_resp.status_code == status.HTTP_201_CREATED
        assert Port.no_workspace_objects.get(node_id=ok_id).ref_port_id == own_port.id
    else:
        target = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.SUBGRAPH,
            name="Patch Port Ref",
            ref_graph_version=active_referenced_graph_version,
            config={},
        )
        initial_port = Port.no_workspace_objects.create(
            node=target,
            key="custom",
            display_name="initial",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
            ref_port=own_port,
        )

        bad_resp = authenticated_client.patch(
            _node_detail_url(graph, graph_version, target.pk),
            {"ports": [_fe_port(sibling_port.id)]},
            format="json",
        )
        assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert f"Referenced port '{sibling_port.id}' not found" in str(bad_resp.data)
        assert not Port.all_objects.filter(ref_port=sibling_port).exists()
        live_ports = list(
            Port.no_workspace_objects.filter(
                node=target, direction=PortDirection.OUTPUT
            ).values_list("id", flat=True)
        )
        assert live_ports == [initial_port.id]

        ok_resp = authenticated_client.patch(
            _node_detail_url(graph, graph_version, target.pk),
            {"ports": [_fe_port(own_port.id, display_name="updated")]},
            format="json",
        )
        assert ok_resp.status_code == status.HTTP_200_OK
        updated_port = Port.no_workspace_objects.get(
            node=target, direction=PortDirection.OUTPUT
        )
        assert updated_port.display_name == "updated"
        assert updated_port.ref_port_id == own_port.id
