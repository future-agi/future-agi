"""Tests for clamping out-of-range pages on the annotation queue list endpoint."""

import pytest
from rest_framework import status

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import QueueItemSourceType

QUEUE_URL = "/model-hub/annotation-queues/"
LABEL_URL = "/model-hub/annotations-labels/"


def _create_label(auth_client, name="Pagination Label"):
    payload = {
        "name": name,
        "type": "categorical",
        "settings": {
            "options": [{"label": "A"}, {"label": "B"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    }
    auth_client.post(LABEL_URL, payload, format="json")
    resp = auth_client.get(LABEL_URL, {"search": name})
    return resp.data["results"][0]["id"]


@pytest.mark.django_db
class TestAnnotationQueueListPaginationClamp:
    def test_list_page_past_end_returns_last_page(self, auth_client):
        label_id = str(_create_label(auth_client))
        for idx in range(11):
            resp = auth_client.post(
                QUEUE_URL,
                {"name": f"Queue {idx:02d}", "label_ids": [label_id]},
                format="json",
            )
            assert resp.status_code == status.HTTP_201_CREATED

        page2 = auth_client.get(
            QUEUE_URL, {"page": 2, "limit": 10, "archived": "false"}
        )
        assert page2.status_code == status.HTTP_200_OK
        assert page2.data["count"] == 11
        assert len(page2.data["results"]) == 1
        archived_id = page2.data["results"][0]["id"]

        delete_resp = auth_client.delete(f"{QUEUE_URL}{archived_id}/")
        assert delete_resp.status_code in (
            status.HTTP_200_OK,
            status.HTTP_204_NO_CONTENT,
        )

        clamped = auth_client.get(
            QUEUE_URL, {"page": 2, "limit": 10, "archived": "false"}
        )
        assert clamped.status_code == status.HTTP_200_OK
        assert clamped.data["current_page"] == 1
        assert clamped.data["total_pages"] == 1
        assert clamped.data["count"] == 10
        assert all(row["id"] != archived_id for row in clamped.data["results"])

        page0 = auth_client.get(
            QUEUE_URL, {"page": 0, "limit": 10, "archived": "false"}
        )
        assert page0.status_code == status.HTTP_200_OK
        assert page0.data["current_page"] == 1

    def test_list_non_numeric_page_still_404(self, auth_client):
        resp = auth_client.get(QUEUE_URL, {"page": "abc", "limit": 10})
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_items_page_past_end_still_404(self, auth_client, organization, workspace):
        queue = AnnotationQueue.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            name="Items Pagination Queue",
        )
        for idx in range(2):
            QueueItem.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                queue=queue,
                source_type=QueueItemSourceType.TRACE,
                order=idx,
            )

        resp = auth_client.get(
            f"{QUEUE_URL}{queue.id}/items/", {"page": 3, "limit": 1}
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND
