"""Runs check the subgraph links they use when they start.

The synchronous activity bodies are called directly against the test
database, in the order a workflow calls them. Links are changed after the
graphs are built, as they can change after activation. A link that may not
be used, or whose version is gone, stops the run or the module node run
before any input is stored or any node of the linked graph runs, and only
the fixed message is recorded.
"""

import uuid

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
    NodeExecutionStatus,
)
from agent_playground.utils import graph_validation, reference_locks
from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE
from tfc import routers
from tfc.temporal.agent_playground import activities, client
from tfc.temporal.agent_playground.activities import (
    _analyze_graph_sync,
    _finalize_module_execution_sync,
    _inject_inputs_sync,
    _setup_module_execution_sync,
)
from tfc.temporal.agent_playground.tests.conftest import GraphBuilder

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

CHILD_NAME = "Linked Child Graph"
# Ways a link stops being usable after it was made.
UNUSABLE = ["other-org", "deleted-version", "deleted-graph"]


def _graph(organization, workspace, user, name, link=None):
    """An active version of a new graph holding a node "X", or a module node
    "M" linking ``link``."""
    builder = GraphBuilder(organization, workspace, user).set_name(name)
    if link is None:
        builder.add_node("X", inputs=["input1"], outputs=["output1"])
    else:
        builder.add_module_node("M", ref_graph_version=link)
    return builder.build()


@pytest.fixture
def chain(organization, workspace, user):
    """Active versions in one organization and workspace: "Top Graph" links
    "Middle Graph", which links the child."""
    child = _graph(organization, workspace, user, CHILD_NAME)
    middle = _graph(organization, workspace, user, "Middle Graph", link=child)
    top = _graph(organization, workspace, user, "Top Graph", link=middle)
    return {"child": child, "middle": middle, "top": top}


def _make_unusable(version, how, user):
    """Make links to ``version`` unusable in the way ``how`` names."""
    if how == "other-org":
        other_org = Organization.objects.create(
            name=f"Other Org {uuid.uuid4().hex[:8]}"
        )
        other_workspace = Workspace.objects.create(
            name=f"Other Workspace {uuid.uuid4().hex[:8]}",
            organization=other_org,
            is_active=True,
            created_by=user,
        )
        Graph.no_workspace_objects.filter(id=version.graph_id).update(
            organization=other_org, workspace=other_workspace
        )
    elif how == "deleted-version":
        GraphVersion.no_workspace_objects.filter(id=version.id).update(deleted=True)
    else:
        Graph.no_workspace_objects.filter(id=version.graph_id).update(deleted=True)


def _start(version):
    """Analyse ``version`` and create a pending run of it."""
    analysis = _analyze_graph_sync(str(version.id))
    assert analysis["status"] == "SUCCESS"
    run = GraphExecution.no_workspace_objects.create(
        graph_version=version,
        status=GraphExecutionStatus.PENDING,
        input_payload={"input1": "hello"},
    )
    return run, analysis["topology_data"]


def _inject(run, topology_data):
    return _inject_inputs_sync(
        str(run.id), str(run.graph_version_id), run.input_payload, topology_data
    )


def _setup(run, topology_data):
    """Set up the module node "M" of ``run``; return the result and the node."""
    node = Node.no_workspace_objects.get(
        graph_version_id=run.graph_version_id, name="M"
    )
    result = _setup_module_execution_sync(
        str(run.id), str(run.graph_version_id), str(node.id), topology_data
    )
    return result, node


def _module_run(run, node):
    return NodeExecution.no_workspace_objects.get(graph_execution=run, node=node)


def _assert_module_refused(result, run, node, chain):
    """The module setup step of the top run failed with the fixed message,
    the module node run is FAILED with that message, nothing came back from
    the linked graph and no inner run exists."""
    assert result["status"] == "FAILED"
    assert result["error"] == REFERENCE_NOT_FOUND_MESSAGE
    assert result["child_graph_execution_id"] == ""
    module_run = _module_run(run, node)
    assert module_run.status == NodeExecutionStatus.FAILED
    assert module_run.error_message == REFERENCE_NOT_FOUND_MESSAGE
    assert module_run.completed_at is not None
    returned = ExecutionData.all_objects.filter(
        node_execution=module_run, port__direction="output"
    )
    assert not returned.exists()
    for version in (chain["middle"], chain["child"]):
        assert not GraphExecution.all_objects.filter(graph_version=version).exists()


