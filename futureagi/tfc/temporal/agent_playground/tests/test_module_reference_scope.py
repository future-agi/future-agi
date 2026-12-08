"""
Module (subgraph) dispatch follows the reference rule at run time.

These tests call the synchronous activity bodies directly against the test
database, using topology data produced by an analysis that ran while the
reference was still allowed. That stands in for a run whose parent was
analysed before the referenced graph moved out of the parent's scope.
"""

import uuid
from unittest import mock

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agent_playground.models import (
    ExecutionData,
    Graph,
    GraphExecution,
    GraphVersion,
    Node,
    NodeExecution,
)
from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeExecutionStatus,
    NodeType,
)
from tfc.temporal.agent_playground import activities
from tfc.temporal.agent_playground.tests.conftest import GraphBuilder

NOT_FOUND = "Referenced graph version not found"
CHILD_GRAPH_NAME = "Child Module Graph"


@pytest.fixture
def direct_activity_calls():
    """Run activity bodies inside the test transaction, outside Temporal."""
    with mock.patch.object(activities, "close_old_connections"):
        with mock.patch.object(activities, "activity"):
            yield


@pytest.fixture
def module_run(organization, workspace, user, direct_activity_calls):
    """A parent version holding one module node, analysed and injected."""
    child_builder = GraphBuilder(organization, workspace, user)
    child_builder.set_name(CHILD_GRAPH_NAME)
    child_builder.add_node("X", inputs=["input1"], outputs=["output1"])
    child_version = child_builder.build(activate=True)

    parent_builder = GraphBuilder(organization, workspace, user)
    parent_builder.set_name("Parent Graph")
    parent_builder.add_module_node(
        "Module_M",
        ref_graph_version=child_version,
        inputs=["input1"],
        outputs=["output1"],
    )
    parent_version = parent_builder.build(activate=True)
    module_node = Node.no_workspace_objects.get(
        graph_version=parent_version, name="Module_M"
    )

    analysis = activities._analyze_graph_sync(str(parent_version.id))
    assert analysis["status"] == "SUCCESS"

    parent_execution = GraphExecution.no_workspace_objects.create(
        graph_version=parent_version,
        status=GraphExecutionStatus.PENDING,
        input_payload={"input1": "hello"},
    )
    injected = activities._inject_inputs_sync(
        str(parent_execution.id),
        str(parent_version.id),
        {"input1": "hello"},
        analysis["topology_data"],
    )
    assert injected["status"] == "SUCCESS"

    return {
        "child_version": child_version,
        "parent_version": parent_version,
        "module_node": module_node,
        "parent_execution": parent_execution,
        "topology_data": analysis["topology_data"],
    }


def _setup(run):
    return activities._setup_module_execution_sync(
        str(run["parent_execution"].id),
        str(run["parent_version"].id),
        str(run["module_node"].id),
        run["topology_data"],
    )


def _move_graph_to_other_org(graph_id, user):
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_active=True,
        created_by=user,
    )
    Graph.no_workspace_objects.filter(id=graph_id).update(
        organization=other_org,
        workspace=other_workspace,
    )


def _module_node_execution(run):
    return NodeExecution.no_workspace_objects.get(
        graph_execution=run["parent_execution"],
        node=run["module_node"],
    )


@pytest.mark.django_db
class TestModuleSetupReferenceScope:
    def test_allowed_reference_creates_child_with_remapped_inputs(self, module_run):
        result = _setup(module_run)

        assert result["status"] == "SUCCESS"
        child_execution = GraphExecution.no_workspace_objects.get(
            id=result["child_graph_execution_id"]
        )
        assert child_execution.graph_version_id == module_run["child_version"].id
        assert child_execution.parent_node_execution == _module_node_execution(
            module_run
        )
        assert child_execution.input_payload == {"input1": "hello"}
        assert _module_node_execution(module_run).status == NodeExecutionStatus.RUNNING

    def test_reference_moved_after_analysis_creates_no_child(self, module_run, user):
        child_version = module_run["child_version"]
        _move_graph_to_other_org(child_version.graph_id, user)

        result = _setup(module_run)

        assert result["status"] == "FAILED"
        assert result["child_graph_execution_id"] == ""
        assert result["error"] == NOT_FOUND
        assert CHILD_GRAPH_NAME not in result["error"]
        assert str(child_version.id) not in result["error"]
        assert not GraphExecution.no_workspace_objects.filter(
            graph_version=child_version
        ).exists()

        node_execution = _module_node_execution(module_run)
        assert node_execution.status == NodeExecutionStatus.FAILED
        assert node_execution.completed_at is not None
        assert node_execution.error_message == NOT_FOUND
        assert not ExecutionData.no_workspace_objects.filter(
            node_execution=node_execution
        ).exists()

    def test_nested_link_added_after_analysis_creates_no_child(
        self, module_run, organization, user
    ):
        """A link inside the child version to another workspace is refused."""
        other_workspace = Workspace.objects.create(
            name=f"Sibling Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        sibling_graph = Graph.no_workspace_objects.create(
            organization=organization,
            workspace=other_workspace,
            name="Sibling Graph",
            created_by=user,
        )
        sibling_version = GraphVersion.no_workspace_objects.create(
            graph=sibling_graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
        )
        Node(
            graph_version=module_run["child_version"],
            ref_graph_version=sibling_version,
            type=NodeType.SUBGRAPH,
            name="Sibling Link",
            config={},
            position={},
        ).save(skip_validation=True)

        result = _setup(module_run)

        assert result["status"] == "FAILED"
        assert result["error"] == NOT_FOUND
        assert not GraphExecution.no_workspace_objects.filter(
            graph_version=module_run["child_version"]
        ).exists()
        assert _module_node_execution(module_run).status == NodeExecutionStatus.FAILED


