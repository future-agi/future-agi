import pytest
from rest_framework import status

pytestmark = [pytest.mark.django_db, pytest.mark.api]

MALFORMED_UUID_400_OR_404_PATHS = [
    "/tracer/dataset/not-a-uuid/",
    "/tracer/custom-eval-config/not-a-uuid/",
    "/tracer/project-version/not-a-uuid/",
    "/tracer/user-alerts/not-a-uuid/",
    "/model-hub/projects/not-a-uuid/automation-rules/",
    "/model-hub/projects/not-a-uuid/automation-rules/not-a-uuid/",
]

MALFORMED_UUID_404_PATHS = [
    "/agent-playground/graphs/not-a-uuid/referenceable-graphs/",
    "/model-hub/eval-groups/not-a-uuid/",
    "/model-hub/experiments/not-a-uuid/download/",
    "/tracer/replay-session/not-a-uuid/",
    "/tracer/trace-error-task/not-a-uuid/",
    "/tracer/trace-session/not-a-uuid/eval_logs/",
]

BROKEN_JSON_POST_PATHS = [
    "/agent-playground/graphs/",
    "/model-hub/feedback/",
    "/model-hub/feedback/submit-feedback/",
    "/model-hub/prompt-templates/bulk-delete/",
    "/model-hub/eval-groups/apply-eval-group/",
    "/model-hub/eval-groups/edit-eval-list/",
    "/tracer/custom-eval-config/get_custom_eval_by_name/",
    "/tracer/custom-eval-config/run_evaluation/",
    "/tracer/dataset/add_to_new_dataset/",
    "/tracer/dataset/add_to_existing_dataset/",
    "/tracer/observation-span/create_otel_span/",
]


@pytest.mark.parametrize("path", MALFORMED_UUID_400_OR_404_PATHS)
def test_malformed_uuid_returns_json_client_error(auth_client, path):
    response = auth_client.get(path)

    assert response.status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_404_NOT_FOUND,
    )
    assert response["Content-Type"].startswith("application/json")
    body = response.json()
    assert body["status"] is False


@pytest.mark.parametrize("path", MALFORMED_UUID_404_PATHS)
def test_malformed_uuid_handler_returns_json_not_found(auth_client, path):
    response = auth_client.get(path)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response["Content-Type"].startswith("application/json")
    body = response.json()
    assert body["status"] is False


@pytest.mark.parametrize("path", BROKEN_JSON_POST_PATHS)
def test_broken_json_post_returns_400_parse_error(auth_client, path):
    response = auth_client.post(
        path,
        data='{"name": ',
        content_type="application/json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response["Content-Type"].startswith("application/json")
    body = response.json()
    assert body["status"] is False
    assert body["code"] == "parse_error"
    assert "JSON parse error" in body["message"]
