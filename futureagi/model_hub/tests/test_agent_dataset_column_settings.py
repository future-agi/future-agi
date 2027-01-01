"""What an agent reads of the saved settings of a dataset column.

An MCP or in-app agent reads how a column that sends a request or runs code works,
never what it sends.
The web app fills its edit form from the saved settings.
"""

import json

import pytest

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Column, Dataset

pytestmark = pytest.mark.django_db

PRIVATE = "private-setting-fixture"


@pytest.fixture
def dataset(user, workspace):
    return Dataset.objects.create(
        name="Refunds",
        user=user,
        organization=workspace.organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )


@pytest.fixture
def make_column(dataset):
    def make(source, metadata):
        return Column.objects.create(
            dataset=dataset,
            name="lookup",
            data_type=DataTypeChoices.TEXT.value,
            source=source.value,
            metadata=metadata,
        )

    return make


@pytest.fixture
def agent_read(auth_client, dataset):
    """The dataset as the agent tool returns it."""

    def read(**params):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "get_dataset",
                "params": {"dataset_id": str(dataset.id), **params},
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        assert response.data["result"]["is_error"] is False
        return response.data["result"]["data"]

    return read


@pytest.mark.parametrize("columns_only", [True, False])
@pytest.mark.parametrize(
    ("source", "metadata", "shown"),
    [
        (
            SourceChoices.API_CALL,
            {
                "url": f"https://api.example.com/v1/{PRIVATE}?key={PRIVATE}",
                "method": "POST",
                "output_type": "string",
                "headers": {"Authorization": {"type": "PlainText", "value": PRIVATE}},
                "params": {"key": {"type": "PlainText", "value": PRIVATE}},
                "body": {"token": PRIVATE},
                "concurrency": 5,
            },
            {
                "method": "POST",
                "output_type": "string",
                "concurrency": 5,
                "host": "api.example.com",
            },
        ),
        # The same request as an older version of the view saved it.
        (
            SourceChoices.API_CALL,
            {"api_config": {"headers": {"X-Key": PRIVATE}}, "concurrency": 5},
            {"concurrency": 5},
        ),
        (
            SourceChoices.CONDITIONAL,
            {"config": [{"branch_node_config": {"headers": {"X-Key": PRIVATE}}}]},
            {},
        ),
        (
            SourceChoices.VECTOR_DB,
            {
                "sub_type": "pinecone",
                "index_name": "docs",
                "embedding_config": {"api_key": PRIVATE},
                "url": f"https://user:{PRIVATE}@db.example.com",
            },
            {"sub_type": "pinecone", "index_name": "docs", "host": "db.example.com"},
        ),
        (SourceChoices.PYTHON_CODE, {"code": f"key = '{PRIVATE}'"}, {}),
    ],
    ids=["request", "older-request", "conditional", "vector-db", "code"],
)
def test_an_agent_reads_how_a_column_works_not_what_it_sends(
    agent_read, make_column, source, metadata, shown, columns_only
):
    column = make_column(source, metadata)

    answer = agent_read(column_config_only=columns_only)

    assert PRIVATE not in json.dumps(answer, default=str)
    [read] = [c for c in answer["column_config"] if c["id"] == str(column.id)]
    assert read["metadata"].items() >= shown.items()


def test_an_agent_still_reads_the_settings_of_other_columns(agent_read, make_column):
    column = make_column(SourceChoices.EXTRACTED_JSON, {"json_key": "order.id"})

    answer = agent_read(column_config_only=True)

    [read] = [c for c in answer["column_config"] if c["id"] == str(column.id)]
    assert read["metadata"]["json_key"] == "order.id"


def test_the_web_app_still_reads_the_saved_request(auth_client, dataset, make_column):
    headers = {"X-Team": {"type": "PlainText", "value": "support"}}
    column = make_column(
        SourceChoices.API_CALL,
        {"url": "https://api.example.com/v1", "method": "GET", "headers": headers},
    )

    page = auth_client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")

    assert page.status_code == 200, page.content
    [read] = [
        c for c in page.json()["result"]["column_config"] if c["id"] == str(column.id)
    ]
    assert read["metadata"]["url"] == "https://api.example.com/v1"
    assert read["metadata"]["headers"] == headers
