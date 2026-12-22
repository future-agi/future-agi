"""Graph, port and node references in request bodies resolve within scope.

A ``ref_graph_version_id``, a ``ports[].ref_port_id`` or a node-connection node
id that belongs to another organization or workspace answers exactly like a
random id. System templates and the caller's own graphs still resolve.
"""

import uuid
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeExecutionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.edge import Edge
from agent_playground.models.execution_data import ExecutionData
from agent_playground.models.graph import Graph
from agent_playground.models.graph_execution import GraphExecution
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.node_execution import NodeExecution
from agent_playground.models.port import Port
from agent_playground.services.node_crud import (
    _replace_output_ports,
    create_node_with_ports,
)
from agent_playground.views import graph_execution as graph_execution_views
from model_hub.models.develop_dataset import Cell, Column, Row

# ── helpers ────────────────────────────────────────────────────────────


def _versions_url(graph):
    return reverse("graph-versions", kwargs={"pk": graph.id})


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


def _replace(value, old, new):
    if isinstance(value, dict):
        return {k: _replace(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace(v, old, new) for v in value]
    if isinstance(value, str):
        return value.replace(old, new)
    return value


def _assert_same_answer(response, missing_response, *, swap=None):
    """Same status and body, modulo the echoed id in ``swap``."""
    body = response.json()
    if swap:
        body = _replace(body, *swap)
    assert (response.status_code, body) == (
        missing_response.status_code,
        missing_response.json(),
    )


def _assert_other_org_names_absent(response, other):
    """No detail of the other organization's graph appears in the response."""
    text = response.content.decode()
    for value in (
        str(other["graph"].id),
        other["graph"].name,
        other["node"].name,
        other["node_b"].name,
    ):
        assert value not in text


def _own_versions(graph):
    return sorted(
        GraphVersion.all_objects.filter(graph=graph).values_list("id", flat=True)
    )


def _subgraph_version_body(ref_graph_version_id, ref_port_id=None):
    port = {
        "id": str(uuid.uuid4()),
        "key": "custom",
        "display_name": "summary",
        "direction": PortDirection.OUTPUT,
        "data_schema": {"type": "string"},
    }
    if ref_port_id is not None:
        port["ref_port_id"] = str(ref_port_id)
    return {
        "nodes": [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": "Subgraph",
                "ref_graph_version_id": str(ref_graph_version_id),
                "ports": [port],
            }
        ]
    }


def _fe_port(ref_port_id):
    return {
        "id": str(uuid.uuid4()),
        "key": "custom",
        "display_name": "summary",
        "direction": PortDirection.OUTPUT,
        "ref_port_id": str(ref_port_id),
    }


def _port_writer(client, route, version, **node_fields):
    """Send port data to the same draft node on each request."""
    data = {"id": str(uuid.uuid4()), "name": "Parent Node", **node_fields}
    graph = version.graph
    if route == "node-patch":
        node = Node(graph_version=version, **data)
        node.save(skip_validation=True)
        url = _node_detail_url(graph, version, node.id)

        def send(ref):
            return client.patch(url, {"ports": [_fe_port(ref)]}, format="json")

        return send

    def post(ref):
        body = {**data, "ports": [_fe_port(ref)]}
        if route == "version-create":
            return client.post(_versions_url(graph), {"nodes": [body]}, format="json")
        return client.post(_node_create_url(graph, version), body, format="json")

    return post


def _parent_pointing_at(version, ref_version):
    """A SUBGRAPH node on ``version`` whose stored ``ref_graph_version`` is
    ``ref_version``. The reference is written straight to the row with a
    queryset update."""
    parent = Node(graph_version=version, type=NodeType.SUBGRAPH, name="Parent Node")
    parent.save(skip_validation=True)
    Node.no_workspace_objects.filter(pk=parent.pk).update(
        ref_graph_version_id=ref_version.id
    )
    parent = Node.no_workspace_objects.get(pk=parent.pk)
    assert parent.type == NodeType.SUBGRAPH
    assert parent.ref_graph_version_id == ref_version.id
    return parent


def _assert_ports_step_refuses_like_missing(parent, ref_port, organization, workspace):
    """The node PATCH ports step answers ``ref_port`` exactly like a random id
    and stores no port that points at it."""
    missing_id = uuid.uuid4()
    with pytest.raises(ValidationError, match="not found") as ref_error:
        _replace_output_ports(parent, [_fe_port(ref_port.id)], organization, workspace)
    with pytest.raises(ValidationError, match="not found") as missing_error:
        _replace_output_ports(parent, [_fe_port(missing_id)], organization, workspace)

    assert ref_error.value.messages == [
        message.replace(str(missing_id), str(ref_port.id))
        for message in missing_error.value.messages
    ]
    assert not Port.all_objects.filter(ref_port=ref_port).exists()


# ── fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def other_org(db, node_template):
    """A graph in another organization with a draft and an inactive version,
    two nodes on the draft and an output port on the first node."""
    org = Organization.objects.create(name="Other Organization")
    owner = User.objects.create_user(
        email="other-ref-scope@example.com",
        password="testpassword123",
        name="Other Owner",
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=owner, organization=org, defaults={"is_active": True}
    )
    workspace = Workspace.objects.create(
        name="Other Org Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    graph = Graph.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        name="Other Org Graph",
        created_by=owner,
    )
    draft = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=1, status=GraphVersionStatus.DRAFT
    )
    inactive = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=2, status=GraphVersionStatus.INACTIVE
    )
    first, second = (
        Node.no_workspace_objects.create(
            graph_version=draft,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name=name,
            config={},
        )
        for name in ("Other Node A", "Other Node B")
    )
    port = Port.no_workspace_objects.create(
        node=first,
        key="output1",
        display_name="summary",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
    )
    return {
        "graph": graph,
        "draft": draft,
        "inactive": inactive,
        "node": first,
        "node_b": second,
        "port": port,
    }


@pytest.fixture
def make_ref_port(node_template):
    """Build an exposed port on a node of the given version."""

    def _make(version, direction=PortDirection.OUTPUT):
        node = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Ref Node",
            config={},
        )
        return Port.no_workspace_objects.create(
            node=node,
            key=f"{direction}1",
            display_name="child port",
            direction=direction,
            data_schema={"type": "string"},
        )

    return _make


# =====================================================================
# Version create: body references
# =====================================================================