def _assert_refused_before_start(result, run):
    """The input step failed with the fixed message, and the run is FAILED
    with no start time, no node run and no stored value."""
    assert result["status"] == "FAILED"
    assert result["error"] == REFERENCE_NOT_FOUND_MESSAGE
    assert CHILD_NAME not in str(result)
    run.refresh_from_db()
    assert run.status == GraphExecutionStatus.FAILED
    assert run.error_message == REFERENCE_NOT_FOUND_MESSAGE
    assert run.started_at is None
    assert run.completed_at is not None
    assert not NodeExecution.all_objects.filter(graph_execution=run).exists()
    stored = ExecutionData.all_objects.filter(node_execution__graph_execution=run)
    assert not stored.exists()


@pytest.mark.parametrize("how", UNUSABLE)
def test_run_with_an_unusable_link_stops_before_start(chain, user, how):
    """A run whose link stopped being usable fails at its input step with
    the fixed message; no node of it runs and no inner run is created."""
    child = chain["child"]
    run, topology_data = _start(chain["middle"])
    _make_unusable(child, how, user)

    result = _inject(run, topology_data)

    _assert_refused_before_start(result, run)
    assert not GraphExecution.all_objects.filter(graph_version=child).exists()


@pytest.mark.parametrize("how", UNUSABLE)
def test_unusable_link_two_levels_down_stops_the_run_before_start(chain, user, how):
    """The same holds when the unusable link sits two levels down."""
    run, topology_data = _start(chain["top"])
    _make_unusable(chain["child"], how, user)

    result = _inject(run, topology_data)

    _assert_refused_before_start(result, run)
    for version in (chain["middle"], chain["child"]):
        assert not GraphExecution.all_objects.filter(graph_version=version).exists()


