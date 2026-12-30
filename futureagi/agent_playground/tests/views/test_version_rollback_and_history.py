"""Rolling back, deleting and running graph versions through the API."""

import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status

from agent_playground.models import (
    ExecutionData,
    GraphExecution,
    GraphVersion,
    Node,
    NodeExecution,
    Port,
)
from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeExecutionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.edge import Edge
from agent_playground.models.node_connection import NodeConnection
from agent_playground.utils.graph_validation import EMPTY_GRAPH_MESSAGE

CANCEL = "agent_playground.utils.cascade_delete.cancel_graph_execution"
START = "tfc.temporal.agent_playground.client.start_workflow_sync"


def _detail(client, graph):
    response = client.get(reverse("graph-detail", kwargs={"pk": graph.pk}))
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.data["result"]


def _version(route, version):
    return reverse(route, kwargs={"pk": version.graph_id, "version_id": version.pk})


def _add_node(version, node_template, name="Step"):
    node = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=node_template,
        type=NodeType.ATOMIC,
        name=name,
        config={},
        position={"x": 0, "y": 0},
    )
    for key, direction in (
        ("input1", PortDirection.INPUT),
        ("output1", PortDirection.OUTPUT),
    ):
        Port.no_workspace_objects.create(
            node=node,
            key=key,
            display_name=f"{name}-{key}",
            direction=direction,
            data_schema={"type": "string"},
        )
    return node


