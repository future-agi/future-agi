"""Granular graph-version writes lock owner scope and enforce port-reference scope."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from unittest.mock import patch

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
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.services import node_crud
from agent_playground.services.node_crud import (
    _create_ports_from_fe_array,
    create_node,
    update_node,
)
from agent_playground.utils.reference_locks import lock_reference_graphs
from tfc.utils.error_codes import get_error_message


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


def _nc_create_url(graph, version):
    return reverse(
        "graph-version-nc-create",
        kwargs={"pk": graph.id, "version_id": version.id},
    )


def _nc_delete_url(graph, version, nc_id):
    return reverse(
        "graph-version-nc-delete",
        kwargs={"pk": graph.id, "version_id": version.id, "nc_id": nc_id},
    )


def _port_update_url(graph, version, port_id):
    return reverse(
        "graph-version-port-update",
        kwargs={"pk": graph.id, "version_id": version.id, "port_id": port_id},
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
@pytest.mark.parametrize("route", ["nc-create", "nc-delete", "port-update"])
def test_connect_and_port_routes_reauthorize_after_workspace_move(
    authenticated_client,
    graph,
    graph_version,
    node,
    second_node,
    input_port,
    separate_workspace,
    route,
):
    existing_nc = None
    if route == "nc-delete":
        existing_nc = NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=node,
            target_node=second_node,
        )
    new_nc_id = str(uuid.uuid4())

    def move_owner_workspace():
        locked = (
            Graph.no_workspace_objects.using("default")
            .select_for_update()
            .get(pk=graph.pk)
        )
        locked.workspace = separate_workspace
        locked.save(update_fields=["workspace"])

    def send_write():
        if route == "nc-create":
            return authenticated_client.post(
                _nc_create_url(graph, graph_version),
                {
                    "id": new_nc_id,
                    "source_node_id": str(node.id),
                    "target_node_id": str(second_node.id),
                },
                format="json",
            )
        if route == "nc-delete":
            assert existing_nc is not None
            return authenticated_client.delete(
                _nc_delete_url(graph, graph_version, existing_nc.id)
            )
        return authenticated_client.patch(
            _port_update_url(graph, graph_version, input_port.id),
            {"display_name": "renamed_after_move"},
            format="json",
        )

    _, response = _race_writes(move_owner_workspace, send_write)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    if route == "nc-create":
        ncs = NodeConnection.all_objects.using("default")
        assert not ncs.filter(pk=new_nc_id).exists()
    elif route == "nc-delete":
        assert existing_nc is not None
        existing_nc.refresh_from_db(using="default")
        assert not existing_nc.deleted
    else:
        input_port.refresh_from_db(using="default")
        assert input_port.display_name == "input1"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "route",
    [
        "node-create",
        "node-patch",
        "node-delete",
        "nc-create",
        "nc-delete",
        "port-update",
    ],
)
def test_granular_writes_reject_version_turned_non_draft_under_version_lock(
    authenticated_client,
    graph,
    graph_version,
    node_template,
    node,
    second_node,
    input_port,
    route,
):
    existing_nc = None
    if route == "nc-delete":
        existing_nc = NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=node,
            target_node=second_node,
        )
    new_node_id = str(uuid.uuid4())
    new_nc_id = str(uuid.uuid4())

    def promote_version_under_version_lock():
        versions = GraphVersion.no_workspace_objects.using("default")
        versions.select_for_update().get(pk=graph_version.pk)
        versions.filter(pk=graph_version.pk).update(status=GraphVersionStatus.ACTIVE)

    def send_write():
        if route == "node-create":
            return authenticated_client.post(
                _node_create_url(graph, graph_version),
                {
                    "id": new_node_id,
                    "type": NodeType.ATOMIC,
                    "name": "Late Draft Node",
                    "node_template_id": str(node_template.id),
                },
                format="json",
            )
        if route == "node-patch":
            return authenticated_client.patch(
                _node_detail_url(graph, graph_version, node.pk),
                {"name": "Late Draft Rename"},
                format="json",
            )
        if route == "node-delete":
            return authenticated_client.delete(
                _node_detail_url(graph, graph_version, node.pk)
            )
        if route == "nc-create":
            return authenticated_client.post(
                _nc_create_url(graph, graph_version),
                {
                    "id": new_nc_id,
                    "source_node_id": str(node.id),
                    "target_node_id": str(second_node.id),
                },
                format="json",
            )
        if route == "nc-delete":
            assert existing_nc is not None
            return authenticated_client.delete(
                _nc_delete_url(graph, graph_version, existing_nc.id)
            )
        return authenticated_client.patch(
            _port_update_url(graph, graph_version, input_port.id),
            {"display_name": "late_draft_port"},
            format="json",
        )

    _, response = _race_writes(promote_version_under_version_lock, send_write)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.content.decode()
    assert get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE") in body
    assert "['" not in body
    if route == "node-create":
        assert not Node.all_objects.using("default").filter(pk=new_node_id).exists()
    elif route == "node-patch":
        node.refresh_from_db(using="default")
        assert node.name == "Test Node"
    elif route == "node-delete":
        node.refresh_from_db(using="default")
        assert not node.deleted
    elif route == "nc-create":
        ncs = NodeConnection.all_objects.using("default")
        assert not ncs.filter(pk=new_nc_id).exists()
    elif route == "nc-delete":
        assert existing_nc is not None
        existing_nc.refresh_from_db(using="default")
        assert not existing_nc.deleted
    else:
        input_port.refresh_from_db(using="default")
        assert input_port.display_name == "input1"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "route", ["node-create", "node-patch", "nc-create", "port-update"]
)
def test_granular_writes_land_when_concurrent_owner_update_keeps_scope(
    authenticated_client,
    graph,
    graph_version,
    node_template,
    node,
    second_node,
    input_port,
    route,
):
    new_node_id = str(uuid.uuid4())
    new_nc_id = str(uuid.uuid4())

    def rename_owner_in_same_scope():
        locked = (
            Graph.no_workspace_objects.using("default")
            .select_for_update()
            .get(pk=graph.pk)
        )
        locked.name = "Renamed Same Scope Graph"
        locked.save(update_fields=["name"])

    def send_write():
        if route == "node-create":
            return authenticated_client.post(
                _node_create_url(graph, graph_version),
                {
                    "id": new_node_id,
                    "type": NodeType.ATOMIC,
                    "name": "Allowed Concurrent Node",
                    "node_template_id": str(node_template.id),
                },
                format="json",
            )
        if route == "node-patch":
            return authenticated_client.patch(
                _node_detail_url(graph, graph_version, node.pk),
                {"name": "Allowed Concurrent Rename"},
                format="json",
            )
        if route == "nc-create":
            return authenticated_client.post(
                _nc_create_url(graph, graph_version),
                {
                    "id": new_nc_id,
                    "source_node_id": str(node.id),
                    "target_node_id": str(second_node.id),
                },
                format="json",
            )
        return authenticated_client.patch(
            _port_update_url(graph, graph_version, input_port.id),
            {"display_name": "allowed_concurrent_port"},
            format="json",
        )

    _, response = _race_writes(rename_owner_in_same_scope, send_write)

    graph.refresh_from_db(using="default")
    assert graph.name == "Renamed Same Scope Graph"
    if route == "node-create":
        assert response.status_code == status.HTTP_201_CREATED
        nodes = Node.no_workspace_objects.using("default")
        assert nodes.filter(pk=new_node_id).exists()
    elif route == "node-patch":
        assert response.status_code == status.HTTP_200_OK
        node.refresh_from_db(using="default")
        assert node.name == "Allowed Concurrent Rename"
    elif route == "nc-create":
        assert response.status_code == status.HTTP_201_CREATED
        ncs = NodeConnection.no_workspace_objects.using("default")
        assert ncs.filter(pk=new_nc_id).exists()
    else:
        assert response.status_code == status.HTTP_200_OK
        input_port.refresh_from_db(using="default")
        assert input_port.display_name == "allowed_concurrent_port"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["node-create", "node-patch"])
def test_owner_version_deleted_under_race_maps_to_404(
    authenticated_client,
    graph,
    graph_version,
    node_template,
    node,
    route,
):
    new_node_id = str(uuid.uuid4())

    def soft_delete_version():
        versions = GraphVersion.no_workspace_objects.using("default")
        versions.select_for_update().get(pk=graph_version.pk)
        versions.filter(pk=graph_version.pk).update(deleted=True)

    def send_write():
        if route == "node-create":
            return authenticated_client.post(
                _node_create_url(graph, graph_version),
                {
                    "id": new_node_id,
                    "type": NodeType.ATOMIC,
                    "name": "Node On Deleted Version",
                    "node_template_id": str(node_template.id),
                },
                format="json",
            )
        return authenticated_client.patch(
            _node_detail_url(graph, graph_version, node.pk),
            {"name": "Patch On Deleted Version"},
            format="json",
        )

    _, response = _race_writes(soft_delete_version, send_write)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert get_error_message("VERSION_NOT_FOUND") in response.content.decode()
    if route == "node-create":
        assert not Node.all_objects.using("default").filter(pk=new_node_id).exists()
    else:
        node.refresh_from_db(using="default")
        assert node.name == "Test Node"


@pytest.mark.unit
def test_create_version_maps_node_save_version_does_not_exist_to_404(
    authenticated_client,
    graph,
    active_referenced_graph_version,
):
    before_versions = set(
        GraphVersion.all_objects.filter(graph=graph).values_list("id", flat=True)
    )
    payload = {
        "nodes": [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": "Race Node",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
            }
        ]
    }
    with patch.object(Node, "save", side_effect=GraphVersion.DoesNotExist):
        response = authenticated_client.post(
            reverse("graph-versions", kwargs={"pk": graph.pk}),
            payload,
            format="json",
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert get_error_message("VERSION_NOT_FOUND") in response.content.decode()
    after_versions = set(
        GraphVersion.all_objects.filter(graph=graph).values_list("id", flat=True)
    )
    assert after_versions == before_versions


@pytest.mark.django_db(transaction=True)
def test_granular_node_patch_relocks_in_pk_order_when_ref_changes_while_waiting(
    authenticated_client,
    graph,
    graph_version,
    active_referenced_graph_version,
):
    target_node = Node(
        graph_version=graph_version,
        type=NodeType.SUBGRAPH,
        name="Unreferenced Subgraph",
        config={},
    )
    target_node.save(skip_validation=True)

    recorded_existing_refs: list[object] = []
    real_lock_owner = node_crud.lock_owner_for_granular_write

    def spy_lock_owner(*args, **kwargs):
        recorded_existing_refs.append(kwargs.get("existing_ref_graph_version_id"))
        return real_lock_owner(*args, **kwargs)

    def attach_ref_while_holding_graph_lock():
        graphs = Graph.no_workspace_objects.using("default")
        graphs.select_for_update().get(pk=graph.pk)
        nodes = Node.no_workspace_objects.using("default")
        nodes.filter(pk=target_node.pk).update(
            ref_graph_version_id=active_referenced_graph_version.pk
        )

    def send_patch():
        return authenticated_client.patch(
            _node_detail_url(graph, graph_version, target_node.pk),
            {"name": "Renamed During Ref Attach"},
            format="json",
        )

    with patch.object(
        node_crud, "lock_owner_for_granular_write", side_effect=spy_lock_owner
    ):
        _, response = _race_writes(attach_ref_while_holding_graph_lock, send_patch)

    assert response.status_code == status.HTTP_200_OK
    assert recorded_existing_refs == [None, active_referenced_graph_version.pk]
    target_node.refresh_from_db(using="default")
    assert target_node.name == "Renamed During Ref Attach"
    assert target_node.ref_graph_version_id == active_referenced_graph_version.pk


@pytest.mark.unit
@pytest.mark.parametrize(
    "route",
    [
        "node-create",
        "node-patch",
        "node-delete",
        "nc-create",
        "nc-delete",
        "port-update",
    ],
)
def test_granular_writes_return_404_when_request_has_no_workspace(
    api_client,
    user,
    organization,
    graph,
    graph_version,
    node_template,
    node,
    second_node,
    input_port,
    route,
):
    existing_nc = None
    if route == "nc-delete":
        existing_nc = NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=node,
            target_node=second_node,
        )
    api_client.force_authenticate(user=user)
    api_client.set_organization(organization)

    new_node_id = str(uuid.uuid4())
    new_nc_id = str(uuid.uuid4())
    if route == "node-create":
        response = api_client.post(
            _node_create_url(graph, graph_version),
            {
                "id": new_node_id,
                "type": NodeType.ATOMIC,
                "name": "No Workspace Node",
                "node_template_id": str(node_template.id),
            },
            format="json",
        )
    elif route == "node-patch":
        response = api_client.patch(
            _node_detail_url(graph, graph_version, node.pk),
            {"name": "No Workspace Rename"},
            format="json",
        )
    elif route == "node-delete":
        response = api_client.delete(_node_detail_url(graph, graph_version, node.pk))
    elif route == "nc-create":
        response = api_client.post(
            _nc_create_url(graph, graph_version),
            {
                "id": new_nc_id,
                "source_node_id": str(node.id),
                "target_node_id": str(second_node.id),
            },
            format="json",
        )
    elif route == "nc-delete":
        assert existing_nc is not None
        response = api_client.delete(
            _nc_delete_url(graph, graph_version, existing_nc.id)
        )
    else:
        response = api_client.patch(
            _port_update_url(graph, graph_version, input_port.id),
            {"display_name": "no_workspace_port"},
            format="json",
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    if route == "node-create":
        assert not Node.all_objects.filter(pk=new_node_id).exists()
    elif route == "node-patch":
        node.refresh_from_db()
        assert node.name == "Test Node"
    elif route == "node-delete":
        node.refresh_from_db()
        assert not node.deleted
    elif route == "nc-create":
        assert not NodeConnection.all_objects.filter(pk=new_nc_id).exists()
    elif route == "nc-delete":
        assert existing_nc is not None
        existing_nc.refresh_from_db()
        assert not existing_nc.deleted
    else:
        input_port.refresh_from_db()
        assert input_port.display_name == "input1"


@pytest.mark.unit
def test_granular_write_integrity_errors_return_fixed_messages(
    authenticated_client,
    graph,
    graph_version,
    node_template,
    node,
    second_node,
    node_connection,
):
    dup_node_resp = authenticated_client.post(
        _node_create_url(graph, graph_version),
        {
            "id": str(uuid.uuid4()),
            "type": NodeType.ATOMIC,
            "name": node.name,
            "node_template_id": str(node_template.id),
        },
        format="json",
    )
    assert dup_node_resp.status_code == status.HTTP_400_BAD_REQUEST
    dup_node_body = dup_node_resp.content.decode()
    assert get_error_message("FAILED_TO_CREATE_NODE") in dup_node_body
    assert "unique_node_name_per_graph_version" not in dup_node_body
    assert "duplicate key" not in dup_node_body.lower()

    dup_patch_resp = authenticated_client.patch(
        _node_detail_url(graph, graph_version, second_node.pk),
        {"name": node.name},
        format="json",
    )
    assert dup_patch_resp.status_code == status.HTTP_400_BAD_REQUEST
    dup_patch_body = dup_patch_resp.content.decode()
    assert get_error_message("FAILED_TO_UPDATE_NODE") in dup_patch_body
    assert "unique_node_name_per_graph_version" not in dup_patch_body
    assert "duplicate key" not in dup_patch_body.lower()

    dup_nc_resp = authenticated_client.post(
        _nc_create_url(graph, graph_version),
        {
            "id": str(uuid.uuid4()),
            "source_node_id": str(node_connection.source_node_id),
            "target_node_id": str(node_connection.target_node_id),
        },
        format="json",
    )
    assert dup_nc_resp.status_code == status.HTTP_400_BAD_REQUEST
    dup_nc_body = dup_nc_resp.content.decode()
    assert get_error_message("FAILED_TO_CREATE_NODE_CONNECTION") in dup_nc_body
    assert "unique_node_connection" not in dup_nc_body
    assert "duplicate key" not in dup_nc_body.lower()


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
        owner = parent.graph_version.graph
        _create_ports_from_fe_array(
            parent, [_fe_port(other_port.id)], owner.organization, owner.workspace
        )

    assert not Port.all_objects.filter(ref_port=other_port).exists()
