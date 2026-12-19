"""Scope tests for graph and version delete reference guards."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.urls import reverse
from rest_framework import status

from agent_playground.models import Graph, GraphVersion, Node
from agent_playground.models.choices import NodeType
from agent_playground.views.graph import GraphViewSet

NEUTRAL_GRAPH_DELETE_MESSAGE = (
    "Unable to delete: a graph version is referenced by another graph"
)


class _FakeGraphQueryset:
    """Minimal queryset stub mirroring GraphViewSet.get_queryset() scope."""

    def __init__(self, graphs: list[SimpleNamespace]) -> None:
        self._graphs = list(graphs)

    def using(self, alias: str) -> _FakeGraphQueryset:
        return self

    def filter(self, **kwargs) -> _FakeGraphQueryset:
        matched = []
        for g in self._graphs:
            ok = True
            for key, value in kwargs.items():
                attr = "id" if key == "pk" else key
                if getattr(g, attr, None) != value:
                    ok = False
                    break
            if ok:
                matched.append(g)
        return _FakeGraphQueryset(matched)

    def values_list(self, field: str, flat: bool = False) -> _FakeValuesList:
        return _FakeValuesList([getattr(g, field) for g in self._graphs])


class _FakeValuesList:
    def __init__(self, values: list) -> None:
        self._values = values

    def first(self):
        return self._values[0] if self._values else None


def _make_node_chain(node_result):
    qs = MagicMock()
    qs.using.return_value = qs
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.select_related.return_value = qs
    qs.first.return_value = node_result
    return qs


def _make_version_chain(version_ids):
    qs = MagicMock()
    qs.using.return_value = qs
    qs.filter.return_value = qs
    qs.values_list.return_value = version_ids
    return qs


def _run_blocking_message_unit(
    monkeypatch: pytest.MonkeyPatch,
    *,
    scoped_graphs: list[SimpleNamespace],
    request_workspace,
    blocking_node,
    target_graph_ids: list[uuid.UUID],
):
    from agent_playground.views import graph as graph_views

    monkeypatch.setattr(
        graph_views.GraphVersion,
        "no_workspace_objects",
        _make_version_chain([uuid.uuid4()]),
    )
    monkeypatch.setattr(
        graph_views.Node,
        "no_workspace_objects",
        _make_node_chain(blocking_node),
    )

    view = GraphViewSet()
    view.request = SimpleNamespace(workspace=request_workspace)
    monkeypatch.setattr(view, "get_queryset", lambda: _FakeGraphQueryset(scoped_graphs))
    return view._blocking_reference_message(target_graph_ids)


def test_blocking_reference_message_names_in_scope_graph(monkeypatch):
    ws = SimpleNamespace(id=uuid.uuid4())
    target_id = uuid.uuid4()
    ref_graph_id = uuid.uuid4()
    ref_graph = SimpleNamespace(id=ref_graph_id, name="Caller Flow", workspace=ws)
    target_graph = SimpleNamespace(id=target_id, name="Shared Helper", workspace=ws)
    node = SimpleNamespace(
        graph_version=SimpleNamespace(graph_id=ref_graph_id, deleted=False),
        ref_graph_version=SimpleNamespace(graph=target_graph),
    )

    message = _run_blocking_message_unit(
        monkeypatch,
        scoped_graphs=[ref_graph, target_graph],
        request_workspace=ws,
        blocking_node=node,
        target_graph_ids=[target_id],
    )

    assert message == "Unable to delete Shared Helper: referenced by Caller Flow"


def test_blocking_reference_message_names_in_scope_graph_for_org_admin_without_workspace(
    monkeypatch,
):
    """Org-wide callers (request.workspace is None) still resolve in-scope graph names."""
    ws = SimpleNamespace(id=uuid.uuid4())
    target_id = uuid.uuid4()
    ref_graph_id = uuid.uuid4()
    ref_graph = SimpleNamespace(id=ref_graph_id, name="Org Caller Flow", workspace=ws)
    target_graph = SimpleNamespace(id=target_id, name="Org Helper", workspace=ws)
    node = SimpleNamespace(
        graph_version=SimpleNamespace(graph_id=ref_graph_id, deleted=False),
        ref_graph_version=SimpleNamespace(graph=target_graph),
    )

    message = _run_blocking_message_unit(
        monkeypatch,
        scoped_graphs=[ref_graph, target_graph],
        request_workspace=None,
        blocking_node=node,
        target_graph_ids=[target_id],
    )

    assert message == "Unable to delete Org Helper: referenced by Org Caller Flow"


def test_blocking_reference_message_hides_other_org_graph_name_and_id(monkeypatch):
    ws = SimpleNamespace(id=uuid.uuid4())
    target_id = uuid.uuid4()
    other_org_graph_id = uuid.uuid4()
    other_org_graph_name = "External Org Private Flow"
    target_graph = SimpleNamespace(id=target_id, name="Shared Helper", workspace=ws)
    node = SimpleNamespace(
        graph_version=SimpleNamespace(graph_id=other_org_graph_id, deleted=False),
        ref_graph_version=SimpleNamespace(graph=target_graph),
    )

    message = _run_blocking_message_unit(
        monkeypatch,
        scoped_graphs=[target_graph],
        request_workspace=ws,
        blocking_node=node,
        target_graph_ids=[target_id],
    )

    assert message == NEUTRAL_GRAPH_DELETE_MESSAGE
    assert other_org_graph_name not in message
    assert str(other_org_graph_id) not in message


def test_blocking_reference_message_hides_other_workspace_graph_name_and_id(
    monkeypatch,
):
    ws = SimpleNamespace(id=uuid.uuid4())
    target_id = uuid.uuid4()
    other_ws_graph_id = uuid.uuid4()
    other_ws_graph_name = "Sibling Workspace Private Flow"
    target_graph = SimpleNamespace(id=target_id, name="Shared Helper", workspace=ws)
    node = SimpleNamespace(
        graph_version=SimpleNamespace(graph_id=other_ws_graph_id, deleted=False),
        ref_graph_version=SimpleNamespace(graph=target_graph),
    )

    message = _run_blocking_message_unit(
        monkeypatch,
        scoped_graphs=[target_graph],
        request_workspace=ws,
        blocking_node=node,
        target_graph_ids=[target_id],
    )

    assert message == NEUTRAL_GRAPH_DELETE_MESSAGE
    assert other_ws_graph_name not in message
    assert str(other_ws_graph_id) not in message


def test_blocking_reference_message_returns_neutral_when_referencing_version_deleted(
    monkeypatch,
):
    ws = SimpleNamespace(id=uuid.uuid4())
    target_id = uuid.uuid4()
    ref_graph_id = uuid.uuid4()
    ref_graph = SimpleNamespace(id=ref_graph_id, name="Archived Caller", workspace=ws)
    target_graph = SimpleNamespace(id=target_id, name="Shared Helper", workspace=ws)
    node = SimpleNamespace(
        graph_version=SimpleNamespace(graph_id=ref_graph_id, deleted=True),
        ref_graph_version=SimpleNamespace(graph=target_graph),
    )

    message = _run_blocking_message_unit(
        monkeypatch,
        scoped_graphs=[ref_graph, target_graph],
        request_workspace=ws,
        blocking_node=node,
        target_graph_ids=[target_id],
    )

    assert message == NEUTRAL_GRAPH_DELETE_MESSAGE
    assert "Archived Caller" not in message


def test_blocking_reference_message_returns_none_when_unreferenced(monkeypatch):
    ws = SimpleNamespace(id=uuid.uuid4())
    target_id = uuid.uuid4()

    message = _run_blocking_message_unit(
        monkeypatch,
        scoped_graphs=[],
        request_workspace=ws,
        blocking_node=None,
        target_graph_ids=[target_id],
    )

    assert message is None


def _delete_graph(client, route: str, target_graph: Graph):
    if route == "single":
        return client.delete(
            reverse("graph-detail", kwargs={"pk": str(target_graph.pk)})
        )
    return client.post(
        reverse("graph-bulk-delete"),
        data={"ids": [str(target_graph.pk)]},
        format="json",
    )


def _attach_external_reference(
    store_reference,
    parent_version: GraphVersion,
    target_version: GraphVersion,
) -> Node:
    node = Node(
        graph_version=parent_version,
        type=NodeType.SUBGRAPH,
        name="External Subgraph Ref",
        config={},
    )
    node.save(skip_validation=True)
    return store_reference(node, target_version)


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["single", "bulk"])
def test_graph_delete_blocked_by_other_org_reference_uses_neutral_message(
    route,
    authenticated_client,
    referenced_graph,
    active_referenced_graph_version,
    other_org_active_graph_version,
    store_reference,
):
    """Out-of-org references block deletion without naming or identifying the external graph."""
    external_graph = other_org_active_graph_version.graph
    _attach_external_reference(
        store_reference,
        other_org_active_graph_version,
        active_referenced_graph_version,
    )

    response = _delete_graph(authenticated_client, route, referenced_graph)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["result"] == NEUTRAL_GRAPH_DELETE_MESSAGE
    assert external_graph.name not in str(response.data)
    assert str(external_graph.id) not in str(response.data)

    referenced_graph.refresh_from_db()
    assert referenced_graph.deleted is False


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["single", "bulk"])
def test_graph_delete_blocked_by_other_workspace_reference_uses_neutral_message(
    route,
    authenticated_client,
    referenced_graph,
    active_referenced_graph_version,
    sibling_workspace_active_graph_version,
    store_reference,
):
    """Sibling-workspace references block deletion without naming or identifying the other graph."""
    sibling_graph = sibling_workspace_active_graph_version.graph
    _attach_external_reference(
        store_reference,
        sibling_workspace_active_graph_version,
        active_referenced_graph_version,
    )

    response = _delete_graph(authenticated_client, route, referenced_graph)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["result"] == NEUTRAL_GRAPH_DELETE_MESSAGE
    assert sibling_graph.name not in str(response.data)
    assert str(sibling_graph.id) not in str(response.data)

    referenced_graph.refresh_from_db()
    assert referenced_graph.deleted is False


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["single", "bulk"])
def test_org_admin_delete_names_in_org_reference_and_hides_other_org_reference(
    route,
    api_client,
    organization,
    user,
    graph,
    graph_version,
    referenced_graph,
    active_referenced_graph_version,
    other_org_active_graph_version,
    store_reference,
):
    """Org admins without a workspace header see in-org referencing names, never external org ones."""
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    api_client.force_authenticate(user=user)
    api_client.set_organization(organization)
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )

    in_org_node = Node.no_workspace_objects.create(
        graph_version=graph_version,
        type=NodeType.SUBGRAPH,
        name="In-Org Ref",
        ref_graph_version=active_referenced_graph_version,
        config={},
    )
    in_org_response = _delete_graph(api_client, route, referenced_graph)
    assert in_org_response.status_code == status.HTTP_400_BAD_REQUEST
    assert referenced_graph.name in in_org_response.data["result"]
    assert graph.name in in_org_response.data["result"]

    in_org_node.delete()

    external_graph = other_org_active_graph_version.graph
    _attach_external_reference(
        store_reference,
        other_org_active_graph_version,
        active_referenced_graph_version,
    )
    ext_response = _delete_graph(api_client, route, referenced_graph)
    assert ext_response.status_code == status.HTTP_400_BAD_REQUEST
    assert ext_response.data["result"] == NEUTRAL_GRAPH_DELETE_MESSAGE
    assert external_graph.name not in str(ext_response.data)
    assert str(external_graph.id) not in str(ext_response.data)


@pytest.mark.django_db
def test_version_delete_blocked_by_other_org_reference_uses_neutral_message(
    authenticated_client,
    referenced_graph,
    referenced_graph_version,
    active_referenced_graph_version,
    other_org_active_graph_version,
    store_reference,
):
    """Version delete stays blocked with a neutral message for out-of-scope references."""
    external_graph = other_org_active_graph_version.graph
    _attach_external_reference(
        store_reference,
        other_org_active_graph_version,
        active_referenced_graph_version,
    )

    url = reverse(
        "graph-version-detail",
        kwargs={
            "pk": str(referenced_graph.pk),
            "version_id": str(active_referenced_graph_version.pk),
        },
    )
    response = authenticated_client.delete(url)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["result"] == "Unable to delete a referenced version"
    assert external_graph.name not in str(response.data)
    assert str(external_graph.id) not in str(response.data)

    active_referenced_graph_version.refresh_from_db()
    assert active_referenced_graph_version.deleted is False
