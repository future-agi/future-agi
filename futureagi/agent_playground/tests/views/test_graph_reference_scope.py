"""Graph, port and node references in request bodies resolve within scope.

A ``ref_graph_version_id``, a ``ports[].ref_port_id`` or a node-connection node
id that belongs to another organization or workspace answers exactly like a
random id. System templates and the caller's own graphs still resolve.
"""

import uuid

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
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
from agent_playground.services.node_crud import _replace_output_ports
from agent_playground.utils.version_content import create_node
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
        assert f"Referenced port '{ref_port.id}' not found" in response.content.decode()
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


# =====================================================================
# version_content.create_node: scope of the owner graph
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
        """Called directly, create_node resolves versions in the owner graph's
        organization and workspace and system templates; a version of another
        organization answers like a random id."""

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
            create_node(graph_version, _subgraph(other_ref), skip_validation=True)
        with pytest.raises(ValidationError, match="not found") as missing_error:
            create_node(graph_version, _subgraph(missing_ref), skip_validation=True)

        assert other_error.value.messages == [
            message.replace(str(missing_ref), str(other_ref))
            for message in missing_error.value.messages
        ]
        assert not Node.all_objects.filter(ref_graph_version_id=other_ref).exists()

        own = create_node(
            graph_version,
            _subgraph(active_referenced_graph_version.id, name="Own Subgraph"),
            skip_validation=True,
        )
        template = create_node(
            graph_version,
            _subgraph(active_template_graph_version.id, name="Template Subgraph"),
            skip_validation=True,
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
# Routes: nested, deleted, earlier-link and no-link ports
# =====================================================================

# How the masked node's ports come to mirror a graph its graph may not use.
MASKED_CASES = ["nested", "deleted", "stale", "no-link"]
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


@pytest.mark.unit
class TestMaskedPortsAcrossRoutes:
    """Every route that describes ports blanks the ports of a nested link, a
    deleted linked version, an earlier link and a node without a link."""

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

    @pytest.mark.parametrize("case", ["nested", "deleted"])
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

    @pytest.mark.parametrize("case", ["direct", *MASKED_CASES])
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


@pytest.fixture
def nested_link_version(active_referenced_graph_version, node_template, other_org):
    """A usable version holding its own exposed input and output, and a link
    to the other organization with an exposed input and output mirrored from
    there."""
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
    parent = _parent_pointing_at(version, other_org["draft"])
    Port.no_workspace_objects.create(
        node=parent,
        key="custom",
        display_name="hidden_question",
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    )
    hidden_port = Port.no_workspace_objects.create(
        node=parent,
        key="custom",
        display_name="hidden_answer",
        direction=PortDirection.OUTPUT,
        data_schema={"type": "string"},
        ref_port=other_org["port"],
    )
    return {"version": version, "hidden": hidden_port}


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
    may describe."""

    def test_copied_ports_leave_out_mirrored_ports(
        self, authenticated_client, graph, graph_version, nested_link_version
    ):
        body = _subgraph_node_body(nested_link_version["version"])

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
        self, authenticated_client, graph, graph_version, nested_link_version
    ):
        hidden_id = nested_link_version["hidden"].id
        missing_id = uuid.uuid4()
        version = nested_link_version["version"]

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
    graph carries that name."""

    @pytest.fixture
    def masked_column_cells(
        self, graph_version, user, node_template, dynamic_node, dataset, other_org
    ):
        node, ports = _masked_node(
            "direct", graph_version, other_org, user, node_template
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
