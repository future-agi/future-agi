import contextlib
import json
import shutil
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

import pytest
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.views.develop_dataset import CompareDatasetsView
from tfc.constants.api_calls import (
    DATASET_EVALUATION_SOURCE,
    FIX_CHECK_RUN_EVAL_SOURCE,
)
from tfc.utils import storage
from tfc.utils.storage import get_compare_local_dir, get_compare_metadata_path


@pytest.fixture
def compare_datasets(db, organization, workspace):
    base_dataset = Dataset.objects.create(
        name="Base Compare Dataset",
        organization=organization,
        workspace=workspace,
    )
    other_dataset = Dataset.objects.create(
        name="Other Compare Dataset",
        organization=organization,
        workspace=workspace,
    )

    base_input = Column.objects.create(
        name="input",
        dataset=base_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    other_input = Column.objects.create(
        name="input",
        dataset=other_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    base_eval = Column.objects.create(
        name="judge",
        dataset=base_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=None,
    )
    other_eval = Column.objects.create(
        name="judge",
        dataset=other_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=None,
    )

    base_row = Row.objects.create(dataset=base_dataset, order=0)
    other_row = Row.objects.create(dataset=other_dataset, order=0)
    Cell.objects.create(
        dataset=base_dataset,
        column=base_input,
        row=base_row,
        value="alpha",
    )
    Cell.objects.create(
        dataset=other_dataset,
        column=other_input,
        row=other_row,
        value="alpha",
    )
    Cell.objects.create(
        dataset=base_dataset,
        column=base_eval,
        row=base_row,
        value="pass",
    )
    Cell.objects.create(
        dataset=other_dataset,
        column=other_eval,
        row=other_row,
        value="fail",
    )

    return {
        "base_dataset": base_dataset,
        "other_dataset": other_dataset,
        "base_input": base_input,
        "other_input": other_input,
        "base_eval": base_eval,
        "other_eval": other_eval,
        "base_row": base_row,
        "other_row": other_row,
    }


@pytest.fixture
def compare_eval_metrics(compare_datasets, organization, workspace, user):
    template = EvalTemplate.objects.create(
        name="Compare score template",
        organization=organization,
        workspace=workspace,
        config={"output": "score"},
    )
    metrics = []
    for key in ("base_dataset", "other_dataset"):
        dataset = compare_datasets[key]
        dataset.column_order = list(
            Column.objects.filter(dataset=dataset).values_list("id", flat=True)
        )
        dataset.column_order = [str(column_id) for column_id in dataset.column_order]
        dataset.save(update_fields=["column_order"])
        metrics.append(
            UserEvalMetric.objects.create(
                name="Compare score",
                organization=organization,
                workspace=workspace,
                user=user,
                dataset=dataset,
                template=template,
                status=StatusType.INACTIVE.value,
            )
        )
    return metrics


@pytest.mark.django_db
def test_compare_start_evals_creates_columns(auth_client, compare_eval_metrics):
    base_metric, other_metric = compare_eval_metrics
    original_orders = {
        metric.dataset_id: list(metric.dataset.column_order)
        for metric in compare_eval_metrics
    }

    response = auth_client.post(
        f"/model-hub/datasets/{base_metric.dataset_id}/compare-datasets/start-eval/",
        {
            "user_eval_names": [base_metric.name],
            "dataset_ids": [str(other_metric.dataset_id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    for metric in compare_eval_metrics:
        metric.refresh_from_db()
        metric.dataset.refresh_from_db()
        assert metric.status == StatusType.NOT_STARTED.value
        column = Column.objects.get(dataset=metric.dataset, source_id=str(metric.id))
        reason = Column.objects.get(
            dataset=metric.dataset,
            source_id=f"{column.id}-sourceid-{metric.id}",
        )
        assert column.name == metric.name
        assert column.source == SourceChoices.EVALUATION.value
        assert column.data_type == DataTypeChoices.FLOAT.value
        assert reason.name == f"{metric.name}-reason"
        assert reason.source == SourceChoices.EVALUATION_REASON.value
        assert reason.data_type == DataTypeChoices.TEXT.value
        assert metric.dataset.column_order == [
            *original_orders[metric.dataset_id],
            str(column.id),
            str(reason.id),
        ]


@pytest.mark.django_db
def test_compare_start_evals_reuses_existing_columns(auth_client, compare_eval_metrics):
    base_metric, other_metric = compare_eval_metrics
    original_orders = {}
    reason_cells = []
    for metric in compare_eval_metrics:
        column = Column.objects.create(
            name=metric.name,
            dataset=metric.dataset,
            source_id=str(metric.id),
            source=SourceChoices.EVALUATION.value,
            data_type=DataTypeChoices.FLOAT.value,
        )
        reason = Column.objects.create(
            name=f"{metric.name}-reason",
            dataset=metric.dataset,
            source_id=f"{column.id}-sourceid-{metric.id}",
            source=SourceChoices.EVALUATION_REASON.value,
            data_type=DataTypeChoices.TEXT.value,
        )
        metric.dataset.column_order.extend([str(column.id), str(reason.id)])
        metric.dataset.save(update_fields=["column_order"])
        original_orders[metric.dataset_id] = list(metric.dataset.column_order)
        reason_cells.append(
            Cell.objects.create(
                dataset=metric.dataset,
                column=reason,
                row=Row.objects.get(dataset=metric.dataset),
                value="Previous reason",
                status=CellStatus.PASS.value,
            )
        )

    response = auth_client.post(
        f"/model-hub/datasets/{base_metric.dataset_id}/compare-datasets/start-eval/",
        {
            "user_eval_names": [base_metric.name],
            "dataset_ids": [str(other_metric.dataset_id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    for metric in compare_eval_metrics:
        metric.refresh_from_db()
        metric.dataset.refresh_from_db()
        assert metric.status == StatusType.NOT_STARTED.value
        assert metric.dataset.column_order == original_orders[metric.dataset_id]
        assert Column.objects.filter(dataset=metric.dataset).count() == 4
    for cell in reason_cells:
        cell.refresh_from_db()
        assert cell.status == CellStatus.RUNNING.value
        assert cell.value == "Previous reason"


@pytest.mark.django_db
def test_compare_delete_route_get_is_method_guarded(auth_client):
    response = auth_client.get(f"/model-hub/datasets/delete-compare/{uuid.uuid4()}/")

    assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
    assert response.json()["detail"] == "Use DELETE to remove compare dataset files."


@pytest.mark.django_db
def test_compare_row_route_delete_is_method_guarded(auth_client):
    response = auth_client.delete(
        f"/model-hub/datasets/get-compare-row/{uuid.uuid4()}/{uuid.uuid4()}/"
    )

    assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
    assert (
        response.json()["detail"]
        == "Use DELETE /datasets/delete-compare/{compare_id}/ to remove compare dataset files."
    )


def wait_for(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return condition()


def join_compare_cleanups():
    for thread in threading.enumerate():
        if thread.name == "compare-cleanup":
            thread.join(10)


def stub_storage(monkeypatch, objects):
    storage_client = Mock()
    storage_client.list_objects.return_value = objects
    monkeypatch.setattr("tfc.utils.storage.get_storage_client", lambda: storage_client)
    return storage_client


def _comparison_marker(*datasets):
    """The metadata a stored comparison of ``datasets`` keeps on this server."""
    return json.dumps({"comparison_datasets": [str(ds.id) for ds in datasets]})


@pytest.mark.django_db
def test_compare_delete_cleans_up_in_the_api_process(
    auth_client, compare_datasets, monkeypatch, tmp_path
):
    """Exit removes the marker the API wrote, even when a worker is available.

    In the distributed install a worker cannot see this process's root, so a
    cleanup handed to it leaves the marker behind.
    """
    compare_id = uuid.uuid4()
    monkeypatch.chdir(tmp_path)
    compare_dir = Path(get_compare_local_dir(compare_id))
    compare_dir.mkdir(parents=True)
    (compare_dir / "metadata.json").write_text(
        _comparison_marker(
            compare_datasets["base_dataset"], compare_datasets["other_dataset"]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("tfc.temporal.drop_in.start_activity", Mock())
    page = SimpleNamespace(object_name=f"compare/{compare_id}/page_1.json")
    storage_client = stub_storage(monkeypatch, [page])

    response = auth_client.delete(f"/model-hub/datasets/delete-compare/{compare_id}/")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"] == {"message": "File(s) deleted successfully"}
    assert compare_dir.resolve().parent == tmp_path / "media" / "compare"
    assert wait_for(lambda: not compare_dir.exists())
    storage_client.remove_object.assert_called_once_with(
        storage.UPLOAD_BUCKET_NAME, page.object_name
    )


@pytest.mark.django_db
def test_compare_delete_keeps_marker_when_storage_fails(
    auth_client, compare_datasets, monkeypatch, tmp_path
):
    compare_id = uuid.uuid4()
    monkeypatch.setenv("COMPARE_DATASET_LOCAL_ROOT", str(tmp_path / "compare"))
    compare_dir = Path(get_compare_local_dir(compare_id))
    compare_dir.mkdir(parents=True)
    (compare_dir / "metadata.json").write_text(
        _comparison_marker(
            compare_datasets["base_dataset"], compare_datasets["other_dataset"]
        ),
        encoding="utf-8",
    )
    storage_client = stub_storage(monkeypatch, [])
    storage_client.list_objects.side_effect = PermissionError("remote denied")

    response = auth_client.delete(f"/model-hub/datasets/delete-compare/{compare_id}/")
    join_compare_cleanups()

    # Cleanup runs after the response; the marker stays for the sweeps.
    assert response.status_code == status.HTTP_200_OK
    assert storage_client.list_objects.called
    assert (compare_dir / "metadata.json").exists()

    storage_client.list_objects.side_effect = None
    response = auth_client.delete(f"/model-hub/datasets/delete-compare/{compare_id}/")
    assert response.status_code == status.HTTP_200_OK
    assert wait_for(lambda: not compare_dir.exists())


# The view prepares pages on threads with their own connections.
@pytest.mark.django_db(transaction=True)
def test_compare_request_starts_the_api_sweeper(
    auth_client, compare_datasets, monkeypatch, tmp_path
):
    """The process that writes a comparison's marker also expires it."""
    monkeypatch.setenv("COMPARE_DATASET_LOCAL_ROOT", str(tmp_path / "compare"))
    sweeper = Mock()
    monkeypatch.setattr("model_hub.views.develop_dataset.start_local_sweeper", sweeper)
    pages = {}
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.upload_compare_json_to_s3",
        lambda compare_json, compare_id, page_name: pages.setdefault(
            f"compare/{compare_id}/{page_name}", compare_json
        ),
    )
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.download_json_from_s3",
        lambda object_key: pages[object_key],
    )
    base_dataset = compare_datasets["base_dataset"]

    response = auth_client.post(
        f"/model-hub/datasets/{base_dataset.id}/compare-datasets/",
        {
            "base_column_name": "input",
            "dataset_ids": [str(compare_datasets["other_dataset"].id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    compare_id = response.json()["result"]["metadata"]["compare_id"]
    assert Path(get_compare_local_dir(compare_id), "metadata.json").exists()
    sweeper.assert_called_once_with()


@pytest.mark.django_db
def test_compare_pagination_tolerates_eval_columns_without_source_id(
    compare_datasets, monkeypatch
):
    base_dataset = compare_datasets["base_dataset"]
    other_dataset = compare_datasets["other_dataset"]
    base_input = compare_datasets["base_input"]
    base_eval = compare_datasets["base_eval"]
    other_eval = compare_datasets["other_eval"]
    base_row = compare_datasets["base_row"]
    other_row = compare_datasets["other_row"]

    def fake_download_json_from_s3(object_key):
        return {
            "column_config": [
                {
                    "id": str(base_input.id),
                    "name": "input",
                    "data_type": DataTypeChoices.TEXT.value,
                }
            ],
            "table": [
                {
                    "row_id": str(base_row.id),
                    str(base_input.id): {
                        "cell_value": "alpha",
                        "cell_row_id": str(base_row.id),
                    },
                }
            ],
        }

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.download_json_from_s3",
        fake_download_json_from_s3,
    )

    view = CompareDatasetsView()
    view.process_base_values = lambda *args, **kwargs: (True, {})
    columns_qs = Column.objects.filter(dataset__in=[base_dataset, other_dataset])
    dynamic_sources = [
        SourceChoices.RUN_PROMPT.value,
        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        SourceChoices.EVALUATION_TAGS.value,
        SourceChoices.OPTIMISATION_EVALUATION_TAGS.value,
        SourceChoices.EVALUATION.value,
        SourceChoices.EXPERIMENT_EVALUATION.value,
        SourceChoices.OPTIMISATION_EVALUATION.value,
        SourceChoices.EVALUATION_REASON.value,
    ]

    result = view.get_paginated_compare_json(
        compare_id=uuid.uuid4(),
        start=0,
        end=1,
        start_page=1,
        end_page=2,
        common_columns={"judge"},
        comparison_datasets=[base_dataset, other_dataset],
        columns_lookup={
            (base_dataset.id, "judge"): base_eval,
            (other_dataset.id, "judge"): other_eval,
        },
        dataset_id=base_dataset.id,
        columns_qs=columns_qs,
        common_base_values=["alpha"],
        dataset_info={
            "alpha": {
                str(base_dataset.id): str(base_row.id),
                str(other_dataset.id): str(other_row.id),
            }
        },
        base_column_name="input",
        dynamic_sources=dynamic_sources,
        result={},
        total_pages=1,
    )

    eval_configs = [
        column
        for column in result["column_config"]
        if column.get("origin_type") == SourceChoices.EVALUATION.value
    ]
    assert len(eval_configs) == 2
    assert {column["source_id"] for column in eval_configs} == {None}
    assert result["table"][0][str(base_eval.id)]["cell_value"] == "pass"
    assert result["table"][0][str(other_eval.id)]["cell_value"] == "fail"


class _ComparisonPageStore(dict):
    """Comparison pages by storage key, with every key read and written."""

    def __init__(self):
        super().__init__()
        self.reads = []
        self.writes = []

    def keys_used_under(self, compare_id):
        prefix = f"compare/{compare_id}/"
        return [key for key in [*self.reads, *self.writes] if key.startswith(prefix)]


@pytest.fixture
def comparison_page_store(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COMPARE_DATASET_LOCAL_ROOT", str(tmp_path / "compare"))
    pages = _ComparisonPageStore()

    def upload(*, compare_id, compare_json, page_name):
        key = f"compare/{compare_id}/{page_name}"
        pages.writes.append(key)
        pages[key] = json.loads(json.dumps(compare_json))

    def download(object_key):
        pages.reads.append(object_key)
        return pages[object_key]

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.upload_compare_json_to_s3", upload
    )
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.download_json_from_s3", download
    )
    return pages


@pytest.fixture
def comparison_cell_reads(monkeypatch):
    from model_hub.views import develop_dataset

    calls = []
    original = CompareDatasetsView.process_base_values
    original_prepare = develop_dataset._prepare_compare_dataset_impl

    def read_base(self, *args, **kwargs):
        calls.append("base")
        return original(self, *args, **kwargs)

    def prepare(*args, **kwargs):
        calls.append("prepare")
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(CompareDatasetsView, "process_base_values", read_base)
    monkeypatch.setattr(develop_dataset, "_prepare_compare_dataset_impl", prepare)
    return calls


@pytest.fixture
def other_org_dataset(db):
    from accounts.models.organization import Organization

    org = Organization.objects.create(name="Second organization")
    dataset = Dataset.objects.create(name="Second dataset", organization=org)
    input_column = Column.objects.create(
        name="input",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    output_column = Column.objects.create(
        name="judge",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=input_column, row=row, value="alpha")
    Cell.objects.create(
        dataset=dataset, column=output_column, row=row, value="other-org-row"
    )
    return dataset


def _compare_request(
    client,
    base,
    compared,
    *,
    download=False,
    compare_id=None,
    base_column_name="input",
    current_page_index=0,
):
    payload = {
        "dataset_ids": [str(compared.id)],
        "base_column_name": base_column_name,
        "page_size": 10,
        "current_page_index": current_page_index,
    }
    if compare_id is not None:
        payload["compare_id"] = compare_id
    if download:
        payload["dataset_info"] = {
            "alpha": {
                str(base.id): str(Row.objects.get(dataset=base).id),
                str(compared.id): str(Row.objects.get(dataset=compared).id),
            }
        }
        payload["common_column_names"] = ["judge"]
    endpoint = "compare-datasets/download/" if download else "compare-datasets/"
    response = client.post(
        f"/model-hub/datasets/{base.id}/{endpoint}", payload, format="json"
    )
    if response.streaming:
        response._proof_body = b"".join(response.streaming_content)
    return response


def _assert_no_comparison_cells(response, cell_reads, captured):
    body = response._proof_body if response.streaming else response.content
    assert response.status_code == status.HTTP_404_NOT_FOUND, body
    assert not cell_reads
    assert not any(
        '"model_hub_cell"' in query["sql"] for query in captured.captured_queries
    )


@pytest.mark.django_db(transaction=True)
def test_compare_without_organization_returns_not_found_before_cells(
    compare_datasets, comparison_page_store, comparison_cell_reads
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.user import User
    from conftest import WorkspaceAwareAPIClient

    user = User.objects.create_user(
        email=f"compare-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Comparison user",
        organization=None,
    )
    User.objects.filter(pk=user.pk).update(organization=None)
    user.refresh_from_db()
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    base = compare_datasets["base_dataset"]
    compared = compare_datasets["other_dataset"]
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(client, base, compared)
    _assert_no_comparison_cells(response, comparison_cell_reads, captured)


@pytest.mark.django_db(transaction=True)
def test_compare_with_organization_and_no_workspace_checks_compared_dataset(
    user,
    compare_datasets,
    other_org_dataset,
    comparison_page_store,
    comparison_cell_reads,
    monkeypatch,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from rest_framework.views import APIView

    from conftest import WorkspaceAwareAPIClient

    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = compare_datasets["base_dataset"].organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client, compare_datasets["base_dataset"], other_org_dataset
        )
    _assert_no_comparison_cells(response, comparison_cell_reads, captured)


@pytest.mark.django_db(transaction=True)
def test_compare_checks_base_dataset_with_organization_and_no_workspace(
    user,
    compare_datasets,
    other_org_dataset,
    comparison_page_store,
    comparison_cell_reads,
    monkeypatch,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from rest_framework.views import APIView

    from conftest import WorkspaceAwareAPIClient

    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = user.organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client, other_org_dataset, compare_datasets["other_dataset"]
        )
    _assert_no_comparison_cells(response, comparison_cell_reads, captured)


@pytest.mark.django_db(transaction=True)
def test_compare_removed_member_returns_not_found_before_cells(
    organization, compare_datasets, comparison_page_store, comparison_cell_reads
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from conftest import WorkspaceAwareAPIClient

    member = User.objects.create_user(
        email=f"compare-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Previous member",
        organization=organization,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member, organization=organization, is_active=False
    )
    assert member.organization_id == organization.id
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client, compare_datasets["base_dataset"], compare_datasets["other_dataset"]
        )
    _assert_no_comparison_cells(response, comparison_cell_reads, captured)


@pytest.mark.django_db(transaction=True)
def test_compare_own_datasets_returns_rows(
    auth_client, compare_datasets, comparison_page_store
):
    response = _compare_request(
        auth_client, compare_datasets["base_dataset"], compare_datasets["other_dataset"]
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.data["result"]["table"]
    assert '"cell_value":"fail"' in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_compare_without_a_common_value_returns_its_columns(
    auth_client, comparison_page_store, organization, workspace
):
    base, compared = _new_compare_pair(organization, workspace, "No match")

    response = _compare_request(auth_client, base, compared, base_column_name="judge")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.data["result"]
    assert result["table"] == []
    assert [c["group"]["name"] for c in result["column_config"]] == [
        "judge",
        "input",
        "input",
    ]
    assert result["metadata"]["total_rows"] == 0
    # Nothing is stored, so there is nothing for the page to delete either.
    assert comparison_page_store == {}


@pytest.mark.django_db(transaction=True)
def test_compare_cached_page_checks_dataset_scope(
    auth_client,
    user,
    compare_datasets,
    other_org_dataset,
    comparison_page_store,
    comparison_cell_reads,
    monkeypatch,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from rest_framework.views import APIView

    from conftest import WorkspaceAwareAPIClient

    base = compare_datasets["base_dataset"]
    own = compare_datasets["other_dataset"]
    built = _compare_request(auth_client, base, own)
    assert built.status_code == status.HTTP_200_OK, built.content
    compare_id = built.data["result"]["metadata"]["compare_id"]
    comparison_cell_reads.clear()
    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = other_org_dataset.organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(client, base, own, compare_id=compare_id)
    _assert_no_comparison_cells(response, comparison_cell_reads, captured)


@pytest.mark.django_db(transaction=True)
def test_compare_download_checks_compared_dataset_before_cells(
    user, compare_datasets, other_org_dataset, comparison_page_store, monkeypatch
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from rest_framework.views import APIView

    from conftest import WorkspaceAwareAPIClient

    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = user.organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client, compare_datasets["base_dataset"], other_org_dataset, download=True
        )
    _assert_no_comparison_cells(response, [], captured)


@pytest.mark.django_db(transaction=True)
def test_compare_download_checks_base_dataset_before_cells(
    user, compare_datasets, other_org_dataset, comparison_page_store, monkeypatch
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from rest_framework.views import APIView

    from conftest import WorkspaceAwareAPIClient

    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = user.organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client, other_org_dataset, compare_datasets["other_dataset"], download=True
        )
    _assert_no_comparison_cells(response, [], captured)


@pytest.mark.django_db(transaction=True)
def test_compare_download_without_organization_returns_not_found_before_cells(
    compare_datasets,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.user import User
    from conftest import WorkspaceAwareAPIClient

    member = User.objects.create_user(
        email=f"compare-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Comparison user",
        organization=None,
    )
    User.objects.filter(pk=member.pk).update(organization=None)
    member.refresh_from_db()
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client,
            compare_datasets["base_dataset"],
            compare_datasets["other_dataset"],
            download=True,
        )
    _assert_no_comparison_cells(response, [], captured)


@pytest.mark.django_db(transaction=True)
def test_compare_download_own_datasets_returns_rows(auth_client, compare_datasets):
    response = _compare_request(
        auth_client,
        compare_datasets["base_dataset"],
        compare_datasets["other_dataset"],
        download=True,
    )
    assert response.status_code == status.HTTP_200_OK
    assert b"fail" in response._proof_body


@pytest.mark.django_db(transaction=True)
def test_compare_download_removed_member_returns_not_found_before_cells(
    organization, compare_datasets
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from conftest import WorkspaceAwareAPIClient

    member = User.objects.create_user(
        email=f"compare-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Previous member",
        organization=organization,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member, organization=organization, is_active=False
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client,
            compare_datasets["base_dataset"],
            compare_datasets["other_dataset"],
            download=True,
        )
    _assert_no_comparison_cells(response, [], captured)


@pytest.mark.django_db(transaction=True)
def test_compare_download_uses_rows_from_resolved_datasets(
    auth_client, compare_datasets, other_org_dataset
):
    base = compare_datasets["base_dataset"]
    compared = compare_datasets["other_dataset"]
    second_row = Row.objects.get(dataset=other_org_dataset)
    response = auth_client.post(
        f"/model-hub/datasets/{base.id}/compare-datasets/download/",
        {
            "dataset_ids": [str(compared.id)],
            "base_column_name": "input",
            "dataset_info": {
                "alpha": {
                    str(base.id): str(compare_datasets["base_row"].id),
                    str(compared.id): str(second_row.id),
                }
            },
            "common_column_names": ["judge"],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    csv = b"".join(response.streaming_content).decode()
    assert "pass" in csv
    assert "other-org-row" not in csv
    assert "judge-Other Compare Dataset" not in csv


@pytest.mark.django_db(transaction=True)
def test_compare_download_ignores_rows_from_another_dataset_in_organization(
    auth_client, compare_datasets
):
    base = compare_datasets["base_dataset"]
    compared = compare_datasets["other_dataset"]
    another = Dataset.objects.create(
        name="Additional Compare Dataset",
        organization=base.organization,
        workspace=base.workspace,
    )
    column = Column.objects.create(
        name="judge",
        dataset=another,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
    )
    row = Row.objects.create(dataset=another, order=0)
    Cell.objects.create(dataset=another, column=column, row=row, value="extra-row")
    response = auth_client.post(
        f"/model-hub/datasets/{base.id}/compare-datasets/download/",
        {
            "dataset_ids": [str(compared.id)],
            "base_column_name": "input",
            "dataset_info": {
                "alpha": {
                    str(base.id): str(compare_datasets["base_row"].id),
                    str(compared.id): str(row.id),
                }
            },
            "common_column_names": ["judge"],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    csv = b"".join(response.streaming_content).decode()
    assert "pass" in csv
    assert "extra-row" not in csv
    assert "judge-Other Compare Dataset" not in csv


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize("repeat_base", [False, True])
def test_compare_repeated_dataset_ids_return_bad_request(
    auth_client, compare_datasets, download, repeat_base
):
    base = compare_datasets["base_dataset"]
    compared = compare_datasets["other_dataset"]
    dataset_ids = (
        [str(base.id)] if repeat_base else [str(compared.id), str(compared.id)]
    )
    endpoint = "compare-datasets/download/" if download else "compare-datasets/"
    payload: dict[str, object] = {
        "dataset_ids": dataset_ids,
        "base_column_name": "input",
        "page_size": 10,
        "current_page_index": 0,
    }
    if download:
        payload["dataset_info"] = {
            "alpha": {
                str(base.id): str(compare_datasets["base_row"].id),
                str(compared.id): str(compare_datasets["other_row"].id),
            }
        }
        payload["common_column_names"] = ["judge"]
    response = auth_client.post(
        f"/model-hub/datasets/{base.id}/{endpoint}", payload, format="json"
    )
    if download:
        assert response.status_code == status.HTTP_200_OK, response.content
        csv = b"".join(response.streaming_content).decode()
        assert "judge-Base Compare Dataset" in csv
        assert csv.count("judge-Other Compare Dataset") == (0 if repeat_base else 1)
        assert csv.count("pass") == 1
        assert csv.count("fail") == (0 if repeat_base else 1)
    else:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "Invalid dataset IDs provided." in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_compare_download_resolves_repeated_dataset_once(auth_client, compare_datasets):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    base = compare_datasets["base_dataset"]
    compared = compare_datasets["other_dataset"]
    with CaptureQueriesContext(connection) as queries:
        response = auth_client.post(
            f"/model-hub/datasets/{base.id}/compare-datasets/download/",
            {
                "dataset_ids": [str(compared.id), str(compared.id)],
                "base_column_name": "input",
                "dataset_info": {
                    "alpha": {
                        str(base.id): str(compare_datasets["base_row"].id),
                        str(compared.id): str(compare_datasets["other_row"].id),
                    }
                },
                "common_column_names": ["judge"],
            },
            format="json",
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    compared_lookups = [
        query
        for query in queries
        if f'FROM "{Dataset._meta.db_table}"' in query["sql"]
        and compared.id.hex in query["sql"]
    ]
    assert len(compared_lookups) == 1


@pytest.mark.django_db(transaction=True)
def test_compare_download_base_in_selected_ids_returns_rows(
    auth_client, compare_datasets
):
    base = compare_datasets["base_dataset"]
    compared = compare_datasets["other_dataset"]
    response = auth_client.post(
        f"/model-hub/datasets/{base.id}/compare-datasets/download/",
        {
            "dataset_ids": [str(base.id), str(compared.id)],
            "base_column_name": "input",
            "dataset_info": {
                "alpha": {
                    str(base.id): str(compare_datasets["base_row"].id),
                    str(compared.id): str(compare_datasets["other_row"].id),
                }
            },
            "common_column_names": ["judge"],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    csv = b"".join(response.streaming_content).decode()
    assert csv.count("judge-Base Compare Dataset") == 1
    assert csv.count("judge-Other Compare Dataset") == 1
    assert "pass" in csv and "fail" in csv


@pytest.mark.django_db(transaction=True)
def test_compare_cached_page_repeated_ids_return_bad_request(
    auth_client, compare_datasets, comparison_page_store
):
    base = compare_datasets["base_dataset"]
    compared = compare_datasets["other_dataset"]
    built = _compare_request(auth_client, base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content
    compare_id = built.data["result"]["metadata"]["compare_id"]
    response = auth_client.post(
        f"/model-hub/datasets/{base.id}/compare-datasets/",
        {
            "dataset_ids": [str(compared.id), str(compared.id)],
            "base_column_name": "input",
            "page_size": 10,
            "current_page_index": 0,
            "compare_id": compare_id,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "Invalid dataset IDs provided." in response.content.decode()


def _compare_dataset(organization, workspace, name, rows):
    """Create a dataset with input and judge columns and one row for each
    (input, judge) value pair in ``rows``."""
    dataset = Dataset.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    columns = [
        Column.objects.create(
            name=column_name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        for column_name in ("input", "judge")
    ]
    for order, values in enumerate(rows):
        row = Row.objects.create(dataset=dataset, order=order)
        for column, value in zip(columns, values, strict=True):
            Cell.objects.create(dataset=dataset, column=column, row=row, value=value)
    return dataset


def _new_compare_pair(organization, workspace, label, base_value="alpha"):
    return [
        _compare_dataset(
            organization,
            workspace,
            f"{label} {index}",
            [(base_value, f"{label}-{index}")],
        )
        for index in range(2)
    ]


def _another_organization():
    """Create another organization with an owner and a default workspace."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level

    other_organization = Organization.objects.create(name="Additional organization")
    other_owner = User.objects.create_user(
        email=f"compare-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Comparison owner",
        organization=other_organization,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=other_owner,
        organization=other_organization,
        level=Level.OWNER,
        is_active=True,
    )
    other_workspace = Workspace.objects.create(
        name="Additional workspace",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=other_owner,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=other_owner,
        workspace=other_workspace,
        level=Level.OWNER,
        is_active=True,
        organization_membership=membership,
    )
    return other_organization, other_owner, other_workspace


def _client_without_workspace(user):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    return client


@contextlib.contextmanager
def _request_binding(organization, workspace=None):
    """Bind the organization and workspace of requests from clients that send
    no workspace header. Requests from a workspace-bound client inside the
    block would replace this binding, so the block must not make any."""
    from rest_framework.views import APIView

    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = workspace
        return initial(view, request, *args, **kwargs)

    APIView.initial = bound_initial
    try:
        yield
    finally:
        APIView.initial = initial


def _store_comparison(owner, base, compared, *, any_organization=False):
    """Build and store a comparison of ``base`` and ``compared`` as ``owner``
    with no bound workspace, and return its compare_id.

    With ``any_organization`` the datasets are resolved without the
    organization filter, so the stored comparison can pair datasets of two
    organizations.
    """
    from model_hub.views import develop_dataset

    resolver = (
        mock.patch.object(
            develop_dataset,
            "_request_dataset_queryset",
            lambda _request: Dataset.objects.filter(deleted=False),
        )
        if any_organization
        else contextlib.nullcontext()
    )
    with resolver, _request_binding(base.organization):
        built = _compare_request(_client_without_workspace(owner), base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content
    return built.data["result"]["metadata"]["compare_id"]


def _download(
    client,
    base,
    datasets,
    *,
    compare_id=None,
    with_rows=False,
    base_column_name="input",
):
    """Download a comparison. Without ``with_rows`` the payload has the shape
    the comparison page sends: the selected datasets, the base column and the
    compare_id."""
    payload: dict[str, object] = {
        "dataset_ids": [str(dataset.id) for dataset in datasets],
        "base_column_name": base_column_name,
    }
    if compare_id is not None:
        payload["compare_id"] = compare_id
    if with_rows:
        payload["dataset_info"] = {
            "alpha": {
                str(dataset.id): str(Row.objects.get(dataset=dataset).id)
                for dataset in [base, *datasets]
            }
        }
        payload["common_column_names"] = ["judge"]
    response = client.post(
        f"/model-hub/datasets/{base.id}/compare-datasets/download/",
        payload,
        format="json",
    )
    if response.streaming:
        response._proof_body = b"".join(response.streaming_content)
    return response


def _body(response):
    body = response._proof_body if response.streaming else response.content
    return body.decode()


def _member_client(organization, workspace):
    """An active organization member, not an admin, bound to ``workspace``."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from conftest import WorkspaceAwareAPIClient
    from tfc.constants.levels import Level

    member = User.objects.create_user(
        email=f"compare-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Comparison member",
        organization=organization,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member, organization=organization, level=Level.MEMBER, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
        organization_membership=org_membership,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    return client


@pytest.fixture
def compare_member_client(organization, workspace):
    client = _member_client(organization, workspace)
    yield client
    client.stop_workspace_injection()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize("scope", ["another_organization", "another_workspace"])
def test_compare_cached_id_of_another_scope_builds_requested_datasets(
    auth_client,
    compare_member_client,
    compare_datasets,
    comparison_page_store,
    organization,
    workspace,
    scope,
    download,
):
    from accounts.models.workspace import Workspace
    from conftest import WorkspaceAwareAPIClient

    if scope == "another_organization":
        other_organization, other_user, other_workspace = _another_organization()
        builder = WorkspaceAwareAPIClient()
        builder.force_authenticate(user=other_user)
    else:
        other_organization = organization
        other_workspace = Workspace.objects.create(
            name="Additional workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=workspace.created_by,
        )
        builder = WorkspaceAwareAPIClient()
        builder.force_authenticate(user=workspace.created_by)

    builder.set_workspace(other_workspace)
    cached_base, cached_other = _new_compare_pair(
        other_organization, other_workspace, "Cached pair", "cached-alpha"
    )
    built = _compare_request(builder, cached_base, cached_other)
    assert built.status_code == status.HTTP_200_OK, built.content
    compare_id = built.data["result"]["metadata"]["compare_id"]
    builder.stop_workspace_injection()

    base, compared = _new_compare_pair(organization, workspace, "Requested pair")
    response = _compare_request(
        compare_member_client, base, compared, download=download, compare_id=compare_id
    )
    body = _body(response)
    assert response.status_code == status.HTTP_200_OK, body
    assert "Requested pair-1" in body
    assert "Cached pair" not in body
    if not download:
        assert response.data["result"]["metadata"]["compare_id"] != compare_id


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize("scope", ["another_organization", "another_workspace"])
def test_compare_cached_id_for_same_base_and_another_compared_dataset_is_not_served(
    user,
    compare_member_client,
    comparison_page_store,
    organization,
    workspace,
    scope,
    download,
):
    """A comparison stored for the requested base and a dataset outside the
    request scope is not served for the base and the requested dataset: the
    request is handled like one with a compare_id that has no stored
    comparison."""
    from accounts.models.workspace import Workspace

    base = _compare_dataset(
        organization,
        workspace,
        "Requested base",
        [("alpha", "requested-base-alpha"), ("stored-beta", "requested-base-beta")],
    )
    compared = _compare_dataset(
        organization,
        workspace,
        "Requested compared",
        [("alpha", "requested-compared-alpha")],
    )
    if scope == "another_workspace":
        stored_organization = organization
        stored_workspace = Workspace.objects.create(
            name="Additional workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
    else:
        stored_organization, _, stored_workspace = _another_organization()
    stored = _compare_dataset(
        stored_organization,
        stored_workspace,
        "Stored compared",
        [("stored-beta", "stored-compared-beta")],
    )
    compare_id = _store_comparison(
        user, base, stored, any_organization=scope == "another_organization"
    )

    if download:
        response = _download(
            compare_member_client, base, [compared], compare_id=compare_id
        )
    else:
        response = _compare_request(
            compare_member_client, base, compared, compare_id=compare_id
        )
    body = _body(response)
    assert "stored-" not in body
    if download:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, body
        assert "Unable to download dataset" in body
    else:
        assert response.status_code == status.HTTP_200_OK, body
        assert "requested-compared-alpha" in body
        assert response.data["result"]["metadata"]["compare_id"] != compare_id


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize(
    "compare_id_kind", ["another_organization", "mixed_organizations", "unknown"]
)
def test_compare_owner_without_workspace_gets_not_found_for_another_organization_datasets(
    user,
    comparison_page_store,
    organization,
    workspace,
    compare_id_kind,
    download,
):
    """An owner with no bound workspace passes the workspace check, and every
    named dataset is still resolved within the owner's organization, whether
    the compare_id is stored or unknown."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    other_organization, other_owner, other_workspace = _another_organization()
    own_base, own_compared = _new_compare_pair(organization, workspace, "Own pair")
    if compare_id_kind == "mixed_organizations":
        base = own_base
        compared = _compare_dataset(
            other_organization,
            other_workspace,
            "Stored pair 1",
            [("alpha", "Stored pair-1")],
        )
        compare_id = _store_comparison(user, base, compared, any_organization=True)
    else:
        base, compared = _new_compare_pair(
            other_organization, other_workspace, "Stored pair"
        )
        if compare_id_kind == "another_organization":
            compare_id = _store_comparison(other_owner, base, compared)
        else:
            compare_id = str(uuid.uuid4())

    client = _client_without_workspace(user)
    with _request_binding(organization):
        if download:
            own = _download(client, own_base, [own_compared], with_rows=True)
        else:
            own = _compare_request(client, own_base, own_compared)
        with CaptureQueriesContext(connection) as captured:
            if download:
                response = _download(
                    client, base, [compared], compare_id=compare_id, with_rows=True
                )
            else:
                response = _compare_request(
                    client, base, compared, compare_id=compare_id
                )
    assert own.status_code == status.HTTP_200_OK, _body(own)
    assert "Own pair-1" in _body(own)
    _assert_no_comparison_cells(response, [], captured)
    assert "Stored pair" not in _body(response)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("requester", ["owner", "member"])
def test_compare_matching_compare_id_serves_stored_pages_and_download(
    requester,
    auth_client,
    compare_member_client,
    comparison_page_store,
    comparison_cell_reads,
    organization,
    workspace,
):
    client = auth_client if requester == "owner" else compare_member_client
    base, compared = _new_compare_pair(organization, workspace, "Served pair")
    built = _compare_request(client, base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content
    assert "prepare" in comparison_cell_reads
    compare_id = built.data["result"]["metadata"]["compare_id"]
    comparison_cell_reads.clear()

    cached = _compare_request(client, base, compared, compare_id=compare_id)
    assert cached.status_code == status.HTTP_200_OK, cached.content
    assert cached.data["result"]["metadata"]["compare_id"] == compare_id
    assert "Served pair-1" in cached.content.decode()
    assert "prepare" not in comparison_cell_reads

    csv = _download(client, base, [compared], compare_id=compare_id)
    assert csv.status_code == status.HTTP_200_OK, _body(csv)
    assert "Served pair-1" in _body(csv)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "request_shape", ["compare", "download_with_rows", "download_without_rows"]
)
def test_compare_unknown_compare_id_is_a_cache_miss(
    auth_client,
    comparison_page_store,
    comparison_cell_reads,
    organization,
    workspace,
    request_shape,
):
    """A compare_id with no stored comparison on this server is built again
    from the requested datasets under a new compare_id, and nothing is read
    or stored under the id sent. Its download uses the rows sent with the
    request."""
    base, compared = _new_compare_pair(organization, workspace, "Fresh pair")
    compare_id = str(uuid.uuid4())
    if request_shape == "compare":
        response = _compare_request(auth_client, base, compared, compare_id=compare_id)
        assert response.status_code == status.HTTP_200_OK, response.content
        new_compare_id = response.data["result"]["metadata"]["compare_id"]
        assert new_compare_id != compare_id
        assert "prepare" in comparison_cell_reads
        assert "Fresh pair-1" in response.content.decode()
        assert comparison_page_store.keys_used_under(compare_id) == []
        assert not Path(get_compare_local_dir(compare_id)).exists()
        assert f"compare/{new_compare_id}/page_1.json" in comparison_page_store
    elif request_shape == "download_with_rows":
        response = _download(
            auth_client, base, [compared], compare_id=compare_id, with_rows=True
        )
        assert response.status_code == status.HTTP_200_OK, _body(response)
        assert "Fresh pair-1" in _body(response)
    else:
        response = _download(auth_client, base, [compared], compare_id=compare_id)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, _body(response)
        assert "Unable to download dataset" in _body(response)


def _page_of_another_selection(label):
    """A stored comparison page in the shape the comparison builder writes."""
    column_id = str(uuid.uuid4())
    return {
        "column_config": [
            {
                "id": column_id,
                "name": f"{label} column",
                "data_type": DataTypeChoices.TEXT.value,
            }
        ],
        "table": [
            {
                "row_id": str(uuid.uuid4()),
                column_id: {
                    "cell_value": f"{label} value",
                    "cell_row_id": str(uuid.uuid4()),
                },
            }
        ],
    }


@pytest.mark.django_db(transaction=True)
def test_compare_id_without_stored_metadata_reads_none_of_its_pages(
    auth_client, comparison_page_store, organization, workspace
):
    """Storage can hold pages under a compare_id that has no stored comparison
    on this server, written for another selection. A later block request
    with that id builds the requested comparison under a new compare_id, and
    reads and writes nothing under the id sent."""
    base, compared = _new_compare_pair(organization, workspace, "Requested pair")
    compare_id = str(uuid.uuid4())
    comparison_page_store[f"compare/{compare_id}/page_2.json"] = (
        _page_of_another_selection("Earlier selection")
    )

    response = _compare_request(
        auth_client, base, compared, compare_id=compare_id, current_page_index=1
    )

    body = _body(response)
    assert response.status_code == status.HTTP_200_OK, body
    assert "Earlier selection" not in body
    new_compare_id = response.data["result"]["metadata"]["compare_id"]
    assert new_compare_id != compare_id
    assert response.data["result"]["table"] == []
    assert response.data["result"]["metadata"]["total_rows"] == 1
    assert comparison_page_store.keys_used_under(compare_id) == []
    assert not Path(get_compare_local_dir(compare_id)).exists()
    assert f"compare/{new_compare_id}/page_1.json" in comparison_page_store.writes


@pytest.mark.django_db(transaction=True)
def test_compare_reads_only_the_pages_of_the_stored_comparison(
    auth_client, comparison_page_store, organization, workspace
):
    """A block after the last page of a stored comparison is empty, even when
    storage has a later page under the same compare_id."""
    base, compared = _new_compare_pair(organization, workspace, "One page pair")
    built = _compare_request(auth_client, base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content
    compare_id = built.data["result"]["metadata"]["compare_id"]
    comparison_page_store[f"compare/{compare_id}/page_2.json"] = (
        _page_of_another_selection("Later page")
    )
    comparison_page_store.reads.clear()

    response = _compare_request(
        auth_client, base, compared, compare_id=compare_id, current_page_index=1
    )

    body = _body(response)
    assert response.status_code == status.HTTP_200_OK, body
    assert "Later page" not in body
    assert response.data["result"]["metadata"]["compare_id"] == compare_id
    assert response.data["result"]["table"] == []
    assert comparison_page_store.reads == []


def _base_values(response, base):
    base_column_id = str(Column.objects.get(dataset=base, name="input").id)
    table = response.data["result"]["table"]
    return [row[base_column_id]["cell_value"] for row in table]


@pytest.mark.django_db(transaction=True)
def test_compare_later_blocks_return_rows_of_the_requested_comparison(
    auth_client, comparison_page_store, comparison_cell_reads, organization, workspace
):
    """Later blocks sent with the returned compare_id get the next pages of
    that comparison. On a server with no stored comparison for the id, the
    block is the requested page of a new build under a new compare_id, and
    the blocks after it are served from that build."""
    values = [f"value-{index:02d}" for index in range(25)]
    base, compared = [
        _compare_dataset(
            organization,
            workspace,
            f"Paged {index}",
            [(value, f"Paged {index} {value}") for value in values],
        )
        for index in range(2)
    ]
    first = _compare_request(auth_client, base, compared)
    assert first.status_code == status.HTTP_200_OK, first.content
    compare_id = first.data["result"]["metadata"]["compare_id"]
    blocks = [first] + [
        _compare_request(
            auth_client, base, compared, compare_id=compare_id, current_page_index=page
        )
        for page in (1, 2)
    ]
    for block in blocks:
        assert block.status_code == status.HTTP_200_OK, block.content
        assert block.data["result"]["metadata"]["compare_id"] == compare_id
        assert block.data["result"]["metadata"]["total_rows"] == len(values)
    block_values = [_base_values(block, base) for block in blocks]
    assert [len(page) for page in block_values] == [10, 10, 5]
    assert sorted(value for page in block_values for value in page) == values
    assert comparison_cell_reads.count("prepare") == 1

    # The stored metadata is kept on the server that built the comparison.
    shutil.rmtree(get_compare_local_dir(compare_id))
    rebuilt = _compare_request(
        auth_client, base, compared, compare_id=compare_id, current_page_index=1
    )
    assert rebuilt.status_code == status.HTTP_200_OK, rebuilt.content
    new_compare_id = rebuilt.data["result"]["metadata"]["compare_id"]
    assert new_compare_id != compare_id
    assert comparison_cell_reads.count("prepare") == 2
    assert (
        rebuilt.data["result"]["table"]
        == comparison_page_store[f"compare/{new_compare_id}/page_2.json"]["table"]
    )
    assert len(_base_values(rebuilt, base)) == 10
    assert set(_base_values(rebuilt, base)) <= set(values)

    last = _compare_request(
        auth_client, base, compared, compare_id=new_compare_id, current_page_index=2
    )
    assert last.status_code == status.HTTP_200_OK, last.content
    assert last.data["result"]["metadata"]["compare_id"] == new_compare_id
    assert comparison_cell_reads.count("prepare") == 2
    assert (
        last.data["result"]["table"]
        == comparison_page_store[f"compare/{new_compare_id}/page_3.json"]["table"]
    )
    assert len(_base_values(last, base)) == 5


class _TimeWithoutWaits:
    """The time module, except that a wait fails the request at once."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(seconds):
        raise AssertionError("waited for a stored comparison")


def _comparison_shown(response):
    """The columns, rows and counts a comparison response shows, without the
    ids each build assigns."""
    result = response.data["result"]
    rows = sorted(
        json.dumps(
            {key: value for key, value in row.items() if key != "row_id"},
            sort_keys=True,
        )
        for row in result.get("table", [])
    )
    counts = {
        key: value for key, value in result["metadata"].items() if key != "compare_id"
    }
    return result.get("column_config"), rows, counts


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize(
    "stored_state", ["completed", "too_few_pages", "still_building"]
)
def test_compare_id_of_another_selection_gets_the_unknown_id_response(
    auth_client,
    comparison_page_store,
    organization,
    workspace,
    monkeypatch,
    stored_state,
    download,
):
    """A compare_id stored on this server for another selection gets the same
    response as a compare_id with no stored comparison. Its page count is
    not checked and its build is not waited for."""
    from model_hub.views import develop_dataset

    stored_base, stored_compared = _new_compare_pair(
        organization, workspace, "Stored pair"
    )
    built = _compare_request(auth_client, stored_base, stored_compared)
    assert built.status_code == status.HTTP_200_OK, built.content
    compare_id = built.data["result"]["metadata"]["compare_id"]
    metadata_path = Path(get_compare_metadata_path(compare_id))
    metadata = json.loads(metadata_path.read_text())
    if stored_state == "too_few_pages":
        metadata["total_pages"] = 0
    elif stored_state == "still_building":
        metadata.update(status="processing", total_processed=1)
    stored_metadata = json.dumps(metadata)
    metadata_path.write_text(stored_metadata)
    comparison_page_store.reads.clear()
    comparison_page_store.writes.clear()
    monkeypatch.setattr(develop_dataset, "time", _TimeWithoutWaits())

    base, compared = _new_compare_pair(organization, workspace, "Requested pair")
    if download:
        responses = [
            _download(auth_client, base, [compared], compare_id=sent, with_rows=True)
            for sent in (compare_id, str(uuid.uuid4()))
        ]
    else:
        responses = [
            _compare_request(auth_client, base, compared, compare_id=sent)
            for sent in (compare_id, str(uuid.uuid4()))
        ]
    stored_id_response, unknown_id_response = responses

    body = _body(stored_id_response)
    assert stored_id_response.status_code == status.HTTP_200_OK, body
    assert unknown_id_response.status_code == status.HTTP_200_OK
    assert "Requested pair-1" in body
    assert "Stored pair" not in body
    if download:
        assert body == _body(unknown_id_response)
    else:
        assert _comparison_shown(stored_id_response) == _comparison_shown(
            unknown_id_response
        )
        assert stored_id_response.data["result"]["metadata"]["compare_id"] not in (
            compare_id,
            unknown_id_response.data["result"]["metadata"]["compare_id"],
        )
    assert metadata_path.read_text() == stored_metadata
    assert comparison_page_store.keys_used_under(compare_id) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
def test_compare_id_still_building_checks_dataset_scope_first(
    user, comparison_page_store, organization, monkeypatch, download
):
    """A compare_id stored for the requested selection and still being built
    returns 404 at once when the datasets are not found in the request's
    organization. The page count and the build are not checked first."""
    from model_hub.views import develop_dataset

    other_organization, other_owner, other_workspace = _another_organization()
    base, compared = _new_compare_pair(
        other_organization, other_workspace, "Building pair"
    )
    compare_id = _store_comparison(other_owner, base, compared)
    metadata_path = Path(get_compare_metadata_path(compare_id))
    metadata = json.loads(metadata_path.read_text())
    metadata.update(status="processing", total_processed=1)
    metadata_path.write_text(json.dumps(metadata))
    monkeypatch.setattr(develop_dataset, "time", _TimeWithoutWaits())

    client = _client_without_workspace(user)
    with _request_binding(organization):
        if download:
            response = _download(client, base, [compared], compare_id=compare_id)
        else:
            response = _compare_request(client, base, compared, compare_id=compare_id)
    body = _body(response)
    assert response.status_code == status.HTTP_404_NOT_FOUND, body
    assert "Building pair" not in body


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("with_compare_id", [False, True])
@pytest.mark.parametrize("selection", ["base_missing", "base_last"])
def test_compare_download_keeps_selected_dataset_order(
    auth_client,
    comparison_page_store,
    organization,
    workspace,
    selection,
    with_compare_id,
):
    base, compared = _new_compare_pair(organization, workspace, "Ordered pair")
    if selection == "base_missing":
        listed, expected = [compared], [base, compared]
    else:
        listed, expected = [compared, base], [compared, base]
    compare_id = None
    if with_compare_id:
        built = _compare_request(auth_client, base, compared)
        assert built.status_code == status.HTTP_200_OK, built.content
        compare_id = built.data["result"]["metadata"]["compare_id"]

    response = _download(
        auth_client,
        base,
        listed,
        compare_id=compare_id,
        with_rows=not with_compare_id,
    )
    assert response.status_code == status.HTTP_200_OK, _body(response)
    header = _body(response).splitlines()[0].split(",")
    assert header[0] == "input"
    dataset_order = list(
        dict.fromkeys(column.rsplit("-", 1)[1] for column in header[1:])
    )
    assert dataset_order == [dataset.name for dataset in expected]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
def test_compare_cached_id_with_another_base_column_is_not_served(
    auth_client, comparison_page_store, organization, workspace, download
):
    """Joined on the judge column, the pair has no common value. The pages
    stored for the input column are not served, and download has no rows."""
    base, compared = _new_compare_pair(organization, workspace, "Joined pair")
    built = _compare_request(auth_client, base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content
    compare_id = built.data["result"]["metadata"]["compare_id"]
    if download:
        response = _download(
            auth_client,
            base,
            [compared],
            compare_id=compare_id,
            base_column_name="judge",
        )
    else:
        response = _compare_request(
            auth_client,
            base,
            compared,
            compare_id=compare_id,
            base_column_name="judge",
        )
    body = _body(response)
    # A stored cell value; an answer without rows still names its columns.
    assert "Joined pair-" not in body
    if download:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, body
        assert "Unable to download dataset" in body
    else:
        assert response.status_code == status.HTTP_200_OK, body
        assert not response.data["result"].get("table")
        assert response.data["result"]["metadata"]["total_rows"] == 0
        assert response.data["result"]["metadata"]["compare_id"] != compare_id


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
def test_compare_member_without_workspace_returns_not_found(
    compare_member_client,
    compare_datasets,
    comparison_page_store,
    organization,
    workspace,
    monkeypatch,
    download,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from rest_framework.views import APIView

    from accounts.models.workspace import Workspace

    another_workspace = Workspace.objects.create(
        name="Additional workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=workspace.created_by,
    )
    base, compared = _new_compare_pair(organization, another_workspace, "Other pair")
    compare_member_client.stop_workspace_injection()
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=compare_member_client.handler._force_user)
    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)
    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(client, base, compared, download=download)
    _assert_no_comparison_cells(response, [], captured)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
def test_compare_member_of_non_default_workspace_gets_not_found_for_default_workspace_datasets(
    compare_datasets,
    comparison_page_store,
    organization,
    workspace,
    download,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.workspace import Workspace

    bound_workspace = Workspace.objects.create(
        name="Team workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=workspace.created_by,
    )
    assert bound_workspace.is_default is False
    assert compare_datasets["base_dataset"].workspace.is_default is True
    client = _member_client(organization, bound_workspace)
    own_base, own_compared = _new_compare_pair(organization, bound_workspace, "Team")
    own = _compare_request(client, own_base, own_compared, download=download)
    assert own.status_code == status.HTTP_200_OK, _body(own)
    assert "Team-1" in _body(own)

    with CaptureQueriesContext(connection) as captured:
        response = _compare_request(
            client,
            compare_datasets["base_dataset"],
            compare_datasets["other_dataset"],
            download=download,
        )
    client.stop_workspace_injection()
    _assert_no_comparison_cells(response, [], captured)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("download", [False, True])
def test_compare_owner_without_workspace_keeps_organization_scope(
    user, compare_datasets, comparison_page_store, download
):
    client = _client_without_workspace(user)
    with _request_binding(compare_datasets["base_dataset"].organization):
        response = _compare_request(
            client,
            compare_datasets["base_dataset"],
            compare_datasets["other_dataset"],
            download=download,
        )
    assert response.status_code == status.HTTP_200_OK, _body(response)
    assert "fail" in _body(response)


def _store_one_row_comparison(pages, datasets, value):
    """Store a completed one-page comparison of ``datasets`` on this server
    and in ``pages``, with one row whose base cell shows ``value``. Return
    the compare_id and the row id."""
    compare_id = str(uuid.uuid4())
    row_id = str(uuid.uuid4())
    base_input = Column.objects.get(dataset=datasets[0], name="input")
    metadata = {
        "status": "completed",
        "total_rows": 1,
        "total_pages": 1,
        "total_processed": 1,
        "dataset_info": {},
        "base_column_name": "input",
        "base_dataset_id": str(datasets[0].id),
        "comparison_datasets": [str(dataset.id) for dataset in datasets],
        "common_column_names": ["input", "judge"],
        "file_row_ids": {row_id: "page_1"},
    }
    compare_dir = Path(get_compare_local_dir(compare_id))
    compare_dir.mkdir(parents=True)
    (compare_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    pages[f"compare/{compare_id}/page_1.json"] = {
        "column_config": [],
        "table": [{"row_id": row_id, str(base_input.id): {"cell_value": value}}],
    }
    return compare_id, row_id


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["another_organization", "own_organization"])
def test_compare_row_reads_only_comparisons_in_the_request_scope(
    auth_client, comparison_page_store, organization, workspace, scope
):
    """A stored comparison is read only when every one of its datasets is in
    the request scope. Otherwise the response is 404 and no page is read."""
    base = _compare_dataset(organization, workspace, "Row base", [("alpha", "a")])
    if scope == "another_organization":
        other_organization, _, other_workspace = _another_organization()
        compared = _compare_dataset(
            other_organization, other_workspace, "Row compared", [("alpha", "b")]
        )
    else:
        compared = _compare_dataset(
            organization, workspace, "Row compared", [("alpha", "b")]
        )
    compare_id, row_id = _store_one_row_comparison(
        comparison_page_store, [base, compared], "stored-row-value"
    )

    response = auth_client.get(
        f"/model-hub/datasets/get-compare-row/{compare_id}/{row_id}/"
    )

    body = response.content.decode()
    if scope == "another_organization":
        assert response.status_code == status.HTTP_404_NOT_FOUND, body
        assert "stored-row-value" not in body
        assert comparison_page_store.reads == []
    else:
        assert response.status_code == status.HTTP_200_OK, body
        assert "stored-row-value" in body


def _judge_cells_by_row_input(client, built, base, compared):
    """Open every row of a built comparison. Return the judge cells of
    ``base`` and ``compared`` under the row's input value."""
    result = built.data["result"]
    compare_id = result["metadata"]["compare_id"]
    base_input = Column.objects.get(dataset=base, name="input")
    judges = [Column.objects.get(dataset=ds, name="judge") for ds in (base, compared)]
    cells = {}
    for row in result["table"]:
        response = client.get(
            f"/model-hub/datasets/get-compare-row/{compare_id}/{row['row_id']}/"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        opened = response.json()["result"]["table"][0]
        cells[opened[str(base_input.id)]["cell_value"]] = [
            opened[str(judge.id)] for judge in judges
        ]
    return cells


@pytest.mark.django_db(transaction=True)
def test_compare_row_with_a_prompt_column_only_in_the_compared_dataset(
    auth_client, comparison_page_store, organization, workspace
):
    base, compared = _new_compare_pair(organization, workspace, "Answer")
    Column.objects.filter(dataset=compared, name="judge").update(
        source=SourceChoices.RUN_PROMPT.value
    )
    built = _compare_request(auth_client, base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content

    cells = _judge_cells_by_row_input(auth_client, built, base, compared)

    base_cell, compared_cell = cells["alpha"]
    assert base_cell["cell_value"] == "Answer-0"
    assert compared_cell["cell_value"] == "Answer-1"
    assert compared_cell["cell_diff_value"] is None


@pytest.mark.django_db(transaction=True)
def test_compare_reads_a_row_without_a_base_value_again(
    auth_client, comparison_page_store, organization, workspace
):
    base, compared = (
        _compare_dataset(
            organization,
            workspace,
            f"Empty base value {name}",
            [(None, f"empty {name}"), ("alpha", f"alpha {name}")],
        )
        for name in ("one", "two")
    )
    Column.objects.filter(dataset__in=[base, compared], name="judge").update(
        source=SourceChoices.RUN_PROMPT.value
    )
    built = _compare_request(auth_client, base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content
    compare_id = built.data["result"]["metadata"]["compare_id"]

    # The stored comparison is JSON, where the key None became "null".
    again = _compare_request(auth_client, base, compared, compare_id=compare_id)
    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.data["result"]["metadata"]["compare_id"] == compare_id
    assert "empty two" in again.content.decode()

    cells = _judge_cells_by_row_input(auth_client, again, base, compared)
    assert {
        value: [cell["cell_value"] for cell in pair] for value, pair in cells.items()
    } == {None: ["empty one", "empty two"], "alpha": ["alpha one", "alpha two"]}


@pytest.mark.django_db(transaction=True)
def test_compare_row_with_an_evaluation_that_failed_before_it_ran(
    auth_client, comparison_page_store, organization, workspace
):
    base, compared = _new_compare_pair(organization, workspace, "Limit")
    Column.objects.filter(dataset__in=[base, compared], name="judge").update(
        source=SourceChoices.EVALUATION.value
    )
    # As _mark_cells_usage_limit_error stores it: an object, not JSON text.
    limit_infos = {
        "error_code": "USAGE_LIMIT_EXCEEDED",
        "reason": "Usage limit exceeded",
        "dimension": "ai_credits",
        "current_usage": 100,
        "limit": 100,
        "upgrade_cta": None,
    }
    Cell.objects.filter(dataset=base, column__name="judge").update(
        status=CellStatus.ERROR.value,
        value=limit_infos["reason"],
        value_infos=limit_infos,
    )
    # A finished evaluation is stored as JSON text.
    Cell.objects.filter(dataset=compared, column__name="judge").update(
        value_infos=json.dumps({"reason": "It matches"})
    )
    built = _compare_request(auth_client, base, compared)
    assert built.status_code == status.HTTP_200_OK, built.content

    cells = _judge_cells_by_row_input(auth_client, built, base, compared)

    assert [cell["value_infos"] for cell in cells["alpha"]] == [
        limit_infos,
        {"reason": "It matches"},
    ]


@pytest.mark.django_db(transaction=True)
def test_compare_builds_when_a_failed_cell_stored_its_details_as_an_object(
    auth_client, comparison_page_store, organization, workspace
):
    base, compared = _new_compare_pair(organization, workspace, "Synthetic")
    # As a failed synthetic value is stored, here in the column compared by.
    details = {"reason": "Generation failed"}
    Cell.objects.filter(dataset__in=[base, compared], column__name="input").update(
        status=CellStatus.ERROR.value, value_infos=details
    )

    built = _compare_request(auth_client, base, compared)

    assert built.status_code == status.HTTP_200_OK, built.content
    assert built.data["result"]["metadata"]["total_rows"] == 1
    cells = _judge_cells_by_row_input(auth_client, built, base, compared)
    assert [cell["cell_value"] for cell in cells["alpha"]] == [
        "Synthetic-0",
        "Synthetic-1",
    ]


@pytest.mark.django_db
def test_compare_delete_with_dataset_of_another_organization_returns_not_found(
    auth_client, compare_datasets, monkeypatch, tmp_path
):
    """A stored comparison with a dataset outside the request scope is not
    removed: no page is listed or removed, and the marker stays."""
    other_organization, _, other_workspace = _another_organization()
    foreign = _compare_dataset(
        other_organization, other_workspace, "Foreign compared", [("alpha", "b")]
    )
    compare_id = uuid.uuid4()
    monkeypatch.setenv("COMPARE_DATASET_LOCAL_ROOT", str(tmp_path / "compare"))
    compare_dir = Path(get_compare_local_dir(compare_id))
    compare_dir.mkdir(parents=True)
    marker = compare_dir / "metadata.json"
    stored = _comparison_marker(compare_datasets["base_dataset"], foreign)
    marker.write_text(stored, encoding="utf-8")
    storage_client = stub_storage(monkeypatch, [])

    response = auth_client.delete(f"/model-hub/datasets/delete-compare/{compare_id}/")
    join_compare_cleanups()

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert marker.read_text(encoding="utf-8") == stored
    storage_client.list_objects.assert_not_called()
    storage_client.remove_object.assert_not_called()


@pytest.fixture
def compare_eval_template(organization, workspace):
    return EvalTemplate.objects.create(
        name="compare-scope-template",
        organization=organization,
        workspace=workspace,
        config={"output": "score"},
    )


def _add_compare_eval(client, base, compared, template, **extra):
    payload = {
        "name": "compare-scope-eval",
        "template_id": str(template.id),
        "config": {"mapping": {"input": "input"}},
        "dataset_ids": [str(compared.id)],
        **extra,
    }
    return client.post(
        f"/model-hub/datasets/{base.id}/compare-datasets/add-eval/",
        payload,
        format="json",
    )


@pytest.mark.django_db
def test_compare_add_eval_with_dataset_of_another_organization_returns_not_found(
    auth_client, compare_eval_template, organization, workspace
):
    other_organization, _, other_workspace = _another_organization()
    base = _compare_dataset(organization, workspace, "Eval base", [("alpha", "a")])
    foreign = _compare_dataset(
        other_organization, other_workspace, "Eval foreign", [("alpha", "b")]
    )
    foreign.refresh_from_db()
    foreign_order = list(foreign.column_order)

    response = _add_compare_eval(
        auth_client, base, foreign, compare_eval_template, run=True
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    metrics = UserEvalMetric.no_workspace_objects.filter(dataset__in=[base, foreign])
    assert not metrics.exists()
    assert Column.no_workspace_objects.filter(dataset=foreign).count() == 2
    foreign.refresh_from_db()
    assert foreign.column_order == foreign_order


@pytest.mark.django_db
@pytest.mark.parametrize("copy_template", [False, True])
def test_compare_add_eval_with_template_of_another_organization_returns_not_found(
    auth_client, organization, workspace, copy_template
):
    """A template of another organization is neither bound nor copied."""
    other_organization, _, other_workspace = _another_organization()
    foreign_template = EvalTemplate.objects.create(
        name="foreign-scope-template",
        organization=other_organization,
        workspace=other_workspace,
        config={"output": "score"},
    )
    base, compared = _new_compare_pair(organization, workspace, "Copy pair")

    response = _add_compare_eval(
        auth_client, base, compared, foreign_template, save_as_template=copy_template
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    copies = EvalTemplate.no_workspace_objects.filter(name="compare-scope-eval")
    assert not copies.exists()
    metrics = UserEvalMetric.no_workspace_objects.filter(dataset__in=[base, compared])
    assert not metrics.exists()


@pytest.mark.django_db
def test_compare_add_eval_on_own_datasets_creates_metrics(
    auth_client, compare_eval_template, organization, workspace
):
    base, compared = _new_compare_pair(organization, workspace, "Own eval pair")

    response = _add_compare_eval(auth_client, base, compared, compare_eval_template)

    assert response.status_code == status.HTTP_200_OK, response.content
    metrics = UserEvalMetric.no_workspace_objects.filter(dataset__in=[base, compared])
    assert {metric.dataset_id for metric in metrics} == {base.id, compared.id}


@pytest.fixture
def preview_rows_evaluated(monkeypatch):
    """The rows the compare preview sends for evaluation. No evaluation runs."""
    rows = []

    def evaluate(runner, user, row, mapping, *args, **kwargs):
        rows.append(row.id)
        return {"row_id": str(row.id)}

    monkeypatch.setattr("model_hub.views.develop_dataset.EvaluationRunner", Mock())
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.process_eval_for_single_row", evaluate
    )
    return rows


def _preview_compare_eval(client, template, datasets, rows=None, extra=None):
    """Preview an eval on one row of each dataset. ``rows`` defaults to the
    only row of each dataset; ``extra`` adds fields to the request body."""
    if rows is None:
        rows = [Row.objects.get(dataset=dataset) for dataset in datasets]
    return client.post(
        "/model-hub/datasets/compare/preview-run-eval/",
        {
            "config": {"mapping": {"input": "input"}, "config": {}},
            "template_id": str(template.id),
            "dataset_ids": [str(dataset.id) for dataset in datasets],
            "dataset_info": {
                "alpha": {
                    str(dataset.id): str(row.id)
                    for dataset, row in zip(datasets, rows, strict=True)
                }
            },
            **(extra or {}),
        },
        format="json",
    )


@pytest.mark.django_db
def test_compare_preview_eval_with_dataset_of_another_organization_returns_not_found(
    auth_client, compare_datasets, compare_eval_template, preview_rows_evaluated
):
    other_organization, _, other_workspace = _another_organization()
    base = compare_datasets["base_dataset"]
    foreign = _compare_dataset(
        other_organization, other_workspace, "Preview foreign", [("alpha", "b")]
    )

    response = _preview_compare_eval(
        auth_client, compare_eval_template, [base, foreign]
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert preview_rows_evaluated == []


@pytest.mark.django_db
def test_compare_preview_eval_with_row_of_another_organization_returns_not_found(
    auth_client, compare_datasets, compare_eval_template, preview_rows_evaluated
):
    """A row of another organization listed under an own dataset is refused."""
    other_organization, _, other_workspace = _another_organization()
    foreign = _compare_dataset(
        other_organization, other_workspace, "Preview foreign", [("alpha", "b")]
    )
    datasets = [compare_datasets["base_dataset"], compare_datasets["other_dataset"]]
    rows = [compare_datasets["base_row"], Row.objects.get(dataset=foreign)]

    response = _preview_compare_eval(
        auth_client, compare_eval_template, datasets, rows=rows
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert preview_rows_evaluated == []


@pytest.mark.django_db
def test_compare_preview_eval_with_template_of_another_organization_returns_not_found(
    auth_client, compare_datasets, preview_rows_evaluated
):
    other_organization, _, other_workspace = _another_organization()
    foreign_template = EvalTemplate.objects.create(
        name="foreign-preview-template",
        organization=other_organization,
        workspace=other_workspace,
        config={"output": "score"},
    )
    datasets = [compare_datasets["base_dataset"], compare_datasets["other_dataset"]]

    response = _preview_compare_eval(auth_client, foreign_template, datasets)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert preview_rows_evaluated == []


@pytest.mark.django_db
def test_compare_preview_eval_on_own_datasets_evaluates_their_rows(
    auth_client, compare_datasets, compare_eval_template, preview_rows_evaluated
):
    datasets = [compare_datasets["base_dataset"], compare_datasets["other_dataset"]]

    response = _preview_compare_eval(auth_client, compare_eval_template, datasets)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert set(preview_rows_evaluated) == {
        compare_datasets["base_row"].id,
        compare_datasets["other_row"].id,
    }


@pytest.fixture
def preview_runner_class(monkeypatch):
    """The runner class the compare preview builds its runner from. No
    evaluation runs."""
    runner_class = Mock()
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.EvaluationRunner", runner_class
    )
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.process_eval_for_single_row",
        lambda runner, user, row, *args, **kwargs: {"row_id": str(row.id)},
    )
    return runner_class


@pytest.mark.django_db
@pytest.mark.parametrize(
    "extra",
    [
        {"source": FIX_CHECK_RUN_EVAL_SOURCE},
        {"source": "dataset_optimization"},
        {"source": ""},
        {},
    ],
    ids=["fix-check-run", "other-source", "blank", "absent"],
)
def test_compare_preview_eval_records_the_server_usage_source(
    auth_client, compare_datasets, compare_eval_template, preview_runner_class, extra
):
    """The compare preview records its own usage source whatever source the
    request names, so the call counts towards the organization's eval rate
    limits."""
    datasets = [compare_datasets["base_dataset"], compare_datasets["other_dataset"]]

    response = _preview_compare_eval(
        auth_client, compare_eval_template, datasets, extra=extra
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert preview_runner_class.call_count == len(datasets)
    assert all(
        call.kwargs["source"] == DATASET_EVALUATION_SOURCE
        for call in preview_runner_class.call_args_list
    )


@pytest.fixture
def compare_stats_reads(monkeypatch):
    """The datasets the compare stats view reads eval or prompt stats for. No
    stats query runs."""
    reads = []

    def eval_stats(template, dataset_id, *args):
        reads.append(str(dataset_id))
        return {"template": str(template.id)}

    def prompt_stats(run_prompters, dataset_id, row_ids):
        reads.append(str(dataset_id))
        return []

    monkeypatch.setattr("model_hub.views.develop_dataset.get_eval_stats", eval_stats)
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.get_prompt_stats", prompt_stats
    )
    return reads


def _compare_stats(client, base, datasets, stat_type):
    return client.post(
        f"/model-hub/datasets/{base.id}/compare-stats/",
        {
            "base_column_name": "input",
            "dataset_ids": [str(dataset.id) for dataset in datasets],
            "stat_type": stat_type,
        },
        format="json",
    )


_COMPARE_STATS_TABLES = (
    '"model_hub_column"',
    '"model_hub_cell"',
    '"model_hub_userevalmetric"',
    '"model_hub_runprompter"',
)


@pytest.mark.django_db
@pytest.mark.parametrize("stat_type", ["evaluation", "run_prompt"])
def test_compare_stats_with_dataset_of_another_organization_returns_not_found(
    auth_client, compare_eval_metrics, compare_stats_reads, stat_type
):
    """No column, cell, eval or prompt of any requested dataset is read."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    other_organization, _, other_workspace = _another_organization()
    foreign = _compare_dataset(
        other_organization, other_workspace, "Stats foreign", [("alpha", "b")]
    )
    base = compare_eval_metrics[0].dataset

    with CaptureQueriesContext(connection) as captured:
        response = _compare_stats(auth_client, base, [foreign], stat_type)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert compare_stats_reads == []
    for query in captured.captured_queries:
        assert not any(table in query["sql"] for table in _COMPARE_STATS_TABLES)


@pytest.mark.django_db
@pytest.mark.parametrize("stat_type", ["evaluation", "run_prompt"])
def test_compare_stats_on_own_datasets_returns_stats(
    auth_client, compare_datasets, compare_eval_metrics, compare_stats_reads, stat_type
):
    base = compare_datasets["base_dataset"]
    other = compare_datasets["other_dataset"]

    response = _compare_stats(auth_client, base, [other], stat_type)

    assert response.status_code == status.HTTP_200_OK, response.content
    expected = {str(base.id), str(other.id)}
    assert set(response.data["result"]) == expected
    assert set(compare_stats_reads) == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stat_type", "stats_reader", "row_ids_position"),
    [("evaluation", "get_eval_stats", 3), ("run_prompt", "get_prompt_stats", 2)],
)
def test_compare_stats_without_matching_rows_cover_every_row(
    auth_client,
    compare_datasets,
    compare_eval_metrics,
    monkeypatch,
    stat_type,
    stats_reader,
    row_ids_position,
):
    base = compare_datasets["base_dataset"]
    other = compare_datasets["other_dataset"]
    Cell.objects.filter(dataset=other, column__name="input").update(value="beta")
    stats = Mock(return_value={})
    monkeypatch.setattr(f"model_hub.views.develop_dataset.{stats_reader}", stats)

    response = _compare_stats(auth_client, base, [other], stat_type)

    assert response.status_code == status.HTTP_200_OK, response.content
    # An empty list would select no rows at all.
    row_ids = [call.args[row_ids_position] for call in stats.call_args_list]
    assert row_ids == [None, None]


def _add_input_row(dataset, value, cell_status=CellStatus.PASS.value):
    """Add a row with ``value`` in the dataset's input column."""
    row = Row.objects.create(
        dataset=dataset, order=Row.objects.filter(dataset=dataset).count()
    )
    Cell.objects.create(
        dataset=dataset,
        column=Column.objects.get(dataset=dataset, name="input"),
        row=row,
        value=value,
        status=cell_status,
    )
    return row


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stat_type", "stats_reader", "row_ids_position"),
    [("evaluation", "get_eval_stats", 3), ("run_prompt", "get_prompt_stats", 2)],
)
def test_compare_stats_cover_the_rows_of_every_shared_value(
    auth_client,
    compare_datasets,
    compare_eval_metrics,
    monkeypatch,
    stat_type,
    stats_reader,
    row_ids_position,
):
    """A value counts when every dataset has it, however often it occurs."""
    base = compare_datasets["base_dataset"]
    other = compare_datasets["other_dataset"]
    base_shared = [compare_datasets["base_row"]]
    other_shared = [compare_datasets["other_row"]]
    for value in ("beta", "gamma"):
        base_shared.append(_add_input_row(base, value))
        other_shared.append(_add_input_row(other, value))
    # Three "beta" cells over two datasets.
    base_shared.append(_add_input_row(base, "beta"))
    # Two cells, both in one dataset.
    _add_input_row(base, "base only")
    _add_input_row(base, "base only")
    _add_input_row(other, "other only")
    _add_input_row(base, "failed in other")
    _add_input_row(other, "failed in other", CellStatus.ERROR.value)
    stats = Mock(return_value={})
    monkeypatch.setattr(f"model_hub.views.develop_dataset.{stats_reader}", stats)

    response = _compare_stats(auth_client, base, [other], stat_type)

    assert response.status_code == status.HTTP_200_OK, response.content
    expected_base = sorted(str(row.id) for row in base_shared)
    expected_other = sorted(str(row.id) for row in other_shared)
    row_ids = [sorted(call.args[row_ids_position]) for call in stats.call_args_list]
    assert row_ids == [expected_base, expected_other]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stat_type", "stats_reader", "row_ids_position"),
    [("evaluation", "get_eval_stats", 3), ("run_prompt", "get_prompt_stats", 2)],
)
def test_compare_stats_without_passed_base_cells_cover_every_row(
    auth_client,
    compare_datasets,
    compare_eval_metrics,
    monkeypatch,
    stat_type,
    stats_reader,
    row_ids_position,
):
    base = compare_datasets["base_dataset"]
    other = compare_datasets["other_dataset"]
    Cell.objects.filter(dataset__in=[base, other], column__name="input").update(
        status=CellStatus.ERROR.value
    )
    stats = Mock(return_value={})
    monkeypatch.setattr(f"model_hub.views.develop_dataset.{stats_reader}", stats)

    response = _compare_stats(auth_client, base, [other], stat_type)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert set(response.data["result"]) == {str(base.id), str(other.id)}
    row_ids = [call.args[row_ids_position] for call in stats.call_args_list]
    assert row_ids == [None, None]


# The view reads each template's stats on its own thread and connection.
@pytest.mark.django_db(transaction=True)
def test_compare_stats_average_the_scores_of_every_shared_value(
    auth_client, compare_datasets, compare_eval_metrics
):
    """Each dataset's average covers its matched rows only."""
    scores = {
        "base_dataset": {"alpha": "0.2", "beta": "0.4", "base only": "1"},
        "other_dataset": {"alpha": "0.6", "beta": "0.8", "other only": "0"},
    }
    for metric, (key, score_by_value) in zip(
        compare_eval_metrics, scores.items(), strict=True
    ):
        dataset = compare_datasets[key]
        score_column = Column.objects.create(
            name="Compare score",
            dataset=dataset,
            data_type=DataTypeChoices.FLOAT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        for value, score in score_by_value.items():
            if value == "alpha":
                row = Row.objects.get(dataset=dataset)
            else:
                row = _add_input_row(dataset, value)
            Cell.objects.create(
                dataset=dataset, column=score_column, row=row, value=score
            )

    response = _compare_stats(
        auth_client,
        compare_datasets["base_dataset"],
        [compare_datasets["other_dataset"]],
        "evaluation",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    (base_stats,) = result[str(compare_datasets["base_dataset"].id)]
    (other_stats,) = result[str(compare_datasets["other_dataset"].id)]
    assert base_stats["output_type"] == other_stats["output_type"] == "score"
    assert float(base_stats["total_avg"]) == pytest.approx(30)
    assert float(other_stats["total_avg"]) == pytest.approx(70)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stat_type", "stats_reader", "row_ids_position"),
    [("evaluation", "get_eval_stats", 3), ("run_prompt", "get_prompt_stats", 2)],
)
def test_compare_stats_read_each_dataset_with_its_own_matched_rows(
    auth_client,
    compare_datasets,
    compare_eval_metrics,
    monkeypatch,
    stat_type,
    stats_reader,
    row_ids_position,
):
    base = compare_datasets["base_dataset"]
    other = compare_datasets["other_dataset"]
    stats = Mock(return_value={})
    monkeypatch.setattr(f"model_hub.views.develop_dataset.{stats_reader}", stats)

    response = _compare_stats(auth_client, base, [other], stat_type)

    assert response.status_code == status.HTTP_200_OK, response.content
    row_ids = {
        call.args[1]: call.args[row_ids_position] for call in stats.call_args_list
    }
    assert row_ids == {
        str(dataset.id): [str(Row.objects.get(dataset=dataset).id)]
        for dataset in (base, other)
    }


@pytest.mark.django_db(transaction=True)
def test_compare_stats_of_a_choices_eval_are_the_shares_of_every_choice(
    auth_client, organization, workspace, user
):
    """The shape the comparison's choices card reads: numbers, 0 for a choice
    nobody gave."""
    template = EvalTemplate.objects.create(
        name="compare-tone",
        organization=organization,
        workspace=workspace,
        config={"output": "choices"},
        choices=["good", "bad"],
    )
    datasets = []
    for name, answers in (
        ("Tone base", ('["good"]', '["good"]', '["bad"]')),
        ("Tone other", ('["bad"]', '["bad"]', '["bad"]')),
    ):
        dataset = _compare_dataset(
            organization, workspace, name, [("alpha", "-"), ("beta", "-"), ("c", "-")]
        )
        metric = UserEvalMetric.objects.create(
            name="Tone",
            organization=organization,
            workspace=workspace,
            user=user,
            dataset=dataset,
            template=template,
            config={"mapping": {}},
        )
        column = Column.objects.create(
            name="Tone",
            dataset=dataset,
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        for row, value in zip(
            Row.objects.filter(dataset=dataset).order_by("order"), answers, strict=True
        ):
            Cell.objects.create(dataset=dataset, column=column, row=row, value=value)
        datasets.append(dataset)
    base, other = datasets

    response = _compare_stats(auth_client, base, [other], "evaluation")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    for dataset, shares in (
        (base, {"good": 66.67, "bad": 33.33}),
        (other, {"good": 0.0, "bad": 100.0}),
    ):
        assert result[str(dataset.id)] == [
            {
                "name": "compare-tone",
                "total_choices_avg": shares,
                "result": [{"name": "Tone", "total_cells": 3, "output": shares}],
                "output_type": "choices",
                "id": str(template.id),
            }
        ]


@pytest.mark.django_db(transaction=True)
def test_compare_stats_average_every_matched_row(
    auth_client, organization, workspace, user
):
    """The figures cover each base value that every dataset holds, not only the
    last one read, and no row that one dataset lacks."""
    from model_hub.models.run_prompt import RunPrompter

    templates = {
        output: EvalTemplate.objects.create(
            name=f"compare-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            config={"output": output},
        )
        for output in ("Pass/Fail", "numeric")
    }
    datasets = []
    for name, own_value, verdicts, latencies in (
        (
            "Matched base",
            "base only",
            ("Passed", "Failed", "Passed"),
            (1.0, 3000.0, 9000.0),
        ),
        (
            "Matched other",
            "other only",
            ("Passed", "Passed", "Failed"),
            (500.0, 700.0, 9000.0),
        ),
    ):
        dataset = _compare_dataset(
            organization,
            workspace,
            name,
            [("alpha", "-"), ("beta", "-"), (own_value, "-")],
        )
        rows = list(Row.objects.filter(dataset=dataset).order_by("order"))
        for output, values in (
            ("Pass/Fail", verdicts),
            ("numeric", ("1", "2", "3")),
        ):
            metric = UserEvalMetric.objects.create(
                name=output,
                organization=organization,
                workspace=workspace,
                user=user,
                dataset=dataset,
                template=templates[output],
                config={"mapping": {}},
            )
            column = Column.objects.create(
                name=output,
                dataset=dataset,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.EVALUATION.value,
                source_id=str(metric.id),
            )
            for row, value in zip(rows, values, strict=True):
                Cell.objects.create(
                    dataset=dataset, column=column, row=row, value=value
                )
        prompter = RunPrompter.objects.create(
            name="Answer",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            model="gpt-4o-mini",
        )
        column = Column.objects.create(
            name="Answer",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=str(prompter.id),
        )
        for row, latency in zip(rows, latencies, strict=True):
            Cell.objects.create(
                dataset=dataset,
                column=column,
                row=row,
                value="ok",
                response_time=latency,
                prompt_tokens=10,
                completion_tokens=20,
            )
        datasets.append(dataset)
    base, other = datasets

    evals = _compare_stats(auth_client, base, [other], "evaluation")
    assert evals.status_code == status.HTTP_200_OK, evals.content
    result = evals.json()["result"]
    # The numeric eval has no figures and is left out, not sent as null.
    assert [
        [(entry["output_type"], entry["total_pass_rate"]) for entry in result[key]]
        for key in (str(base.id), str(other.id))
    ] == [[("Pass/Fail", 50.0)], [("Pass/Fail", 100.0)]]

    prompts = _compare_stats(auth_client, base, [other], "run_prompt")
    assert prompts.status_code == status.HTTP_200_OK, prompts.content
    result = prompts.json()["result"]
    assert result[str(base.id)]["avg_time"] == 2000.0
    assert result[str(other.id)]["avg_time"] == 600.0
    assert result[str(base.id)]["avg_tokens"] == 30
    # 10 + 20 tokens of a small model cost less than $0.0001, but not nothing.
    assert 0 < result[str(base.id)]["avg_cost"] < 0.0001


@pytest.mark.django_db
def test_get_compare_evals_list_keeps_eval_when_dataset_has_duplicate_named_metric(
    auth_client, compare_datasets, compare_eval_metrics
):
    base = compare_datasets["base_dataset"]
    other = compare_datasets["other_dataset"]
    base_metric = compare_eval_metrics[0]

    # A second metric row with the same name on one dataset (or repeated
    # dataset_ids) must not hide the shared evaluation on reload.
    UserEvalMetric.objects.create(
        name=base_metric.name,
        organization=base.organization,
        dataset=base,
        template=base_metric.template,
        config=base_metric.config,
        status=StatusType.INACTIVE.value,
        user=base_metric.user,
    )

    response = auth_client.post(
        "/model-hub/datasets/compare/get-evals-list/",
        {
            "eval_type": "user",
            "dataset_ids": [str(base.id), str(other.id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    names = [item["name"] for item in response.data["result"]["evals"]]
    assert base_metric.name in names


@pytest.mark.django_db(transaction=True)
def test_get_compare_evals_list_asks_for_datasets_of_the_workspace(
    compare_member_client, compare_datasets, compare_eval_metrics, organization, user
):
    from accounts.models.workspace import Workspace

    base = compare_datasets["base_dataset"]
    other_workspace = Workspace.objects.create(
        name="Additional workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    elsewhere = _compare_dataset(
        organization, other_workspace, "Elsewhere", [("alpha", "elsewhere-alpha")]
    )
    metric = compare_eval_metrics[0]
    UserEvalMetric.no_workspace_objects.create(
        name=metric.name,
        organization=organization,
        workspace=other_workspace,
        dataset=elsewhere,
        template=metric.template,
        config=metric.config,
        status=StatusType.INACTIVE.value,
        show_in_sidebar=True,
        user=metric.user,
    )

    for dataset_ids in ([base.id, elsewhere.id], [elsewhere.id], [uuid.uuid4()]):
        response = compare_member_client.post(
            "/model-hub/datasets/compare/get-evals-list/",
            {"eval_type": "user", "dataset_ids": [str(pk) for pk in dataset_ids]},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
