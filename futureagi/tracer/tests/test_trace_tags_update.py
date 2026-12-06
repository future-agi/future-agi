"""PATCH /tracer/trace/{id}/tags/ (TraceView.update_tags).

The endpoint stores a list of tag names (``TraceTagsUpdateSerializer``). The
UI keeps tags as ``{name, color}`` objects and must send only the names; an
object payload is rejected with 400 and leaves the stored tags untouched.
"""

import pytest
from rest_framework import status


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestTraceTagsUpdate:
    def test_saves_tag_names(self, auth_client, trace):
        response = auth_client.patch(
            f"/tracer/trace/{trace.id}/tags/",
            {"tags": ["prod", "need improvement"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        trace.refresh_from_db()
        assert trace.tags == ["prod", "need improvement"]

    def test_clears_tags_with_an_empty_list(self, auth_client, trace):
        trace.tags = ["prod"]
        trace.save(update_fields=["tags"])

        response = auth_client.patch(
            f"/tracer/trace/{trace.id}/tags/", {"tags": []}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        trace.refresh_from_db()
        assert trace.tags == []

    def test_rejects_tag_objects_without_saving(self, auth_client, trace):
        trace.tags = ["prod"]
        trace.save(update_fields=["tags"])

        response = auth_client.patch(
            f"/tracer/trace/{trace.id}/tags/",
            {"tags": [{"name": "need improvement", "color": "#EF4444"}]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Not a valid string" in response.content.decode()
        trace.refresh_from_db()
        assert trace.tags == ["prod"]

    def test_saves_when_the_project_matches(self, auth_client, trace):
        response = auth_client.patch(
            f"/tracer/trace/{trace.id}/tags/",
            {"tags": ["prod", "vip"], "project_id": str(trace.project_id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        trace.refresh_from_db()
        assert trace.tags == ["prod", "vip"]

    # The client read the tags from another project's copy of this trace id,
    # so they must not replace this row's list.
    def test_rejects_another_projects_trace_without_saving(
        self, auth_client, trace, observe_project
    ):
        trace.tags = ["prod"]
        trace.save(update_fields=["tags"])

        response = auth_client.patch(
            f"/tracer/trace/{trace.id}/tags/",
            {"tags": ["vip"], "project_id": str(observe_project.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Trace not found" in response.content.decode()
        trace.refresh_from_db()
        assert trace.tags == ["prod"]
