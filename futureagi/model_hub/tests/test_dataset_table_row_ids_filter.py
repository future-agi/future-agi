import json
import uuid

import pytest
from rest_framework import status

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.django_db


def _row_ids(ids):
    return json.dumps(
        [
            {
                "column_id": "system:row_ids",
                "filter_config": {
                    "filter_type": "categorical",
                    "filter_op": "in",
                    "filter_value": [str(i) for i in ids],
                },
            }
        ]
    )


@pytest.fixture
def seed(organization, workspace):
    def build(name):
        dataset = Dataset.objects.create(
            name=name, organization=organization, workspace=workspace
        )
        column = Column.objects.create(
            name="question",
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
        )
        rows = [Row.objects.create(dataset=dataset, order=i) for i in range(1, 4)]
        for row in rows:
            Cell.objects.create(
                dataset=dataset, row=row, column=column, value=f"{name}-{row.order}"
            )
        return dataset, rows

    return build


def _read(client, dataset, ids):
    return client.get(
        f"/model-hub/develops/{dataset.id}/get-dataset-table/",
        {"filters": _row_ids(ids), "page_size": 100},
    )


def test_table_read_returns_exactly_the_selected_rows(auth_client, seed):
    dataset, rows = seed("export-own")

    response = _read(auth_client, dataset, [rows[0].id, rows[2].id])

    assert response.status_code == status.HTTP_200_OK
    table = response.json()["result"]["table"]
    assert {r["row_id"] for r in table} == {str(rows[0].id), str(rows[2].id)}


def test_more_than_five_thousand_row_ids_are_refused(auth_client, seed):
    dataset, _rows = seed("export-many")

    response = _read(auth_client, dataset, [uuid.uuid4() for _ in range(5001)])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
