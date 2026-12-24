"""What deleting a prompt does to the Playground agents that use it.

A saved version keeps its step: it opens, runs from the text it stored, and can
be edited further. Only a draft loses the step, and the prompt's detail names
the agents, so the delete dialog can say so before anything is deleted.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from agent_playground.models.choices import GraphVersionStatus, NodeType
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.prompt_template_node import PromptTemplateNode
from agent_playground.services.engine.runners.llm_prompt import LLMPromptRunner
from agent_playground.services.node_crud import cascade_soft_delete_node
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.experiment_submit import native_graph_plan

BULK_DELETE = "/model-hub/prompt-templates/bulk-delete/"
SAVED = [GraphVersionStatus.ACTIVE, GraphVersionStatus.INACTIVE]
MESSAGES = [
    {"id": "m1", "role": "user", "content": [{"type": "text", "text": "Say hello"}]}
]


def _prompt_url(prompt):
    return f"/model-hub/prompt-templates/{prompt.pk}/"


def _version_url(version):
    return reverse(
        "graph-version-detail",
        kwargs={"pk": version.graph_id, "version_id": version.pk},
    )


@pytest.fixture
def stored_prompt(prompt_version):
    prompt_version.prompt_config_snapshot = {
        "messages": MESSAGES,
        "configuration": {"model": "gpt-4o-mini"},
    }
    prompt_version.is_draft = False
    prompt_version.save()
    return prompt_version


@pytest.fixture
def add_step(db, llm_node_template, prompt_template, stored_prompt):
    def add(version, name="llm_prompt_node_1"):
        node = Node(
            graph_version=version,
            node_template=llm_node_template,
            type=NodeType.ATOMIC,
            name=name,
            config={},
            position={"x": 0, "y": 0},
        )
        node.save(skip_validation=True)
        PromptTemplateNode.no_workspace_objects.create(
            node=node, prompt_template=prompt_template, prompt_version=stored_prompt
        )
        return node

    return add


@pytest.fixture
def saved_step(graph_version, add_step):
    """A step in a version with the given status."""

    def make(version_status):
        node = add_step(graph_version)
        GraphVersion.no_workspace_objects.filter(pk=graph_version.pk).update(
            status=version_status
        )
        graph_version.refresh_from_db()
        return node

    return make


def _delete_prompt(client, prompt):
    response = client.post(BULK_DELETE, {"ids": [str(prompt.pk)]}, format="json")
    assert response.status_code == status.HTTP_200_OK
    assert PromptTemplate._base_manager.get(pk=prompt.pk).deleted is True


def _opened_nodes(client, version):
    response = client.get(_version_url(version))
    assert response.status_code == status.HTTP_200_OK
    return response.data["result"]["nodes"]


@pytest.mark.parametrize("version_status", SAVED)
def test_saved_version_keeps_and_runs_its_step_after_the_prompt_is_deleted(
    authenticated_client,
    organization,
    workspace,
    graph_version,
    prompt_template,
    saved_step,
    version_status,
):
    node = saved_step(version_status)

    _delete_prompt(authenticated_client, prompt_template)

    (opened,) = _opened_nodes(authenticated_client, graph_version)
    assert opened["name"] == "llm_prompt_node_1"
    assert opened["prompt_template"]["messages"] == MESSAGES
    with patch(
        "agent_playground.services.engine.runners.llm_prompt.RunPrompt"
    ) as run_prompt:
        run_prompt.return_value.litellm_response.return_value = ("Hello", {})
        result = LLMPromptRunner().run(
            {},
            {},
            {
                "node_id": str(node.pk),
                "organization_id": str(organization.pk),
                "workspace_id": str(workspace.pk),
            },
        )
    assert result == {"response": "Hello"}
    assert "Say hello" in str(run_prompt.call_args.kwargs["messages"])
    # What the step's drawer is answered, so it can say the prompt is gone.
    versions = "/model-hub/prompt-history-executions/"
    version_id = opened["prompt_template"]["prompt_version_id"]
    assert (
        authenticated_client.get(
            versions, {"template_id": str(prompt_template.pk)}
        ).status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert (
        authenticated_client.get(f"{versions}{version_id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_an_experiment_says_why_it_cannot_use_such_a_version(
    authenticated_client, dataset, graph_version, prompt_template, saved_step
):
    """An experiment pins every prompt it runs, so it refuses, in plain words."""
    saved_step(GraphVersionStatus.ACTIVE)
    _delete_prompt(authenticated_client, prompt_template)

    with pytest.raises(RunWriteError, match="has a step whose prompt was deleted"):
        native_graph_plan(
            SimpleNamespace(graph_version_id=graph_version.pk),
            SimpleNamespace(experiment=SimpleNamespace(dataset=dataset)),
        )


def test_a_draft_loses_the_step(
    authenticated_client, graph_version, prompt_template, saved_step
):
    saved_step(GraphVersionStatus.DRAFT)

    _delete_prompt(authenticated_client, prompt_template)

    assert _opened_nodes(authenticated_client, graph_version) == []


def test_a_saved_version_emptied_before_the_change_still_opens(
    authenticated_client, graph_version, prompt_template, saved_step
):
    """Existing customers have versions whose step went with its prompt."""
    node = saved_step(GraphVersionStatus.ACTIVE)
    cascade_soft_delete_node(node)
    now = timezone.now()
    PromptVersion.no_workspace_objects.filter(original_template=prompt_template).update(
        deleted=True, deleted_at=now
    )
    PromptTemplate.no_workspace_objects.filter(pk=prompt_template.pk).update(
        deleted=True, deleted_at=now
    )

    assert _opened_nodes(authenticated_client, graph_version) == []


def _copy_of(node):
    """The step as the page sends it back in a new version."""
    prompt = node["prompt_template"]
    return {
        "id": str(uuid.uuid4()),
        "type": node["type"],
        "name": node["name"],
        "node_template_id": str(node["node_template_id"]),
        "position": node["position"],
        "config": {},
        "prompt_template": {
            "prompt_template_id": str(prompt["prompt_template_id"]),
            "prompt_version_id": str(prompt["prompt_version_id"]),
            "messages": prompt["messages"],
            "model": prompt["model"],
        },
    }


def test_editing_a_saved_version_gives_the_step_a_prompt_of_its_own(
    authenticated_client, graph, graph_version, prompt_template, saved_step
):
    saved_step(GraphVersionStatus.ACTIVE)
    _delete_prompt(authenticated_client, prompt_template)
    (opened,) = _opened_nodes(authenticated_client, graph_version)

    response = authenticated_client.post(
        reverse("graph-versions", kwargs={"pk": graph.pk}),
        {"nodes": [_copy_of(opened)]},
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.data
    (copied,) = response.data["result"]["nodes"]
    prompt = copied["prompt_template"]
    assert prompt["messages"] == MESSAGES
    assert prompt["prompt_template_id"] != prompt_template.pk
    own = PromptTemplate.no_workspace_objects.get(pk=prompt["prompt_template_id"])
    assert (own.name, own.workspace_id) == ("llm_prompt_node_1", graph.workspace_id)
    # The deleted prompt stays deleted.
    assert PromptTemplate._base_manager.get(pk=prompt_template.pk).deleted is True


def test_a_deleted_prompt_of_another_organization_is_still_refused(
    authenticated_client, graph, graph_version, prompt_template, saved_step
):
    saved_step(GraphVersionStatus.ACTIVE)
    (opened,) = _opened_nodes(authenticated_client, graph_version)
    foreign = PromptTemplate.no_workspace_objects.create(
        name="Foreign", organization=Organization.objects.create(name="Other")
    )
    PromptTemplate.no_workspace_objects.filter(pk=foreign.pk).update(deleted=True)
    payload = _copy_of(opened)
    payload["prompt_template"]["prompt_template_id"] = str(foreign.pk)

    response = authenticated_client.post(
        reverse("graph-versions", kwargs={"pk": graph.pk}),
        {"nodes": [payload]},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Prompt template not found" in str(response.data)


def test_the_prompt_detail_names_the_agents_that_use_it(
    authenticated_client,
    organization,
    workspace,
    user,
    graph,
    graph_version,
    prompt_template,
    add_step,
):
    url = _prompt_url(prompt_template)
    assert authenticated_client.get(url).data["used_by_agents"] == []

    # Two steps and a second version of one agent name it once.
    add_step(graph_version)
    add_step(graph_version, name="second")
    saved = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=2, status=GraphVersionStatus.INACTIVE
    )
    add_step(saved)
    other = Graph.no_workspace_objects.create(
        name="A helper", organization=organization, workspace=workspace, created_by=user
    )
    add_step(
        GraphVersion.no_workspace_objects.create(
            graph=other, version_number=1, status=GraphVersionStatus.DRAFT
        )
    )
    deleted = Graph.no_workspace_objects.create(
        name="Gone", organization=organization, workspace=workspace, created_by=user
    )
    add_step(
        GraphVersion.no_workspace_objects.create(
            graph=deleted, version_number=1, status=GraphVersionStatus.DRAFT
        )
    )
    Graph.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)

    assert authenticated_client.get(url).data["used_by_agents"] == [
        {"id": str(other.pk), "name": "A helper"},
        {"id": str(graph.pk), "name": graph.name},
    ]


def test_an_agent_of_another_workspace_is_not_named(
    authenticated_client,
    sibling_workspace_active_graph_version,
    prompt_template,
    add_step,
):
    add_step(sibling_workspace_active_graph_version)

    response = authenticated_client.get(_prompt_url(prompt_template))

    assert response.data["used_by_agents"] == []
