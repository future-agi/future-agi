"""Offline catalog contracts; real Django routes and destination authorization.

Hub responses are deterministic fixtures, not evidence from the external service.
"""

from unittest.mock import Mock, patch

import pytest

from model_hub.serializers.contracts import (
    HuggingFaceDatasetListItemSerializer,
    HuggingFaceDatasetListRequestSerializer,
)
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import tenants  # noqa: F401

URL = "/model-hub/datasets/huggingface/list/"
DATASETS = [
    {"id": "fixture/ordinary", "tags": ["license:mit"]},
    {"id": "fixture/benchmark", "tags": ["benchmark", "license:apache-2.0"]},
    {"id": "fixture/unknown", "tags": None, "curated": "true"},
    {"id": "fixture/another", "tags": ["benchmark"]},
]


def test_request_defaults_and_response_fields_are_explicit():
    request = HuggingFaceDatasetListRequestSerializer(data={})
    assert request.is_valid(), request.errors
    assert request.validated_data["curated_first"] is False
    fields = HuggingFaceDatasetListItemSerializer().fields
    assert fields["curated"].required is True
    assert fields["license"].required is True
    assert fields["license"].allow_null is True


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [False, True])
def test_catalog_stably_promotes_benchmarks_on_the_requested_page(auth_client, enabled):
    upstream = Mock(status_code=200)
    upstream.json.return_value = {"datasets": DATASETS, "numTotalItems": 80}
    with patch(
        "model_hub.views.develop_dataset.requests.get", return_value=upstream
    ) as get:
        response = auth_client.post(
            URL,
            {
                "search_query": "fixture",
                "curated_first": enabled,
                "filter_params": {
                    "page_number": 1,
                    "sort": "downloads",
                    "modalities": ["text"],
                },
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["total_datasets"] == 80
    expected = [1, 3, 0, 2] if enabled else [0, 1, 2, 3]
    assert result["datasets"] == [
        {
            "id": DATASETS[i]["id"],
            "name": DATASETS[i]["id"],
            "downloads": 0,
            "likes": 0,
            "author": None,
            "curated": i in (1, 3),
            "license": ["mit", "apache-2.0", None, None][i],
        }
        for i in expected
    ]
    assert get.call_count == 1
    assert get.call_args.kwargs == {
        "params": {
            "search": "fixture",
            "modality": "modality:text",
            "sort": "downloads",
            "p": 1,
            "withCount": True,
        },
        "timeout": 30,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("body", [{"curated_first": "maybe"}, {"unexpected": True}])
def test_invalid_catalog_requests_never_contact_the_hub(auth_client, body):
    with patch("model_hub.views.develop_dataset.requests.get") as get:
        response = auth_client.post(URL, body, format="json")
    assert response.status_code == 400
    get.assert_not_called()


@pytest.mark.django_db
def test_public_catalog_does_not_grant_access_to_another_tenants_destination(tenants):  # noqa: F811
    a, b, clients = tenants
    upstream = Mock(status_code=200)
    upstream.json.return_value = {"datasets": DATASETS, "numTotalItems": 4}
    with patch("model_hub.views.develop_dataset.requests.get", return_value=upstream):
        results = [
            client.post(URL, {"curated_first": True}, format="json")
            for client in clients.values()
        ]
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json() == results[1].json()  # Public catalog, not tenant records.
    for owner, foreign, target in [("a", "b", a), ("b", "a", b)]:
        dataset = target["dataset"]
        table = f"/model-hub/develops/{dataset.id}/get-dataset-table/"
        assert clients[owner].get(table).status_code == 200
        assert clients[foreign].get(table).status_code == 404
        before = [cell.value for cell in target["cells"]]
        with (
            patch(
                "model_hub.views.datasets.add_rows.huggingface.huggingface_import_available",
                return_value=True,
            ),
            patch(
                "model_hub.views.datasets.add_rows.huggingface.import_revision"
            ) as resolve,
        ):
            denied = clients[foreign].post(
                f"/model-hub/develops/{dataset.id}/add_rows_from_huggingface/",
                {
                    "huggingface_dataset_name": "fixture/benchmark",
                    "huggingface_dataset_config": "default",
                    "huggingface_dataset_split": "train",
                    "num_rows": 1,
                    "revision": "v1",
                },
                format="json",
            )
        assert denied.status_code == 404
        resolve.assert_not_called()
        for cell in target["cells"]:
            cell.refresh_from_db()
        assert [cell.value for cell in target["cells"]] == before