@pytest.mark.unit
class TestVersionCreateReferenceScope:
    def test_other_org_ref_graph_version_reads_like_missing(
        self, authenticated_client, graph, graph_version, other_org
    ):
        other_ref = other_org["inactive"]
        missing_ref = uuid.uuid4()
        before = _own_versions(graph)

        response = authenticated_client.post(
            _versions_url(graph), _subgraph_version_body(other_ref.id), format="json"
        )
        missing_response = authenticated_client.post(
            _versions_url(graph), _subgraph_version_body(missing_ref), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_same_answer(
            response, missing_response, swap=(str(other_ref.id), str(missing_ref))
        )
        _assert_other_org_names_absent(response, other_org)
        assert not Node.all_objects.filter(ref_graph_version=other_ref).exists()
        assert _own_versions(graph) == before

    def test_other_org_ref_port_reads_like_missing(
        self,
        authenticated_client,
        graph,
        graph_version,
        active_referenced_graph_version,
        other_org,
    ):
        other_port = other_org["port"]
        missing_port = uuid.uuid4()
        before = _own_versions(graph)

        response = authenticated_client.post(
            _versions_url(graph),
            _subgraph_version_body(
                active_referenced_graph_version.id, ref_port_id=other_port.id
            ),
            format="json",
        )
        missing_response = authenticated_client.post(
            _versions_url(graph),
            _subgraph_version_body(
                active_referenced_graph_version.id, ref_port_id=missing_port
            ),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_same_answer(
            response, missing_response, swap=(str(other_port.id), str(missing_port))
        )
        _assert_other_org_names_absent(response, other_org)
        assert not Port.all_objects.filter(ref_port=other_port).exists()
        assert _own_versions(graph) == before

    def test_other_workspace_ref_graph_version_reads_like_missing(
        self, authenticated_client, graph, graph_version, user
    ):
        """A version in another workspace of the caller's organization is not
        referenceable, matching the granular node route."""
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=graph.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_graph = Graph.no_workspace_objects.create(
            organization=graph.organization,
            workspace=other_workspace,
            name="Other Workspace Graph",
            created_by=user,
        )
        other_version = GraphVersion.no_workspace_objects.create(
            graph=other_graph, version_number=1, status=GraphVersionStatus.ACTIVE
        )
        missing_ref = uuid.uuid4()
        before = _own_versions(graph)

        response = authenticated_client.post(
            _versions_url(graph),
            _subgraph_version_body(other_version.id),
            format="json",
        )
        missing_response = authenticated_client.post(
            _versions_url(graph), _subgraph_version_body(missing_ref), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_same_answer(
            response, missing_response, swap=(str(other_version.id), str(missing_ref))
        )
        assert other_graph.name not in response.content.decode()
        assert not Node.all_objects.filter(ref_graph_version=other_version).exists()
        assert _own_versions(graph) == before

    @pytest.mark.parametrize("referenced", ["own", "template"])
    def test_own_and_template_references_still_resolve(
        self,
        authenticated_client,
        graph,
        graph_version,
        active_referenced_graph_version,
        active_template_graph_version,
        make_ref_port,
        referenced,
    ):
        ref_version = {
            "own": active_referenced_graph_version,
            "template": active_template_graph_version,
        }[referenced]
        ref_port = make_ref_port(ref_version)

        response = authenticated_client.post(
            _versions_url(graph),
            _subgraph_version_body(ref_version.id, ref_port_id=ref_port.id),
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        created_id = response.data["result"]["id"]
        node = Node.no_workspace_objects.get(graph_version_id=created_id)
        assert node.ref_graph_version_id == ref_version.id
        assert Port.no_workspace_objects.get(node=node).ref_port_id == ref_port.id


# =====================================================================
# Granular node create / PATCH: ports[].ref_port_id
# =====================================================================


@pytest.mark.unit
class TestNodePortReferenceScope:
    @pytest.mark.parametrize("route", ["node-create", "node-patch"])
    def test_other_org_ref_port_reads_like_missing(
        self,
        authenticated_client,
        graph_version,
        active_referenced_graph_version,
        other_org,
        route,
    ):
        other_port = other_org["port"]
        missing_port = uuid.uuid4()
        send = _port_writer(
            authenticated_client,
            route,
            graph_version,
            type=NodeType.SUBGRAPH,
            ref_graph_version_id=active_referenced_graph_version.id,
        )

        response = send(other_port.id)
        missing_response = send(missing_port)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_same_answer(
            response, missing_response, swap=(str(other_port.id), str(missing_port))
        )
        _assert_other_org_names_absent(response, other_org)
        assert not Port.all_objects.filter(ref_port=other_port).exists()

    @pytest.mark.parametrize("referenced", ["own", "template"])
    @pytest.mark.parametrize("route", ["node-create", "node-patch"])
    def test_own_and_template_ref_port_still_resolve(
        self,
        authenticated_client,
        graph_version,
        active_referenced_graph_version,
        active_template_graph_version,
        make_ref_port,
        route,
        referenced,
    ):
        ref_version = {
            "own": active_referenced_graph_version,
            "template": active_template_graph_version,
        }[referenced]
        ref_port = make_ref_port(ref_version)

        send = _port_writer(
            authenticated_client,
            route,
            graph_version,
            type=NodeType.SUBGRAPH,
            ref_graph_version_id=ref_version.id,
        )
        response = send(ref_port.id)

        expected = (
            status.HTTP_201_CREATED if route == "node-create" else status.HTTP_200_OK
        )
        assert response.status_code == expected
        port = Port.no_workspace_objects.get(node__graph_version=graph_version)
        assert port.node.ref_graph_version_id == ref_version.id
        assert port.ref_port_id == ref_port.id

    @pytest.mark.parametrize("route", ["version-create", "node-create", "node-patch"])
    @pytest.mark.parametrize(
        "case",
        ["other-version", "wrong-direction", "deleted-node", "atomic", "no-version"],
    )
    def test_incompatible_ref_port_reads_like_missing(
        self,
        authenticated_client,
        graph_version,
        active_referenced_graph_version,
        referenced_graph_version,
        node_template,
        make_ref_port,
        route,
        case,
    ):
        ref_version = active_referenced_graph_version
        target_version = (
            referenced_graph_version if case == "other-version" else ref_version
        )
        direction = (
            PortDirection.INPUT if case == "wrong-direction" else PortDirection.OUTPUT
        )
        ref_port = make_ref_port(target_version, direction)
        if case == "deleted-node":
            Node.no_workspace_objects.filter(pk=ref_port.node_id).update(deleted=True)

        fields = {"type": NodeType.SUBGRAPH, "ref_graph_version_id": ref_version.id}
        if case == "atomic":
            fields = {"type": NodeType.ATOMIC, "node_template_id": node_template.id}
        elif case == "no-version":
            fields = {"type": NodeType.SUBGRAPH}
        send = _port_writer(authenticated_client, route, graph_version, **fields)
        missing_id = uuid.uuid4()

        missing_response = send(missing_id)
        response = send(ref_port.id)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        if case != "atomic":
            # An atomic node's template port rules answer first, the same for both ids.
            assert (
                f"Referenced port '{ref_port.id}' not found"
                in response.content.decode()
            )
        _assert_same_answer(
            response, missing_response, swap=(str(ref_port.id), str(missing_id))
        )
        assert not Port.all_objects.filter(ref_port=ref_port).exists()


# =====================================================================
# Node PATCH ports step: parent reference outside the caller's scope
# =====================================================================


@pytest.mark.unit
class TestNodePatchPortsStepScope:
    """The ports step of a node PATCH (``_replace_output_ports``, called by
    ``update_node``) resolves a ``ref_port_id`` only inside a version the
    caller's organization and workspace may reference, whichever version the
    parent node row names."""

    def test_other_org_draft_parent_ref_port_reads_like_missing(
        self,
        graph_version,
        organization,
        workspace,
        other_org,
    ):
        parent = _parent_pointing_at(graph_version, other_org["draft"])

        _assert_ports_step_refuses_like_missing(
            parent, other_org["port"], organization, workspace
        )

    def test_sibling_workspace_draft_parent_ref_port_reads_like_missing(
        self,
        graph_version,
        organization,
        workspace,
        user,
        make_ref_port,
    ):
        sibling_workspace = Workspace.objects.create(
            name="Sibling Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling_graph = Graph.no_workspace_objects.create(
            organization=organization,
            workspace=sibling_workspace,
            name="Sibling Workspace Graph",
            created_by=user,
        )
        sibling_draft = GraphVersion.no_workspace_objects.create(
            graph=sibling_graph, version_number=1, status=GraphVersionStatus.DRAFT
        )
        parent = _parent_pointing_at(graph_version, sibling_draft)

        _assert_ports_step_refuses_like_missing(
            parent, make_ref_port(sibling_draft), organization, workspace
        )

    def test_http_patch_other_org_draft_parent_ref_port_reads_like_missing(
        self,
        authenticated_client,
        graph,
        graph_version,
        other_org,
    ):
        """The node save lock rejects the stored reference before port updates."""
        parent = _parent_pointing_at(graph_version, other_org["draft"])
        url = _node_detail_url(graph, graph_version, parent.id)
        ref_port = other_org["port"]
        missing_id = uuid.uuid4()

        response = authenticated_client.patch(
            url, {"ports": [_fe_port(ref_port.id)]}, format="json"
        )
        missing_response = authenticated_client.patch(
            url, {"ports": [_fe_port(missing_id)]}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_same_answer(
            response, missing_response, swap=(str(ref_port.id), str(missing_id))
        )
        _assert_other_org_names_absent(response, other_org)
        assert not Port.all_objects.filter(ref_port=ref_port).exists()

    def test_http_patch_sibling_workspace_draft_parent_ref_port_reads_like_missing(
        self,
        authenticated_client,
        graph,
        graph_version,
        organization,
        user,
        make_ref_port,
    ):
        """The node save lock rejects the stored reference before port updates."""
        sibling_workspace = Workspace.objects.create(
            name="Sibling Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling_graph = Graph.no_workspace_objects.create(
            organization=organization,
            workspace=sibling_workspace,
            name="Sibling Workspace Graph",
            created_by=user,
        )
        sibling_draft = GraphVersion.no_workspace_objects.create(
            graph=sibling_graph, version_number=1, status=GraphVersionStatus.DRAFT
        )
        ref_port = make_ref_port(sibling_draft)
        parent = _parent_pointing_at(graph_version, sibling_draft)
        url = _node_detail_url(graph, graph_version, parent.id)
        missing_id = uuid.uuid4()

        response = authenticated_client.patch(
            url, {"ports": [_fe_port(ref_port.id)]}, format="json"
        )
        missing_response = authenticated_client.patch(
            url, {"ports": [_fe_port(missing_id)]}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_same_answer(
            response, missing_response, swap=(str(ref_port.id), str(missing_id))
        )
        assert not Port.all_objects.filter(ref_port=ref_port).exists()


# =====================================================================
# create_node_with_ports: scope of the owner graph
# =====================================================================


@pytest.mark.unit
class TestVersionContentOwnerScope:
    def test_create_node_resolves_in_owner_graph_scope(
        self,
        graph_version,
        active_referenced_graph_version,
        active_template_graph_version,
        other_org,
    ):
        """Called directly with the owner graph's organization and workspace,
        create_node_with_ports resolves versions in that scope and system
        templates; a version of another organization answers like a random id."""
        owner = graph_version.graph

        def create_node(version, data):
            return create_node_with_ports(
                version, data, None, owner.organization, owner.workspace
            )

        def _subgraph(ref_version_id, name="Subgraph"):
            return {
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": name,
                "ref_graph_version_id": str(ref_version_id),
            }

        other_ref = other_org["inactive"].id
        missing_ref = uuid.uuid4()
        with pytest.raises(ValidationError, match="not found") as other_error:
            create_node(graph_version, _subgraph(other_ref))
        with pytest.raises(ValidationError, match="not found") as missing_error:
            create_node(graph_version, _subgraph(missing_ref))

        assert other_error.value.messages == [
            message.replace(str(missing_ref), str(other_ref))
            for message in missing_error.value.messages
        ]
        assert not Node.all_objects.filter(ref_graph_version_id=other_ref).exists()

        own = create_node(
            graph_version,
            _subgraph(active_referenced_graph_version.id, name="Own Subgraph"),
        )
        template = create_node(
            graph_version,
            _subgraph(active_template_graph_version.id, name="Template Subgraph"),
        )
        assert own.ref_graph_version_id == active_referenced_graph_version.id
        assert template.ref_graph_version_id == active_template_graph_version.id


# =====================================================================
# Node connection create: node ids
# =====================================================================


@pytest.mark.unit
class TestNodeConnectionNodeScope:
    def test_other_org_nodes_read_like_missing(
        self, authenticated_client, graph, graph_version, other_org
    ):
        url = _nc_create_url(graph, graph_version)

        response = authenticated_client.post(
            url,
            {
                "id": str(uuid.uuid4()),
                "source_node_id": str(other_org["node"].id),
                "target_node_id": str(other_org["node_b"].id),
            },
            format="json",
        )
        missing_response = authenticated_client.post(
            url,
            {
                "id": str(uuid.uuid4()),
                "source_node_id": str(uuid.uuid4()),
                "target_node_id": str(uuid.uuid4()),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        _assert_same_answer(response, missing_response)
        _assert_other_org_names_absent(response, other_org)
        assert not NodeConnection.all_objects.filter(
            source_node=other_org["node"]
        ).exists()

    def test_nodes_from_another_version_read_like_missing(
        self,
        authenticated_client,
        graph,
        graph_version,
        node,
        node_in_active_version,
    ):
        """Every node in the body must belong to the version in the URL."""
        url = _nc_create_url(graph, graph_version)

        response = authenticated_client.post(
            url,
            {
                "id": str(uuid.uuid4()),
                "source_node_id": str(node_in_active_version.id),
                "target_node_id": str(node.id),
            },
            format="json",
        )
        missing_response = authenticated_client.post(
            url,
            {
                "id": str(uuid.uuid4()),
                "source_node_id": str(uuid.uuid4()),
                "target_node_id": str(node.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        _assert_same_answer(response, missing_response)
        assert not NodeConnection.all_objects.filter(
            source_node=node_in_active_version
        ).exists()


# =====================================================================
# Responses: ports that mirror a graph the graph may not use
# =====================================================================


def _mirrored_port(parent, other, direction=PortDirection.OUTPUT):
    """A port on ``parent`` mirroring the other organization's graph: the
    output mirrors its port, the input only carries a name from it."""
    is_output = direction == PortDirection.OUTPUT
    return Port.no_workspace_objects.create(
        node=parent,
        key="custom",
        display_name="other_summary" if is_output else "other_question",
        direction=direction,
        data_schema={"type": "string", "title": "other_summary"},
        ref_port=other["port"] if is_output else None,
    )


@pytest.mark.unit
class TestResponsesLeaveOutUnusableLinks:
    """Routes that list exposed ports leave out the ports of a link the graph
    may not use."""

    def test_version_list_leaves_out_mirrored_inputs(
        self, authenticated_client, graph, graph_version, dynamic_node, other_org
    ):
        parent = _parent_pointing_at(graph_version, other_org["draft"])
        _mirrored_port(parent, other_org, PortDirection.INPUT)
        Port.no_workspace_objects.create(
            node=dynamic_node,
            key="custom",
            display_name="own_input",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        )

        response = authenticated_client.get(_versions_url(graph))

        assert response.status_code == status.HTTP_200_OK
        [version] = response.data["result"]["versions"]
        assert version["global_variables"] == ["own_input"]

    def test_referenceable_graphs_leave_out_mirrored_ports(
        self,
        authenticated_client,
        graph,
        active_referenced_graph_version,
        node_template,
        other_org,
    ):
        candidate = active_referenced_graph_version
        parent = _parent_pointing_at(candidate, other_org["draft"])
        _mirrored_port(parent, other_org, PortDirection.INPUT)
        own = Node.no_workspace_objects.create(
            graph_version=candidate,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Own Step",
            config={},
        )
        Port.no_workspace_objects.create(
            node=own,
            key="input1",
            display_name="own_input",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        )

        response = authenticated_client.get(
            reverse("graph-referenceable-graphs", kwargs={"pk": str(graph.id)})
        )

        assert response.status_code == status.HTTP_200_OK
        [listed] = response.data["result"]["graphs"]
        [version] = listed["versions"]
        names = [p["display_name"] for p in version["exposed_ports"]]
        assert names == ["own_input"]
        assert "other_question" not in response.content.decode()


# =====================================================================
# Routes: direct, nested, deleted, earlier-link and no-link ports
# =====================================================================

# How the masked node's ports come to mirror a graph its graph may not use.
MASKED_CASES = ["direct", "nested", "deleted", "stale", "no-link"]
# Cases where the masked node's own link may not be used.
LINK_MASKED_CASES = ["direct", "nested", "deleted"]
MASKED_NAMES = ("masked_question", "masked_answer")


def _scope_version(graph, user, name):
    """An active version of a new graph in ``graph``'s organization and
    workspace."""
    new_graph = Graph.no_workspace_objects.create(
        organization=graph.organization,
        workspace=graph.workspace,
        name=name,
        created_by=user,
    )
    return GraphVersion.no_workspace_objects.create(
        graph=new_graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )


def _inner_ports(version, node_template, name):
    """An atomic node on ``version`` with an input and an output port."""
    inner = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=node_template,
        type=NodeType.ATOMIC,
        name=name,
        config={},
    )
    return {
        direction: Port.no_workspace_objects.create(
            node=inner,
            key=f"{direction}1",
            display_name=f"{direction}1",
            direction=direction,
            data_schema={"type": "string"},
        )
        for direction in (PortDirection.INPUT, PortDirection.OUTPUT)
    }


def _masked_node(case, version, other, user, node_template):
    """A SUBGRAPH node "Masked Node" on ``version`` whose ports mirror a
    graph the version's graph may not use.

    By ``case``: "direct" links the other organization's draft; "nested"
    links a usable version that itself links there; "deleted" links a
    version that is then deleted; "stale" links a usable version while its
    ports still point at the other organization; "no-link" has no link and
    its ports still point there. Returns the node and its ports by
    direction.
    """
    linked = _scope_version(version.graph, user, "Linked Graph")
    if case == "nested":
        _parent_pointing_at(linked, other["draft"])
    ref_version = {
        "direct": other["draft"],
        "nested": linked,
        "deleted": linked,
        "stale": linked,
        "no-link": None,
    }[case]
    source = linked if case in ("nested", "deleted") else other["draft"]
    inner = _inner_ports(source, node_template, "Mirrored Step")

    node = Node(graph_version=version, type=NodeType.SUBGRAPH, name="Masked Node")
    node.save(skip_validation=True)
    if ref_version is not None:
        Node.no_workspace_objects.filter(pk=node.pk).update(
            ref_graph_version_id=ref_version.id
        )
        node = Node.no_workspace_objects.get(pk=node.pk)
    ports = {}
    for direction, name in zip(
        (PortDirection.INPUT, PortDirection.OUTPUT), MASKED_NAMES, strict=True
    ):
        port = Port(
            node=node,
            key="custom",
            display_name=name,
            direction=direction,
            data_schema={"type": "string", "title": name},
            ref_port=inner[direction],
        )
        port.save(skip_validation=True)
        ports[direction] = port
    if case == "deleted":
        GraphVersion.no_workspace_objects.filter(pk=linked.pk).update(deleted=True)
    return node, ports


def _assert_masked_names_absent(response, case, other):
    """No name of a masked port, and no name of a graph the masked node may
    not use, appears in the response."""
    text = response.content.decode()
    for name in MASKED_NAMES:
        assert name not in text
    assert other["graph"].name not in text
    if case in LINK_MASKED_CASES:
        assert "Linked Graph" not in text


def _own_input(node, name="own_input"):
    """An exposed input port on one of the graph's own nodes."""
    return Port.no_workspace_objects.create(
        node=node,
        key="custom",
        display_name=name,
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )


def _version_detail_url(graph, version):
    return reverse(
        "graph-version-detail", kwargs={"pk": graph.id, "version_id": version.id}
    )


def _custom_node(version, template, name, port_names):
    """An atomic node ``name`` on ``version`` with a custom port for each
    (direction, display name) pair in ``port_names``. Returns the node and
    its ports by display name."""
    node = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=template,
        type=NodeType.ATOMIC,
        name=name,
        config={},
    )
    ports = {
        display_name: Port.no_workspace_objects.create(
            node=node,
            key="custom",
            display_name=display_name,
            direction=direction,
            data_schema={"type": "string"},
        )
        for direction, display_name in port_names
    }
    return node, ports


def _connect(version, source_port, target_port):
    """Connect an output to an input of ``version``, nodes first."""
    NodeConnection.no_workspace_objects.create(
        graph_version=version,
        source_node=source_port.node,
        target_node=target_port.node,
    )
    return Edge.no_workspace_objects.create(
        graph_version=version, source_port=source_port, target_port=target_port
    )


def _record_run(execution, node, ports, payload):
    """A successful run of ``node`` in ``execution`` holding ``payload`` on
    each of ``ports``."""
    run = NodeExecution.no_workspace_objects.create(
        graph_execution=execution,
        node=node,
        status=NodeExecutionStatus.SUCCESS,
    )
    for port in ports:
        ExecutionData.no_workspace_objects.create(
            node_execution=run, port=port, payload=payload
        )
    return run


def _node_payloads(client, execution, run):
    """The payloads node detail shows for ``run``, inputs first, and the
    response."""
    url = reverse(
        "graph-node-execution-detail",
        kwargs={"execution_id": execution.id, "node_execution_id": run.id},
    )
    response = client.get(url)
    assert response.status_code == status.HTTP_200_OK
    result = response.data["result"]
    payloads = [entry["payload"] for entry in result["inputs"] + result["outputs"]]
    return payloads, response


def _execution_detail(client, graph, execution):
    url = reverse(
        "graph-execution-detail",
        kwargs={"graph_id": graph.id, "execution_id": execution.id},
    )
    response = client.get(url)
    assert response.status_code == status.HTTP_200_OK
    return response


def _rename_port(client, graph, version, port, name):
    """Rename ``port`` in place through the port PATCH route."""
    url = reverse(
        "graph-version-port-update",
        kwargs={"pk": graph.id, "version_id": version.id, "port_id": port.id},
    )
    response = client.patch(url, {"display_name": name}, format="json")
    assert response.status_code == status.HTTP_200_OK
    return response


@pytest.mark.unit
class TestMaskedPortsAcrossRoutes:
    """Every route that describes ports blanks the ports of a direct or
    nested link, a deleted linked version, an earlier link and a node without
    a link."""

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_node_detail(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)

        response = authenticated_client.get(
            _node_detail_url(graph, graph_version, node.id)
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert {p["display_name"] for p in result["ports"]} == {""}
        assert {p["ref_port_id"] for p in result["ports"]} == {None}
        if case in LINK_MASKED_CASES:
            assert result["ref_graph_version_id"] is None
            assert result["ref_graph_name"] is None
        _assert_masked_names_absent(response, case, other_org)

    @pytest.mark.parametrize("case", LINK_MASKED_CASES)
    def test_port_patch_response(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        _, ports = _masked_node(case, graph_version, other_org, user, node_template)
        url = reverse(
            "graph-version-port-update",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "port_id": ports[PortDirection.OUTPUT].id,
            },
        )

        response = authenticated_client.patch(
            url, {"display_name": "renamed"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["display_name"] == ""
        assert result["data_schema"] == {}
        assert result["ref_port_id"] is None
        _assert_masked_names_absent(response, case, other_org)

    @pytest.mark.parametrize("case", LINK_MASKED_CASES)
    def test_port_patch_collision_matches_non_colliding_masked_response(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        _, ports = _masked_node(case, graph_version, other_org, user, node_template)
        output_port = ports[PortDirection.OUTPUT]
        colliding_name = ports[PortDirection.INPUT].display_name
        url = reverse(
            "graph-version-port-update",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "port_id": output_port.id,
            },
        )

        colliding = authenticated_client.patch(
            url, {"display_name": colliding_name}, format="json"
        )
        assert colliding.status_code == status.HTTP_200_OK
        _assert_masked_names_absent(colliding, case, other_org)
        output_port.refresh_from_db()
        assert output_port.display_name == MASKED_NAMES[1]

        non_colliding = authenticated_client.patch(
            url, {"display_name": "renamed_without_collision"}, format="json"
        )
        assert non_colliding.status_code == status.HTTP_200_OK
        assert colliding.data == non_colliding.data
        _assert_masked_names_absent(non_colliding, case, other_org)
        output_port.refresh_from_db()
        assert output_port.display_name == "renamed_without_collision"

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_possible_edge_mappings(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        target = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Target Node",
            config={},
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=node, target_node=target
        )
        url = reverse(
            "node-possible-edge-mappings",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": target.id,
            },
        )

        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        [entry] = response.data["result"]
        assert entry["source_node_name"] == "Masked Node"
        [port] = entry["output_ports"]
        assert port["display_name"] == ""
        assert port["data_schema"] == {}
        assert port["ref_port_id"] is None
        _assert_masked_names_absent(response, case, other_org)

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_possible_edge_mappings_orders_ports_by_id(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        existing_out = ports[PortDirection.OUTPUT]
        ref_port = existing_out.ref_port
        Port.no_workspace_objects.filter(pk=existing_out.pk).update(deleted=True)

        first_id, second_id = sorted((uuid.uuid4(), uuid.uuid4()))
        for port_id, name in ((first_id, "zzz_masked"), (second_id, "aaa_masked")):
            port = Port(
                id=port_id,
                node=node,
                key="custom",
                display_name=name,
                direction=PortDirection.OUTPUT,
                data_schema={"type": "string"},
                ref_port=ref_port,
            )
            port.save(skip_validation=True)

        target = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Target Node",
            config={},
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=node, target_node=target
        )
        url = reverse(
            "node-possible-edge-mappings",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": target.id,
            },
        )

        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        [entry] = response.data["result"]
        returned_ids = [p["id"] for p in entry["output_ports"]]
        assert returned_ids == [str(first_id), str(second_id)]
        assert [p["display_name"] for p in entry["output_ports"]] == ["", ""]

    def test_possible_edge_mappings_orders_mixed_ports_by_id(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
    ):
        node, ports = _masked_node(
            "stale", graph_version, other_org, user, node_template
        )
        existing_out = ports[PortDirection.OUTPUT]
        ref_port = existing_out.ref_port
        Port.no_workspace_objects.filter(pk=existing_out.pk).update(deleted=True)

        first_id, second_id, third_id = sorted(
            (uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
        )
        for port_id, name, linked in (
            (first_id, "zzz_masked", ref_port),
            (second_id, "mmm_visible", None),
            (third_id, "aaa_masked", ref_port),
        ):
            port = Port(
                id=port_id,
                node=node,
                key="custom",
                display_name=name,
                direction=PortDirection.OUTPUT,
                data_schema={"type": "string"},
                ref_port=linked,
            )
            port.save(skip_validation=True)

        target = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Target Node",
            config={},
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=node, target_node=target
        )
        url = reverse(
            "node-possible-edge-mappings",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": target.id,
            },
        )

        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        [entry] = response.data["result"]
        assert [p["id"] for p in entry["output_ports"]] == [
            str(first_id),
            str(second_id),
            str(third_id),
        ]
        assert [p["display_name"] for p in entry["output_ports"]] == [
            "",
            "mmm_visible",
            "",
        ]

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_version_detail(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        _masked_node(case, graph_version, other_org, user, node_template)
        url = _version_detail_url(graph, graph_version)

        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        [masked] = response.data["result"]["nodes"]
        assert {p["display_name"] for p in masked["ports"]} == {""}
        if case in LINK_MASKED_CASES:
            assert masked["ref_graph_version_id"] is None
            assert masked["input_mappings"] is None
        else:
            assert masked["input_mappings"] == [{"key": "", "value": None}]
        _assert_masked_names_absent(response, case, other_org)

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_execution_node_detail_and_one_hop_downstream(
        self,
        authenticated_client,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        """The masked node's run shows no payloads, and neither does the
        input of the node it feeds, which holds a copy of that output."""
        masked = _masked_node(case, graph_version, other_org, user, node_template)
        node, ports = masked
        consumer = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Consumer Node",
            config={},
        )
        consumer_input = Port.no_workspace_objects.create(
            node=consumer,
            key="input1",
            display_name="input1",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=node, target_node=consumer
        )
        Edge.no_workspace_objects.create(
            graph_version=graph_version,
            source_port=ports[PortDirection.OUTPUT],
            target_port=consumer_input,
        )
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version, status=GraphExecutionStatus.SUCCESS
        )
        runs = {}
        for run_node, port in (
            (node, ports[PortDirection.OUTPUT]),
            (consumer, consumer_input),
        ):
            runs[run_node.name] = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=run_node,
                status=NodeExecutionStatus.SUCCESS,
            )
            ExecutionData.no_workspace_objects.create(
                node_execution=runs[run_node.name],
                port=port,
                payload="masked answer value",
            )

        results = {}
        for name, run in runs.items():
            url = reverse(
                "graph-node-execution-detail",
                kwargs={"execution_id": execution.id, "node_execution_id": run.id},
            )
            response = authenticated_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            results[name] = response
            assert "masked answer value" not in response.content.decode()

        masked = results["Masked Node"].data["result"]
        assert masked["outputs"][0]["payload"] is None
        assert masked["outputs"][0]["validation_errors"] is None
        consumer_data = results["Consumer Node"].data["result"]
        assert consumer_data["inputs"][0]["payload"] is None

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_execution_hides_values_at_every_hop(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """A value from the masked node stays blank two hops on: in the input
        and both outputs of the node it feeds, in the input and output of the
        next node, and in the run's output keys of those outputs. Nodes off
        that path still show their values, and a connected output among them
        named like a graph output on the path does not bring that key back."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        middle, middle_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Middle Node",
            [
                (PortDirection.INPUT, "middle_in"),
                (PortDirection.OUTPUT, "middle_out"),
                (PortDirection.OUTPUT, "middle_extra"),
            ],
        )
        last, last_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Last Node",
            [(PortDirection.INPUT, "last_in"), (PortDirection.OUTPUT, "last_out")],
        )
        feeder, feeder_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Feeder Node",
            [(PortDirection.OUTPUT, "last_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.INPUT, "apart_in"), (PortDirection.OUTPUT, "apart_out")],
        )
        _connect(graph_version, ports[PortDirection.OUTPUT], middle_ports["middle_in"])
        _connect(graph_version, middle_ports["middle_out"], last_ports["last_in"])
        _connect(graph_version, feeder_ports["last_out"], apart_ports["apart_in"])
        chain, apart_value = "chain value", "apart value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={
                "middle_extra": chain,
                "last_out": chain,
                "apart_out": apart_value,
            },
        )
        runs = {}
        for run_node, run_ports, value in (
            (node, ports, chain),
            (middle, middle_ports, chain),
            (last, last_ports, chain),
            (feeder, feeder_ports, apart_value),
            (apart, apart_ports, apart_value),
        ):
            runs[run_node.name] = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=run_node,
                status=NodeExecutionStatus.SUCCESS,
            )
            for port in run_ports.values():
                ExecutionData.no_workspace_objects.create(
                    node_execution=runs[run_node.name], port=port, payload=value
                )

        payloads = {}
        for name, run in runs.items():
            url = reverse(
                "graph-node-execution-detail",
                kwargs={"execution_id": execution.id, "node_execution_id": run.id},
            )
            response = authenticated_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            result = response.data["result"]
            entries = result["inputs"] + result["outputs"]
            payloads[name] = [entry["payload"] for entry in entries]
            assert chain not in response.content.decode()
        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        assert payloads == {
            "Masked Node": [None, None],
            "Middle Node": [None, None, None],
            "Last Node": [None, None],
            "Feeder Node": [apart_value],
            "Apart Node": [apart_value, apart_value],
        }
        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["output_payload"] == {"apart_out": apart_value}
        assert chain not in response.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_skip_reason_naming_a_hidden_port_is_blanked(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """A skipped run's message names the input it lacked. When that input
        is hidden, node detail and execution detail show no message, also
        when the node's own link may be used. A node off the masked path keeps
        its message."""
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        own, _ = _custom_node(
            graph_version,
            dynamic_node_template,
            "Own Node",
            [(PortDirection.INPUT, "own_question")],
        )
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version, status=GraphExecutionStatus.FAILED
        )
        upstream_id = uuid.uuid4()
        runs = {}
        for run_node, port_name in ((node, "masked_question"), (own, "own_question")):
            runs[run_node.name] = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=run_node,
                status=NodeExecutionStatus.SKIPPED,
                error_message=(
                    f"Upstream node {upstream_id} is failed, "
                    f"port '{port_name}' has no default value"
                ),
            )

        messages = {}
        for name, run in runs.items():
            url = reverse(
                "graph-node-execution-detail",
                kwargs={"execution_id": execution.id, "node_execution_id": run.id},
            )
            response = authenticated_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            messages[name] = response.data["result"]["error_message"]
            assert "masked_question" not in response.content.decode()
        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        own_message = runs["Own Node"].error_message
        assert messages == {"Masked Node": None, "Own Node": own_message}
        assert response.status_code == status.HTTP_200_OK
        nodes = {n["name"]: n for n in response.data["result"]["nodes"]}
        assert nodes["Masked Node"]["node_execution"]["error_message"] is None
        assert nodes["Own Node"]["node_execution"]["error_message"] == own_message
        assert "masked_question" not in response.content.decode()

    @pytest.mark.parametrize("case", LINK_MASKED_CASES)
    def test_unusable_link_hides_what_it_feeds_without_port_flags(
        self,
        monkeypatch,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Both execution views hide what a node with an unusable link feeds
        because of the link itself, not only because its ports are flagged.
        Stored data cannot flag the link without its ports, so the port check
        is made to flag nothing and the link is the only signal left."""
        monkeypatch.setattr(
            graph_execution_views,
            "port_reference_unusable",
            lambda port, checks=None: False,
        )
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        fed, fed_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Fed Node",
            [(PortDirection.INPUT, "fed_in"), (PortDirection.OUTPUT, "fed_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        _connect(graph_version, ports[PortDirection.OUTPUT], fed_ports["fed_in"])
        chain, apart_value = "chain value", "apart value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"fed_out": chain, "apart_out": apart_value},
        )
        fed_run = _record_run(execution, fed, fed_ports.values(), chain)
        _record_run(execution, apart, apart_ports.values(), apart_value)

        payloads, response = _node_payloads(authenticated_client, execution, fed_run)
        detail = _execution_detail(authenticated_client, graph, execution)

        assert payloads == [None, None]
        assert chain not in response.content.decode()
        assert detail.data["result"]["output_payload"] == {"apart_out": apart_value}
        assert chain not in detail.content.decode()

    def test_hidden_inner_run_hides_what_it_feeds(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
    ):
        """A node whose link may be used, but whose inner run belongs to a
        graph this graph may not use, hides what it feeds: the fed node's
        payloads in node detail and its output key in execution detail."""
        usable = _scope_version(graph, user, "Usable Graph")
        inner = _inner_ports(usable, node_template, "Inner Step")
        runner = _parent_pointing_at(graph_version, usable)
        runner_output = Port.no_workspace_objects.create(
            node=runner,
            key="custom",
            display_name="runner_answer",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
            ref_port=inner[PortDirection.OUTPUT],
        )
        fed, fed_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Fed Node",
            [(PortDirection.INPUT, "fed_in"), (PortDirection.OUTPUT, "fed_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        _connect(graph_version, runner_output, fed_ports["fed_in"])
        value, apart_value = "inner value", "apart value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"fed_out": value, "apart_out": apart_value},
        )
        runner_run = _record_run(execution, runner, [runner_output], value)
        GraphExecution.no_workspace_objects.create(
            graph_version=other_org["draft"],
            parent_node_execution=runner_run,
            status=GraphExecutionStatus.SUCCESS,
        )
        fed_run = _record_run(execution, fed, fed_ports.values(), value)
        _record_run(execution, apart, apart_ports.values(), apart_value)

        payloads, response = _node_payloads(authenticated_client, execution, fed_run)
        detail = _execution_detail(authenticated_client, graph, execution)

        assert payloads == [None, None]
        assert value not in response.content.decode()
        result = detail.data["result"]
        assert result["output_payload"] == {"apart_out": apart_value}
        nodes = {n["name"]: n for n in result["nodes"]}
        assert nodes["Parent Node"]["sub_graph"] is None
        assert value not in detail.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_execution_values_stay_hidden_after_the_edge_is_deleted(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Deleting the edge from the masked node on a draft leaves the run's
        copied values hidden: the payloads of the node it fed and of the next
        node, and the run's output key at the end of that path."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        middle, middle_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Middle Node",
            [(PortDirection.INPUT, "middle_in"), (PortDirection.OUTPUT, "middle_out")],
        )
        last, last_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Last Node",
            [(PortDirection.INPUT, "last_in"), (PortDirection.OUTPUT, "last_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        masked_output = ports[PortDirection.OUTPUT]
        edge = _connect(graph_version, masked_output, middle_ports["middle_in"])
        _connect(graph_version, middle_ports["middle_out"], last_ports["last_in"])
        chain, apart_value = "chain value", "apart value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"last_out": chain, "apart_out": apart_value},
        )
        middle_run = _record_run(execution, middle, middle_ports.values(), chain)
        last_run = _record_run(execution, last, last_ports.values(), chain)
        _record_run(execution, apart, apart_ports.values(), apart_value)
        Edge.no_workspace_objects.filter(pk=edge.pk).update(deleted=True)

        shown = {}
        for name, run in (("Middle Node", middle_run), ("Last Node", last_run)):
            payloads, response = _node_payloads(authenticated_client, execution, run)
            shown[name] = payloads
            assert chain not in response.content.decode()
        detail = _execution_detail(authenticated_client, graph, execution)

        assert shown == {"Middle Node": [None, None], "Last Node": [None, None]}
        assert detail.data["result"]["output_payload"] == {"apart_out": apart_value}
        assert chain not in detail.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_payload_keys_stay_dropped_after_the_masked_node_is_deleted(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Deleting the masked node on a draft after a run does not bring back
        the run's payload keys of its exposed input and output. The keys of a
        node off the masked path stay."""
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.INPUT, "apart_in"), (PortDirection.OUTPUT, "apart_out")],
        )
        own_inputs = {"apart_in": "apart input"}
        own_outputs = {"apart_out": "apart output"}
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            input_payload={"masked_question": "question value", **own_inputs},
            output_payload={"masked_answer": "answer value", **own_outputs},
        )
        apart_in = apart_ports["apart_in"]
        apart_run = _record_run(execution, apart, [apart_in], "apart input")
        ExecutionData.no_workspace_objects.create(
            node_execution=apart_run,
            port=apart_ports["apart_out"],
            payload="apart output",
        )
        deleted = authenticated_client.delete(
            _node_detail_url(graph, graph_version, node.id)
        )

        detail = _execution_detail(authenticated_client, graph, execution)

        assert deleted.status_code == status.HTTP_200_OK
        result = detail.data["result"]
        assert result["input_payload"] == own_inputs
        assert result["output_payload"] == own_outputs
        text = detail.content.decode()
        assert "question value" not in text
        assert "answer value" not in text
        _assert_masked_names_absent(detail, case, other_org)

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_output_key_stays_dropped_after_the_last_node_is_deleted(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Deleting the last node of the masked path on a draft after a run
        keeps its output key dropped and its run's payloads blank. The key of
        a node off that path stays."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        _, middle_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Middle Node",
            [(PortDirection.INPUT, "middle_in"), (PortDirection.OUTPUT, "middle_out")],
        )
        last, last_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Last Node",
            [(PortDirection.INPUT, "last_in"), (PortDirection.OUTPUT, "last_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        masked_output = ports[PortDirection.OUTPUT]
        _connect(graph_version, masked_output, middle_ports["middle_in"])
        _connect(graph_version, middle_ports["middle_out"], last_ports["last_in"])
        chain = "chain value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"last_out": chain, "apart_out": "apart value"},
        )
        last_run = _record_run(execution, last, last_ports.values(), chain)
        _record_run(execution, apart, apart_ports.values(), "apart value")
        deleted = authenticated_client.delete(
            _node_detail_url(graph, graph_version, last.id)
        )

        payloads, response = _node_payloads(authenticated_client, execution, last_run)
        detail = _execution_detail(authenticated_client, graph, execution)

        assert deleted.status_code == status.HTTP_200_OK
        assert payloads == [None, None]
        assert chain not in response.content.decode()
        assert detail.data["result"]["output_payload"] == {"apart_out": "apart value"}
        assert chain not in detail.content.decode()

    @pytest.mark.parametrize("left", ["hidden", "equal"])
    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_output_key_shared_with_a_hidden_graph_output_is_dropped(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
        left,
    ):
        """Two graph outputs share a key and one of them holds a value from
        the masked node. The run keeps one value under that key: the hidden
        one, or one equal to it. Either way the key is dropped; other keys
        stay."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        middle, middle_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Middle Node",
            [(PortDirection.INPUT, "middle_in"), (PortDirection.OUTPUT, "shared")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "shared"), (PortDirection.OUTPUT, "apart_out")],
        )
        masked_output = ports[PortDirection.OUTPUT]
        _connect(graph_version, masked_output, middle_ports["middle_in"])
        hidden_value = "hidden shared"
        apart_shared = hidden_value if left == "equal" else "apart shared"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"shared": hidden_value, "apart_out": "apart value"},
        )
        _record_run(execution, middle, middle_ports.values(), hidden_value)
        shared_port = apart_ports["shared"]
        apart_run = _record_run(execution, apart, [shared_port], apart_shared)
        ExecutionData.no_workspace_objects.create(
            node_execution=apart_run,
            port=apart_ports["apart_out"],
            payload="apart value",
        )

        detail = _execution_detail(authenticated_client, graph, execution)

        assert detail.data["result"]["output_payload"] == {"apart_out": "apart value"}
        assert hidden_value not in detail.content.decode()

    @pytest.mark.parametrize("case", LINK_MASKED_CASES)
    def test_renaming_the_masked_output_brings_no_key_back(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Renaming the masked node's exposed output on a draft after a run
        brings back no payload key holding its value, under the old name or
        the new one. Other keys stay."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        answer = "answer value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"masked_answer": answer, "apart_out": "apart value"},
        )
        masked_output = ports[PortDirection.OUTPUT]
        _record_run(execution, node, [masked_output], answer)
        _record_run(execution, apart, apart_ports.values(), "apart value")
        client = authenticated_client
        _rename_port(client, graph, graph_version, masked_output, "renamed_answer")

        detail = _execution_detail(authenticated_client, graph, execution)

        assert detail.data["result"]["output_payload"] == {"apart_out": "apart value"}
        assert answer not in detail.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_renaming_a_downstream_output_brings_no_key_back(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Renaming the graph's own exposed output fed by the masked node, on
        a draft after a run, brings back no payload key holding the copied
        value. Other keys stay."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        own, own_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Own Node",
            [(PortDirection.INPUT, "own_in"), (PortDirection.OUTPUT, "own_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        masked_output = ports[PortDirection.OUTPUT]
        _connect(graph_version, masked_output, own_ports["own_in"])
        chain = "chain value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"own_out": chain, "apart_out": "apart value"},
        )
        _record_run(execution, node, [masked_output], chain)
        _record_run(execution, own, own_ports.values(), chain)
        _record_run(execution, apart, apart_ports.values(), "apart value")
        own_out = own_ports["own_out"]
        _rename_port(authenticated_client, graph, graph_version, own_out, "renamed")

        detail = _execution_detail(authenticated_client, graph, execution)

        assert detail.data["result"]["output_payload"] == {"apart_out": "apart value"}
        assert chain not in detail.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_edge_added_after_the_run_brings_no_key_back(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Joining the masked node's exposed output to an edge on a draft
        after a run keeps its payload key dropped, even though a shown output
        of the same name now gives that key: the shown output recorded another
        value in the run. Other keys stay."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        _, later_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Later Node",
            [(PortDirection.INPUT, "later_in")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [
                (PortDirection.OUTPUT, "masked_answer"),
                (PortDirection.OUTPUT, "apart_out"),
            ],
        )
        answer = "answer value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"masked_answer": answer, "apart_out": "apart value"},
        )
        masked_output = ports[PortDirection.OUTPUT]
        _record_run(execution, node, [masked_output], answer)
        apart_out = apart_ports["apart_out"]
        apart_run = _record_run(execution, apart, [apart_out], "apart value")
        ExecutionData.no_workspace_objects.create(
            node_execution=apart_run,
            port=apart_ports["masked_answer"],
            payload="apart answer",
        )
        _connect(graph_version, masked_output, later_ports["later_in"])

        detail = _execution_detail(authenticated_client, graph, execution)

        assert detail.data["result"]["output_payload"] == {"apart_out": "apart value"}
        assert answer not in detail.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_run_message_is_blanked_while_a_port_is_hidden(
        self,
        authenticated_client,
        graph,
        graph_version,
        active_graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """A run's message may name a missing required input. A run of a
        version with a hidden port shows no message; a run of a version
        without one keeps it."""
        _masked_node(case, graph_version, other_org, user, node_template)
        _custom_node(
            active_graph_version,
            dynamic_node_template,
            "Own Node",
            [(PortDirection.INPUT, "own_question")],
        )
        missing = "Required input '{}' not provided in input_payload"
        messages = {}
        for version, name in (
            (graph_version, "masked_question"),
            (active_graph_version, "own_question"),
        ):
            execution = GraphExecution.no_workspace_objects.create(
                graph_version=version,
                status=GraphExecutionStatus.FAILED,
                error_message=missing.format(name),
            )
            detail = _execution_detail(authenticated_client, graph, execution)
            messages[name] = detail.data["result"]["error_message"]
            if name == "masked_question":
                assert name not in detail.content.decode()

        assert messages == {
            "masked_question": None,
            "own_question": missing.format("own_question"),
        }

    @pytest.mark.parametrize("case", LINK_MASKED_CASES)
    def test_renaming_the_masked_input_brings_no_key_back(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Renaming the masked node's exposed input on a draft after a run
        brings back no input key holding its value, under the old name or the
        new one. Other keys stay."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.INPUT, "apart_in")],
        )
        question = "question value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            input_payload={"masked_question": question, "apart_in": "apart value"},
        )
        masked_input = ports[PortDirection.INPUT]
        _record_run(execution, node, [masked_input], question)
        _record_run(execution, apart, apart_ports.values(), "apart value")
        client = authenticated_client
        _rename_port(client, graph, graph_version, masked_input, "renamed_question")

        detail = _execution_detail(authenticated_client, graph, execution)

        assert detail.data["result"]["input_payload"] == {"apart_in": "apart value"}
        assert question not in detail.content.decode()

    def test_sub_graph_keeps_only_keys_its_own_run_backs(
        self, authenticated_client, graph, graph_version, user, dynamic_node_template
    ):
        """Inside sub_graph, the inner run of a usable subgraph whose version
        hides nothing keeps the payload keys its own port data backs and drops
        keys no port of that run backs. Its run message stays."""
        usable = _scope_version(graph, user, "Usable Graph")
        own, own_ports = _custom_node(
            usable,
            dynamic_node_template,
            "Own Step",
            [(PortDirection.INPUT, "own_in"), (PortDirection.OUTPUT, "own_out")],
        )
        sub = _parent_pointing_at(graph_version, usable)
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version, status=GraphExecutionStatus.FAILED
        )
        sub_run = _record_run(execution, sub, [], None)
        message = "Own Step failed"
        inner_execution = GraphExecution.no_workspace_objects.create(
            graph_version=usable,
            parent_node_execution=sub_run,
            status=GraphExecutionStatus.FAILED,
            error_message=message,
            input_payload={"own_in": "own value", "stray_in": "stray value"},
            output_payload={"own_out": "own value", "stray_out": "stray value"},
        )
        _record_run(inner_execution, own, own_ports.values(), "own value")

        detail = _execution_detail(authenticated_client, graph, execution)

        nodes = {n["name"]: n for n in detail.data["result"]["nodes"]}
        sub_graph = nodes["Parent Node"]["sub_graph"]
        assert sub_graph is not None
        assert sub_graph["input_payload"] == {"own_in": "own value"}
        assert sub_graph["output_payload"] == {"own_out": "own value"}
        assert sub_graph["error_message"] == message
        assert "stray value" not in detail.content.decode()

    @pytest.mark.parametrize("deleted", [False, True])
    @pytest.mark.parametrize("depth", [1, 2])
    @pytest.mark.parametrize("case", ["stale", "no-link"])
    def test_hidden_port_inside_an_inner_run_hides_what_it_returns(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
        depth,
        deleted,
    ):
        """An inner graph whose own step is fed from a port mirroring the
        other organization, while every link in it may be used, hides what
        its run returned, one or two links in: the subgraph node's mirroring
        output, what it feeds, the run's output key and the node and run
        messages, in node detail and execution detail. The subgraph node gets
        no sub_graph. This holds when the inner runs are deleted after the
        run."""
        innermost = _scope_version(graph, user, "Usable Graph")
        masked, masked_ports = _masked_node(
            case, innermost, other_org, user, node_template
        )
        own, own_ports = _custom_node(
            innermost,
            dynamic_node_template,
            "Own Step",
            [(PortDirection.INPUT, "own_in"), (PortDirection.OUTPUT, "own_out")],
        )
        masked_output = masked_ports[PortDirection.OUTPUT]
        _connect(innermost, masked_output, own_ports["own_in"])
        linked, mirrored = innermost, own_ports["own_out"]
        if depth == 2:
            linked = _scope_version(graph, user, "Outer Graph")
            middle_link = _parent_pointing_at(linked, innermost)
            mirrored = Port.no_workspace_objects.create(
                node=middle_link,
                key="custom",
                display_name="middle_answer",
                direction=PortDirection.OUTPUT,
                data_schema={"type": "string"},
                ref_port=own_ports["own_out"],
            )
        sub = _parent_pointing_at(graph_version, linked)
        sub_output = Port.no_workspace_objects.create(
            node=sub,
            key="custom",
            display_name="sub_answer",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
            ref_port=mirrored,
        )
        fed, fed_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Fed Node",
            [(PortDirection.INPUT, "fed_in"), (PortDirection.OUTPUT, "fed_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        _connect(graph_version, sub_output, fed_ports["fed_in"])
        value = "returned value"
        message = "Required input 'masked_question' not provided in input_payload"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.FAILED,
            error_message=message,
            output_payload={"fed_out": value, "apart_out": "apart value"},
        )
        sub_run = NodeExecution.no_workspace_objects.create(
            graph_execution=execution,
            node=sub,
            status=NodeExecutionStatus.FAILED,
            error_message=message,
        )
        ExecutionData.no_workspace_objects.create(
            node_execution=sub_run, port=sub_output, payload=value
        )
        inner_execution = GraphExecution.no_workspace_objects.create(
            graph_version=linked,
            parent_node_execution=sub_run,
            status=GraphExecutionStatus.FAILED,
            error_message=message,
            output_payload={mirrored.display_name: value},
        )
        if depth == 2:
            middle_run = _record_run(inner_execution, middle_link, [mirrored], value)
            inner_execution = GraphExecution.no_workspace_objects.create(
                graph_version=innermost,
                parent_node_execution=middle_run,
                status=GraphExecutionStatus.FAILED,
                error_message=message,
            )
        _record_run(inner_execution, masked, [masked_output], value)
        _record_run(inner_execution, own, own_ports.values(), value)
        fed_run = _record_run(execution, fed, fed_ports.values(), value)
        _record_run(execution, apart, apart_ports.values(), "apart value")
        if deleted:
            # The inner runs, and the node runs inside them, are deleted.
            inner = GraphExecution.no_workspace_objects.filter(
                graph_version_id__in=[linked.id, innermost.id]
            )
            inner_runs = NodeExecution.no_workspace_objects.filter(
                graph_execution__in=inner
            )
            inner_runs.update(deleted=True)
            inner.update(deleted=True)

        shown = {}
        messages = {}
        for name, run in (("Parent Node", sub_run), ("Fed Node", fed_run)):
            payloads, response = _node_payloads(authenticated_client, execution, run)
            shown[name] = payloads
            messages[name] = response.data["result"]["error_message"]
            assert value not in response.content.decode()
            assert "masked_question" not in response.content.decode()
        detail = _execution_detail(authenticated_client, graph, execution)

        assert shown == {"Parent Node": [None], "Fed Node": [None, None]}
        assert messages == {"Parent Node": None, "Fed Node": None}
        result = detail.data["result"]
        assert result["output_payload"] == {"apart_out": "apart value"}
        assert result["error_message"] is None
        nodes = {n["name"]: n for n in result["nodes"]}
        assert nodes["Parent Node"]["sub_graph"] is None
        assert nodes["Parent Node"]["node_execution"]["error_message"] is None
        text = detail.content.decode()
        for hidden_text in (value, "masked_question"):
            assert hidden_text not in text

    def test_deleted_inner_run_of_a_usable_subgraph_is_not_shown(
        self, authenticated_client, graph, graph_version, user, dynamic_node_template
    ):
        """Inner runs are read with deleted ones to judge what a run used. A
        deleted inner run of a subgraph whose version hides nothing still
        gets no sub_graph, and the subgraph node's own values still show."""
        usable = _scope_version(graph, user, "Usable Graph")
        own, own_ports = _custom_node(
            usable,
            dynamic_node_template,
            "Own Step",
            [(PortDirection.OUTPUT, "own_out")],
        )
        sub = _parent_pointing_at(graph_version, usable)
        sub_output = Port.no_workspace_objects.create(
            node=sub,
            key="custom",
            display_name="sub_answer",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
            ref_port=own_ports["own_out"],
        )
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version, status=GraphExecutionStatus.SUCCESS
        )
        sub_run = _record_run(execution, sub, [sub_output], "own value")
        inner_execution = GraphExecution.no_workspace_objects.create(
            graph_version=usable,
            parent_node_execution=sub_run,
            status=GraphExecutionStatus.SUCCESS,
        )
        _record_run(inner_execution, own, own_ports.values(), "own value")
        inner = GraphExecution.no_workspace_objects.filter(pk=inner_execution.pk)
        inner.update(deleted=True)

        payloads, _ = _node_payloads(authenticated_client, execution, sub_run)
        detail = _execution_detail(authenticated_client, graph, execution)

        assert payloads == ["own value"]
        nodes = {n["name"]: n for n in detail.data["result"]["nodes"]}
        assert nodes["Parent Node"]["sub_graph"] is None

    @pytest.mark.parametrize("with_live_replacement", [False, True])
    def test_deleted_top_level_execution_still_redacts_copied_values(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        with_live_replacement,
    ):
        """Soft-deleting a top-level NodeExecution never un-redacts copied outputs
        or downstream node payloads, whether or not a live replacement execution
        exists for the same node."""
        usable = _scope_version(graph, user, "Usable Wrapper")
        unusable_graph = other_org["draft"]
        masked, masked_ports = _custom_node(
            unusable_graph,
            dynamic_node_template,
            "Restricted Step",
            [(PortDirection.OUTPUT, "secret_out")],
        )
        sub = _parent_pointing_at(graph_version, usable)
        sub_output = Port.no_workspace_objects.create(
            node=sub,
            key="custom",
            display_name="sub_answer",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )
        fed, fed_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Fed Node",
            [(PortDirection.INPUT, "fed_in"), (PortDirection.OUTPUT, "fed_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        _connect(graph_version, sub_output, fed_ports["fed_in"])

        secret = "secret-from-deleted-top-level"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"fed_out": secret, "apart_out": "apart value"},
        )
        deleted_sub_run = _record_run(execution, sub, [sub_output], secret)
        inner_restricted = GraphExecution.no_workspace_objects.create(
            graph_version=unusable_graph,
            parent_node_execution=deleted_sub_run,
            status=GraphExecutionStatus.SUCCESS,
        )
        _record_run(inner_restricted, masked, masked_ports.values(), secret)
        NodeExecution.no_workspace_objects.filter(pk=deleted_sub_run.pk).update(
            deleted=True
        )

        live_sub_run = None
        if with_live_replacement:
            live_sub_run = _record_run(execution, sub, [sub_output], "benign retry")
            inner_usable = GraphExecution.no_workspace_objects.create(
                graph_version=usable,
                parent_node_execution=live_sub_run,
                status=GraphExecutionStatus.SUCCESS,
            )
            own_step, own_ports = _custom_node(
                usable,
                dynamic_node_template,
                "Own Step",
                [(PortDirection.OUTPUT, "own_out")],
            )
            _record_run(inner_usable, own_step, own_ports.values(), "benign retry")

        fed_run = _record_run(execution, fed, fed_ports.values(), secret)
        _record_run(execution, apart, apart_ports.values(), "apart value")

        fed_payloads, fed_resp = _node_payloads(
            authenticated_client, execution, fed_run
        )
        assert fed_payloads == [None, None]
        assert secret not in fed_resp.content.decode()

        detail = _execution_detail(authenticated_client, graph, execution)
        result = detail.data["result"]
        assert result["output_payload"] == {"apart_out": "apart value"}
        assert secret not in detail.content.decode()
        nodes = {n["name"]: n for n in result["nodes"]}
        assert nodes["Parent Node"]["sub_graph"] is None
        if with_live_replacement:
            assert nodes["Parent Node"]["node_execution"] is not None
            assert (
                nodes["Parent Node"]["node_execution"]["status"]
                == NodeExecutionStatus.PENDING
            )
        else:
            assert nodes["Parent Node"]["node_execution"] is None

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_runs_near_hidden_values_show_as_never_started(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """The masked node's run, and the run of a node that failed on a
        value it fed, show as never started in node detail and in execution
        detail: pending, with no timings and no message. An own node's run
        shows as it was."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        fed, fed_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Fed Node",
            [(PortDirection.INPUT, "fed_in")],
        )
        own, _ = _custom_node(
            graph_version,
            dynamic_node_template,
            "Own Node",
            [(PortDirection.INPUT, "own_in")],
        )
        _connect(graph_version, ports[PortDirection.OUTPUT], fed_ports["fed_in"])
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version, status=GraphExecutionStatus.FAILED
        )
        finished = timezone.now()
        started = finished - timedelta(seconds=5)
        runs = {}
        for run_node, run_status in (
            (node, NodeExecutionStatus.SUCCESS),
            (fed, NodeExecutionStatus.FAILED),
            (own, NodeExecutionStatus.FAILED),
        ):
            runs[run_node.name] = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=run_node,
                status=run_status,
                started_at=started,
                completed_at=finished,
                error_message=f"{run_node.name} stopped",
            )

        shown = {}
        for name, run in runs.items():
            url = reverse(
                "graph-node-execution-detail",
                kwargs={"execution_id": execution.id, "node_execution_id": run.id},
            )
            response = authenticated_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            shown[name] = response.data["result"]
        detail = _execution_detail(authenticated_client, graph, execution)
        nodes = detail.data["result"]["nodes"]
        briefs = {n["name"]: n["node_execution"] for n in nodes}

        never_started = {
            "status": NodeExecutionStatus.PENDING,
            "started_at": None,
            "completed_at": None,
            "error_message": None,
        }
        for name in ("Masked Node", "Fed Node"):
            assert {key: shown[name][key] for key in never_started} == never_started
            assert shown[name]["duration_seconds"] is None
            assert {key: briefs[name][key] for key in never_started} == never_started
        own_shown, own_brief = shown["Own Node"], briefs["Own Node"]
        assert own_shown["status"] == NodeExecutionStatus.FAILED
        assert own_shown["started_at"] is not None
        assert own_shown["completed_at"] is not None
        assert own_shown["duration_seconds"] == pytest.approx(5.0, abs=0.1)
        assert own_shown["error_message"] == "Own Node stopped"
        assert own_brief["status"] == NodeExecutionStatus.FAILED
        assert own_brief["started_at"] is not None
        assert own_brief["completed_at"] is not None
        assert own_brief["error_message"] == "Own Node stopped"

    @pytest.mark.parametrize("depth", [1, 2])
    def test_hidden_link_inside_an_inner_run_hides_what_it_returns(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        depth,
    ):
        """A subgraph node whose inner run used a graph this graph may not
        use, at any depth, hides what that run returned: its outputs, what
        they feed and the run's output key, in node detail and execution
        detail. This holds after the node linking that graph is deleted,
        which leaves the subgraph node's own link usable."""
        usable = _scope_version(graph, user, "Usable Graph")
        inner = _inner_ports(usable, node_template, "Inner Step")
        holder = usable
        if depth == 2:
            holder = _scope_version(graph, user, "Deeper Graph")
            middle_link = _parent_pointing_at(usable, holder)
        hidden_link = _parent_pointing_at(holder, other_org["draft"])
        sub = _parent_pointing_at(graph_version, usable)
        sub_output = Port.no_workspace_objects.create(
            node=sub,
            key="custom",
            display_name="sub_answer",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
            ref_port=inner[PortDirection.OUTPUT],
        )
        fed, fed_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Fed Node",
            [(PortDirection.INPUT, "fed_in"), (PortDirection.OUTPUT, "fed_out")],
        )
        apart, apart_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Apart Node",
            [(PortDirection.OUTPUT, "apart_out")],
        )
        _connect(graph_version, sub_output, fed_ports["fed_in"])
        value = "returned value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            output_payload={"fed_out": value, "apart_out": "apart value"},
        )
        sub_run = _record_run(execution, sub, [sub_output], value)
        inner_execution = GraphExecution.no_workspace_objects.create(
            graph_version=usable,
            parent_node_execution=sub_run,
            status=GraphExecutionStatus.SUCCESS,
        )
        if depth == 2:
            middle_run = _record_run(inner_execution, middle_link, [], None)
            GraphExecution.no_workspace_objects.create(
                graph_version=holder,
                parent_node_execution=middle_run,
                status=GraphExecutionStatus.SUCCESS,
            )
        fed_run = _record_run(execution, fed, fed_ports.values(), value)
        _record_run(execution, apart, apart_ports.values(), "apart value")
        Node.no_workspace_objects.filter(pk=hidden_link.pk).update(deleted=True)

        shown = {}
        for name, run in (("Parent Node", sub_run), ("Fed Node", fed_run)):
            payloads, response = _node_payloads(authenticated_client, execution, run)
            shown[name] = payloads
            assert value not in response.content.decode()
        detail = _execution_detail(authenticated_client, graph, execution)

        assert shown == {"Parent Node": [None], "Fed Node": [None, None]}
        result = detail.data["result"]
        assert result["output_payload"] == {"apart_out": "apart value"}
        nodes = {n["name"]: n for n in result["nodes"]}
        assert nodes["Parent Node"]["sub_graph"] is None
        assert value not in detail.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_node_detail_blanks_validity_and_status(
        self,
        authenticated_client,
        graph_version,
        user,
        node_template,
        dynamic_node_template,
        other_org,
        case,
    ):
        """Node detail shows a hidden entry as valid with no errors, whatever
        its data was, and a hidden node's run as pending, whatever it was. An
        own node shows both as they are."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        own, own_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Own Node",
            [(PortDirection.OUTPUT, "own_out")],
        )
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version, status=GraphExecutionStatus.FAILED
        )
        results = {}
        for run_node, port in (
            (node, ports[PortDirection.OUTPUT]),
            (own, own_ports["own_out"]),
        ):
            run = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=run_node,
                status=NodeExecutionStatus.FAILED,
            )
            # An integer fails the string schema, so the entry is not valid.
            ExecutionData.no_workspace_objects.create(
                node_execution=run, port=port, payload=123
            )
            url = reverse(
                "graph-node-execution-detail",
                kwargs={"execution_id": execution.id, "node_execution_id": run.id},
            )
            response = authenticated_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            results[run_node.name] = response.data["result"]

        [masked_entry] = results["Masked Node"]["outputs"]
        assert masked_entry["is_valid"] is True
        assert masked_entry["validation_errors"] is None
        if case in LINK_MASKED_CASES:
            assert results["Masked Node"]["status"] == NodeExecutionStatus.PENDING
        [own_entry] = results["Own Node"]["outputs"]
        assert own_entry["is_valid"] is False
        assert own_entry["validation_errors"] is not None
        assert results["Own Node"]["status"] == NodeExecutionStatus.FAILED

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_subgraph_fed_a_hidden_value_shows_no_inner_run(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        """A usable subgraph node fed by the masked node gets no sub_graph in
        execution detail, since its inner run holds the copied value, and its
        own payloads are blank in node detail."""
        node, ports = _masked_node(case, graph_version, other_org, user, node_template)
        usable = _scope_version(graph, user, "Usable Graph")
        inner = _inner_ports(usable, node_template, "Inner Step")
        sub = _parent_pointing_at(graph_version, usable)
        sub_ports = {
            direction: Port.no_workspace_objects.create(
                node=sub,
                key="custom",
                display_name=f"sub_{direction}",
                direction=direction,
                data_schema={"type": "string"},
                ref_port=inner[direction],
            )
            for direction in (PortDirection.INPUT, PortDirection.OUTPUT)
        }
        masked_output = ports[PortDirection.OUTPUT]
        _connect(graph_version, masked_output, sub_ports[PortDirection.INPUT])
        chain = "chain value"
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version, status=GraphExecutionStatus.SUCCESS
        )
        sub_run = _record_run(execution, sub, sub_ports.values(), chain)
        inner_execution = GraphExecution.no_workspace_objects.create(
            graph_version=usable,
            parent_node_execution=sub_run,
            status=GraphExecutionStatus.SUCCESS,
            input_payload={"input1": chain},
            output_payload={"output1": chain},
        )
        inner_node = inner[PortDirection.INPUT].node
        _record_run(inner_execution, inner_node, inner.values(), chain)

        payloads, response = _node_payloads(authenticated_client, execution, sub_run)
        detail = _execution_detail(authenticated_client, graph, execution)

        assert payloads == [None, None]
        assert chain not in response.content.decode()
        nodes = {n["name"]: n for n in detail.data["result"]["nodes"]}
        assert nodes["Parent Node"]["sub_graph"] is None
        assert chain not in detail.content.decode()

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_version_list_global_variables(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node,
        other_org,
        case,
    ):
        _masked_node(case, graph_version, other_org, user, node_template)
        _own_input(dynamic_node)

        response = authenticated_client.get(_versions_url(graph))

        assert response.status_code == status.HTTP_200_OK
        [version] = response.data["result"]["versions"]
        assert version["global_variables"] == ["own_input"]

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_dataset_detail(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node,
        dataset,
        graph_dataset,
        other_org,
        case,
    ):
        _masked_node(case, graph_version, other_org, user, node_template)
        _own_input(dynamic_node)
        row = Row.no_workspace_objects.create(dataset=dataset, order=1)
        for name in ("own_input", "masked_question"):
            column = Column.no_workspace_objects.create(
                name=name, data_type="text", dataset=dataset, source="run_prompt"
            )
            Cell.no_workspace_objects.create(
                dataset=dataset, column=column, row=row, value=f"{name} value"
            )

        response = authenticated_client.get(
            reverse("graph-dataset-detail", kwargs={"graph_id": graph.id})
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert [c["name"] for c in result["columns"]] == ["own_input"]
        assert "masked_question" not in response.content.decode()


@pytest.mark.unit
class TestRunPayloadKeysFollowPortData:
    """Execution detail keeps a key of the run's payloads only with the port
    data this run recorded under it."""

    def test_keys_need_the_value_their_port_recorded(
        self, authenticated_client, graph, graph_version, dynamic_node_template
    ):
        """A key is kept when a live exposed port carrying it recorded the same
        value in this run. A key with no such port, with a port that recorded
        nothing, or with a port that recorded another value is dropped."""
        own, own_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Own Node",
            [(PortDirection.INPUT, "own_in"), (PortDirection.OUTPUT, "own_out")],
        )
        _custom_node(
            graph_version,
            dynamic_node_template,
            "Quiet Node",
            [(PortDirection.INPUT, "quiet_in"), (PortDirection.OUTPUT, "quiet_out")],
        )
        changed, changed_ports = _custom_node(
            graph_version,
            dynamic_node_template,
            "Changed Node",
            [(PortDirection.OUTPUT, "changed_out")],
        )
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=graph_version,
            status=GraphExecutionStatus.SUCCESS,
            input_payload={
                "own_in": "own input",
                "quiet_in": "quiet input",
                "stray_in": "stray input",
            },
            output_payload={
                "own_out": "own output",
                "quiet_out": "quiet output",
                "changed_out": "new value",
                "stray_out": "stray output",
            },
        )
        own_run = _record_run(execution, own, [own_ports["own_in"]], "own input")
        ExecutionData.no_workspace_objects.create(
            node_execution=own_run,
            port=own_ports["own_out"],
            payload="own output",
        )
        _record_run(execution, changed, changed_ports.values(), "old value")

        detail = _execution_detail(authenticated_client, graph, execution)

        result = detail.data["result"]
        assert result["input_payload"] == {"own_in": "own input"}
        assert result["output_payload"] == {"own_out": "own output"}


# =====================================================================
# Changing the link of a node whose link may not be used
# =====================================================================


@pytest.mark.unit
class TestLinkChangeWhileMasked:
    """While a node's link may not be used, PATCH may not change or remove
    the link, answering like a missing version. The node may be deleted."""

    @pytest.mark.parametrize("change", ["unlink", "relink"])
    @pytest.mark.parametrize("case", LINK_MASKED_CASES)
    def test_link_change_is_refused(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        active_referenced_graph_version,
        other_org,
        case,
        change,
    ):
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        linked_before = node.ref_graph_version_id
        new_link = None
        if change == "relink":
            new_link = str(active_referenced_graph_version.id)
        own = Node(graph_version=graph_version, type=NodeType.SUBGRAPH, name="Own")
        own.save(skip_validation=True)

        response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, node.id),
            {"ref_graph_version_id": new_link},
            format="json",
        )
        missing_response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, own.id),
            {"ref_graph_version_id": str(uuid.uuid4())},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        _assert_same_answer(response, missing_response)
        node.refresh_from_db()
        assert node.ref_graph_version_id == linked_before
        _assert_masked_names_absent(response, case, other_org)

    def test_repeating_the_current_link_with_a_rename_goes_through(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
    ):
        """A PATCH that repeats the node's current link and renames the node
        is saved, and the response still masks the link and its ports."""
        case = "nested"
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        linked_id = node.ref_graph_version_id

        response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, node.id),
            {"ref_graph_version_id": str(linked_id), "name": "Renamed Node"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["name"] == "Renamed Node"
        assert result["ref_graph_version_id"] is None
        assert result["ref_graph_name"] is None
        assert {p["display_name"] for p in result["ports"]} == {""}
        node.refresh_from_db()
        assert node.name == "Renamed Node"
        assert node.ref_graph_version_id == linked_id
        _assert_masked_names_absent(response, case, other_org)

    @pytest.mark.parametrize("case", ["direct", "deleted"])
    def test_repeating_the_current_link_reads_like_missing(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        """With a direct link or a deleted linked version, a PATCH repeating
        the node's current link answers like a missing version, saves
        nothing and names neither the linked graph nor the version."""
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        linked_id = node.ref_graph_version_id
        own = Node(graph_version=graph_version, type=NodeType.SUBGRAPH, name="Own")
        own.save(skip_validation=True)

        response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, node.id),
            {"ref_graph_version_id": str(linked_id), "name": "Renamed Node"},
            format="json",
        )
        missing_response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, own.id),
            {"ref_graph_version_id": str(uuid.uuid4())},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Version not found." in response.content.decode()
        _assert_same_answer(response, missing_response)
        assert str(linked_id) not in response.content.decode()
        node.refresh_from_db()
        assert node.name == "Masked Node"
        assert node.ref_graph_version_id == linked_id
        _assert_masked_names_absent(response, case, other_org)

    @pytest.mark.parametrize("case", ["direct", "deleted"])
    def test_rename_only_is_refused(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        """With a direct link or a deleted linked version, a PATCH that only
        renames the node is refused, saves nothing and names neither the
        linked graph nor the version."""
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        linked_id = node.ref_graph_version_id

        response = authenticated_client.patch(
            _node_detail_url(graph, graph_version, node.id),
            {"name": "Renamed Node"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert str(linked_id) not in response.content.decode()
        node.refresh_from_db()
        assert node.name == "Masked Node"
        assert node.ref_graph_version_id == linked_id
        _assert_masked_names_absent(response, case, other_org)

    @pytest.mark.parametrize("case", LINK_MASKED_CASES)
    def test_masked_node_can_still_be_deleted(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        other_org,
        case,
    ):
        node, _ = _masked_node(case, graph_version, other_org, user, node_template)
        url = _node_detail_url(graph, graph_version, node.id)

        refused = authenticated_client.patch(
            url, {"ref_graph_version_id": None}, format="json"
        )
        deleted = authenticated_client.delete(url)

        assert refused.status_code == status.HTTP_404_NOT_FOUND
        assert deleted.status_code == status.HTTP_200_OK
        assert not Node.no_workspace_objects.filter(pk=node.pk).exists()


# =====================================================================
# Answers naming exposed ports
# =====================================================================


@pytest.mark.unit
class TestSharedExposedNameAnswer:
    """Two exposed outputs sharing a display name are refused without naming
    a port or node when either mirrors a graph the graph may not use."""

    @pytest.mark.parametrize("case", MASKED_CASES)
    def test_commit_message_patch(
        self,
        authenticated_client,
        graph,
        graph_version,
        user,
        node_template,
        dynamic_node,
        dynamic_node_template,
        other_org,
        case,
    ):
        _masked_node(case, graph_version, other_org, user, node_template)
        Port.no_workspace_objects.create(
            node=dynamic_node,
            key="custom",
            display_name="masked_answer",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )
        usable_version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=5, status=GraphVersionStatus.DRAFT
        )
        for name in ("Usable A", "Usable B"):
            usable = Node.no_workspace_objects.create(
                graph_version=usable_version,
                node_template=dynamic_node_template,
                type=NodeType.ATOMIC,
                name=name,
                config={},
            )
            Port.no_workspace_objects.create(
                node=usable,
                key="custom",
                display_name="shared_answer",
                direction=PortDirection.OUTPUT,
                data_schema={"type": "string"},
            )

        body = {"commit_message": "note"}
        response = authenticated_client.patch(
            _version_detail_url(graph, graph_version), body, format="json"
        )
        usable_response = authenticated_client.patch(
            _version_detail_url(graph, usable_version), body, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        text = response.content.decode()
        assert "Two exposed output ports share a display name" in text
        for name in ("Masked Node", "Dynamic Node"):
            assert name not in text
        _assert_masked_names_absent(response, case, other_org)
        assert usable_response.status_code == status.HTTP_400_BAD_REQUEST
        usable_text = usable_response.content.decode()
        assert "shared_answer" in usable_text
        assert "Usable A" in usable_text
        assert "Usable B" in usable_text


# =====================================================================
# Ports copied from a linked version
# =====================================================================


@pytest.fixture(params=["nested", "stale"])
def hidden_link_version(
    request, graph, user, active_referenced_graph_version, node_template, other_org
):
    """A usable version holding its own exposed input and output, and a
    subgraph node with an exposed input and output mirrored from the other
    organization. With "nested" that node links there; with "stale" it links
    a usable version while its ports still point there."""
    version = active_referenced_graph_version
    own_step = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=node_template,
        type=NodeType.ATOMIC,
        name="Own Step",
        config={},
    )
    for direction, name in (
        (PortDirection.INPUT, "own_question"),
        (PortDirection.OUTPUT, "own_answer"),
    ):
        Port.no_workspace_objects.create(
            node=own_step,
            key=f"{direction}1",
            display_name=name,
            direction=direction,
            data_schema={"type": "string"},
        )
    if request.param == "nested":
        parent = _parent_pointing_at(version, other_org["draft"])
        sources = {PortDirection.INPUT: None, PortDirection.OUTPUT: other_org["port"]}
    else:
        usable = _scope_version(graph, user, "Usable Graph")
        parent = _parent_pointing_at(version, usable)
        sources = _inner_ports(other_org["draft"], node_template, "Other Step")
    ports = {}
    for direction, name in (
        (PortDirection.INPUT, "hidden_question"),
        (PortDirection.OUTPUT, "hidden_answer"),
    ):
        port = Port(
            node=parent,
            key="custom",
            display_name=name,
            direction=direction,
            data_schema={"type": "string"},
            ref_port=sources[direction],
        )
        port.save(skip_validation=True)
        ports[direction] = port
    return {"version": version, "hidden": ports[PortDirection.OUTPUT]}


def _subgraph_node_body(ref_version, ports=None):
    body = {
        "id": str(uuid.uuid4()),
        "type": NodeType.SUBGRAPH,
        "name": "Linked Copy",
        "ref_graph_version_id": str(ref_version.id),
    }
    if ports is not None:
        body["ports"] = ports
    return body


@pytest.mark.unit
class TestPortsCopiedFromLinkedVersion:
    """A new subgraph node copies or accepts only ports its linked version
    may describe. Each test runs for a nested link and for ports left from
    an earlier link inside the linked version."""

    def test_copied_ports_leave_out_mirrored_ports(
        self, authenticated_client, graph, graph_version, hidden_link_version
    ):
        body = _subgraph_node_body(hidden_link_version["version"])

        response = authenticated_client.post(
            _node_create_url(graph, graph_version), body, format="json"
        )

        assert response.status_code == status.HTTP_201_CREATED
        names = set(
            Port.no_workspace_objects.filter(node_id=body["id"]).values_list(
                "display_name", flat=True
            )
        )
        assert names == {"own_question", "own_answer"}

    def test_sent_port_mirroring_an_unusable_graph_reads_like_missing(
        self, authenticated_client, graph, graph_version, hidden_link_version
    ):
        hidden_id = hidden_link_version["hidden"].id
        missing_id = uuid.uuid4()
        version = hidden_link_version["version"]

        response = authenticated_client.post(
            _node_create_url(graph, graph_version),
            _subgraph_node_body(version, ports=[_fe_port(hidden_id)]),
            format="json",
        )
        missing_response = authenticated_client.post(
            _node_create_url(graph, graph_version),
            _subgraph_node_body(version, ports=[_fe_port(missing_id)]),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_same_answer(
            response, missing_response, swap=(str(hidden_id), str(missing_id))
        )
        created = Port.all_objects.filter(node__graph_version=graph_version)
        assert not created.exists()


# =====================================================================
# Dataset cell update after the masked port changes
# =====================================================================


@pytest.mark.unit
class TestCellUpdateColumnName:
    """A cell update names its column only while a usable exposed port of the
    graph carries that name. Each test runs for a direct link, a nested link
    and a deleted linked version."""

    @pytest.fixture(params=LINK_MASKED_CASES)
    def masked_column_cells(
        self,
        request,
        graph_version,
        user,
        node_template,
        dynamic_node,
        dataset,
        other_org,
    ):
        node, ports = _masked_node(
            request.param, graph_version, other_org, user, node_template
        )
        _own_input(dynamic_node)
        row = Row.no_workspace_objects.create(dataset=dataset, order=1)
        cells = {}
        for name in ("own_input", "masked_question"):
            column = Column.no_workspace_objects.create(
                name=name, data_type="text", dataset=dataset, source="run_prompt"
            )
            cells[name] = Cell.no_workspace_objects.create(
                dataset=dataset, column=column, row=row, value=None
            )
        return {"node": node, "port": ports[PortDirection.INPUT], "cells": cells}

    def _column_names(self, client, graph, cells):
        names = {}
        for name, cell in cells.items():
            url = reverse(
                "graph-dataset-cell-update",
                kwargs={"graph_id": graph.id, "cell_id": cell.id},
            )
            response = client.put(url, data={"value": "updated"}, format="json")
            assert response.status_code == status.HTTP_200_OK
            names[name] = response.data["result"]["column_name"]
        return names

    def test_after_the_masked_port_is_renamed(
        self,
        authenticated_client,
        graph,
        graph_version,
        graph_dataset,
        masked_column_cells,
    ):
        url = reverse(
            "graph-version-port-update",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "port_id": masked_column_cells["port"].id,
            },
        )
        renamed = authenticated_client.patch(
            url, {"display_name": "renamed_question"}, format="json"
        )
        assert renamed.status_code == status.HTTP_200_OK

        names = self._column_names(
            authenticated_client, graph, masked_column_cells["cells"]
        )

        assert names == {"own_input": "own_input", "masked_question": None}

    def test_after_the_masked_node_is_deleted(
        self,
        authenticated_client,
        graph,
        graph_version,
        graph_dataset,
        masked_column_cells,
    ):
        node = masked_column_cells["node"]
        deleted = authenticated_client.delete(
            _node_detail_url(graph, graph_version, node.id)
        )
        assert deleted.status_code == status.HTTP_200_OK

        names = self._column_names(
            authenticated_client, graph, masked_column_cells["cells"]
        )

        assert names == {"own_input": "own_input", "masked_question": None}
