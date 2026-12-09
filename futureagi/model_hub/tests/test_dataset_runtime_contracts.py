import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError
from django.http import QueryDict
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey, User
from model_hub.constants import (
    MAX_EMPTY_DATASET_ROWS,
    SDK_API_KEY_PLACEHOLDER,
    SDK_SECRET_KEY_PLACEHOLDER,
)
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.contracts import (
    CreateEmptyDatasetRequestSerializer,
    DatasetTableQuerySerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    DatasetListQuerySerializer,
    DatasetTableResponseSerializer,
)
from model_hub.services.dataset_service import delete_datasets
from model_hub.services.dataset_table_format import format_table_column
from model_hub.views.develop_dataset import GetDatasetTableView


class _SuccessfulResourceCallLog:
    status = "created"

    def save(self):
        return None


def assert_unknown_field(response, field_name):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["details"][field_name] == ["Unknown field."]


def _query_data(values):
    query = QueryDict("", mutable=True)
    for key, value in values.items():
        if isinstance(value, list):
            query.setlist(key, value)
        else:
            query[key] = value
    return query


def _post_add_rows_sdk(auth_client, dataset_id):
    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        return_value=_SuccessfulResourceCallLog(),
    ):
        return auth_client.post(
            "/model-hub/develops/add_rows_sdk/",
            {"dataset_id": str(dataset_id)},
            format="json",
        )


def _get_knowledge_base_sdk(auth_client, kb_type="create"):
    return auth_client.get(
        "/model-hub/knowledge-base/",
        {"type": kb_type, "name": "SDK Snippet Knowledge Base"},
    )


