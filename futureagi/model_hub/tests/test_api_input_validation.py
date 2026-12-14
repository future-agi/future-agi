"""Regression tests for REST API input validation on annotation queues and run-prompt config."""

import json
import uuid

import pytest
from rest_framework import status

pytestmark = pytest.mark.django_db

FOR_SOURCE_URL = "/model-hub/annotation-queues/for-source/"
RUN_PROMPT_CONFIG_URL = "/model-hub/develops/retrieve_run_prompt_column_config/"


@pytest.mark.parametrize(
    "source_type",
    ["trace", "dataset_row", "prototype_run", "call_execution", "trace_session"],
)
def test_queue_for_source_rejects_non_uuid_source_id_with_400(auth_client, source_type):
    response = auth_client.get(
        f"{FOR_SOURCE_URL}?source_type={source_type}&source_id=not-a-uuid"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data


def test_queue_for_source_rejects_non_uuid_in_sources_list_with_400(auth_client):
    sources = json.dumps([{"source_type": "trace", "source_id": "not-a-uuid"}])
    response = auth_client.get(FOR_SOURCE_URL, {"sources": sources})
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data


def test_queue_for_source_keeps_accepting_non_uuid_observation_span(auth_client):
    response = auth_client.get(
        f"{FOR_SOURCE_URL}?source_type=observation_span&source_id=span-123"
    )
    assert response.status_code == status.HTTP_200_OK, response.data


def test_queue_for_source_accepts_valid_uuid_source_id(auth_client):
    response = auth_client.get(
        f"{FOR_SOURCE_URL}?source_type=trace&source_id={uuid.uuid4()}"
    )
    assert response.status_code == status.HTTP_200_OK, response.data


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?column_id=",
        "?column_id=%20%20",
        "?column_id=not-a-uuid",
        "?column_id=null",
    ],
)
def test_retrieve_run_prompt_column_config_invalid_or_missing_column_id_returns_400(
    auth_client, query
):
    response = auth_client.get(f"{RUN_PROMPT_CONFIG_URL}{query}")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data


def test_retrieve_run_prompt_column_config_nonexistent_uuid_returns_404(auth_client):
    response = auth_client.get(f"{RUN_PROMPT_CONFIG_URL}?column_id={uuid.uuid4()}")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