@pytest.fixture
def versions(authenticated_client, graph, node_template):
    """v1 and v2 of ``graph``, activated in that order through the API."""
    made = []
    for number in (1, 2):
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=number, status=GraphVersionStatus.DRAFT
        )
        _add_node(version, node_template, f"Step {number}")
        response = authenticated_client.patch(
            _version("graph-version-detail", version),
            data={"status": "active"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        made.append(version)
    return made


class TestRollback:
    def test_restored_version_is_the_one_that_opens(
        self, authenticated_client, graph, versions
    ):
        v1, v2 = versions
        before = _detail(authenticated_client, graph)
        assert before["active_version"]["id"] == str(v2.id)

        response = authenticated_client.post(_version("graph-version-activate", v1))
        assert response.status_code == status.HTTP_200_OK, response.data

        after = _detail(authenticated_client, graph)
        assert after["active_version"]["id"] == str(v1.id)
        assert after["active_version"]["status"] == GraphVersionStatus.ACTIVE
        assert [n["name"] for n in after["active_version"]["nodes"]] == ["Step 1"]
        assert after["active_version_id"] == str(v1.id)
        assert after["active_version_number"] == 1

    def test_draft_left_behind_by_the_rollback_does_not_open(
        self, authenticated_client, graph, versions
    ):
        draft = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=3, status=GraphVersionStatus.DRAFT
        )
        assert _detail(authenticated_client, graph)["active_version"]["id"] == str(
            draft.id
        )

        authenticated_client.post(_version("graph-version-activate", versions[0]))

        after = _detail(authenticated_client, graph)
        assert after["active_version"]["id"] == str(versions[0].id)

    def test_draft_made_after_the_rollback_opens(
        self, authenticated_client, graph, versions
    ):
        """Editing the restored version starts a draft; reopening the agent
        must show those edits, while the restored version still runs."""
        authenticated_client.post(_version("graph-version-activate", versions[0]))
        created = authenticated_client.post(
            reverse("graph-versions", kwargs={"pk": graph.pk}),
            data={"base_version_id": str(versions[0].id)},
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.data

        after = _detail(authenticated_client, graph)
        assert after["active_version"]["id"] == created.data["result"]["id"]
        assert after["active_version"]["status"] == GraphVersionStatus.DRAFT
        assert after["active_version_id"] == str(versions[0].id)

    def test_graph_that_never_ran_has_no_active_version_id(
        self, authenticated_client, graph, graph_version
    ):
        detail = _detail(authenticated_client, graph)
        assert detail["active_version"]["id"] == str(graph_version.id)
        assert detail["active_version_id"] is None
        assert detail["active_version_number"] is None


class TestEmptyGraph:
    def test_activation_is_refused(self, authenticated_client, graph, graph_version):
        inactive = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=2, status=GraphVersionStatus.INACTIVE
        )
        responses = [
            authenticated_client.patch(
                _version("graph-version-detail", graph_version),
                data={"status": "active"},
                format="json",
            ),
            authenticated_client.post(_version("graph-version-activate", inactive)),
            authenticated_client.post(
                reverse("graph-versions", kwargs={"pk": graph.pk}),
                data={"status": "active"},
                format="json",
            ),
        ]
        for response in responses:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.data["result"] == EMPTY_GRAPH_MESSAGE
        assert not GraphVersion.no_workspace_objects.filter(
            graph=graph, status=GraphVersionStatus.ACTIVE
        ).exists()

    def test_execution_is_refused_and_leaves_no_pending_run(
        self, authenticated_client, graph, graph_dataset, active_graph_version
    ):
        """A version without nodes that was activated before the check."""
        with patch(START) as start:
            response = authenticated_client.post(
                reverse("graph-dataset-execute", kwargs={"graph_id": graph.pk}),
                data={},
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["result"] == EMPTY_GRAPH_MESSAGE
        start.assert_not_called()
        assert not GraphExecution.no_workspace_objects.exists()


def test_execution_ignores_the_queue_a_client_names(
    authenticated_client, graph, graph_dataset, active_graph_version, node_template
):
    _add_node(active_graph_version, node_template)
    Port.no_workspace_objects.filter(direction=PortDirection.INPUT).delete()
    with patch(START) as start:
        response = authenticated_client.post(
            reverse("graph-dataset-execute", kwargs={"graph_id": graph.pk}),
            data={"task_queue": "someone-elses-queue"},
            format="json",
        )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    assert start.call_args.kwargs["task_queue"] == "tasks_l"
    assert start.call_args.kwargs["workflow_input"].task_queue == "tasks_l"


@pytest.fixture
def two_step_run(versions, node_template):
    """A finished run of v1, which has two connected nodes and one node that was
    removed while v1 was a draft."""
    v1 = versions[0]
    first = Node.no_workspace_objects.get(graph_version=v1)
    second = _add_node(v1, node_template, "Last")
    removed = _add_node(v1, node_template, "Removed")
    removed.delete()
    NodeConnection.no_workspace_objects.create(
        graph_version=v1, source_node=first, target_node=second
    )
    out_port = first.ports.get(direction=PortDirection.OUTPUT)
    in_port = second.ports.get(direction=PortDirection.INPUT)
    Edge.no_workspace_objects.create(
        graph_version=v1, source_port=out_port, target_port=in_port
    )
    run = GraphExecution.no_workspace_objects.create(
        graph_version=v1,
        status=GraphExecutionStatus.SUCCESS,
        input_payload={"input1": "hello"},
        output_payload={"output1": "done"},
    )
    for node, given, made in ((first, "hello", "mid"), (second, "mid", "done")):
        node_run = NodeExecution.no_workspace_objects.create(
            graph_execution=run, node=node, status=NodeExecutionStatus.SUCCESS
        )
        for port in node.ports.all():
            value = given if port.direction == PortDirection.INPUT else made
            ExecutionData.no_workspace_objects.create(
                node_execution=node_run, node=node, port=port, payload=value
            )
    return run


class TestVersionDeleteKeepsHistory:
    def _read(self, client, run):
        graph_id = run.graph_version.graph_id
        listed = client.get(
            reverse("graph-execution-list", kwargs={"graph_id": graph_id})
        ).data["result"]["executions"]
        detail = client.get(
            reverse(
                "graph-execution-detail",
                kwargs={"graph_id": graph_id, "execution_id": run.id},
            )
        )
        assert detail.status_code == status.HTTP_200_OK, detail.data
        node_runs = [
            client.get(
                reverse(
                    "graph-node-execution-detail",
                    kwargs={
                        "execution_id": run.id,
                        "node_execution_id": node["node_execution"]["id"],
                    },
                )
            ).data["result"]
            for node in detail.data["result"]["nodes"]
        ]
        return [row["id"] for row in listed], detail.data["result"], node_runs

    def test_finished_run_reads_the_same_after_its_version_is_deleted(
        self, authenticated_client, versions, two_step_run
    ):
        before = self._read(authenticated_client, two_step_run)
        assert {n["name"] for n in before[1]["nodes"]} == {"Step 1", "Last"}
        assert before[1]["output_payload"] == {"output1": "done"}
        assert len(before[1]["node_connections"]) == 1

        with patch(CANCEL) as cancel:
            deleted = authenticated_client.delete(
                _version("graph-version-detail", versions[0])
            )
        assert deleted.status_code == status.HTTP_200_OK, deleted.data
        cancel.assert_not_called()

        after = self._read(authenticated_client, two_step_run)
        assert after[0] == before[0] == [str(two_step_run.id)]
        by_id = {node["id"]: node for node in before[1].pop("nodes")}
        assert {node["id"]: node for node in after[1].pop("nodes")} == by_id
        assert after[1] == before[1]
        order = {"key": lambda run: run["node_name"]}
        assert sorted(after[2], **order) == sorted(before[2], **order)

        gone = authenticated_client.get(_version("graph-version-detail", versions[0]))
        assert gone.status_code == status.HTTP_404_NOT_FOUND

    def test_unfinished_run_is_cancelled(
        self, authenticated_client, versions, two_step_run
    ):
        unfinished = GraphExecution.no_workspace_objects.create(
            graph_version=versions[0], status=GraphExecutionStatus.RUNNING
        )
        with (
            patch(CANCEL) as cancel,
            patch(
                "agent_playground.utils.cascade_delete.transaction.on_commit",
                side_effect=lambda call, using: call(),
            ),
        ):
            authenticated_client.delete(_version("graph-version-detail", versions[0]))
        cancel.assert_called_once_with(str(unfinished.id))
        unfinished.refresh_from_db()
        two_step_run.refresh_from_db()
        assert unfinished.deleted and not two_step_run.deleted

    def test_deleting_the_graph_still_removes_its_runs(
        self, authenticated_client, graph, two_step_run
    ):
        with patch(CANCEL):
            authenticated_client.delete(
                reverse("graph-detail", kwargs={"pk": graph.pk})
            )
        two_step_run.refresh_from_db()
        assert two_step_run.deleted

    def test_active_version_cannot_be_deleted(self, authenticated_client, versions):
        response = authenticated_client.delete(
            _version("graph-version-detail", versions[1])
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "active version" in response.data["result"]
        versions[1].refresh_from_db()
        assert not versions[1].deleted


SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
}


class TestPromptNodeResponseFormat:
    def _prompt(self, **fields):
        content = [{"type": "text", "text": "Return the city of {{q}} as json"}]
        messages = [{"id": "m1", "role": "user", "content": content}]
        return {"messages": messages, "model": "gpt-4o-mini", **fields}

    @pytest.fixture
    def save(self, authenticated_client, graph_version, llm_node_template):
        """Save a prompt node through both write endpoints."""

        def call(method, **fields):
            body = {
                "id": str(uuid.uuid4()),
                "type": "atomic",
                "name": "Prompt",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": self._prompt(),
            }
            url = _version("graph-version-node-create", graph_version)
            if method == "create":
                body["prompt_template"] = self._prompt(**fields)
                return authenticated_client.post(url, data=body, format="json")
            created = authenticated_client.post(url, data=body, format="json")
            assert created.status_code == status.HTTP_201_CREATED, created.data
            return authenticated_client.patch(
                f"{url}{body['id']}/",
                data={"prompt_template": self._prompt(**fields)},
                format="json",
            )

        return call

    @pytest.mark.parametrize("method", ["create", "update"])
    @pytest.mark.parametrize(
        "fields",
        [
            {"response_format": "json_schema"},
            {"response_format": "json_schema", "response_schema": {}},
            {"response_format": "string"},
            {"response_format": "xml"},
            {"response_format": {"type": "json_schema"}},
            {"response_format": {"name": "city", "schema": None}},
        ],
    )
    def test_format_that_cannot_run_is_refused(self, save, method, fields):
        response = save(method, **fields)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "response_format" in str(response.data)

    @pytest.mark.parametrize("method", ["create", "update"])
    @pytest.mark.parametrize(
        "schema,name",
        [
            (SCHEMA, "response_schema"),
            ({"id": "s-1", "name": "city", "schema": SCHEMA}, "city"),
        ],
        ids=["plain", "saved-schema"],
    )
    def test_schema_reaches_the_model_call(self, save, method, schema, name):
        from agentic_eval.core_evals.run_prompt.litellm_response import (
            _normalize_response_format,
        )

        response = save(method, response_format="json_schema", response_schema=schema)

        assert response.status_code in (200, 201), response.data
        saved = response.data["result"]["prompt_template"]["response_format"]
        assert _normalize_response_format(saved) == {
            "type": "json_schema",
            "json_schema": {"name": name, "strict": True, "schema": SCHEMA},
        }
        (output,) = [
            port
            for port in response.data["result"]["ports"]
            if port["direction"] == PortDirection.OUTPUT
        ]
        assert output["data_schema"] == SCHEMA
