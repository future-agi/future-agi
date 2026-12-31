"""Editing a run prompt column without ``config`` or ``name``.

``config`` is required, so leaving it out or sending null is a 400 that names
the field, with the code "required". An empty ``config`` object is accepted.
``name`` is optional, and leaving it out keeps the saved name.
"""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.run_prompt import RunPrompter
from model_hub.serializers.run_prompt import EditRunPromptColumnSerializer

EDIT_URL = "/model-hub/develops/edit_run_prompt_column/"
REQUIRED = ["This field is required."]

missing_or_null_config = pytest.mark.parametrize(
    "config_fields",
    [{}, {"config": None}],
    ids=["missing", "null"],
)
missing_or_null_name = pytest.mark.parametrize(
    "name_fields",
    [{}, {"name": None}],
    ids=["missing", "null"],
)


def prompt_config():
    return {
        "model": "gpt-4",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Say hello."}]}
        ],
        "output_format": "string",
        "run_prompt_config": {"max_tokens": 128},
    }


def edit_ids():
    return {"dataset_id": str(uuid4()), "column_id": str(uuid4())}


@missing_or_null_config
def test_serializer_requires_config(config_fields):
    serializer = EditRunPromptColumnSerializer(
        data={**edit_ids(), "name": "Answer", **config_fields}
    )

    assert not serializer.is_valid()
    assert serializer.errors == {"config": REQUIRED}
    assert [error.code for error in serializer.errors["config"]] == ["required"]


def test_serializer_accepts_an_empty_config():
    serializer = EditRunPromptColumnSerializer(
        data={**edit_ids(), "name": "Answer", "config": {}}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["config"] == {}


@missing_or_null_name
def test_serializer_returns_none_for_a_missing_or_null_name(name_fields):
    serializer = EditRunPromptColumnSerializer(
        data={**edit_ids(), "config": prompt_config(), **name_fields}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["name"] is None
    assert serializer.validated_data["config"]["model"] == "gpt-4"


def test_serializer_keeps_a_full_payload():
    ids = edit_ids()
    serializer = EditRunPromptColumnSerializer(
        data={**ids, "name": "Renamed", "config": prompt_config(), "scope": "failed"}
    )

    assert serializer.is_valid(), serializer.errors
    validated = serializer.validated_data
    assert str(validated["dataset_id"]) == ids["dataset_id"]
    assert str(validated["column_id"]) == ids["column_id"]
    assert validated["name"] == "Renamed"
    assert validated["config"]["messages"] == prompt_config()["messages"]
    assert validated["scope"] == "failed"


@pytest.fixture
def data(organization, workspace):
    dataset = Dataset.objects.create(
        name="Edit required fields",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    prompt = RunPrompter.objects.create(
        name="Answer",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        model="gpt-4",
        messages=prompt_config()["messages"],
        max_tokens=64,
        run_prompt_config={},
    )
    column = Column.objects.create(
        name="Answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(prompt.id),
    )
    dataset.column_order = [str(column.id)]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    cell = Cell.objects.create(
        dataset=dataset,
        column=column,
        row=row,
        value="saved output",
        status=CellStatus.PASS.value,
    )
    return SimpleNamespace(dataset=dataset, prompt=prompt, column=column, cell=cell)


@pytest.fixture
def dispatch():
    with patch(
        "model_hub.tasks.run_prompt.process_prompts_single.apply_async"
    ) as apply_async:
        yield apply_async


def edit(client, data, **fields):
    payload = {
        "dataset_id": str(data.dataset.id),
        "column_id": str(data.column.id),
        **fields,
    }
    return client.post(EDIT_URL, payload, format="json")


def assert_unchanged(data):
    data.prompt.refresh_from_db()
    data.column.refresh_from_db()
    data.cell.refresh_from_db()
    assert data.prompt.name == "Answer"
    assert data.prompt.max_tokens == 64
    assert data.prompt.status == StatusType.COMPLETED.value
    assert data.column.name == "Answer"
    assert data.cell.value == "saved output"
    assert data.cell.status == CellStatus.PASS.value


@pytest.mark.django_db
class TestEditRunPromptColumnRequiredFields:
    @missing_or_null_config
    def test_edit_without_config_is_a_400_that_names_config(
        self, auth_client, data, dispatch, config_fields
    ):
        with patch("model_hub.views.run_prompt._request_dataset_queryset") as lookup:
            response = edit(auth_client, data, name="Renamed", **config_fields)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = response.json()
        assert body["code"] == "required"
        assert body["details"] == {"config": REQUIRED}
        lookup.assert_not_called()
        dispatch.assert_not_called()
        assert_unchanged(data)

    @pytest.mark.parametrize(
        "malformed_config",
        [[], "gpt-4", 1],
        ids=["list", "string", "number"],
    )
    def test_edit_with_a_config_that_is_not_an_object_is_a_400(
        self, auth_client, data, dispatch, malformed_config
    ):
        response = edit(auth_client, data, name="Renamed", config=malformed_config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = response.json()
        assert body["code"] == "invalid"
        assert list(body["details"]) == ["config"]
        dispatch.assert_not_called()
        assert_unchanged(data)

    def test_edit_with_a_blank_name_is_still_a_400(self, auth_client, data, dispatch):
        response = edit(auth_client, data, name="", config=prompt_config())

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = response.json()
        assert body["code"] == "blank"
        assert body["details"] == {"name": ["This field may not be blank."]}
        dispatch.assert_not_called()
        assert_unchanged(data)

    @missing_or_null_name
    def test_edit_without_name_keeps_the_saved_name(
        self, auth_client, data, dispatch, name_fields
    ):
        response = edit(auth_client, data, config=prompt_config(), **name_fields)

        assert response.status_code == status.HTTP_200_OK, response.content
        dispatch.assert_called_once()
        data.prompt.refresh_from_db()
        data.column.refresh_from_db()
        assert data.prompt.name == "Answer"
        assert data.column.name == "Answer"
        assert data.prompt.max_tokens == 128
        assert data.prompt.status == StatusType.RUNNING.value

    def test_edit_with_every_field_still_saves(self, auth_client, data, dispatch):
        response = edit(auth_client, data, name="Renamed", config=prompt_config())

        assert response.status_code == status.HTTP_200_OK, response.content
        dispatch.assert_called_once()
        data.prompt.refresh_from_db()
        data.column.refresh_from_db()
        assert data.prompt.name == "Renamed"
        assert data.column.name == "Renamed"
        assert data.prompt.max_tokens == 128

    @pytest.mark.parametrize("unknown_field", ["dataset_id", "column_id"])
    def test_edit_of_an_unknown_dataset_or_column_is_still_a_404(
        self, auth_client, data, dispatch, unknown_field
    ):
        response = edit(
            auth_client,
            data,
            name="Renamed",
            config=prompt_config(),
            **{unknown_field: str(uuid4())},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        dispatch.assert_not_called()
        assert_unchanged(data)
