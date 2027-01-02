"""
Tests for validate_version_for_activation() holistic validation.
"""

from itertools import pairwise
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.port import Port
from agent_playground.services import dataset_bridge
from agent_playground.utils import graph_validation
from agent_playground.utils.graph_validation import (
    MAX_REFERENCE_DEPTH,
    nested_references_allowed,
    validate_version_for_activation,
)


def _create_node_no_validation(**kwargs):
    """Create a Node bypassing clean() validation."""
    node = Node(**kwargs)
    node.save(skip_validation=True)
    return node


def _active_version(name, organization=None, workspace=None, user=None):
    """An active version of a new graph; a template when no organization."""
    new_graph = Graph.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=name,
        is_template=organization is None,
        created_by=user,
    )
    return GraphVersion.no_workspace_objects.create(
        graph=new_graph,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
        tags=[],
    )


def _link(version, ref_version, name, store_reference):
    """A subgraph node on ``version`` whose stored link is ``ref_version``."""
    node = _create_node_no_validation(
        graph_version=version,
        type=NodeType.SUBGRAPH,
        name=name,
        config={},
        position={"x": 0, "y": 0},
    )
    return store_reference(node, ref_version)


def _create_port_no_validation(**kwargs):
    """Create a Port bypassing clean() validation."""
    port = Port(**kwargs)
    port.save(skip_validation=True)
    return port


