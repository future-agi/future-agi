"""A sub-agent step takes the answer of an HTTP Request step before it.

That answer is an object, while the inputs of the linked agent are typed as text.
Both graphs are stored through the service the builder saves with, and the
activity bodies run in the order the workflow calls them.
"""

import json
import uuid
from unittest.mock import patch

import pytest

from agent_playground.models import (
    ExecutionData,
    Graph,
    GraphExecution,
    GraphVersion,
    Node,
    NodeExecution,
    NodeTemplate,
)
from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeExecutionStatus,
    NodeType,
)
from agent_playground.services.engine import (
    GraphTopology,
    collect_node_inputs,
    inject_graph_inputs,
)
from agent_playground.services.engine.node_runner import register_runner
from agent_playground.services.engine.runners import http_request as http_runner
from agent_playground.templates._registry import get_all_templates
from agent_playground.utils.version_content import update_version_content
from tfc.temporal.agent_playground.activities import (
    _analyze_graph_sync,
    _execute_node_sync,
    _get_ready_nodes_sync,
    _inject_inputs_sync,
    _setup_module_execution_sync,
)
from tfc.utils.ssrf_guard import SsrfResponse

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

ANSWER = {
    "status_code": 200,
    "headers": {"Content-Type": "application/json"},
    "body": {"name": "Zoë", "plan": "pro"},
}


def _template(name):
    definition = dict(get_all_templates()[name])
    template, _ = NodeTemplate.no_workspace_objects.get_or_create(
        name=definition.pop("name"), defaults=definition
    )
    return template.id


@pytest.fixture
def save_graph(organization, workspace, user):
    """Store an agent the way the builder does and return its version."""

    def save(name, nodes, connections=()):
        graph = Graph.no_workspace_objects.create(
            name=name, organization=organization, workspace=workspace, created_by=user
        )
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=1, status=GraphVersionStatus.DRAFT, tags=[]
        )
        update_version_content(
            graph=graph,
            version=version,
            nodes_data=nodes,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=[
                {"source_node_id": source["id"], "target_node_id": target["id"]}
                for source, target in connections
            ],
            user=user,
            organization=organization,
            workspace=workspace,
        )
        GraphVersion.no_workspace_objects.filter(pk=version.pk).update(
            status=GraphVersionStatus.ACTIVE
        )
        return version

    return save


def _prompt(name, text):
    return {
        "id": uuid.uuid4(),
        "type": NodeType.ATOMIC,
        "name": name,
        "node_template_id": _template("llm_prompt"),
        "prompt_template": {
            "messages": [
                {
                    "id": "m1",
                    "role": "user",
                    "content": [{"type": "text", "text": text}],
                }
            ],
            "model": "gpt-4o",
            "response_format": "text",
        },
    }


def _if_else(name, reference):
    return {
        "id": uuid.uuid4(),
        "type": NodeType.ATOMIC,
        "name": name,
        "node_template_id": _template("conditional"),
        "config": {
            "branches": [
                {
                    "id": "pro",
                    "conditions": [
                        {"left": f"{{{{{reference}}}}}", "operator": "is_not_empty"}
                    ],
                }
            ]
        },
    }


def _start(version, payload):
    analysis = _analyze_graph_sync(str(version.id))
    assert analysis["status"] == "SUCCESS"
    run = GraphExecution.no_workspace_objects.create(
        graph_version=version,
        status=GraphExecutionStatus.PENDING,
        input_payload=payload,
    )
    injected = _inject_inputs_sync(
        str(run.id), str(version.id), payload, analysis["topology_data"]
    )
    assert injected["status"] == "SUCCESS"
    return run, analysis["topology_data"]


def _ready(run_id, version_id, topology_data):
    answer = _get_ready_nodes_sync(str(run_id), str(version_id), topology_data)
    assert answer["status"] == "SUCCESS"
    return answer["ready_node_ids"]


def _inputs(run_id, topology_data, node):
    return collect_node_inputs(
        node_id=node["id"],
        graph_execution_id=run_id,
        topology=GraphTopology.from_dict(topology_data),
    )


