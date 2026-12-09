"""Attachment writes must persist and never cross the request's tenant scope."""

import uuid
from unittest.mock import patch

import pytest

from accounts.models.workspace import Workspace, WorkspaceMembership
from agent_playground.models.graph import Graph
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.serializers.develop_dataset_contracts import (
    DatasetSettingsRequestSerializer,
)
from model_hub.tests.test_dsx_l4_dataset_behavior import _second_tenant
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

LIST_URL = "/model-hub/develops/get-datasets/"


def url(dataset):
    return f"/model-hub/develops/{dataset.id}/edit_dataset_behavior/"


@pytest.mark.parametrize("field", ["attach_agent_ids", "detach_agent_ids"])
def test_attachment_serializer_retains_canonical_ids(field):
    identity = uuid.uuid4()
    serializer = DatasetSettingsRequestSerializer(data={field: [str(identity)]})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data[field] == [identity]


@pytest.mark.parametrize(
    "value",
    [
        None,
        "not-a-list",
        ["invalid"],
        [12],
        [None],
        [str(uuid.uuid4())] * 2,
        [str(uuid.uuid4()) for _ in range(21)],
    ],
)
@pytest.mark.parametrize("field", ["attach_agent_ids", "detach_agent_ids"])
def test_attachment_serializer_refuses_invalid_lists(value, field):
    serializer = DatasetSettingsRequestSerializer(data={field: value})
    assert not serializer.is_valid()
    assert set(serializer.errors) == {field}


def test_attachment_serializer_refuses_replacement_and_unknown_fields():
    serializer = DatasetSettingsRequestSerializer(
        data={"attach_agent_ids": [], "detach_agent_ids": []}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["attach_agent_ids"] == []
    assert serializer.validated_data["detach_agent_ids"] == []
    # Whole-list replacement is not accepted: a stale list could detach others.
    for field in ("agent_ids", "agent_id"):
        serializer = DatasetSettingsRequestSerializer(data={field: [str(uuid.uuid4())]})
        assert not serializer.is_valid()
        assert serializer.errors == {field: ["Unknown field."]}


def test_attachment_serializer_refuses_attach_and_detach_of_one_agent():
    identity = str(uuid.uuid4())
    serializer = DatasetSettingsRequestSerializer(
        data={"attach_agent_ids": [identity], "detach_agent_ids": [identity]}
    )
    assert not serializer.is_valid()
    assert serializer.errors == {
        "detach_agent_ids": ["An agent can't be attached and detached in one save."]
    }


@pytest.fixture
def dataset(organization, workspace):
    return Dataset.no_workspace_objects.create(
        name=f"attachment-{uuid.uuid4().hex[:10]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
        dataset_config={"eval_recommendations": ["groundedness"]},
    )


@pytest.fixture
def graph(organization, workspace, user):
    return Graph.no_workspace_objects.create(
        name="Support agent",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )


def listed(client, dataset):
    response = client.get(LIST_URL, {"search_text": dataset.name})
    assert response.status_code == 200, response.content
    return response.data["result"]["datasets"]


@pytest.mark.django_db
def test_attachment_save_read_preserve_and_clear(auth_client, dataset, graph):
    assert listed(auth_client, dataset)[0]["agent_ids"] == []
    ids = [str(graph.id)]
    response = auth_client.put(url(dataset), {"attach_agent_ids": ids}, format="json")
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {
        "eval_recommendations": ["groundedness"],
        "agent_ids": ids,
    }
    assert listed(auth_client, dataset)[0]["agent_ids"] == ids
    assert listed(auth_client, dataset)[0]["agents"] == [
        {"id": str(graph.id), "name": "Support agent"},
    ]
    response = auth_client.put(url(dataset), {"description": "Kept"}, format="json")
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config["agent_ids"] == ids
    response = auth_client.put(url(dataset), {"attach_agent_ids": ids}, format="json")
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config["agent_ids"] == ids
    response = auth_client.put(url(dataset), {"detach_agent_ids": ids}, format="json")
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {
        "eval_recommendations": ["groundedness"],
        "agent_ids": [],
    }
    assert listed(auth_client, dataset)[0]["agent_ids"] == []


@pytest.mark.django_db
def test_other_tenant_cannot_read_write_or_attach(auth_client, dataset, graph):
    org_b, workspace_b, other = _second_tenant("Attachment isolation")
    try:
        foreign = Graph.no_workspace_objects.create(
            name="Private agent",
            organization=org_b,
            workspace=workspace_b,
            created_by=workspace_b.created_by,
        )
        assert other.get(url(dataset)).status_code == 404
        assert (
            other.put(
                url(dataset), {"detach_agent_ids": [str(graph.id)]}, format="json"
            ).status_code
            == 404
        )
        assert listed(other, dataset) == []
        response = auth_client.put(
            url(dataset),
            {"attach_agent_ids": [str(foreign.id)], "dataset_name": "Changed"},
            format="json",
        )
        assert response.status_code == 404, response.content
        dataset.refresh_from_db()
        assert dataset.name != "Changed"
        assert dataset.dataset_config == {"eval_recommendations": ["groundedness"]}
        # Even legacy, corrupt attachments must not leak another tenant's ids/names.
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
            dataset_config={"agent_ids": [str(graph.id), str(foreign.id)]}
        )
        row = listed(auth_client, dataset)[0]
        assert row["agent_ids"] == [str(graph.id)]
        assert row["agents"] == [{"id": str(graph.id), "name": graph.name}]
    finally:
        other.stop_workspace_injection()


