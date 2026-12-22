"""Concurrency tests proving activation holds reference graph locks."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connections, transaction
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import GraphVersionStatus, NodeType
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.services import dataset_bridge
from agent_playground.utils.graph_validation import validate_version_for_activation

pytestmark = pytest.mark.django_db(transaction=True)


def _is_graph_row_locked(graph_id) -> bool:
    """Return True if ``graph_id`` is currently row-locked by another connection."""

    def _probe() -> bool:
        try:
            with transaction.atomic():
                list(
                    Graph.no_workspace_objects.using("default")
                    .filter(pk=graph_id)
                    .select_for_update(nowait=True)
                    .values_list("pk", flat=True)
                )
            return False
        except DatabaseError:
            return True
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_probe).result(timeout=10)


def _make_subgraph_chain(organization, workspace, user, node_template):
    grandchild = Graph.no_workspace_objects.create(
        name="Grandchild Graph",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    grandchild_v1 = GraphVersion.no_workspace_objects.create(
        graph=grandchild,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
    )
    Node.no_workspace_objects.create(
        graph_version=grandchild_v1,
        type=NodeType.ATOMIC,
        name="Leaf",
        node_template=node_template,
    )

    child = Graph.no_workspace_objects.create(
        name="Child Graph",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    child_v1 = GraphVersion.no_workspace_objects.create(
        graph=child,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
    )
    Node.no_workspace_objects.create(
        graph_version=child_v1,
        type=NodeType.SUBGRAPH,
        name="NestedSubgraph",
        ref_graph_version=grandchild_v1,
    )
    return child, child_v1, grandchild


def test_update_version_activation_holds_direct_and_nested_reference_locks(
    authenticated_client,
    organization,
    workspace,
    user,
    graph,
    graph_version,
    node_template,
):
    child, child_v1, grandchild = _make_subgraph_chain(
        organization, workspace, user, node_template
    )
    Node.no_workspace_objects.create(
        graph_version=graph_version,
        type=NodeType.SUBGRAPH,
        name="DirectSubgraph",
        ref_graph_version=child_v1,
    )

    observed_locks: dict[str, bool] = {}

    def _spy_validate(version):
        observed_locks["owner"] = _is_graph_row_locked(graph.pk)
        observed_locks["child"] = _is_graph_row_locked(child.pk)
        observed_locks["grandchild"] = _is_graph_row_locked(grandchild.pk)
        return validate_version_for_activation(version)

    url = reverse(
        "graph-version-detail",
        kwargs={"pk": str(graph.id), "version_id": str(graph_version.id)},
    )
    with patch.object(
        dataset_bridge, "validate_version_for_activation", side_effect=_spy_validate
    ):
        response = authenticated_client.patch(
            url, {"status": GraphVersionStatus.ACTIVE}, format="json"
        )

    assert response.status_code == status.HTTP_200_OK
    assert observed_locks == {"owner": True, "child": True, "grandchild": True}


def test_activate_inactive_version_holds_reference_locks_during_validation(
    authenticated_client,
    organization,
    workspace,
    user,
    graph,
    node_template,
):
    child, child_v1, grandchild = _make_subgraph_chain(
        organization, workspace, user, node_template
    )
    inactive_v = GraphVersion.no_workspace_objects.create(
        graph=graph,
        version_number=2,
        status=GraphVersionStatus.INACTIVE,
    )
    Node.no_workspace_objects.create(
        graph_version=inactive_v,
        type=NodeType.SUBGRAPH,
        name="DirectSubgraph",
        ref_graph_version=child_v1,
    )

    observed_locks: dict[str, bool] = {}

    def _spy_validate(version):
        observed_locks["owner"] = _is_graph_row_locked(graph.pk)
        observed_locks["child"] = _is_graph_row_locked(child.pk)
        observed_locks["grandchild"] = _is_graph_row_locked(grandchild.pk)
        return validate_version_for_activation(version)

    url = reverse(
        "graph-version-activate",
        kwargs={"pk": str(graph.id), "version_id": str(inactive_v.id)},
    )
    with patch.object(
        dataset_bridge, "validate_version_for_activation", side_effect=_spy_validate
    ):
        response = authenticated_client.post(url, {}, format="json")

    assert response.status_code == status.HTTP_200_OK
    assert observed_locks == {"owner": True, "child": True, "grandchild": True}
