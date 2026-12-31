"""The two requests of a simulated chat's "Move to dataset", as the web app sends them."""

import json
import uuid

import pytest
from rest_framework import status

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.django_db

TURNS = {
    "turns": [
        {"role": "user", "content": "Refund my blender"},
        {"role": "assistant", "content": "Refunded."},
    ]
}


def test_a_chat_becomes_one_row_and_a_repeated_request_adds_none(auth_client):
    created = auth_client.post(
        "/model-hub/develops/create-dataset-manually/",
        {
            "dataset_name": f"Refund chats {uuid.uuid4().hex[:8]}",
            "number_of_rows": 0,
            "number_of_columns": 3,
            "columns": [
                {"name": "input", "type": "text", "role": "input"},
                {"name": "output", "type": "text"},
                {"name": "conversation", "type": "json"},
            ],
        },
        format="json",
    )
    assert created.status_code == status.HTTP_200_OK, created.json()
    dataset = Dataset.objects.get(id=created.json()["result"]["dataset_id"])
    row_id = str(uuid.uuid4())
    body = {
        "rows": [
            {
                "id": row_id,
                "cells": [
                    {"column_name": "input", "value": "Refund my blender"},
                    {"column_name": "output", "value": "Refunded."},
                    {"column_name": "conversation", "value": TURNS},
                ],
            }
        ]
    }

    for _ in range(2):
        added = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_rows/", body, format="json"
        )
        assert added.status_code == status.HTTP_200_OK, added.json()

    assert [
        str(row.id) for row in Row.objects.filter(dataset=dataset, deleted=False)
    ] == [row_id]
    names = dict(Column.objects.filter(dataset=dataset).values_list("id", "name"))
    stored = {
        names[column_id]: value
        for column_id, value in Cell.objects.filter(row_id=row_id).values_list(
            "column_id", "value"
        )
    }
    assert stored["input"] == "Refund my blender"
    assert stored["output"] == "Refunded."
    assert json.loads(stored["conversation"]) == TURNS
