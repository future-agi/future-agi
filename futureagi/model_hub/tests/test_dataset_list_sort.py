"""The dataset list names a bad sort parameter instead of failing."""

import json

import pytest

from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.django_db

DATASETS = "/model-hub/develops/get-datasets/"


@pytest.fixture
def two_datasets(organization, workspace, user):
    for name in ("Sort alpha", "Sort beta"):
        Dataset.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            user=user,
            column_order=[],
            column_config={},
            source="build",
        )


def _names(response):
    assert response.status_code == 200, response.content
    return [
        row["name"]
        for row in response.json()["result"]["datasets"]
        if row["name"].startswith("Sort ")
    ]


@pytest.mark.parametrize(
    "sort",
    [
        "[1]",
        "[null]",
        "not json",
        '{"column_id": "name"}',
        '[{"type": "ascending"}]',
        '[{"column_id": ["name"]}]',
        '[{"column_id": "name", "type": "up"}]',
    ],
)
def test_a_malformed_sort_is_a_400_that_names_it(auth_client, two_datasets, sort):
    response = auth_client.get(DATASETS, {"page": 0, "sort": sort})

    assert response.status_code == 400, response.content
    assert "sort" in json.dumps(response.json())


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        ("ascending", ["Sort alpha", "Sort beta"]),
        ("descending", ["Sort beta", "Sort alpha"]),
    ],
)
def test_a_valid_sort_orders_the_list(auth_client, two_datasets, order, expected):
    sort = json.dumps([{"column_id": "name", "type": order}])

    assert _names(auth_client.get(DATASETS, {"sort": sort})) == expected


@pytest.mark.parametrize("params", [{}, {"sort": ""}, {"sort": "[]"}])
def test_the_list_opens_without_a_sort(auth_client, two_datasets, params):
    assert sorted(_names(auth_client.get(DATASETS, params))) == [
        "Sort alpha",
        "Sort beta",
    ]
