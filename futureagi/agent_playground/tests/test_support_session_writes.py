"""Support sessions may read a graph's nodes and dataset, not change or run them."""

# ruff: noqa: F811

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.urls import reverse
from rest_framework import status

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from agent_playground.models.choices import NodeType
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.services.engine.utils.code_execution import CodeRunResult
from agent_playground.tests.code_node_helpers import (  # noqa: F401
    VALID_CONFIG,
    code_on,
    code_template,
    code_writer,
)
from model_hub.models.develop_dataset import Cell, Column, Row
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

VIEWS = "agent_playground.views"


@pytest.fixture
def writer_client(code_writer, workspace):
    """A workspace member's own sign-in."""
    return sign_in(code_writer, workspace=workspace)


@pytest.fixture
def support_client(code_writer, workspace):
    """A session support started for the same workspace member."""
    access = start_sos_session(code_writer, source="agent-playground-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def scene(
    graph,
    graph_version,
    active_graph_version,
    node_template,
    node,
    input_port,
    output_port,
    second_node,
    node_connection,
    dataset,
    graph_dataset,
    dataset_row_with_cells,
    code_on,
    code_template,
):
    """A draft with connected nodes, an active version and a two-row dataset."""
    row, cells = dataset_row_with_cells
    return SimpleNamespace(
        graph=graph,
        version=graph_version,
        template=node_template,
        node=node,
        port=input_port,
        target_node=second_node,
        code_node=Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="Code Node",
            config=dict(VALID_CONFIG),
        ),
        dataset=dataset,
        row=row,
        second_row=Row.no_workspace_objects.create(dataset=dataset, order=2),
        cell=cells[0],
    )


def _version_url(name, scene, **ids):
    kwargs = {"pk": scene.graph.id, "version_id": scene.version.id, **ids}
    return reverse(name, kwargs=kwargs)


def _dataset_url(name, scene, **ids):
    return reverse(name, kwargs={"graph_id": scene.graph.id, **ids})


def _create_node(client, scene):
    body = {
        "id": str(uuid4()),
        "type": "atomic",
        "name": "Added Node",
        "node_template_id": str(scene.template.id),
    }
    url = _version_url("graph-version-node-create", scene)
    return client.post(url, body, format="json")


def _update_node(client, scene):
    url = _version_url("graph-version-node-detail", scene, node_id=scene.node.id)
    return client.patch(url, {"name": "Renamed Node"}, format="json")


def _delete_node(client, scene):
    url = _version_url("graph-version-node-detail", scene, node_id=scene.node.id)
    return client.delete(url)


def _update_port(client, scene):
    url = _version_url("graph-version-port-update", scene, port_id=scene.port.id)
    return client.patch(url, {"display_name": "renamed_port"}, format="json")


def _create_row(client, scene):
    url = _dataset_url("graph-dataset-row-create", scene)
    return client.post(url, {}, format="json")


def _delete_rows(client, scene):
    url = _dataset_url("graph-dataset-rows-delete", scene)
    return client.delete(url, {"row_ids": [str(scene.row.id)]}, format="json")


def _update_cell(client, scene):
    url = _dataset_url("graph-dataset-cell-update", scene, cell_id=scene.cell.id)
    return client.put(url, {"value": "changed"}, format="json")


def _execute_dataset(client, scene):
    url = _dataset_url("graph-dataset-execute", scene)
    return client.post(url, {}, format="json")


def _test_node(client, scene):
    url = _version_url("graph-version-node-test", scene, node_id=scene.node.id)
    return client.post(url, {"inputs": {"input1": "hi"}}, format="json")


def _test_run_code(client, scene):
    node_id = scene.code_node.id
    url = _version_url("graph-version-node-test-run", scene, node_id=node_id)
    return client.post(url, {"inputs": {"a": 1}}, format="json")


