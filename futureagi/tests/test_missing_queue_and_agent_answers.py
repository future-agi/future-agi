"""What the server answers for a queue, item or playground agent it cannot find.

The annotate page and the agent playground tell "not found" from a failed load
by the status, so each of these reads answers 404 with the shared envelope.
"""

import uuid

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import AnnotationQueue

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

QUEUES = "/model-hub/annotation-queues/"
GRAPHS = "/agent-playground/graphs/"


def _assert_not_found(response):
    body = response.json()
    assert response.status_code == 404, body
    assert body["status"] is False
    assert body["type"] == "not_found"
    assert body["detail"] == body["message"] == body["result"]
    return body["detail"]


@pytest.fixture
def second_workspace(organization, user):
    return Workspace.objects.create(
        name="Second queue workspace", organization=organization, created_by=user
    )


def test_a_queue_of_another_workspace_and_a_deleted_one_are_not_found(
    auth_client, organization, workspace, second_workspace
):
    other = AnnotationQueue.no_workspace_objects.create(
        name="Other queue", organization=organization, workspace=second_workspace
    )
    deleted = AnnotationQueue.no_workspace_objects.create(
        name="Deleted queue", organization=organization, workspace=workspace
    )
    deleted.delete()

    for queue in (other, deleted):
        assert _assert_not_found(auth_client.get(f"{QUEUES}{queue.id}/")) == (
            "No AnnotationQueue matches the given query."
        )


def test_a_missing_item_of_a_queue_is_not_found(auth_client, organization, workspace):
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Queue", organization=organization, workspace=workspace
    )

    response = auth_client.get(
        f"{QUEUES}{queue.id}/items/{uuid.uuid4()}/annotate-detail/"
    )

    assert _assert_not_found(response) == "Queue item not found."


def test_a_missing_playground_agent_and_version_are_not_found(auth_client):
    created = auth_client.post(GRAPHS, {"name": "Support agent"}, format="json")
    assert created.status_code in (200, 201), created.content
    graph_id = created.json()["result"]["id"]

    missing = auth_client.get(f"{GRAPHS}{uuid.uuid4()}/")
    assert _assert_not_found(missing) == "Graph not found."
    version = auth_client.get(f"{GRAPHS}{graph_id}/versions/{uuid.uuid4()}/")
    assert _assert_not_found(version) == "Version not found."
    malformed = auth_client.get(f"{GRAPHS}not-an-id/")
    assert _assert_not_found(malformed) == "Graph not found."
