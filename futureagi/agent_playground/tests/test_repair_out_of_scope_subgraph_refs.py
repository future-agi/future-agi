"""Tests for the repair_out_of_scope_subgraph_refs management command."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import NodeType, PortDirection
from agent_playground.models.node import Node
from agent_playground.models.port import Port


def _attach_subgraph_node(version, ref_version, name, store_reference):
    node = Node(graph_version=version, type=NodeType.SUBGRAPH, name=name)
    node.save(skip_validation=True)
    return store_reference(node, ref_version)


@pytest.mark.django_db
def test_dry_run_reports_out_of_scope_refs_without_mutating(
    graph_version,
    active_referenced_graph_version,
    active_template_graph_version,
    other_org_active_graph_version,
    sibling_workspace_active_graph_version,
    store_reference,
    node_template,
):
    in_scope = _attach_subgraph_node(
        graph_version, active_referenced_graph_version, "In Scope", store_reference
    )
    template_ref = _attach_subgraph_node(
        graph_version, active_template_graph_version, "Template Ref", store_reference
    )
    cross_org = _attach_subgraph_node(
        graph_version, other_org_active_graph_version, "Cross Org", store_reference
    )
    cross_ws = _attach_subgraph_node(
        graph_version,
        sibling_workspace_active_graph_version,
        "Cross Workspace",
        store_reference,
    )

    child_node = Node.no_workspace_objects.create(
        graph_version=other_org_active_graph_version,
        type=NodeType.ATOMIC,
        node_template=node_template,
        name="Remote Child",
    )
    child_port = Port.no_workspace_objects.create(
        node=child_node,
        key="input1",
        display_name="Input",
        direction=PortDirection.INPUT,
    )
    wrapper_port = Port(
        node=cross_org,
        key="input1",
        display_name="Input",
        direction=PortDirection.INPUT,
        ref_port=child_port,
    )
    wrapper_port.save(skip_validation=True)

    out = StringIO()
    call_command("repair_out_of_scope_subgraph_refs", stdout=out)
    output = out.getvalue()

    assert str(cross_org.id) in output
    assert str(cross_ws.id) in output
    assert str(in_scope.id) not in output
    assert str(template_ref.id) not in output
    assert other_org_active_graph_version.graph.name not in output
    assert "Dry run: found 2 out-of-scope subgraph reference(s)." in output

    for node, expected_version in (
        (in_scope, active_referenced_graph_version),
        (template_ref, active_template_graph_version),
        (cross_org, other_org_active_graph_version),
        (cross_ws, sibling_workspace_active_graph_version),
    ):
        node.refresh_from_db()
        assert node.ref_graph_version_id == expected_version.id

    wrapper_port.refresh_from_db()
    assert wrapper_port.ref_port_id == child_port.id


@pytest.mark.django_db
def test_apply_clears_out_of_scope_refs_and_ports_preserving_in_scope(
    graph_version,
    active_referenced_graph_version,
    active_template_graph_version,
    other_org_active_graph_version,
    sibling_workspace_active_graph_version,
    store_reference,
    node_template,
):
    in_scope = _attach_subgraph_node(
        graph_version, active_referenced_graph_version, "In Scope", store_reference
    )
    template_ref = _attach_subgraph_node(
        graph_version, active_template_graph_version, "Template Ref", store_reference
    )
    cross_org = _attach_subgraph_node(
        graph_version, other_org_active_graph_version, "Cross Org", store_reference
    )
    cross_ws = _attach_subgraph_node(
        graph_version,
        sibling_workspace_active_graph_version,
        "Cross Workspace",
        store_reference,
    )

    child_node = Node.no_workspace_objects.create(
        graph_version=other_org_active_graph_version,
        type=NodeType.ATOMIC,
        node_template=node_template,
        name="Remote Child Apply",
    )
    child_port = Port.no_workspace_objects.create(
        node=child_node,
        key="input1",
        display_name="Input",
        direction=PortDirection.INPUT,
    )
    wrapper_port = Port(
        node=cross_org,
        key="input1",
        display_name="Input",
        direction=PortDirection.INPUT,
        ref_port=child_port,
    )
    wrapper_port.save(skip_validation=True)

    out = StringIO()
    call_command(
        "repair_out_of_scope_subgraph_refs", "--apply", "--batch-size", "1", stdout=out
    )
    output = out.getvalue()
    assert (
        "Cleared 2 out-of-scope subgraph reference(s) "
        "and 1 dependent port reference(s)." in output
    )

    cross_org.refresh_from_db()
    cross_ws.refresh_from_db()
    in_scope.refresh_from_db()
    template_ref.refresh_from_db()
    wrapper_port.refresh_from_db()

    assert cross_org.ref_graph_version_id is None
    assert cross_ws.ref_graph_version_id is None
    assert wrapper_port.ref_port_id is None
    assert in_scope.ref_graph_version_id == active_referenced_graph_version.id
    assert template_ref.ref_graph_version_id == active_template_graph_version.id


@pytest.mark.django_db
def test_apply_unblocks_deleting_graph_referenced_from_other_workspace(
    authenticated_client,
    referenced_graph,
    active_referenced_graph_version,
    sibling_workspace_active_graph_version,
    store_reference,
):
    _attach_subgraph_node(
        sibling_workspace_active_graph_version,
        active_referenced_graph_version,
        "Foreign Link",
        store_reference,
    )

    url = reverse("graph-detail", kwargs={"pk": str(referenced_graph.id)})
    blocked = authenticated_client.delete(url)
    assert blocked.status_code == status.HTTP_400_BAD_REQUEST

    call_command("repair_out_of_scope_subgraph_refs", "--apply", stdout=StringIO())

    unblocked = authenticated_client.delete(url)
    assert unblocked.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_invalid_batch_size_raises_command_error():
    with pytest.raises(CommandError):
        call_command("repair_out_of_scope_subgraph_refs", "--batch-size", "0")
