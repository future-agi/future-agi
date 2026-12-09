"""Advertised section selections can be completed through bounded POST batches."""

import uuid

import pytest

from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.tests.dataset_translation_support import body, records, url

pytest_plugins = ["model_hub.tests.dataset_translation_support"]
pytestmark = pytest.mark.django_db


def fields(actor, lengths):
    columns = [
        actor["column"],
        *Column.no_workspace_objects.bulk_create(
            [
                Column(
                    dataset=actor["dataset"],
                    name=f"field-{index}",
                    source="OTHERS",
                    data_type="text",
                )
                for index in range(1, len(lengths))
            ]
        ),
    ]
    texts = {}
    for index, (column, length) in enumerate(zip(columns, lengths, strict=True)):
        prefix = f"hola {index} "
        text = prefix + "x" * (length - len(prefix))
        Cell.no_workspace_objects.filter(
            dataset=actor["dataset"],
            row=actor["rows"][0],
            column=column,
        ).delete()
        Cell.no_workspace_objects.create(
            dataset=actor["dataset"],
            row=actor["rows"][0],
            column=column,
            value=text,
        )
        texts[str(column.id)] = text
    Dataset.no_workspace_objects.filter(pk=actor["dataset"].pk).update(
        column_order=list(texts),
    )
    return texts


@pytest.mark.parametrize(
    "lengths, batches",
    [
        ([20] * 16, [16]),
        ([20] * 17, [16, 1]),
        ([6000, 6000], [2]),
        ([6000, 6001], [1, 1]),
    ],
    ids=["sixteen-fields", "seventeen-fields", "at-text-bound", "past-text-bound"],
)
def test_metadata_limits_enable_complete_section_batches(actors, lengths, batches):
    a, _, client, _, provider = actors
    texts = fields(a, lengths)
    ids = list(texts)
    response = client.get(
        url(a["dataset"]),
        {
            "row_id": str(a["rows"][0].id),
            "include_statistics": "false",
        },
    )
    assert response.status_code == 200, response.content
    info = response.json()["result"]
    assert info["limits"] == {"max_fields": 16, "max_characters": 12000}
    assert [field["column_id"] for field in info["fields"]] == ids
    assert [field["character_count"] for field in info["fields"]] == lengths
    assert all("en" in field["available"] for field in info["fields"])
    found, offset = [], 0
    for count in batches:
        selected = ids[offset : offset + count]
        response = client.post(
            url(a["dataset"]),
            body(a, column_ids=selected),
            format="json",
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert [item["column_id"] for item in result["translations"]] == selected
        assert [item["text"] for item in result["translations"]] == (
            ["Hello, my order is not here."] * count
        )
        assert [item["cached"] for item in result["translations"]] == [False] * count
        found.extend(item["column_id"] for item in result["translations"])
        offset += count
    assert found == ids
    assert provider.call_count == len(batches)
    assert records().filter(dataset=a["dataset"]).count() == len(ids)
    submitted = {}
    for call in provider.call_args_list:
        assert len(call.args[2]) <= 16
        assert sum(map(len, call.args[2].values())) <= 12000
        submitted.update(call.args[2])
    assert submitted == texts
    # Every field remains available from the persisted cache, not just the last batch.
    for key in ids:
        response = client.post(
            url(a["dataset"]),
            body(a, column_ids=[key]),
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["translations"][0]["cached"] is True
    assert provider.call_count == len(batches)


@pytest.mark.parametrize(
    "lengths, status",
    [
        ([20] * 16, 200),
        ([20] * 17, 400),
        ([6000, 6000], 200),
        ([6000, 6001], 413),
    ],
)
def test_backend_retains_per_request_section_bounds(actors, lengths, status):
    a, _, client, _, provider = actors
    texts = fields(a, lengths)
    response = client.post(
        url(a["dataset"]),
        body(a, column_ids=list(texts)),
        format="json",
    )
    assert response.status_code == status, response.content
    if status == 200:
        items = response.json()["result"]["translations"]
        assert [item["column_id"] for item in items] == list(texts)
        assert provider.call_count == 1
    else:
        provider.assert_not_called()
        assert records().count() == 0
        if status == 413:
            assert response.json() == {
                "status": False,
                "result": "Translation text exceeds 12000 characters.",
            }


def test_changed_section_column_is_not_silently_omitted(actors):
    a, _, client, _, provider = actors
    response = client.post(
        url(a["dataset"]),
        body(a, column_ids=[str(a["column"].id), str(uuid.uuid4())]),
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {
        "status": False,
        "result": "One or more text fields are unavailable.",
    }
    provider.assert_not_called()
    assert records().count() == 0


@pytest.mark.parametrize(
    "length, characters, offered",
    [
        (12000, 12000, True),
        (12001, None, False),
    ],
)
def test_metadata_never_offers_an_individually_oversized_field(
    actors,
    length,
    characters,
    offered,
):
    a, _, client, _, provider = actors
    fields(a, [length])
    response = client.get(
        url(a["dataset"]),
        {
            "row_id": str(a["rows"][0].id),
            "include_statistics": "false",
        },
    )
    assert response.status_code == 200
    field = response.json()["result"]["fields"][0]
    assert field["character_count"] == characters
    assert ("en" in field["available"]) is offered
    provider.assert_not_called()
