"""Sink destinations are capabilities of the owning graph, not arbitrary IDs."""

from uuid import uuid4

import pytest
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from django.core.exceptions import ValidationError
from django.urls import reverse
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.middleware.workspace_context import clear_workspace_context

from agent_playground.models import GraphExecution
from agent_playground.models.choices import GraphExecutionStatus
from agent_playground.models.node import Node
from agent_playground.services.engine.output_sink import OutputSinkContext
from agent_playground.services.engine.output_sinks.cell_sink import CellOutputSink

pytestmark = pytest.mark.django_db


@pytest.fixture
def destinations(organization, workspace, user):
    clear_workspace_context()
    other_org = Organization.objects.create(name="sink foreign org")
    other_ws = Workspace.no_workspace_objects.create(
        name="sink foreign workspace", organization=other_org, created_by=user
    )
    sibling_ws = Workspace.no_workspace_objects.create(
        name="sink sibling workspace", organization=organization, created_by=user
    )
    result = {}
    for name, org, ws in (
        ("own", organization, workspace),
        ("foreign", other_org, other_ws),
        ("sibling", organization, sibling_ws),
        ("other_dataset", organization, workspace),
        ("null_workspace", organization, None),
    ):
        dataset = Dataset.no_workspace_objects.create(
            name=name, organization=org, workspace=ws
        )
        column = Column.no_workspace_objects.create(
            dataset=dataset, name="output", data_type="text", source="run_prompt"
        )
        row = Row.no_workspace_objects.create(dataset=dataset, order=0)
        cell = Cell.no_workspace_objects.create(
            dataset=dataset, column=column, row=row, value="untouched", status="pass"
        )
        result[name] = (dataset, column, row, cell)
    return result


def sink_config(destination):
    dataset, column, row, _ = destination
    return {
        "dataset_id": str(dataset.pk),
        "column_id": str(column.pk),
        "row_id": str(row.pk),
    }


def node_payload(node, config):
    return {
        "id": str(uuid4()),
        "name": node.name,
        "type": "atomic",
        "node_template_id": str(node.node_template_id),
        "config": {"_output_sinks": [{"name": "cell", "config": config}]},
    }


@pytest.mark.parametrize("target", ["foreign", "sibling", "null_workspace"])
def test_graph_save_refuses_foreign_or_other_workspace_sink(
    authenticated_client, graph, graph_version, node, destinations, target
):
    payload = {
        "status": "draft",
        "nodes": [node_payload(node, sink_config(destinations[target]))],
    }
    versions_before = graph.versions.count()
    url = reverse("graph-versions", kwargs={"pk": graph.pk})
    response = authenticated_client.post(url, payload, format="json")
    assert response.status_code == 400, response.data
    node.refresh_from_db()
    assert not node.deleted and node.config == {}
    assert graph.versions.count() == versions_before
    destinations[target][3].refresh_from_db()
    assert destinations[target][3].value == "untouched"


@pytest.mark.parametrize("target", ["foreign", "sibling", "null_workspace"])
def test_node_save_refuses_foreign_or_other_workspace_sink_even_when_skip_validation(
    node, destinations, target
):
    node.config = {
        "_output_sinks": [{"name": "cell", "config": sink_config(destinations[target])}]
    }
    with pytest.raises(ValidationError):
        node.save(skip_validation=True)


def test_node_save_refuses_mismatched_column_or_row_from_another_same_workspace_dataset(
    node, destinations
):
    own_ds, own_col, own_row, _ = destinations["own"]
    _, other_col, other_row, _ = destinations["other_dataset"]

    for bad_config in (
        {
            "dataset_id": str(own_ds.pk),
            "column_id": str(other_col.pk),
            "row_id": str(own_row.pk),
        },
        {
            "dataset_id": str(own_ds.pk),
            "column_id": str(own_col.pk),
            "row_id": str(other_row.pk),
        },
    ):
        node.config = {"_output_sinks": [{"name": "cell", "config": bad_config}]}
        with pytest.raises(ValidationError):
            node.save(skip_validation=True)