@pytest.mark.django_db
def test_sibling_workspace_cannot_read_write_or_attach(
    auth_client,
    dataset,
    organization,
    user,
):
    from conftest import WorkspaceAwareAPIClient

    sibling = Workspace.no_workspace_objects.create(
        name=f"sibling-{uuid.uuid4().hex[:10]}",
        organization=organization,
        created_by=user,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=sibling,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    graph = Graph.no_workspace_objects.create(
        name="Sibling agent",
        organization=organization,
        workspace=sibling,
        created_by=user,
    )
    other = WorkspaceAwareAPIClient()
    other.force_authenticate(user=user)
    other.set_workspace(sibling)
    try:
        assert other.get(url(dataset)).status_code == 404
        assert (
            other.put(
                url(dataset), {"detach_agent_ids": [str(graph.id)]}, format="json"
            ).status_code
            == 404
        )
        assert listed(other, dataset) == []
    finally:
        other.stop_workspace_injection()
    response = auth_client.put(
        url(dataset), {"attach_agent_ids": [str(graph.id)]}, format="json"
    )
    assert response.status_code == 404, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"eval_recommendations": ["groundedness"]}


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["missing", "deleted", "template"])
def test_unavailable_agents_refuse_the_entire_write(auth_client, dataset, graph, kind):
    identity = graph.id
    if kind == "missing":
        identity = uuid.uuid4()
    elif kind == "deleted":
        Graph.no_workspace_objects.filter(pk=identity).update(deleted=True)
    else:
        Graph.no_workspace_objects.filter(pk=identity).update(is_template=True)
    response = auth_client.put(
        url(dataset),
        {"attach_agent_ids": [str(identity)], "description": "Must not save"},
        format="json",
    )
    assert response.status_code == 404, response.content
    dataset.refresh_from_db()
    assert dataset.description == ""
    assert dataset.dataset_config == {"eval_recommendations": ["groundedness"]}


@pytest.mark.django_db
def test_read_only_actor_cannot_change_attachments(auth_client, dataset, graph, user):
    with patch.object(type(user), "can_write_to_workspace", return_value=False):
        response = auth_client.put(
            url(dataset),
            {"attach_agent_ids": [str(graph.id)]},
            format="json",
        )
    assert response.status_code == 403, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"eval_recommendations": ["groundedness"]}