def test_dataset_list_query_contract_matches_frontend_list_params():
    serializer = DatasetListQuerySerializer(
        data=_query_data(
            {
                "search_text": "eval",
                "page": "0",
                "page_size": "25",
                "sort": '[{"column_id":"number_of_datapoints","type":"descending"}]',
            }
        )
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["page"] == 0
    assert serializer.validated_data["page_size"] == 25


def test_dataset_list_query_contract_rejects_unknown_params():
    serializer = DatasetListQuerySerializer(data=_query_data({"pageSize": "25"}))

    assert not serializer.is_valid()
    assert "pageSize" in serializer.errors


def test_dataset_table_query_contract_matches_frontend_grid_params():
    serializer = DatasetTableQuerySerializer(
        data=_query_data(
            {
                "current_page_index": "0",
                "page_size": "100",
                "filters": "[]",
                "sort": '[{"column_id":"score","type":"descending"}]',
                "column_config_only": "true",
            }
        )
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["sort"] == [
        {"column_id": "score", "type": "descending"}
    ]
    assert serializer.validated_data["column_config_only"] is True


def test_dataset_table_query_contract_preserves_legacy_oversized_page_clamp():
    serializer = DatasetTableQuerySerializer(
        data=_query_data(
            {
                "current_page_index": "0",
                "page_size": "10000",
            }
        )
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["page_size"] == 500


def test_dataset_table_query_contract_rejects_oversized_exact_page():
    serializer = DatasetTableQuerySerializer(
        data=_query_data(
            {
                "current_page_index": "0",
                "page_size": "10000",
                "exact_snapshot": "true",
            }
        )
    )

    assert not serializer.is_valid()
    assert "page_size" in serializer.errors


def test_dataset_table_query_contract_rejects_legacy_camel_query_param_keys():
    serializer = DatasetTableQuerySerializer(
        data=_query_data(
            {
                "current_page_index": "0",
                "page_size": "100",
                "filters": "[]",
                "sort": '[{"column_id":"score","type":"descending"}]',
                "columnConfigOnly": "true",
            }
        )
    )

    assert not serializer.is_valid()
    assert "columnConfigOnly" in serializer.errors


def test_dataset_table_query_contract_rejects_legacy_camel_sort_keys():
    serializer = DatasetTableQuerySerializer(
        data=_query_data(
            {
                "current_page_index": "0",
                "page_size": "100",
                "filters": "[]",
                "sort": '[{"columnId":"score","type":"descending"}]',
                "column_config_only": "true",
            }
        )
    )

    assert not serializer.is_valid()
    assert "sort" in serializer.errors


def test_dataset_table_response_contract_accepts_metadata_status_object():
    serializer = DatasetTableResponseSerializer(
        data={
            "status": True,
            "result": {
                "metadata": {
                    "dataset_name": "QA dataset",
                    "total_rows": 1,
                    "total_pages": 1,
                    "page_size": 100,
                    "current_page_index": 0,
                    "has_more": False,
                    "next_page_index": None,
                    "next_cursor": None,
                    "is_exact": True,
                    "snapshot_bound": True,
                    "error_messages": [],
                    "status": {"dataset_status": "Completed"},
                },
                "column_config": [],
                "table": [],
                "dataset_config": {},
                "synthetic_dataset": False,
                "synthetic_dataset_percentage": 100.0,
                "synthetic_regenerate": False,
                "is_processing_data": False,
            },
        }
    )

    assert serializer.is_valid(), serializer.errors


def test_exact_dataset_database_timeout_is_a_typed_retryable_503():
    request = SimpleNamespace(validated_query_data={"exact_snapshot": True})
    view = GetDatasetTableView()

    deadline = MagicMock()
    with (
        patch(
            "model_hub.views.develop_dataset.DatasetTableReadDeadline.start",
            return_value=deadline,
        ),
        patch(
            "model_hub.views.develop_dataset.begin_repeatable_read_snapshot",
            side_effect=DatabaseError("statement timeout"),
        ),
    ):
        response = view._get_dataset_table(
            request,
            uuid.UUID("00000000-0000-0000-0000-000000000001"),
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data == {
        "status": False,
        "code": "dataset_snapshot_unavailable",
        "message": "Dataset rows could not be read within the deadline. Retry.",
    }


def test_dataset_table_legacy_read_does_not_open_an_atomic_transaction():
    request = SimpleNamespace(validated_query_data={})
    view = GetDatasetTableView()
    response = object()
    public_get = GetDatasetTableView.get
    while hasattr(public_get, "__wrapped__"):
        public_get = public_get.__wrapped__

    with (
        patch.object(view, "_get_dataset_table", return_value=response) as read,
        patch("model_hub.views.develop_dataset.transaction.atomic") as atomic,
    ):
        assert public_get(view, request, uuid.uuid4()) is response

    read.assert_called_once()
    atomic.assert_not_called()


def test_dataset_table_exact_read_opens_one_atomic_transaction():
    request = SimpleNamespace(validated_query_data={"exact_snapshot": True})
    view = GetDatasetTableView()
    response = object()
    public_get = GetDatasetTableView.get
    while hasattr(public_get, "__wrapped__"):
        public_get = public_get.__wrapped__

    with (
        patch.object(view, "_get_dataset_table", return_value=response) as read,
        patch("model_hub.views.develop_dataset.transaction.atomic") as atomic,
    ):
        assert public_get(view, request, uuid.uuid4()) is response

    read.assert_called_once()
    atomic.assert_called_once_with()


def test_exact_dataset_optimisation_evaluation_uses_column_status_without_enrichment():
    source = Path(GetDatasetTableView.__module__.replace(".", "/") + ".py")
    repository_root = Path(__file__).resolve().parents[2]
    view_source = (repository_root / source).read_text()
    branch_start = view_source.index(
        "elif column.source == SourceChoices.OPTIMISATION_EVALUATION.value:"
    )
    branch_end = view_source.index("result = {", branch_start)
    branch = view_source[branch_start:branch_end]

    assert (
        "if optimisation is not None:\n"
        "                            status = optimisation.status"
    ) in branch


def test_exact_dataset_tolerates_nullable_or_non_object_column_metadata():
    source = Path(GetDatasetTableView.__module__.replace(".", "/") + ".py")
    repository_root = Path(__file__).resolve().parents[2]
    view_source = (repository_root / source).read_text()
    metadata_start = view_source.index('metadata = {"run_prompt": False')
    metadata_end = view_source.index("eval_tag = []", metadata_start)
    metadata_block = view_source[metadata_start:metadata_end]

    assert "if isinstance(column_metadata, dict):" in metadata_block
    assert "metadata.update(column_metadata)" in metadata_block


def test_exact_dataset_tolerates_legacy_optimisation_source_id_shape():
    source = Path(GetDatasetTableView.__module__.replace(".", "/") + ".py")
    repository_root = Path(__file__).resolve().parents[2]
    view_source = (repository_root / source).read_text()
    branch_start = view_source.index(
        "elif column.source == SourceChoices.OPTIMISATION_EVALUATION.value:"
    )
    branch_end = view_source.index("result = {", branch_start)
    branch = view_source[branch_start:branch_end]

    assert ').partition("-sourceid-")' in branch
    assert "if column_config_only and separator and user_metric_id:" in branch
    assert "if separator and optimisation_id and user_metric_id:" in view_source


def test_exact_dataset_tolerates_nullable_or_non_object_dataset_config():
    source = Path(GetDatasetTableView.__module__.replace(".", "/") + ".py")
    repository_root = Path(__file__).resolve().parents[2]
    view_source = (repository_root / source).read_text()

    assert view_source.count("if isinstance(dataset.dataset_config, dict)") >= 3
    assert '"dataset_config": dataset_config' in view_source


def test_exact_dataset_tolerates_nullable_or_non_object_column_config():
    source = Path(GetDatasetTableView.__module__.replace(".", "/") + ".py")
    repository_root = Path(__file__).resolve().parents[2]
    view_source = (repository_root / source).read_text()

    assert "if isinstance(dataset.column_config, dict)" in view_source
    assert "result = format_table_column(" in view_source
    # The shared live/snapshot formatter now owns per-column presentation.
    formatter = Path(format_table_column.__module__.replace(".", "/") + ".py")
    formatter_source = (repository_root / formatter).read_text()
    assert "if isinstance(raw_column_display_config, dict)" in formatter_source
    assert 'column_display_config.get("is_frozen", None)' in formatter_source
    assert 'column_display_config.get("is_visible", True)' in formatter_source


@pytest.mark.parametrize(
    "display_config, expected",
    [
        (None, (None, True, None)),
        ([], (None, True, None)),
        (["legacy"], (None, True, None)),
        ("legacy", (None, True, None)),
        (False, (None, True, None)),
        (42, (None, True, None)),
        ({}, (None, True, None)),
        (
            {"is_frozen": True, "is_visible": False, "role": "input"},
            (True, False, "input"),
        ),
    ],
)
def test_table_column_preserves_display_defaults_and_explicit_settings(
    display_config, expected
):
    column = SimpleNamespace(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        name="Example",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        source_id=None,
        metadata=None,
    )

    result = format_table_column(
        column,
        {str(column.id): display_config},
        0,
        status="Completed",
    )

    assert (result["is_frozen"], result["is_visible"], result["role"]) == expected
    assert result["id"] == str(column.id)
    assert result["metadata"] == {"run_prompt": False, "run_prompt_id": []}


def test_legacy_dataset_sort_stays_database_native_before_pagination():
    source = Path(GetDatasetTableView.__module__.replace(".", "/") + ".py")
    repository_root = Path(__file__).resolve().parents[2]
    view_source = (repository_root / source).read_text()
    sort_start = view_source.index("    def _apply_sorting(")
    sort_end = view_source.index("    def _apply_search(", sort_start)
    sort_source = view_source[sort_start:sort_end]

    assert 'row_id=OuterRef("pk")' in sort_source
    assert "Subquery(value_subquery)" in sort_source
    assert "Subquery(cell_id_subquery)" in sort_source
    assert "list(cells.values_list" not in sort_source
    assert "Case(" not in sort_source


def test_exact_dataset_openapi_and_generated_client_expose_full_contract():
    repository_root = Path(__file__).resolve().parents[3]
    swagger = json.loads(
        (repository_root / "api_contracts/openapi/swagger.json").read_text()
    )
    operation = swagger["paths"]["/model-hub/develops/{dataset_id}/get-dataset-table/"][
        "get"
    ]
    assert {parameter["name"] for parameter in operation["parameters"]} >= {
        "exact_snapshot",
        "cursor",
    }
    assert "503" in operation["responses"]
    assert set(swagger["definitions"]["DatasetTableMetadata"]["properties"]) >= {
        "page_size",
        "current_page_index",
        "has_more",
        "next_page_index",
        "next_cursor",
        "is_exact",
        "snapshot_bound",
    }

    generated_types = (
        repository_root / "frontend/src/generated/api-contracts/api.schemas.ts"
    ).read_text()
    type_start = generated_types.index(
        "export type ModelHubDevelopsGetDatasetTableListParams = {"
    )
    type_end = generated_types.index("\n};", type_start)
    generated_params = generated_types[type_start:type_end]
    assert "exact_snapshot?: boolean;" in generated_params
    assert "cursor?: string;" in generated_params


def test_create_empty_dataset_request_validates_row_bounds():
    at_limit = CreateEmptyDatasetRequestSerializer(
        data={
            "new_dataset_name": "Within Limit",
            "model_type": "generative_llm",
            "row": MAX_EMPTY_DATASET_ROWS,
        }
    )
    over_limit = CreateEmptyDatasetRequestSerializer(
        data={
            "new_dataset_name": "Over Limit",
            "model_type": "generative_llm",
            "row": MAX_EMPTY_DATASET_ROWS + 1,
        }
    )

    assert at_limit.is_valid(), at_limit.errors
    assert at_limit.validated_data["model_type"] == "GenerativeLLM"
    assert not over_limit.is_valid()
    assert "row" in over_limit.errors


def test_create_empty_dataset_request_rejects_unknown_model_type():
    serializer = CreateEmptyDatasetRequestSerializer(
        data={
            "new_dataset_name": "Unknown Model Type",
            "model_type": "not-a-model-type",
        }
    )

    assert not serializer.is_valid()
    assert "model_type" in serializer.errors


# ────────────────────────────────────────────────────────────────────────
# Endpoint × (canonical field, legacy camel-alias) matrix.
#
# All entries share the same shape assertion: POST/PUT the endpoint with a
# valid payload + one legacy camelCase alias field → the serializer must
# reject the alias with an "unknown field" error. The base serializer's
# ``extra = "forbid"`` guard is a single library behaviour; testing it once
# per endpoint (previously 9 nearly-identical tests) is what this
# parametrization replaces.
#
# Each case: (id, method, url_factory, payload, legacy_alias)
# url_factory is a callable so per-test UUIDs are fresh (evaluating
# ``uuid.uuid4()`` at import time would produce a shared value).
# ────────────────────────────────────────────────────────────────────────
_REJECT_UNKNOWN_FIELD_CASES = [
    (
        "create_empty_dataset",
        "post",
        lambda: "/model-hub/develops/create-empty-dataset/",
        {
            "new_dataset_name": "Strict Contract Dataset",
            "model_type": "generative_llm",
            "newDatasetName": "legacy camel alias",
        },
        "newDatasetName",
    ),
    (
        "add_synthetic_data",
        "post",
        lambda: f"/model-hub/develops/{uuid.uuid4()}/add_synthetic_data/",
        {
            "num_rows": 10,
            "columns": [
                {
                    "name": "answer",
                    "data_type": "text",
                    "description": "Answer",
                    "skip": False,
                    "is_new": True,
                    "property": "answer",
                }
            ],
            "dataset": {
                "description": "Dataset",
                "objective": "Generate rows",
                "patterns": [],
            },
            "fill_existing_rows": False,
            "fillExistingRows": "legacy camel alias",
        },
        "fillExistingRows",
    ),
    (
        "add_rows_from_existing_dataset",
        "post",
        lambda: f"/model-hub/develops/{uuid.uuid4()}/add_rows_from_existing_dataset/",
        {
            "source_dataset_id": str(uuid.uuid4()),
            "column_mapping": {str(uuid.uuid4()): str(uuid.uuid4())},
            "sourceDatasetId": "legacy camel alias",
        },
        "sourceDatasetId",
    ),
    (
        "create_dataset_from_experiment",
        "post",
        lambda: f"/model-hub/develops/{uuid.uuid4()}/create-dataset/",
        {
            "name": "From Experiment",
            "model_type": "generative_llm",
            "modelType": "legacy camel alias",
        },
        "modelType",
    ),
    (
        "get_huggingface_config",
        "post",
        lambda: "/model-hub/develops/get-huggingface-dataset-config/",
        {
            "dataset_path": "future-agi/example",
            "datasetPath": "legacy camel alias",
        },
        "datasetPath",
    ),
    (
        "create_huggingface_dataset",
        "post",
        lambda: "/model-hub/develops/create-dataset-from-huggingface/",
        {
            "name": "HF Dataset",
            "model_type": "generative_llm",
            "num_rows": 10,
            "huggingface_dataset_name": "future-agi/example",
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "huggingfaceDatasetName": "legacy camel alias",
        },
        "huggingfaceDatasetName",
    ),
    (
        "create_synthetic_dataset",
        "post",
        lambda: "/model-hub/develops/create-synthetic-dataset/",
        {
            "num_rows": 10,
            "columns": [
                {
                    "name": "answer",
                    "data_type": "text",
                    "description": "Answer",
                    "property": "answer",
                }
            ],
            "dataset": {
                "name": "Synthetic Dataset",
                "description": "Dataset",
                "objective": "Generate rows",
                "patterns": [],
            },
            "numRows": 10,
        },
        "numRows",
    ),
    (
        "update_synthetic_dataset_config",
        "put",
        lambda: f"/model-hub/develops/{uuid.uuid4()}/update-synthetic-config/",
        {
            "num_rows": 10,
            "columns": [
                {
                    "name": "answer",
                    "data_type": "text",
                    "description": "Answer",
                    "property": "answer",
                }
            ],
            "dataset": {
                "name": "Synthetic Dataset",
                "description": "Dataset",
                "objective": "Generate rows",
                "patterns": [],
            },
            "regenerate": True,
            "numRows": 10,
        },
        "numRows",
    ),
    (
        "add_huggingface_rows",
        "post",
        lambda: f"/model-hub/develops/{uuid.uuid4()}/add_rows_from_huggingface/",
        {
            "num_rows": 10,
            "huggingface_dataset_name": "future-agi/example",
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "huggingfaceDatasetName": "legacy camel alias",
        },
        "huggingfaceDatasetName",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method,url_factory,payload,legacy_alias",
    [case[1:] for case in _REJECT_UNKNOWN_FIELD_CASES],
    ids=[case[0] for case in _REJECT_UNKNOWN_FIELD_CASES],
)
def test_endpoint_rejects_unknown_request_field(
    auth_client, method, url_factory, payload, legacy_alias
):
    response = getattr(auth_client, method)(url_factory(), payload, format="json")
    assert_unknown_field(response, legacy_alias)


@pytest.mark.django_db
def test_add_rows_sdk_uses_placeholders_without_creating_user_key(
    auth_client, user, workspace
):
    dataset = Dataset.objects.create(
        name="SDK Snippet Placeholder Dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    OrgApiKey.no_workspace_objects.filter(
        organization=user.organization,
        type="user",
        user=user,
    ).delete()

    response = _post_add_rows_sdk(auth_client, dataset.id)

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    response_text = json.dumps(response.json())
    assert result["api_keys"] == {
        "api_key": SDK_API_KEY_PLACEHOLDER,
        "secret_key": SDK_SECRET_KEY_PLACEHOLDER,
    }
    assert SDK_API_KEY_PLACEHOLDER in response_text
    assert SDK_SECRET_KEY_PLACEHOLDER in response_text
    assert (
        OrgApiKey.no_workspace_objects.filter(
            organization=user.organization,
            type="user",
            user=user,
        ).count()
        == 0
    )


@pytest.mark.django_db
def test_add_rows_sdk_does_not_expose_existing_user_key(auth_client, user, workspace):
    dataset = Dataset.objects.create(
        name="SDK Snippet Existing Key Dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    raw_api_key = "raw-sdk-api-key"
    raw_secret_key = "raw-sdk-secret-key"
    OrgApiKey.no_workspace_objects.create(
        organization=user.organization,
        type="user",
        enabled=True,
        user=user,
        api_key=raw_api_key,
        secret_key=raw_secret_key,
    )

    response = _post_add_rows_sdk(auth_client, dataset.id)

    assert response.status_code == status.HTTP_200_OK
    response_text = json.dumps(response.json())
    assert raw_api_key not in response_text
    assert raw_secret_key not in response_text
    assert SDK_API_KEY_PLACEHOLDER in response_text
    assert SDK_SECRET_KEY_PLACEHOLDER in response_text


@pytest.mark.django_db
def test_add_rows_sdk_rejects_dataset_from_another_organization(auth_client, user):
    other_org = Organization.objects.create(name="Other SDK Snippet Org")
    dataset = Dataset.objects.create(
        name="Other Org SDK Snippet Dataset",
        organization=other_org,
        column_order=[],
        column_config={},
    )

    response = _post_add_rows_sdk(auth_client, dataset.id)

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_knowledge_base_sdk_uses_placeholders_without_creating_user_key(
    auth_client, user
):
    OrgApiKey.no_workspace_objects.filter(
        organization=user.organization,
        type="user",
        user=user,
    ).delete()

    response = _get_knowledge_base_sdk(auth_client)

    assert response.status_code == status.HTTP_200_OK
    code = response.json()["result"]["code"]
    assert SDK_API_KEY_PLACEHOLDER in code
    assert SDK_SECRET_KEY_PLACEHOLDER in code
    assert (
        OrgApiKey.no_workspace_objects.filter(
            organization=user.organization,
            type="user",
            user=user,
        ).count()
        == 0
    )


@pytest.mark.django_db
def test_knowledge_base_sdk_does_not_expose_existing_user_key(auth_client, user):
    raw_api_key = "raw-kb-api-key"
    raw_secret_key = "raw-kb-secret-key"
    OrgApiKey.no_workspace_objects.create(
        organization=user.organization,
        type="user",
        enabled=True,
        user=user,
        api_key=raw_api_key,
        secret_key=raw_secret_key,
    )

    for kb_type in ("create", "update"):
        response = _get_knowledge_base_sdk(auth_client, kb_type=kb_type)

        assert response.status_code == status.HTTP_200_OK
        code = response.json()["result"]["code"]
        assert raw_api_key not in code
        assert raw_secret_key not in code
        assert SDK_API_KEY_PLACEHOLDER in code
        assert SDK_SECRET_KEY_PLACEHOLDER in code


@pytest.mark.django_db
def test_delete_datasets_service_sets_deleted_at():
    organization = Organization.objects.create(name="Delete Dataset Service Org")
    dataset = Dataset.objects.create(
        name="Delete Dataset Service Contract",
        organization=organization,
        column_order=[],
        column_config={},
    )
    second_dataset = Dataset.objects.create(
        name="Delete Dataset Service Contract 2",
        organization=organization,
        column_order=[],
        column_config={},
    )
    previous_updates = {
        dataset.id: dataset.updated_at,
        second_dataset.id: second_dataset.updated_at,
    }

    result = delete_datasets(
        dataset_ids=[str(dataset.id), str(second_dataset.id)],
        organization=organization,
    )

    assert result["deleted"] == 2
    for deleted_dataset in [dataset, second_dataset]:
        deleted_dataset.refresh_from_db()
        assert deleted_dataset.deleted is True
        assert deleted_dataset.deleted_at is not None
        assert deleted_dataset.updated_at == deleted_dataset.deleted_at
        assert deleted_dataset.updated_at > previous_updates[deleted_dataset.id]
    assert dataset.updated_at == second_dataset.updated_at


@pytest.mark.django_db
@pytest.mark.parametrize(
    "operation",
    ["delete_dataset", "delete_column", "delete_row", "update_column_type"],
)
def test_dataset_mutations_without_workspace_are_refused(operation):
    organization = Organization.objects.create(name="Unscoped Dataset Org")
    user = User.objects.create_user(
        email="unscoped-dataset@example.com",
        password="testpassword123",
        name="Unscoped Dataset User",
        organization=organization,
    )
    dataset = Dataset.objects.create(
        name="Unscoped Dataset",
        organization=organization,
        user=user,
        workspace=None,
        column_order=[],
        column_config={},
    )
    column = Column.objects.create(
        name="numeric text",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    cell = Cell.objects.create(dataset=dataset, column=column, row=row, value="42")
    client = APIClient()
    client.force_authenticate(user=user)
    root = f"/model-hub/develops/{dataset.id}"
    requests = {
        "delete_dataset": (
            client.delete,
            "/model-hub/develops/delete_dataset/",
            {"dataset_ids": [str(dataset.id)]},
        ),
        "delete_column": (
            client.delete,
            f"{root}/delete_column/{column.id}/",
            {},
        ),
        "delete_row": (
            client.delete,
            f"{root}/delete_row/",
            {"row_ids": [str(row.id)], "selected_all_rows": False},
        ),
        "update_column_type": (
            client.put,
            f"{root}/update_column_type/{column.id}/",
            {
                "new_column_type": DataTypeChoices.INTEGER.value,
                "preview": False,
                "force_update": True,
            },
        ),
    }

    send, url, data = requests[operation]
    response = send(url, data, format="json")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {
        "status": False,
        "error": "Dataset not found",
        "result": "Dataset not found",
    }
    for instance in (dataset, column, row, cell):
        instance.refresh_from_db()
        assert instance.deleted is False
        assert instance.deleted_at is None
    assert column.data_type == DataTypeChoices.TEXT.value
    assert cell.value == "42"


@pytest.mark.django_db
def test_delete_dataset_api_sets_deleted_at(
    auth_client, organization, user, workspace
):
    dataset = Dataset.objects.create(
        name="Delete Dataset API Contract",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )

    response = auth_client.delete(
        "/model-hub/develops/delete_dataset/",
        {"dataset_ids": [str(dataset.id)]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    dataset.refresh_from_db()
    assert dataset.deleted is True
    assert dataset.deleted_at is not None


@pytest.mark.django_db
def test_delete_column_api_sets_deleted_at_on_column_and_cells(
    auth_client, organization, user, workspace
):
    dataset = Dataset.objects.create(
        name="Delete Column API Contract",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.objects.create(
        name="temp column",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    cell = Cell.objects.create(dataset=dataset, column=column, row=row, value="value")
    dataset.column_order = [str(column.id)]
    dataset.column_config = {str(column.id): {"is_visible": True}}
    dataset.save(update_fields=["column_order", "column_config"])
    previous_column_updated_at = column.updated_at
    previous_cell_updated_at = cell.updated_at

    response = auth_client.delete(
        f"/model-hub/develops/{dataset.id}/delete_column/{column.id}/",
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    column.refresh_from_db()
    cell.refresh_from_db()
    dataset.refresh_from_db()
    assert column.deleted is True
    assert column.deleted_at is not None
    assert column.updated_at == column.deleted_at
    assert column.updated_at > previous_column_updated_at
    assert cell.deleted is True
    assert cell.deleted_at is not None
    assert cell.updated_at == cell.deleted_at
    assert cell.updated_at > previous_cell_updated_at
    assert column.updated_at == cell.updated_at
    assert str(column.id) not in dataset.column_order
    assert str(column.id) not in dataset.column_config


@pytest.mark.django_db
def test_delete_row_api_sets_deleted_at_on_row_and_cells(
    auth_client, organization, user, workspace
):
    dataset = Dataset.objects.create(
        name="Delete Row API Contract",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.objects.create(
        name="temp column",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    cell = Cell.objects.create(dataset=dataset, column=column, row=row, value="value")

    response = auth_client.delete(
        f"/model-hub/develops/{dataset.id}/delete_row/",
        {"row_ids": [str(row.id)], "selected_all_rows": False},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    row.refresh_from_db()
    cell.refresh_from_db()
    assert row.deleted is True
    assert row.deleted_at is not None
    assert cell.deleted is True
    assert cell.deleted_at is not None


@pytest.mark.django_db
def test_update_column_type_falls_back_to_sync_conversion_when_dispatch_fails(
    auth_client, organization, user, workspace
):
    dataset = Dataset.objects.create(
        name="Update Column Type API Contract",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.objects.create(
        name="numeric text",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    cell = Cell.objects.create(dataset=dataset, column=column, row=row, value="42")

    with patch(
        "model_hub.views.develop_dataset.perform_conversion.apply_async",
        side_effect=RuntimeError("Temporal unavailable"),
    ):
        response = auth_client.put(
            f"/model-hub/develops/{dataset.id}/update_column_type/{column.id}/",
            {
                "new_column_type": DataTypeChoices.INTEGER.value,
                "preview": False,
                "force_update": True,
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["status"] == "Completed"
    assert result["new_data_type"] == DataTypeChoices.INTEGER.value
    column.refresh_from_db()
    cell.refresh_from_db()
    assert column.data_type == DataTypeChoices.INTEGER.value
    assert column.status == "Completed"
    assert cell.status == "pass"
    assert cell.value == "42"


def test_add_rows_request_contract_keeps_cells_optional():
    """``{"rows": [{}]}`` has always meant "one empty row"; the contract must not
    turn that into a 400 or require clients to send an empty ``cells`` list."""
    from model_hub.serializers.contracts import DatasetAddRowsRequestSerializer

    serializer = DatasetAddRowsRequestSerializer(data={"rows": [{}]})

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["rows"] == [{"cells": []}]


@pytest.mark.django_db
def test_add_rows_accepts_a_row_without_cells(auth_client, user, workspace):
    dataset = Dataset.objects.create(
        name="Empty Row Dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.objects.create(
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )

    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    ):
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_rows/",
            {"rows": [{}, {"cells": [{"column_name": "question", "value": "hi"}]}]},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = list(Row.objects.filter(dataset=dataset).order_by("order"))
    assert len(rows) == 2
    assert Cell.objects.get(row=rows[0], column=column).value == ""
    assert Cell.objects.get(row=rows[1], column=column).value == "hi"