@pytest.mark.parametrize("target", ["sibling", "null_workspace"])
def test_cell_sink_store_refuses_other_workspace_target(
    graph_execution, destinations, target
):
    config = sink_config(destinations[target])
    with pytest.raises(ValueError):
        CellOutputSink().store(
            OutputSinkContext(
                node_id=str(uuid4()),
                node_name="Node",
                template_name="llm_prompt",
                inputs={},
                outputs={"text": "wrong workspace"},
                status="SUCCESS",
                config=config,
                graph_execution_id=graph_execution.id,
            )
        )
    destinations[target][3].refresh_from_db()
    assert destinations[target][3].value == "untouched"


def test_cell_sink_store_refuses_mismatched_dataset_parent(
    graph_execution, destinations
):
    own_ds, own_col, own_row, _ = destinations["own"]
    _, other_col, _, other_cell = destinations["other_dataset"]
    with pytest.raises(ValueError):
        CellOutputSink().store(
            OutputSinkContext(
                node_id=str(uuid4()),
                node_name="Node",
                template_name="llm_prompt",
                inputs={},
                outputs={"text": "cross dataset"},
                status="SUCCESS",
                config={
                    "dataset_id": str(own_ds.pk),
                    "column_id": str(other_col.pk),
                    "row_id": str(own_row.pk),
                },
                graph_execution_id=graph_execution.id,
            )
        )
    other_cell.refresh_from_db()
    assert other_cell.value == "untouched"


@pytest.mark.parametrize("part", [0, 1, 2], ids=["dataset", "column", "row"])
@pytest.mark.parametrize("operation", ["delete", "metadata"])
def test_removed_same_tenant_sink_allows_non_capability_save_but_blocks_store(
    authenticated_client, graph, graph_version, node, destinations, part, operation
):
    node.config = {
        "_output_sinks": [{"name": "cell", "config": sink_config(destinations["own"])}]
    }
    node.save(skip_validation=True)
    original_config = node.config
    destination = destinations["own"][part]
    type(destination).no_workspace_objects.filter(pk=destination.pk).update(
        deleted=True
    )
    url = reverse(
        "graph-version-node-detail",
        kwargs={"pk": graph.pk, "version_id": graph_version.pk, "node_id": node.pk},
    )
    if operation == "delete":
        response = authenticated_client.delete(url)
    else:
        response = authenticated_client.patch(url, {"name": "renamed"}, format="json")
    assert response.status_code == 200, response.data
    node.refresh_from_db()
    assert node.config == original_config
    assert node.deleted is (operation == "delete")
    if operation == "metadata":
        assert node.name == "renamed"

    execution = GraphExecution.no_workspace_objects.create(
        graph_version=graph_version,
        status=GraphExecutionStatus.RUNNING,
    )
    with pytest.raises(ValueError):
        CellOutputSink().store(
            OutputSinkContext(
                node_id=str(node.pk),
                node_name=node.name,
                template_name="test",
                config=sink_config(destinations["own"]),
                inputs={},
                outputs={"text": "deleted target"},
                status="SUCCESS",
                metadata={},
                graph_execution_id=execution.id,
            )
        )


@pytest.mark.parametrize("target", ["foreign", "sibling"])
@pytest.mark.parametrize("deleted", [False, True])
def test_unchanged_foreign_sink_is_still_refused_on_save(
    node, destinations, target, deleted
):
    config = {
        "_output_sinks": [{"name": "cell", "config": sink_config(destinations[target])}]
    }
    Node.no_workspace_objects.filter(pk=node.pk).update(config=config)
    node.refresh_from_db()
    node.deleted = deleted
    node.name = "not authorized"
    with pytest.raises(ValidationError):
        node.save(skip_validation=True)
    node.refresh_from_db()
    assert not node.deleted and node.name != "not authorized"
