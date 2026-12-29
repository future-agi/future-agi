"""Concurrency tests proving activation holds reference graph locks."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connections, transaction
from django.urls import reverse
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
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


def test_foreign_version_id_does_not_lock_other_org_graphs(
    authenticated_client,
    graph,
    node_template,
):
    other_org = Organization.objects.create(name="Foreign Lock Org")
    other_ws = Workspace.objects.create(name="Foreign Lock WS", organization=other_org)
    other_user = User.objects.create_user(
        email="foreign-lock@example.com",
        password="testpassword123",
        organization=other_org,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=other_user,
        organization=other_org,
        defaults={"is_active": True},
    )
    other_child, other_child_v1, _ = _make_subgraph_chain(
        other_org, other_ws, other_user, node_template
    )
    other_parent = Graph.no_workspace_objects.create(
        name="Foreign Parent",
        organization=other_org,
        workspace=other_ws,
        created_by=other_user,
    )
    other_version = GraphVersion.no_workspace_objects.create(
        graph=other_parent,
        version_number=1,
        status=GraphVersionStatus.DRAFT,
    )
    Node.no_workspace_objects.create(
        graph_version=other_version,
        type=NodeType.SUBGRAPH,
        name="ForeignSubgraph",
        ref_graph_version=other_child_v1,
    )

    locked = Event()
    release = Event()

    def _hold_foreign_lock() -> None:
        try:
            with transaction.atomic():
                list(
                    Graph.no_workspace_objects.using("default")
                    .filter(pk=other_child.pk)
                    .select_for_update()
                    .values_list("pk", flat=True)
                )
                locked.set()
                release.wait(timeout=10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(_hold_foreign_lock)
        assert locked.wait(timeout=5)
        try:
            patch_url = reverse(
                "graph-version-detail",
                kwargs={"pk": str(graph.id), "version_id": str(other_version.id)},
            )
            patch_resp = authenticated_client.patch(
                patch_url, {"status": GraphVersionStatus.ACTIVE}, format="json"
            )
            assert patch_resp.status_code == status.HTTP_404_NOT_FOUND

            activate_url = reverse(
                "graph-version-activate",
                kwargs={"pk": str(graph.id), "version_id": str(other_version.id)},
            )
            activate_resp = authenticated_client.post(activate_url, {}, format="json")
            assert activate_resp.status_code == status.HTTP_404_NOT_FOUND
        finally:
            release.set()
            holder.result(timeout=10)


def test_update_version_non_mapping_body_returns_400(
    authenticated_client,
    graph,
    graph_version,
):
    url = reverse(
        "graph-version-detail",
        kwargs={"pk": str(graph.id), "version_id": str(graph_version.id)},
    )
    response = authenticated_client.patch(url, [], format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def _make_ordered_subgraph_chain(organization, workspace, user, node_template):
    """Create grandchild -> child where grandchild.pk < child.pk."""
    low_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high_id = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffff2")
    grandchild = Graph.no_workspace_objects.create(
        id=low_id,
        name="Ordered Grandchild Graph",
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
        id=high_id,
        name="Ordered Child Graph",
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


def test_create_active_version_locks_direct_and_nested_graphs_before_content_write(
    authenticated_client,
    organization,
    workspace,
    user,
    graph,
    node_template,
):
    from agent_playground.views import graph as graph_view_module

    child, child_v1, grandchild = _make_ordered_subgraph_chain(
        organization, workspace, user, node_template
    )
    assert grandchild.pk < child.pk

    locks_before_content: dict[str, bool] = {}
    locks_during_validate: dict[str, bool] = {}
    orig_update_content = graph_view_module.update_version_content

    def _spy_update_content(*args, **kwargs):
        locks_before_content["owner"] = _is_graph_row_locked(graph.pk)
        locks_before_content["child"] = _is_graph_row_locked(child.pk)
        locks_before_content["grandchild"] = _is_graph_row_locked(grandchild.pk)
        return orig_update_content(*args, **kwargs)

    def _spy_validate(version):
        locks_during_validate["owner"] = _is_graph_row_locked(graph.pk)
        locks_during_validate["child"] = _is_graph_row_locked(child.pk)
        locks_during_validate["grandchild"] = _is_graph_row_locked(grandchild.pk)
        return validate_version_for_activation(version)

    url = reverse("graph-versions", kwargs={"pk": str(graph.id)})
    payload = {
        "status": GraphVersionStatus.ACTIVE,
        "nodes": [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": "DirectSubgraph",
                "ref_graph_version_id": str(child_v1.id),
            }
        ],
    }
    with (
        patch.object(
            graph_view_module,
            "update_version_content",
            side_effect=_spy_update_content,
        ),
        patch.object(
            dataset_bridge,
            "validate_version_for_activation",
            side_effect=_spy_validate,
        ),
    ):
        response = authenticated_client.post(url, payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.data
    assert locks_before_content == {"owner": True, "child": True, "grandchild": True}
    assert locks_during_validate == {"owner": True, "child": True, "grandchild": True}


def test_create_active_version_does_not_deadlock_with_ascending_pk_locker(
    authenticated_client,
    organization,
    workspace,
    user,
    graph,
    node_template,
):
    child, child_v1, grandchild = _make_ordered_subgraph_chain(
        organization, workspace, user, node_template
    )
    assert grandchild.pk < child.pk

    start = Barrier(2)
    stop = Event()

    def _ascending_pk_locker() -> None:
        try:
            start.wait(timeout=10)
            while not stop.is_set():
                with transaction.atomic():
                    list(
                        Graph.no_workspace_objects.using("default")
                        .filter(pk__in=[grandchild.pk, child.pk])
                        .order_by("pk")
                        .select_for_update()
                        .values_list("pk", flat=True)
                    )
        finally:
            connections.close_all()

    url = reverse("graph-versions", kwargs={"pk": str(graph.id)})
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(_ascending_pk_locker)
        start.wait(timeout=10)
        try:
            for _ in range(5):
                payload = {
                    "status": GraphVersionStatus.ACTIVE,
                    "nodes": [
                        {
                            "id": str(uuid.uuid4()),
                            "type": NodeType.SUBGRAPH,
                            "name": "DirectSubgraph",
                            "ref_graph_version_id": str(child_v1.id),
                        }
                    ],
                }
                response = authenticated_client.post(url, payload, format="json")
                assert response.status_code == status.HTTP_201_CREATED, response.data
        finally:
            stop.set()
            worker.result(timeout=10)