@pytest.mark.django_db
class TestChildEntryReferenceScope:
    def test_child_started_after_reference_moved_fails_without_inputs(
        self, module_run, user
    ):
        setup = _setup(module_run)
        assert setup["status"] == "SUCCESS"
        child_version = module_run["child_version"]
        child_execution_id = setup["child_graph_execution_id"]

        _move_graph_to_other_org(child_version.graph_id, user)

        # The child's own analysis only covers links leaving the child.
        child_analysis = activities._analyze_graph_sync(str(child_version.id))
        assert child_analysis["status"] == "SUCCESS"

        result = activities._inject_inputs_sync(
            child_execution_id,
            str(child_version.id),
            setup["input_payload"],
            child_analysis["topology_data"],
        )

        assert result["status"] == "FAILED"
        assert result["error"] == NOT_FOUND
        assert CHILD_GRAPH_NAME not in result["error"]

        child_execution = GraphExecution.no_workspace_objects.get(id=child_execution_id)
        assert child_execution.status == GraphExecutionStatus.FAILED
        assert child_execution.completed_at is not None
        assert child_execution.started_at is None
        assert child_execution.error_message == NOT_FOUND
        assert not ExecutionData.no_workspace_objects.filter(
            node_execution__graph_execution=child_execution
        ).exists()

        node_execution = _module_node_execution(module_run)
        assert node_execution.status == NodeExecutionStatus.FAILED
        assert node_execution.completed_at is not None
        assert node_execution.error_message == NOT_FOUND

    @pytest.mark.parametrize(
        "missing",
        ["child_execution", "parent_node_execution", "parent_execution"],
    )
    def test_child_with_missing_row_fails_without_inputs(self, module_run, missing):
        """A child run whose own or parent row is gone stores no input."""
        setup = _setup(module_run)
        assert setup["status"] == "SUCCESS"
        child_version = module_run["child_version"]
        child_execution_id = setup["child_graph_execution_id"]
        node_execution_id = _module_node_execution(module_run).id
        child_analysis = activities._analyze_graph_sync(str(child_version.id))
        assert child_analysis["status"] == "SUCCESS"

        # Soft-delete one row; a hard delete would cascade to the child run.
        rows = {
            "child_execution": GraphExecution.all_objects.filter(id=child_execution_id),
            "parent_node_execution": NodeExecution.all_objects.filter(
                id=node_execution_id
            ),
            "parent_execution": GraphExecution.all_objects.filter(
                id=module_run["parent_execution"].id
            ),
        }
        assert rows[missing].update(deleted=True) == 1

        result = activities._inject_inputs_sync(
            child_execution_id,
            str(child_version.id),
            setup["input_payload"],
            child_analysis["topology_data"],
        )

        assert result["status"] == "FAILED"
        assert result["error"] == NOT_FOUND
        assert result["injected_count"] == 0
        assert not ExecutionData.all_objects.filter(
            node_execution__graph_execution_id=child_execution_id
        ).exists()

        child_execution = GraphExecution.all_objects.get(id=child_execution_id)
        assert child_execution.started_at is None
        if missing == "child_execution":
            assert child_execution.status == GraphExecutionStatus.PENDING
            assert child_execution.error_message is None
        else:
            assert child_execution.status == GraphExecutionStatus.FAILED
            assert child_execution.completed_at is not None
            assert child_execution.error_message == NOT_FOUND

        node_execution = NodeExecution.all_objects.get(id=node_execution_id)
        if missing == "parent_node_execution":
            assert node_execution.status == NodeExecutionStatus.RUNNING
        else:
            assert node_execution.status == NodeExecutionStatus.FAILED
            assert node_execution.completed_at is not None
            assert node_execution.error_message == NOT_FOUND

    def test_unknown_run_stores_no_input(self, module_run):
        """A run id with no execution row is refused before any input."""
        unknown_id = str(uuid.uuid4())

        result = activities._inject_inputs_sync(
            unknown_id,
            str(module_run["parent_version"].id),
            {"input1": "hello"},
            module_run["topology_data"],
        )

        assert result["status"] == "FAILED"
        assert result["error"] == NOT_FOUND
        assert result["injected_count"] == 0
        assert not GraphExecution.all_objects.filter(id=unknown_id).exists()
        assert not ExecutionData.all_objects.filter(
            node_execution__graph_execution_id=unknown_id
        ).exists()

    def test_child_with_allowed_reference_starts(self, module_run):
        setup = _setup(module_run)
        child_version = module_run["child_version"]
        child_analysis = activities._analyze_graph_sync(str(child_version.id))

        result = activities._inject_inputs_sync(
            setup["child_graph_execution_id"],
            str(child_version.id),
            setup["input_payload"],
            child_analysis["topology_data"],
        )

        assert result["status"] == "SUCCESS"
        child_execution = GraphExecution.no_workspace_objects.get(
            id=setup["child_graph_execution_id"]
        )
        assert child_execution.started_at is not None
        assert child_execution.status == GraphExecutionStatus.PENDING