@pytest.mark.django_db
def test_deleted_agent_is_omitted_from_readback(auth_client, dataset, graph):
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        dataset_config={"agent_ids": [str(graph.id), "invalid"]}
    )
    Graph.no_workspace_objects.filter(pk=graph.pk).update(deleted=True)
    row = listed(auth_client, dataset)[0]
    assert row["agent_ids"] == []
    assert row["agents"] == []


@pytest.mark.django_db
def test_list_readback_without_attachments_issues_no_queries(
    user, organization, workspace, dataset, django_assert_num_queries
):
    from types import SimpleNamespace

    from model_hub.services.dataset_agents import attachment_readback

    legacy = Dataset.no_workspace_objects.create(
        name=f"legacy-{uuid.uuid4().hex[:10]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
        dataset_config={"agent_ids": ["not-a-uuid"]},
    )
    request = SimpleNamespace(user=user, workspace=workspace, organization=organization)
    with django_assert_num_queries(0):
        readback = attachment_readback(request, [dataset, legacy])
    assert readback == {
        dataset.id: {"agent_ids": [], "agents": []},
        legacy.id: {"agent_ids": [], "agents": []},
    }


def _graph(organization, workspace, user, name):
    return Graph.no_workspace_objects.create(
        name=name, organization=organization, workspace=workspace, created_by=user
    )


@pytest.mark.django_db
def test_stale_writer_cannot_detach_another_writers_attachment(
    auth_client, dataset, graph, organization, workspace, user
):
    second = _graph(organization, workspace, user, "Billing agent")
    third = _graph(organization, workspace, user, "Review agent")
    assert (
        auth_client.put(
            url(dataset), {"attach_agent_ids": [str(graph.id)]}, format="json"
        ).status_code
        == 200
    )
    # Writer A opened the dialog on [graph]; writer B then attaches `second`.
    response = auth_client.put(
        url(dataset), {"attach_agent_ids": [str(second.id)]}, format="json"
    )
    assert response.status_code == 200, response.content
    # A saves from its stale view: it only adds `third`.
    response = auth_client.put(
        url(dataset), {"attach_agent_ids": [str(third.id)]}, format="json"
    )
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config["agent_ids"] == [
        str(graph.id),
        str(second.id),
        str(third.id),
    ]
    # A stale detach removes only what it names.
    response = auth_client.put(
        url(dataset), {"detach_agent_ids": [str(graph.id)]}, format="json"
    )
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {
        "eval_recommendations": ["groundedness"],
        "agent_ids": [str(second.id), str(third.id)],
    }
    assert listed(auth_client, dataset)[0]["agent_ids"] == [
        str(second.id),
        str(third.id),
    ]


@pytest.mark.django_db
def test_gone_agents_can_be_detached_and_do_not_count(
    auth_client, dataset, graph, organization, workspace, user
):
    gone = _graph(organization, workspace, user, "Retired agent")
    missing = str(uuid.uuid4())
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        dataset_config={
            "eval_recommendations": ["groundedness"],
            "agent_ids": [str(gone.id), missing, str(graph.id)],
        }
    )
    Graph.no_workspace_objects.filter(pk=gone.pk).update(deleted=True)
    response = auth_client.put(
        url(dataset), {"detach_agent_ids": [str(gone.id)]}, format="json"
    )
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    # Ids that no longer name a live graph of the organization are dropped.
    assert dataset.dataset_config == {
        "eval_recommendations": ["groundedness"],
        "agent_ids": [str(graph.id)],
    }


@pytest.mark.django_db
def test_attachments_of_another_workspace_survive_a_save(
    auth_client, dataset, graph, organization, user
):
    sibling = Workspace.no_workspace_objects.create(
        name=f"kept-{uuid.uuid4().hex[:10]}",
        organization=organization,
        created_by=user,
        is_active=True,
    )
    elsewhere = _graph(organization, sibling, user, "Elsewhere agent")
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        dataset_config={"agent_ids": [str(elsewhere.id)]}
    )
    response = auth_client.put(
        url(dataset), {"attach_agent_ids": [str(graph.id)]}, format="json"
    )
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"agent_ids": [str(elsewhere.id), str(graph.id)]}
    assert listed(auth_client, dataset)[0]["agent_ids"] == [str(graph.id)]