@pytest.mark.unit
class TestValidateVersionForActivation:
    """Tests for the holistic activation validation function."""

    def test_valid_version_passes(
        self, db, graph_version, node, input_port, output_port
    ):
        """A version with valid nodes and ports passes without errors."""
        validate_version_for_activation(graph_version)

    def test_empty_version_is_refused(self, db, graph_version):
        """A version with no nodes has nothing to run."""
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        assert exc_info.value.messages == ["Graph must contain at least one node"]

    def test_node_reserved_chars_in_name(self, db, graph_version, node_template):
        """Node with reserved characters in name is caught."""
        _create_node_no_validation(
            graph_version=graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Bad.Node",
            config={},
            position={"x": 0, "y": 0},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        assert any("Bad.Node" in str(m) for m in messages)
        assert any("reserved characters" in str(m) for m in messages)

    def test_atomic_node_missing_template(self, db, graph_version):
        """Atomic node without node_template is caught."""
        _create_node_no_validation(
            graph_version=graph_version,
            node_template=None,
            type=NodeType.ATOMIC,
            name="No Template",
            config={},
            position={"x": 0, "y": 0},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        assert any("node_template" in str(m) for m in messages)

    def test_subgraph_node_missing_ref(self, db, graph_version):
        """Subgraph node without ref_graph_version is caught."""
        _create_node_no_validation(
            graph_version=graph_version,
            ref_graph_version=None,
            type=NodeType.SUBGRAPH,
            name="No Ref",
            config={},
            position={"x": 0, "y": 0},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        assert any("ref_graph_version" in str(m) for m in messages)

    def test_output_port_reserved_chars(self, db, graph_version, node):
        """Output port with reserved chars in display_name is caught."""
        _create_port_no_validation(
            node=node,
            key="custom",
            display_name="bad.port",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        assert any("reserved characters" in str(m) for m in messages)

    def test_port_invalid_key_for_strict_template(self, db, graph_version, node):
        """Port with key not in STRICT template definition is caught."""
        _create_port_no_validation(
            node=node,
            key="nonexistent_key",
            display_name="bad key port",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        assert any("not allowed" in str(m) for m in messages)

    def test_multiple_errors_collected(self, db, graph_version, node_template):
        """Multiple errors across nodes and ports are collected in a single ValidationError."""
        # Node with reserved chars
        bad_node = _create_node_no_validation(
            graph_version=graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Bad[Node]",
            config={},
            position={"x": 0, "y": 0},
        )
        # Atomic node missing template
        _create_node_no_validation(
            graph_version=graph_version,
            node_template=None,
            type=NodeType.ATOMIC,
            name="Missing Template",
            config={},
            position={"x": 100, "y": 0},
        )
        # Port with reserved chars on bad_node
        _create_port_no_validation(
            node=bad_node,
            key="custom",
            display_name="out.put",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )

        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        # Should have at least 3 errors: name chars, missing template, port display_name
        assert len(messages) >= 3

    def test_integration_activate_version_with_invalid_nodes(
        self,
        db,
        graph,
        graph_version,
        node_template,
    ):
        """Activating a draft with invalid nodes raises ValidationError via activate_version_and_sync()."""
        from agent_playground.services.dataset_bridge import activate_version_and_sync

        # Create a node with reserved chars in name
        _create_node_no_validation(
            graph_version=graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Node.With.Dots",
            config={},
            position={"x": 0, "y": 0},
        )

        with pytest.raises(ValidationError) as exc_info:
            activate_version_and_sync(graph, graph_version)

        messages = exc_info.value.messages
        assert any("reserved characters" in str(m) for m in messages)

        # Verify version was NOT activated (still draft)
        graph_version.refresh_from_db()
        assert graph_version.status == GraphVersionStatus.DRAFT

    def test_input_port_reserved_chars_allowed(self, db, graph_version, dynamic_node):
        """Input ports ARE allowed to have reserved chars in display_name (for dot-notation variables)."""
        Port.no_workspace_objects.create(
            node=dynamic_node,
            key="custom",
            display_name="Node1.response.data",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        )
        # Should not raise
        validate_version_for_activation(graph_version)

    def test_subgraph_node_with_non_empty_config(
        self, db, graph_version, active_referenced_graph_version
    ):
        """Subgraph node with non-empty config is caught."""
        _create_node_no_validation(
            graph_version=graph_version,
            ref_graph_version=active_referenced_graph_version,
            type=NodeType.SUBGRAPH,
            name="Bad Config Subgraph",
            config={"key": "value"},
            position={"x": 0, "y": 0},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        assert any("empty config" in str(m) for m in messages)


@pytest.mark.unit
class TestActivationReferenceScope:
    """Activation refuses a version holding a link its graph may not use."""

    @pytest.mark.parametrize(
        "owner_fixture,ref_fixture",
        [
            ("graph_version", "other_org_active_graph_version"),
            ("graph_version", "sibling_workspace_active_graph_version"),
            ("graph_version_no_ws", "active_referenced_graph_version"),
        ],
        ids=["other-org", "sibling-workspace", "owner-without-workspace"],
    )
    def test_unusable_reference_gets_only_the_fixed_error(
        self,
        request,
        user,
        active_template_graph_version,
        store_reference,
        owner_fixture,
        ref_fixture,
    ):
        """A link the graph may not use gets one fixed error, and the node and
        port checks of that node are skipped. Same-scope and template links
        pass."""
        owner_version = request.getfixturevalue(owner_fixture)
        other_version = request.getfixturevalue(ref_fixture)
        owner = owner_version.graph
        own_version = _active_version(
            "Own Linked Graph", owner.organization, owner.workspace, user
        )
        template = active_template_graph_version
        _link(owner_version, own_version, "Own", store_reference)
        _link(owner_version, template, "Shared", store_reference)
        other = _link(owner_version, other_version, "Other", store_reference)
        # This port fails its own check whenever that check runs.
        _create_port_no_validation(
            node=other,
            key="custom",
            display_name="other.answer",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )

        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(owner_version)

        assert exc_info.value.messages == [
            "Node 'Other': Referenced graph version not found"
        ]

    def test_two_versions_of_unusable_graph_report_only_not_found(
        self,
        db,
        graph,
        graph_version,
        other_org_active_graph_version,
        store_reference,
    ):
        """Reference checks run before the checks that would name the other
        graph, and the version stays a draft."""
        other_graph = other_org_active_graph_version.graph
        second_version = GraphVersion.no_workspace_objects.create(
            graph=other_graph,
            version_number=2,
            status=GraphVersionStatus.INACTIVE,
            tags=[],
        )
        for name, ref_version in (
            ("Other One", other_org_active_graph_version),
            ("Other Two", second_version),
        ):
            _link(graph_version, ref_version, name, store_reference)

        with pytest.raises(ValidationError) as exc_info:
            dataset_bridge.activate_version_and_sync(graph, graph_version)

        text = " ".join(str(m) for m in exc_info.value.messages)
        assert other_graph.name not in text
        assert "different version" not in text
        assert text.count("Referenced graph version not found") == 2
        graph_version.refresh_from_db()
        assert graph_version.status == GraphVersionStatus.DRAFT

    @pytest.mark.parametrize(
        "case", ["template-holds-private", "no-workspace-holds-workspace"]
    )
    def test_unusable_nested_reference_gets_the_fixed_error(
        self,
        request,
        user,
        active_referenced_graph_version,
        store_reference,
        case,
    ):
        """A usable link is refused when a link nested in its version may not
        be used by the graph holding that nested link. Nested links in scope,
        a nested template and a loop of nested links pass."""
        if case == "template-holds-private":
            owner_version = request.getfixturevalue("graph_version")
            middle = _active_version("Shared Middle")
        else:
            owner_version = request.getfixturevalue("graph_version_no_ws")
            org = owner_version.graph.organization
            middle = _active_version("No Workspace Middle", org, None, user)
        owner = owner_version.graph
        scope = (owner.organization, owner.workspace, user)
        loop_a = _active_version("Loop A", *scope)
        loop_b = _active_version("Loop B", *scope)
        nested_template = _active_version("Nested Template")
        private = active_referenced_graph_version
        _link(middle, private, "Private", store_reference)
        _link(loop_a, loop_b, "To B", store_reference)
        _link(loop_b, loop_a, "To A", store_reference)
        _link(loop_b, nested_template, "To Template", store_reference)
        _link(owner_version, middle, "Linked", store_reference)
        _link(owner_version, loop_a, "Looped", store_reference)

        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(owner_version)

        assert exc_info.value.messages == [
            "Node 'Linked': Referenced graph version not found"
        ]

    def test_chain_deeper_than_the_cap_is_not_allowed(
        self, graph, user, store_reference
    ):
        """Nested links are followed at most ``max_depth`` levels deep."""
        scope = (graph.organization, graph.workspace, user)
        first = _active_version("Chain One", *scope)
        second = _active_version("Chain Two", *scope)
        third = _active_version("Chain Three", *scope)
        _link(first, second, "To Two", store_reference)
        _link(second, third, "To Three", store_reference)

        assert nested_references_allowed([first.id], max_depth=2) is True
        assert nested_references_allowed([first.id], max_depth=1) is False

    def test_default_depth_cap_refuses_and_masks_one_level_more(
        self, authenticated_client, graph, graph_version, user, store_reference
    ):
        """With the default cap, a link whose nested chain is one level deeper
        than MAX_REFERENCE_DEPTH is refused on activation and not described
        by the version detail; a link at the cap passes and is described."""
        scope = (graph.organization, graph.workspace, user)
        chain = [
            _active_version(f"Chain {index}", *scope)
            for index in range(MAX_REFERENCE_DEPTH + 2)
        ]
        for upper, lower in pairwise(chain):
            _link(upper, lower, "Down", store_reference)
        _link(graph_version, chain[0], "Deep", store_reference)
        _link(graph_version, chain[1], "At Cap", store_reference)

        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)

        assert exc_info.value.messages == [
            "Node 'Deep': Referenced graph version not found"
        ]
        url = reverse(
            "graph-version-detail",
            kwargs={"pk": graph.id, "version_id": graph_version.id},
        )
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        nodes = {n["name"]: n for n in response.data["result"]["nodes"]}
        assert nodes["Deep"]["ref_graph_version_id"] is None
        assert nodes["At Cap"]["ref_graph_version_id"] == str(chain[1].id)

    def test_links_to_one_version_share_one_check(
        self, graph, graph_version, user, store_reference
    ):
        """Two nodes linking the same version, which holds a link to a deleted
        version, share one chain check, and each gets the fixed error."""
        scope = (graph.organization, graph.workspace, user)
        holder = _active_version("Holder", *scope)
        gone = _active_version("Gone", *scope)
        _link(holder, gone, "To Gone", store_reference)
        GraphVersion.no_workspace_objects.filter(pk=gone.pk).update(deleted=True)
        for name in ("First", "Second"):
            _link(graph_version, holder, name, store_reference)

        original = graph_validation.can_reference_graph_version
        with patch.object(
            graph_validation, "can_reference_graph_version", wraps=original
        ) as check:
            with pytest.raises(ValidationError) as exc_info:
                validate_version_for_activation(graph_version)

        assert check.call_count == 1
        assert sorted(exc_info.value.messages) == [
            "Node 'First': Referenced graph version not found",
            "Node 'Second': Referenced graph version not found",
        ]

    def test_deleted_version_is_refused_directly_and_nested(
        self, graph, graph_version, user, store_reference
    ):
        """A link to a deleted version, or to a version holding a link to a
        deleted version, gets the fixed error. A live version passes."""
        scope = (graph.organization, graph.workspace, user)
        gone = _active_version("Gone", *scope)
        holder = _active_version("Holder", *scope)
        live = _active_version("Live", *scope)
        _link(holder, gone, "To Gone", store_reference)
        GraphVersion.no_workspace_objects.filter(pk=gone.pk).update(deleted=True)
        _link(graph_version, gone, "Direct", store_reference)
        _link(graph_version, holder, "Nested", store_reference)
        _link(graph_version, live, "Live", store_reference)

        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)

        assert sorted(exc_info.value.messages) == [
            "Node 'Direct': Referenced graph version not found",
            "Node 'Nested': Referenced graph version not found",
        ]

    def test_missing_required_config_key_fails_activation(
        self, db, graph_version, required_config_template
    ):
        """Atomic node missing a required config key fails activation validation."""
        _create_node_no_validation(
            graph_version=graph_version,
            node_template=required_config_template,
            type=NodeType.ATOMIC,
            name="Req",
            config={"mode": "fast"},
        )
        with pytest.raises(ValidationError) as exc_info:
            validate_version_for_activation(graph_version)
        messages = exc_info.value.messages
        assert any(
            "Invalid config" in str(m) and "'limits' is a required property" in str(m)
            for m in messages
        )