def test_sub_agent_after_an_http_request_step_receives_its_answer(save_graph):
    summarise = _prompt("Summarise", "Sum up {{question}}")
    # An input without a type of its own takes the object as it is.
    known = _if_else("Known", "question")
    child = save_graph("Summary Agent", [summarise, known])

    fetch = {
        "id": uuid.uuid4(),
        "type": NodeType.ATOMIC,
        "name": "Fetch",
        "node_template_id": _template("http_request"),
        "config": {"method": "GET", "url": "https://api.example.com/users/1"},
    }
    sub_agent = {
        "id": uuid.uuid4(),
        "type": NodeType.SUBGRAPH,
        "name": "Summary",
        "ref_graph_version_id": child.id,
        "input_mappings": [{"key": "question", "value": "Fetch.response"}],
    }
    parent = save_graph("Support Agent", [fetch, sub_agent], [(fetch, sub_agent)])

    run, topology = _start(parent, {})
    assert _ready(run.id, parent.id, topology) == [str(fetch["id"])]
    register_runner("http_request", http_runner.HttpRequestRunner())
    with patch.object(http_runner, "safe_fetch") as fetch_url:
        fetch_url.return_value = SsrfResponse(
            200,
            ANSWER["headers"],
            json.dumps(ANSWER["body"]).encode(),
            fetch["config"]["url"],
        )
        done = _execute_node_sync(
            str(run.id), str(parent.id), str(fetch["id"]), topology_data=topology
        )
    assert done["status"] == "SUCCESS"

    assert _ready(run.id, parent.id, topology) == [str(sub_agent["id"])]
    setup = _setup_module_execution_sync(
        str(run.id), str(parent.id), str(sub_agent["id"]), topology
    )
    assert setup["status"] == "SUCCESS"
    child_run_id = uuid.UUID(setup["child_graph_execution_id"])
    child_topology = _analyze_graph_sync(str(child.id))["topology_data"]
    injected = _inject_inputs_sync(
        str(child_run_id), str(child.id), setup["input_payload"], child_topology
    )

    assert injected["all_valid"] is True
    # A run with no step ready ends without having done anything.
    assert set(_ready(child_run_id, child.id, child_topology)) == {
        str(summarise["id"]),
        str(known["id"]),
    }
    text = _inputs(child_run_id, child_topology, summarise)["question"]
    answer = json.loads(text)
    assert answer["body"] == ANSWER["body"]
    assert "Zoë" in text
    assert _inputs(child_run_id, child_topology, known) == {"question": answer}


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("plain text", "plain text"),
        ('{"already": "text"}', '{"already": "text"}'),
        ("", ""),
        ({"a": [1, None]}, '{"a": [1, null]}'),
        (["x"], '["x"]'),
        (12.5, "12.5"),
        (True, "true"),
    ],
)
def test_text_input_stores_other_values_as_their_json_text(save_graph, value, stored):
    prompt = _prompt("Ask", "Answer {{question}}")
    version = save_graph("Question Agent", [prompt])
    run, topology = _start(version, {"question": value})

    [data] = ExecutionData.no_workspace_objects.filter(node_id=prompt["id"])
    assert (data.payload, data.is_valid) == (stored, True)
    assert _ready(run.id, version.id, topology) == [str(prompt["id"])]


def test_an_input_with_another_type_still_refuses_a_wrong_value(save_graph):
    """Only text takes any value; a number is not made out of an object."""
    prompt = _prompt("Ask", "Answer {{count}}")
    version = save_graph("Counting Agent", [prompt])
    node = Node.no_workspace_objects.get(pk=prompt["id"])
    node.ports.filter(display_name="count").update(data_schema={"type": "integer"})
    analysis = _analyze_graph_sync(str(version.id))
    run = GraphExecution.no_workspace_objects.create(
        graph_version=version, status=GraphExecutionStatus.PENDING, input_payload={}
    )

    result = inject_graph_inputs(
        run.id, GraphTopology.from_dict(analysis["topology_data"]), {"count": {"a": 1}}
    )

    assert result.all_valid is False
    step = NodeExecution.no_workspace_objects.get(graph_execution=run)
    assert step.status == NodeExecutionStatus.PENDING
    assert _ready(run.id, version.id, analysis["topology_data"]) == []
