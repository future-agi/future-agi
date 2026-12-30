"""The prompt behind an LLM node never takes the name of another prompt, and a
workbench prompt a node links to keeps its own.

Prompts are fetched by name, so a second one with the same name, or a new name
for the workbench prompt, would make that one unreachable for the SDK.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import close_old_connections, connection, transaction

from agent_playground.models.node import Node
from agent_playground.services.node_crud import create_node
from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers.prompt_template import lock_prompt_name

pytestmark = pytest.mark.django_db

PROMPT = {
    "messages": [
        {
            "id": "msg-0",
            "role": "user",
            "content": [{"type": "text", "text": "Say {{greeting}}"}],
        }
    ]
}


@pytest.fixture
def production_prompt(organization, workspace, user):
    """A workbench prompt whose v1 has the label ``production``."""
    template = PromptTemplate.no_workspace_objects.create(
        name="prod-p", organization=organization, workspace=workspace, created_by=user
    )
    version = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
        is_draft=False,
        prompt_config_snapshot={"messages": [], "configuration": {}},
        variable_names={},
    )
    label = PromptLabel.no_workspace_objects.create(
        name="production",
        type=LabelTypeChoices.CUSTOM.value,
        organization=organization,
        workspace=workspace,
    )
    version.labels.add(label)
    return template


@pytest.fixture
def assert_reachable(authenticated_client, production_prompt):
    """Check that both by-name endpoints still answer with the production prompt."""

    def check():
        for path, query in (
            ("prompt-labels/get-by-name/", {"label": "production"}),
            ("prompt-labels/get-by-name/", {"version": "v1"}),
            ("prompt-templates/get-template-by-name/", {}),
        ):
            found = authenticated_client.get(
                f"/model-hub/{path}", {"name": "prod-p", **query}
            )
            assert found.status_code == 200, found.content
            body = found.json()
            result = body.get("result", body)
            assert result["id"] == str(production_prompt.id)

    return check


@pytest.fixture
def add_node(authenticated_client, graph, graph_version, llm_node_template):
    """Add an LLM node through the API and return the node as the API answers it."""

    def add(name, **prompt):
        response = authenticated_client.post(
            f"/agent-playground/graphs/{graph.id}/versions/{graph_version.id}/nodes/",
            {
                "id": str(uuid.uuid4()),
                "type": "atomic",
                "name": name,
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {**PROMPT, **prompt},
            },
            format="json",
        )
        assert response.status_code == 201, response.content
        return response.json()["result"]

    return add


def _prompt_of(node):
    return PromptTemplate.no_workspace_objects.get(
        id=node["prompt_template"]["prompt_template_id"]
    )


def test_node_named_like_a_production_prompt_leaves_it_reachable(
    authenticated_client, graph, production_prompt, add_node, assert_reachable
):
    node = add_node("prod-p")

    assert node["name"] == "prod-p"
    assert _prompt_of(node).name.startswith("prod-p (agent node ")
    assert_reachable()

    deleted = authenticated_client.delete(f"/agent-playground/graphs/{graph.id}/")
    assert deleted.status_code in (200, 204), deleted.content
    assert_reachable()


def test_node_prompt_takes_the_node_name_when_it_is_free(add_node):
    node = add_node("free-name")

    assert _prompt_of(node).name == "free-name"


def test_long_taken_name_still_fits_the_column(production_prompt, add_node):
    PromptTemplate.no_workspace_objects.filter(id=production_prompt.id).update(
        name="x" * 255
    )

    node = add_node("x" * 255)

    assert _prompt_of(node).name.startswith("x" * 255 + " (agent node ")


def test_node_that_uses_the_production_prompt_makes_no_second_one(
    production_prompt, add_node, assert_reachable
):
    node = add_node("prod-p", prompt_template_id=str(production_prompt.id))

    assert _prompt_of(node) == production_prompt
    assert PromptTemplate.no_workspace_objects.filter(name="prod-p").count() == 1
    assert_reachable()


def test_renaming_a_node_to_a_taken_name_renames_only_the_node(
    authenticated_client,
    graph,
    graph_version,
    production_prompt,
    add_node,
    assert_reachable,
):
    node = add_node("draft-p")
    url = (
        f"/agent-playground/graphs/{graph.id}/versions/{graph_version.id}"
        f"/nodes/{node['id']}/"
    )

    taken = authenticated_client.patch(url, {"name": "prod-p"}, format="json")

    assert taken.status_code == 200, taken.content
    assert taken.json()["result"]["name"] == "prod-p"
    assert _prompt_of(node).name == "draft-p"
    assert_reachable()

    free = authenticated_client.patch(url, {"name": "other-p"}, format="json")
    assert free.status_code == 200, free.content
    assert _prompt_of(node).name == "other-p"


@pytest.fixture
def save_node(authenticated_client, graph, graph_version):
    """Save a node as the drawer does: always with its name and its prompt."""

    def save(node, name, version_id=graph_version.id):
        linked = node["prompt_template"]
        response = authenticated_client.patch(
            f"/agent-playground/graphs/{graph.id}/versions/{version_id}"
            f"/nodes/{node['id']}/",
            {
                "name": name,
                "prompt_template": {
                    **PROMPT,
                    "prompt_template_id": linked["prompt_template_id"],
                    "prompt_version_id": linked["prompt_version_id"],
                    "save_prompt_version": False,
                },
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        assert response.json()["result"]["name"] == name
        return response.json()["result"]

    return save


@pytest.mark.parametrize(
    ("prompt_name", "node_name", "saved_as"),
    [
        ("Support Reply Bot", "support_reply_bot", "support_reply_bot"),
        ("prod-prompt", "prod_prompt", "prod_prompt"),
        ("qa_judge_v2", "qa_judge_v2", "judge"),
    ],
    ids=["unedited", "unedited-dash", "node-renamed"],
)
def test_saving_a_node_never_renames_the_workbench_prompt_it_links_to(
    authenticated_client,
    production_prompt,
    add_node,
    save_node,
    prompt_name,
    node_name,
    saved_as,
):
    variables = {"greeting": ["Hello", "Hi"], "customer": ["Ada"]}
    production_prompt.name = prompt_name
    production_prompt.variable_names = variables
    production_prompt.save()
    version = PromptVersion.no_workspace_objects.get(
        original_template=production_prompt
    )

    def fetch():
        answers = [
            authenticated_client.get(f"/model-hub/{path}", {"name": prompt_name, **q})
            for path, q in (
                ("prompt-labels/get-by-name/", {"label": "production"}),
                ("prompt-templates/get-template-by-name/", {}),
            )
        ]
        assert [answer.status_code for answer in answers] == [200, 200]
        bodies = [answer.json() for answer in answers]
        fields = ("id", "name", "version", "prompt_config", "variable_names")
        return [
            {field: body.get("result", body)[field] for field in fields}
            for body in bodies
        ]

    before = fetch()
    node = add_node(
        node_name,
        prompt_template_id=str(production_prompt.id),
        prompt_version_id=str(version.id),
    )

    node = save_node(node, node_name)
    save_node(node, saved_as)

    assert _prompt_of(node) == production_prompt
    assert PromptTemplate.objects.get(id=production_prompt.id).name == prompt_name
    assert fetch() == before
    production_prompt.refresh_from_db()
    assert production_prompt.variable_names == variables


def test_a_copy_of_a_workbench_prompt_leaves_it_untouched(
    production_prompt, add_node, save_node, assert_reachable
):
    """The import sends no prompt id, so the node gets a prompt of its own."""
    before = PromptTemplate.no_workspace_objects.filter(id=production_prompt.id)
    row = before.values().get()

    node = save_node(add_node("prod_p", prompt_template_id=None), "prod_p")

    assert _prompt_of(node) != production_prompt
    assert before.values().get() == row
    assert (
        PromptVersion.no_workspace_objects.filter(
            original_template=production_prompt
        ).count()
        == 1
    )
    assert_reachable()


def test_saving_a_node_without_renaming_it_keeps_the_name_given_in_the_workbench(
    add_node, save_node
):
    node = add_node("llm_prompt_1")
    PromptTemplate.no_workspace_objects.filter(id=_prompt_of(node).id).update(
        name="Refund Helper"
    )

    save_node(node, "llm_prompt_1")

    assert _prompt_of(node).name == "Refund Helper"


def test_the_prompt_a_node_made_follows_its_name_in_a_new_version(
    authenticated_client, graph, llm_node_template, add_node, save_node
):
    prompt = add_node("llm_prompt_1")["prompt_template"]
    created = authenticated_client.post(
        f"/agent-playground/graphs/{graph.id}/versions/",
        {
            "status": "draft",
            "nodes": [
                {
                    "id": str(uuid.uuid4()),
                    "type": "atomic",
                    "name": "llm_prompt_1",
                    "node_template_id": str(llm_node_template.id),
                    "prompt_template": {
                        **PROMPT,
                        "prompt_template_id": prompt["prompt_template_id"],
                        "prompt_version_id": prompt["prompt_version_id"],
                    },
                }
            ],
        },
        format="json",
    )
    assert created.status_code == 201, created.content
    version = created.json()["result"]

    node = save_node(version["nodes"][0], "summarizer", version_id=version["id"])

    assert node["prompt_template"]["prompt_template_id"] == prompt["prompt_template_id"]
    assert _prompt_of(node).name == "summarizer"


def test_saving_a_version_leaves_the_production_prompt_reachable(
    authenticated_client, graph, llm_node_template, production_prompt, assert_reachable
):
    node_id = str(uuid.uuid4())
    response = authenticated_client.post(
        f"/agent-playground/graphs/{graph.id}/versions/",
        {
            "status": "draft",
            "nodes": [
                {
                    "id": node_id,
                    "type": "atomic",
                    "name": "prod-p",
                    "node_template_id": str(llm_node_template.id),
                    "prompt_template": PROMPT,
                }
            ],
        },
        format="json",
    )

    assert response.status_code == 201, response.content
    assert Node.no_workspace_objects.get(id=node_id).name == "prod-p"
    assert_reachable()


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql", reason="advisory locks are PostgreSQL's"
)
def test_node_write_does_not_wait_for_a_request_that_gives_out_its_name(
    graph_version, llm_node_template, user, organization, workspace
):
    """Node writes hold row locks, so waiting for a name could deadlock."""

    def add():
        close_old_connections()
        try:
            data = {
                "id": uuid.uuid4(),
                "type": "atomic",
                "name": "prod-p",
                "node_template_id": llm_node_template.id,
                "prompt_template": PROMPT,
            }
            node, _ = create_node(graph_version, data, user, organization, workspace)
            return node.prompt_template_node.prompt_template.name
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        lock_prompt_name(organization, "prod-p")
        name = pool.submit(add).result(timeout=30)

    assert name.startswith("prod-p (agent node ")