def test_usable_links_run_as_before(chain):
    """With every link usable, each run starts and each module node starts
    its inner run with the remapped input, two levels down."""
    run, topology_data = _start(chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"

    for version in (chain["middle"], chain["child"]):
        setup, node = _setup(run, topology_data)
        assert setup["status"] == "SUCCESS"
        assert _module_run(run, node).status == NodeExecutionStatus.RUNNING
        inner = GraphExecution.no_workspace_objects.get(
            id=setup["child_graph_execution_id"]
        )
        assert inner.graph_version_id == version.id
        assert inner.input_payload == {"input1": "hello"}
        analysis = _analyze_graph_sync(str(version.id))
        assert _inject(inner, analysis["topology_data"])["status"] == "SUCCESS"
        inner.refresh_from_db()
        assert inner.started_at is not None
        assert inner.status == GraphExecutionStatus.PENDING
        run, topology_data = inner, analysis["topology_data"]


@pytest.mark.parametrize("how", UNUSABLE)
@pytest.mark.parametrize("target", ["middle", "child"])
def test_module_link_changed_after_start_is_refused(chain, user, target, how):
    """A link that stopped being usable after the run started, directly or
    one level down, fails the module node run with the fixed message; no
    inner run is created and nothing comes back from the linked graph."""
    run, topology_data = _start(chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    _make_unusable(chain[target], how, user)

    result, node = _setup(run, topology_data)

    _assert_module_refused(result, run, node, chain)


def test_link_changed_while_the_inner_run_is_created_is_refused(
    chain, user, monkeypatch
):
    """A link that stops being usable between the module node's check and the
    creation of its inner run gives the same refusal."""
    run, topology_data = _start(chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    _make_unusable(chain["middle"], "other-org", user)
    monkeypatch.setattr(activities, "_module_link_allowed", lambda *args: True)

    result, node = _setup(run, topology_data)

    _assert_module_refused(result, run, node, chain)


def test_refused_module_node_is_not_started_by_a_retry(chain):
    """A module node refused before its inner run started stays refused when
    its setup step runs again after the link can be used again."""
    middle = chain["middle"]
    run, topology_data = _start(chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    GraphVersion.no_workspace_objects.filter(id=middle.id).update(deleted=True)
    first, node = _setup(run, topology_data)
    GraphVersion.all_objects.filter(id=middle.id).update(deleted=False)

    retry, _ = _setup(run, topology_data)

    assert retry == first
    _assert_module_refused(retry, run, node, chain)


@pytest.mark.parametrize("how", UNUSABLE)
def test_inner_run_refused_after_setup_keeps_the_fixed_message(chain, user, how):
    """A link that stopped being usable after the module node set up its
    inner run stops that run when it starts. The module node run records the
    fixed message and keeps it when the module node finishes. This covers a
    refusal at start only; an inner run already past its start is not
    stopped this way."""
    child = chain["child"]
    run, topology_data = _start(chain["middle"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    setup, node = _setup(run, topology_data)
    assert setup["status"] == "SUCCESS"
    inner = GraphExecution.no_workspace_objects.get(
        id=setup["child_graph_execution_id"]
    )
    analysis = _analyze_graph_sync(str(child.id))
    _make_unusable(child, how, user)

    result = _inject(inner, analysis["topology_data"])
    finished = _finalize_module_execution_sync(
        str(run.id),
        str(run.graph_version_id),
        str(inner.id),
        str(child.id),
        str(node.id),
        "FAILED",
        topology_data=topology_data,
    )

    _assert_refused_before_start(result, inner)
    module_run = _module_run(run, node)
    assert module_run.status == NodeExecutionStatus.FAILED
    assert module_run.error_message == REFERENCE_NOT_FOUND_MESSAGE
    assert finished["error"] == REFERENCE_NOT_FOUND_MESSAGE


@pytest.mark.parametrize("missing", ["unknown-id", "read-miss"])
def test_run_whose_row_cannot_be_read_is_refused(chain, monkeypatch, missing):
    """A run whose row is not found when its input step reads it, because the
    id is unknown or the read misses a row that exists, gets the fixed
    refusal. The run is not started, no row of it is written and nothing of
    it is stored."""
    run, topology_data = _start(chain["middle"])
    run_id = str(run.id)
    if missing == "unknown-id":
        run_id = str(uuid.uuid4())
    else:
        monkeypatch.setattr(activities, "_load_run", lambda graph_execution_id: None)
    cancelled = []
    monkeypatch.setattr(client, "cancel_graph_execution", cancelled.append)

    result = _inject_inputs_sync(
        run_id, str(run.graph_version_id), run.input_payload, topology_data
    )

    assert result == {
        "graph_execution_id": run_id,
        "all_valid": False,
        "injected_count": 0,
        "status": "FAILED",
        "error": REFERENCE_NOT_FOUND_MESSAGE,
    }
    assert cancelled == [run_id]
    run.refresh_from_db()
    assert run.status == GraphExecutionStatus.PENDING
    assert run.started_at is None
    assert run.error_message is None
    assert not NodeExecution.all_objects.filter(graph_execution=run).exists()
    stored = ExecutionData.all_objects.filter(node_execution__graph_execution=run)
    assert not stored.exists()


def test_refused_run_is_not_started_by_a_retry(chain):
    """A run refused before start stays refused when its input step runs
    again after the link can be used again."""
    child = chain["child"]
    run, topology_data = _start(chain["middle"])
    GraphVersion.no_workspace_objects.filter(id=child.id).update(deleted=True)
    first = _inject(run, topology_data)
    GraphVersion.all_objects.filter(id=child.id).update(deleted=False)

    retry = _inject(run, topology_data)

    assert retry == first
    _assert_refused_before_start(retry, run)


def _stored(run):
    """What a run has stored: its node runs and values, each with its last
    change."""
    node_runs = NodeExecution.all_objects.filter(graph_execution=run)
    values = ExecutionData.all_objects.filter(node_execution__graph_execution=run)
    return (
        sorted(node_runs.values_list("id", "status", "updated_at")),
        sorted(values.values_list("id", "payload", "updated_at")),
    )


def test_run_refused_after_a_started_attempt_stays_refused(chain):
    """An attempt passes the check and starts the run; the next attempt is
    refused once the link may not be used. A later attempt, after the link
    can be used again, is refused too: nothing new is stored, no node runs
    and the start time is the first attempt's."""
    child = chain["child"]
    run, topology_data = _start(chain["middle"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    run.refresh_from_db()
    started_at = run.started_at
    assert started_at is not None
    stored = _stored(run)
    GraphVersion.no_workspace_objects.filter(id=child.id).update(deleted=True)
    refused = _inject(run, topology_data)
    GraphVersion.all_objects.filter(id=child.id).update(deleted=False)

    again = _inject(run, topology_data)

    assert refused == again
    assert again["status"] == "FAILED"
    assert again["error"] == REFERENCE_NOT_FOUND_MESSAGE
    run.refresh_from_db()
    assert run.status == GraphExecutionStatus.FAILED
    assert run.error_message == REFERENCE_NOT_FOUND_MESSAGE
    assert run.started_at == started_at
    assert _stored(run) == stored
    node_runs = NodeExecution.all_objects.filter(graph_execution=run)
    statuses = set(node_runs.values_list("status", flat=True))
    assert statuses <= {NodeExecutionStatus.PENDING}
    assert not GraphExecution.all_objects.filter(graph_version=child).exists()


def test_run_started_with_another_version_is_refused(chain):
    """An input step naming a version other than the run's own refuses the
    run."""
    run, topology_data = _start(chain["middle"])
    other_version = str(chain["child"].id)

    result = _inject_inputs_sync(
        str(run.id), other_version, run.input_payload, topology_data
    )

    _assert_refused_before_start(result, run)


@pytest.mark.parametrize("gone", ["module-node-run", "parent-run"])
def test_inner_run_whose_parent_rows_are_gone_is_refused(chain, gone):
    """An inner run whose module node run, or whose parent run, is gone by
    the time it starts is refused before start."""
    run, topology_data = _start(chain["middle"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    setup, node = _setup(run, topology_data)
    assert setup["status"] == "SUCCESS"
    inner = GraphExecution.no_workspace_objects.get(
        id=setup["child_graph_execution_id"]
    )
    analysis = _analyze_graph_sync(str(chain["child"].id))
    if gone == "module-node-run":
        module_run_id = _module_run(run, node).id
        NodeExecution.no_workspace_objects.filter(id=module_run_id).update(deleted=True)
    else:
        GraphExecution.no_workspace_objects.filter(id=run.id).update(deleted=True)

    result = _inject(inner, analysis["topology_data"])

    _assert_refused_before_start(result, inner)


@pytest.mark.parametrize(
    "mismatch", ["parent-run-gone", "version-argument", "module-node"]
)
def test_module_setup_refuses_a_parent_that_does_not_match(chain, mismatch):
    """A module setup step is refused when its parent run is gone, when the
    version it names is not the parent run's, or when the module node is not
    in the parent run's version. No inner run is created."""
    run, topology_data = _start(chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"
    version_id = str(run.graph_version_id)
    node = Node.no_workspace_objects.get(graph_version=chain["top"], name="M")
    if mismatch == "parent-run-gone":
        GraphExecution.no_workspace_objects.filter(id=run.id).update(deleted=True)
    elif mismatch == "version-argument":
        version_id = str(chain["middle"].id)
    else:
        node = Node.no_workspace_objects.get(graph_version=chain["middle"], name="M")
        analysis = _analyze_graph_sync(str(chain["middle"].id))
        topology_data = analysis["topology_data"]

    result = _setup_module_execution_sync(
        str(run.id), version_id, str(node.id), topology_data
    )

    assert result == {
        "child_graph_execution_id": "",
        "child_graph_version_id": "",
        "module_node_id": str(node.id),
        "status": "FAILED",
        "error": REFERENCE_NOT_FOUND_MESSAGE,
    }
    module_run = NodeExecution.all_objects.get(graph_execution=run, node=node)
    assert module_run.status == NodeExecutionStatus.FAILED
    assert module_run.error_message == REFERENCE_NOT_FOUND_MESSAGE
    inner_versions = [chain["middle"], chain["child"]]
    inner = GraphExecution.all_objects.filter(graph_version__in=inner_versions)
    assert not inner.exists()


@pytest.mark.parametrize(
    "error", [Graph.DoesNotExist, GraphVersion.DoesNotExist], ids=["graph", "version"]
)
def test_inner_run_creation_finding_nothing_is_refused(chain, monkeypatch, error):
    """When creating the inner run finds its graph or version gone, the
    module node run gets the same refusal."""
    run, topology_data = _start(chain["top"])
    assert _inject(run, topology_data)["status"] == "SUCCESS"

    def _create(*args, **kwargs):
        raise error

    monkeypatch.setattr(client, "_create_graph_execution", _create)

    result, node = _setup(run, topology_data)

    _assert_module_refused(result, run, node, chain)


def test_link_checks_read_from_the_primary(chain, monkeypatch):
    """The link checks made when a run is created, when it starts and when a
    module node sets up its inner run all read from the primary."""
    seen = []

    def _watch(module, name):
        original = getattr(module, name)

        def _call(*args, **kwargs):
            seen.append((name, routers._is_force_primary()))
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, _call)

    _watch(reference_locks, "version_links_usable")
    _watch(graph_validation, "can_reference_graph_version")
    top = chain["top"]
    run_id = client._create_graph_execution(top.id, {"input1": "hello"})
    run = GraphExecution.no_workspace_objects.get(id=run_id)
    topology_data = _analyze_graph_sync(str(top.id))["topology_data"]

    injected = _inject(run, topology_data)
    setup, _ = _setup(run, topology_data)

    assert injected["status"] == setup["status"] == "SUCCESS"
    names = [name for name, _ in seen]
    assert names.count("version_links_usable") == 2
    assert "can_reference_graph_version" in names
    assert all(pinned for _, pinned in seen)
