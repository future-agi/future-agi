"""Request body contracts of the dataset-sourced eval task and OTLP test routes.

Each POST documents its request body in the generated Swagger from the same
serializer that validates it at runtime.
"""

import uuid

import pytest
from django.urls import path, reverse
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator

from tracer.views.eval_task_dataset_source import (
    EvalTaskDatasetRunView,
    EvalTaskDatasetSourceCreateView,
)
from tracer.views.otlp_forwarding import ProjectOtlpForwardingTestView

# The three routes as tracer/urls.py serves them.
ROUTES = [
    path(
        "tracer/eval-task/dataset-source/",
        EvalTaskDatasetSourceCreateView.as_view(),
    ),
    path(
        "tracer/eval-task/<uuid:task_id>/dataset-run/",
        EvalTaskDatasetRunView.as_view(),
    ),
    path(
        "tracer/project/<uuid:project_id>/otlp-forwarding/test/",
        ProjectOtlpForwardingTestView.as_view(),
    ),
]


def _schema():
    return OpenAPISchemaGenerator(
        info=openapi.Info(title="Tracer request contracts", default_version="v1"),
        patterns=ROUTES,
    ).get_schema(public=True)


def _request_body(schema, route_suffix):
    """The POST body schema of the one path ending in route_suffix, resolved."""
    (operation,) = [
        item["post"]
        for key, item in schema["paths"].items()
        if key.endswith(route_suffix)
    ]
    bodies = [
        parameter["schema"]
        for parameter in operation.get("parameters", [])
        if parameter["in"] == "body" and parameter.get("schema")
    ]
    assert len(bodies) == 1, f"{route_suffix} has no request body schema"
    body = bodies[0]
    ref = body.get("$ref")
    if ref:
        body = schema["definitions"][ref.rsplit("/", 1)[-1]]
    return body


@pytest.mark.unit
def test_dataset_source_documents_its_request_body():
    body = _request_body(_schema(), "/eval-task/dataset-source/")

    assert body["required"] == ["dataset_id"]
    assert set(body["properties"]) == {
        "task_id",
        "name",
        "project",
        "evals",
        "dataset_id",
        "dataset_name",
        "dataset_version_id",
        "row_ids",
        "column_mapping",
        "run_immediately",
    }


@pytest.mark.unit
def test_dataset_run_documents_its_request_body():
    body = _request_body(_schema(), "/dataset-run/")

    assert "required" not in body
    assert set(body["properties"]) == {"row_ids", "force_rescore"}


@pytest.mark.unit
def test_otlp_test_ping_documents_an_empty_request_body():
    body = _request_body(_schema(), "/otlp-forwarding/test/")

    assert body["type"] == "object"
    assert body["properties"] == {}
    assert body["additionalProperties"] is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_otlp_test_ping_with_a_body_is_a_bad_request(auth_client, project):
    """The body is checked before the view runs: without the request
    serializer this project, which has no destination, is a 400 that says so
    instead."""
    url = reverse("project-otlp-forwarding-test", kwargs={"project_id": project.id})

    response = auth_client.post(url, {"endpoint_url": "x"}, format="json")

    assert response.status_code == 400
    assert b"This endpoint does not accept a request body." in response.content


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_dataset_source_without_a_dataset_is_a_bad_request(auth_client):
    """Guards existing behaviour: passes with or without the request
    serializer on the decorator, since the view validated the body itself."""
    response = auth_client.post(reverse("eval-task-dataset-source"), {}, format="json")

    assert response.status_code == 400
    assert b"dataset_id" in response.content


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_dataset_run_with_no_body_reaches_the_task_lookup(auth_client):
    """Guards existing behaviour: an empty body is valid, so an unknown task
    is 404."""
    url = reverse("eval-task-dataset-run", kwargs={"task_id": uuid.uuid4()})

    response = auth_client.post(url, format="json")

    assert response.status_code == 404
    assert b"Eval task not found" in response.content