writes = pytest.mark.parametrize(
    ("write", "accepted"),
    [
        pytest.param(_create_node, status.HTTP_201_CREATED, id="create-node"),
        pytest.param(_update_node, status.HTTP_200_OK, id="update-node"),
        pytest.param(_delete_node, status.HTTP_200_OK, id="delete-node"),
        pytest.param(_update_port, status.HTTP_200_OK, id="update-port"),
        pytest.param(_create_row, status.HTTP_201_CREATED, id="create-row"),
        pytest.param(_delete_rows, status.HTTP_200_OK, id="delete-rows"),
        pytest.param(_update_cell, status.HTTP_200_OK, id="update-cell"),
    ],
)

runs = pytest.mark.parametrize(
    ("run", "runner", "result", "accepted"),
    [
        pytest.param(
            _execute_dataset,
            f"{VIEWS}.dataset_link.execute_rows",
            ["execution-1"],
            status.HTTP_201_CREATED,
            id="execute-dataset",
        ),
        pytest.param(
            _test_node,
            f"{VIEWS}.node.run_node_test",
            {"status": "SUCCESS", "outputs": {}, "error": None},
            status.HTTP_200_OK,
            id="test-node",
        ),
        pytest.param(
            _test_run_code,
            f"{VIEWS}.code_execution.run_code",
            CodeRunResult(ok=True, value={"a": 1}),
            status.HTTP_200_OK,
            id="test-run-code",
        ),
    ],
)


def _saved_rows(scene):
    """The live rows of every table these requests can write."""
    version, dataset = scene.version, scene.dataset
    querysets = [
        Node.no_workspace_objects.filter(graph_version=version),
        Port.no_workspace_objects.filter(node__graph_version=version),
        NodeConnection.no_workspace_objects.filter(graph_version=version),
        Column.no_workspace_objects.filter(dataset=dataset),
        Row.no_workspace_objects.filter(dataset=dataset),
        Cell.no_workspace_objects.filter(dataset=dataset),
    ]
    return [list(queryset.order_by("pk").values()) for queryset in querysets]


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "support_session"
    assert payload["detail"] == RefusesSupportSession.message


@writes
def test_support_session_cannot_write(support_client, scene, write, accepted):
    saved = _saved_rows(scene)

    _assert_refused(write(support_client, scene))

    assert _saved_rows(scene) == saved


@writes
def test_workspace_member_can_write(writer_client, scene, write, accepted):
    saved = _saved_rows(scene)

    response = write(writer_client, scene)

    assert response.status_code == accepted, response.content
    assert _saved_rows(scene) != saved


@runs
def test_support_session_cannot_run(
    support_client, scene, run, runner, result, accepted
):
    with patch(runner, return_value=result) as started:
        _assert_refused(run(support_client, scene))

    started.assert_not_called()


@runs
def test_workspace_member_can_run(writer_client, scene, run, runner, result, accepted):
    with patch(runner, return_value=result) as started:
        response = run(writer_client, scene)

    assert response.status_code == accepted, response.content
    started.assert_called_once()


def test_support_session_can_read_a_node(support_client, scene):
    url = _version_url("graph-version-node-detail", scene, node_id=scene.node.id)

    response = support_client.get(url)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["id"] == str(scene.node.id)
    assert {port["key"] for port in result["ports"]} == {"input1", "output1"}


def test_support_session_can_read_possible_edge_mappings(support_client, scene):
    node_id = scene.target_node.id
    url = _version_url("node-possible-edge-mappings", scene, node_id=node_id)

    response = support_client.get(url)

    assert response.status_code == status.HTTP_200_OK, response.content
    sources = [source["source_node_id"] for source in response.json()["result"]]
    assert sources == [str(scene.node.id)]


def test_support_session_can_read_the_dataset(support_client, scene):
    response = support_client.get(_dataset_url("graph-dataset-detail", scene))

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["dataset_id"] == str(scene.dataset.id)
    rows = [row["id"] for row in result["rows"]]
    assert rows == [str(scene.row.id), str(scene.second_row.id)]