@pytest.mark.django_db
def test_attachments_past_the_read_window_survive_a_save(
    auth_client, dataset, graph, organization, user
):
    sibling = Workspace.no_workspace_objects.create(
        name=f"kept-{uuid.uuid4().hex[:10]}",
        organization=organization,
        created_by=user,
        is_active=True,
    )
    elsewhere = _graph(organization, sibling, user, "Elsewhere agent")
    # More stored entries than the list read window; the live one comes last.
    stored = ["not-a-uuid"] * 200 + [str(elsewhere.id)]
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        dataset_config={"agent_ids": stored}
    )
    response = auth_client.put(
        url(dataset), {"attach_agent_ids": [str(graph.id)]}, format="json"
    )
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"agent_ids": [str(elsewhere.id), str(graph.id)]}


@pytest.mark.django_db
def test_attach_refuses_more_than_twenty_resulting_agents(
    auth_client, dataset, organization, workspace, user
):
    graphs = [
        _graph(organization, workspace, user, f"Agent {index}") for index in range(21)
    ]
    first = [str(item.id) for item in graphs[:20]]
    response = auth_client.put(url(dataset), {"attach_agent_ids": first}, format="json")
    assert response.status_code == 200, response.content
    response = auth_client.put(
        url(dataset),
        {"attach_agent_ids": [str(graphs[20].id)], "description": "Must not save"},
        format="json",
    )
    assert response.status_code == 400, response.content
    assert response.json()["result"] == "A dataset can be attached to up to 20 agents."
    dataset.refresh_from_db()
    assert dataset.description == ""
    assert dataset.dataset_config["agent_ids"] == first


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["ready", "processing"])
def test_dataset_table_returns_only_attachments_this_workspace_can_see(
    auth_client, dataset, graph, organization, user, state
):
    sibling = Workspace.no_workspace_objects.create(
        name=f"copied-from-{uuid.uuid4().hex[:10]}",
        organization=organization,
        created_by=user,
        is_active=True,
    )
    elsewhere = _graph(organization, sibling, user, "Elsewhere agent")
    config = {
        "eval_recommendations": ["groundedness"],
        "agent_ids": [str(elsewhere.id), str(graph.id), str(uuid.uuid4())],
    }
    if state == "processing":
        config["file_processing_status"] = "processing"
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(dataset_config=config)
    response = auth_client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")
    assert response.status_code == 200, response.content
    assert response.json()["result"]["dataset_config"] == {
        **config,
        "agent_ids": [str(graph.id)],
    }
    dataset.refresh_from_db()
    assert dataset.dataset_config == config


@pytest.mark.django_db
def test_dataset_table_without_attachments_keeps_its_config(auth_client, dataset):
    response = auth_client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")
    assert response.status_code == 200, response.content
    assert response.json()["result"]["dataset_config"] == {
        "eval_recommendations": ["groundedness"]
    }


@pytest.mark.django_db
def test_hidden_attachments_do_not_count_toward_the_visible_limit(
    auth_client, dataset, graph, organization, user
):
    source = Workspace.no_workspace_objects.create(
        name=f"source-{uuid.uuid4().hex[:10]}",
        organization=organization,
        created_by=user,
        is_active=True,
    )
    hidden = [
        str(_graph(organization, source, user, f"Source agent {index}").id)
        for index in range(20)
    ]
    # A copy keeps the source workspace's 20 attachments, invisible here.
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        dataset_config={"agent_ids": hidden}
    )
    response = auth_client.put(
        url(dataset), {"attach_agent_ids": [str(graph.id)]}, format="json"
    )
    assert response.status_code == 200, response.content
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"agent_ids": [*hidden, str(graph.id)]}
    assert listed(auth_client, dataset)[0]["agent_ids"] == [str(graph.id)]
