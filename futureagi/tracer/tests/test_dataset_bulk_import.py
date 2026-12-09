"""Bounded Observe imports use real tenant fixtures and durable database receipts."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from accounts.models import Organization, Workspace
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tracer.models.project import Project
from tracer.services.dataset_bulk import import_spans_bulk
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.serializers.dataset import AddToExistingDatasetObserveSerializer

pytestmark = pytest.mark.django_db


@pytest.fixture
def destination(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Bulk destination",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    column = Column.objects.create(
        dataset=dataset, name="input", data_type="text", source=SourceChoices.OTHERS.value
    )
    return dataset, [
        {"column_id": str(column.id), "column_name": "input", "span_field": "input"}
    ]


@pytest.fixture
def spans_reader(observe_project):
    reader = MagicMock()
    reader.__enter__.return_value = reader

    def read(ids, **scope):
        assert scope["project_id"] == str(observe_project.id)
        return [
            SimpleNamespace(id=sid, project_id=observe_project.id, trace_id="trace-a")
            for sid in ids
            if sid in {"a", "b", "unrelated"}
        ]

    reader.list_by_ids.side_effect = read
    with (
        patch("tracer.views.dataset.get_reader", return_value=reader),
        patch("tracer.services.dataset_bulk.get_reader", return_value=reader),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
        patch(
            "tracer.tasks.dataset._export_span_rows",
            side_effect=lambda reader, ids, fields, **kwargs: {
                sid: {"id": sid, "input": sid} for sid in ids
            },
        ),
    ):
        yield reader


def invoke(destination, observe_project, organization, workspace, ids):
    dataset, mapping = destination
    return import_spans_bulk(
        dataset_id=dataset.id,
        project_id=observe_project.id,
        organization=organization,
        workspace=workspace,
        span_ids=ids,
        column_span_mapping=mapping,
    )


def test_retries_duplicates_counts_and_unrelated_items(
    destination, observe_project, organization, workspace, spans_reader
):
    first = invoke(
        destination, observe_project, organization, workspace, ["a", "a", "b"]
    )
    assert (first["added"], first["skipped"]) == (2, 1)
    retry = invoke(destination, observe_project, organization, workspace, ["a", "b"])
    assert (retry["added"], retry["skipped"]) == (0, 2)
    assert Row.objects.filter(dataset=destination[0]).count() == 2
    assert set(
        Cell.objects.filter(dataset=destination[0]).values_list("value", flat=True)
    ) == {"a", "b"}
    assert DatasetImportReceipt.objects.filter(dataset=destination[0]).count() == 2
    assert not DatasetImportReceipt.objects.filter(span_id="unrelated").exists()


def test_inaccessible_id_rejects_entire_batch_before_writes(
    destination, observe_project, organization, workspace, spans_reader
):
    with pytest.raises(ValueError, match="unavailable"):
        invoke(destination, observe_project, organization, workspace, ["a", "foreign"])
    assert not Row.objects.filter(dataset=destination[0]).exists()
    assert not DatasetImportReceipt.objects.exists()


@pytest.mark.parametrize("scope", ["organization", "workspace", "project"])
def test_scope_rejection(
    destination, observe_project, organization, workspace, spans_reader, scope, user
):
    if scope == "organization":
        organization = Organization.objects.create(name="Other org")
    elif scope == "workspace":
        workspace = Workspace.objects.create(
            name="Other workspace", organization=organization, created_by=user
        )
    else:
        observe_project = Project.no_workspace_objects.create(
            name="Other project",
            organization=Organization.objects.create(name="Other org"),
            model_type=observe_project.model_type,
            trace_type=observe_project.trace_type,
        )
    with pytest.raises(ValueError):
        invoke(destination, observe_project, organization, workspace, ["a"])
    assert not Row.objects.filter(dataset=destination[0]).exists()


@pytest.mark.parametrize("already_imported", [False, True])
def test_ambiguous_span_identity_rejected_before_receipt_lookup(
    destination, observe_project, organization, workspace, spans_reader, already_imported
):
    if already_imported:
        invoke(destination, observe_project, organization, workspace, ["a"])
    baseline = Row.objects.filter(dataset=destination[0]).count()
    spans_reader.list_by_ids.side_effect = None
    spans_reader.list_by_ids.return_value = [
        SimpleNamespace(id="a", project_id=observe_project.id, trace_id=trace_id)
        for trace_id in ("trace-a", "trace-b")
    ]
    with (
        patch("tracer.services.dataset_bulk.write_spans_to_dataset") as writer,
        pytest.raises(ValueError, match="ambiguous"),
    ):
        invoke(destination, observe_project, organization, workspace, ["a"])
    writer.assert_not_called()
    assert Row.objects.filter(dataset=destination[0]).count() == baseline
    assert DatasetImportReceipt.objects.filter(dataset=destination[0]).count() == baseline


def test_receipt_failure_rolls_back_rows_cells_and_external_event(
    destination, observe_project, organization, workspace, spans_reader,
    django_capture_on_commit_callbacks,
):
    with (
        patch("tracer.tasks.dataset._emit_dataset_storage_usage") as emit,
        django_capture_on_commit_callbacks(execute=True) as callbacks,
    ):
        with (
            patch.object(
                DatasetImportReceipt.objects,
                "bulk_create",
                side_effect=RuntimeError("receipt failed"),
            ),
            pytest.raises(RuntimeError),
        ):
            invoke(destination, observe_project, organization, workspace, ["a"])
        emit.assert_not_called()
    assert callbacks == []
    emit.assert_not_called()
    assert not Row.objects.filter(dataset=destination[0]).exists()
    assert not Cell.objects.filter(dataset=destination[0]).exists()


def test_external_event_waits_for_successful_outer_commit(
    destination, observe_project, organization, workspace, spans_reader,
    django_capture_on_commit_callbacks,
):
    from django.db import transaction

    with (
        patch("tracer.tasks.dataset._emit_dataset_storage_usage") as emit,
        django_capture_on_commit_callbacks(execute=True) as callbacks,
    ):
        with transaction.atomic():
            invoke(destination, observe_project, organization, workspace, ["a"])
            emit.assert_not_called()
        emit.assert_not_called()
    assert len(callbacks) == 1
    emit.assert_called_once_with(str(destination[0].id), 1, 1)


def test_cap_rejects_before_read_or_write(
    destination, observe_project, organization, workspace, spans_reader
):
    with pytest.raises(ValueError, match="200"):
        invoke(
            destination,
            observe_project,
            organization,
            workspace,
            [str(i) for i in range(201)],
        )
    spans_reader.list_by_ids.assert_not_called()
    assert not Row.objects.filter(dataset=destination[0]).exists()


def test_endpoint_opt_in_retries_new_columns_without_row_source_gate(
    destination, observe_project, organization, workspace, user, spans_reader
):
    from tracer.views.dataset import _add_bulk_dataset

    serializer = AddToExistingDatasetObserveSerializer(
        data={
            "dataset_id": str(destination[0].id),
            "project": str(observe_project.id),
            "bulk_sync": True,
            "span_ids": ["a", "b"],
            "source_kind": "span",
            "mapping_config": [{"col_name": "input", "span_field": "input"}],
            "new_mapping_config": [
                {"col_name": "output", "span_field": "output", "data_type": "text"}
            ],
        }
    )
    assert serializer.is_valid(), serializer.errors
    request = SimpleNamespace(organization=organization, workspace=workspace, user=user)
    with patch("tracer.views.dataset.row_source_enabled", return_value=False):
        first = _add_bulk_dataset(request, serializer)
        retry = _add_bulk_dataset(request, serializer)
    assert first["status"] == retry["status"] == "completed"
    assert (first["added"], first["skipped"]) == (2, 0)
    assert (retry["added"], retry["skipped"]) == (0, 2)
    assert Column.objects.filter(dataset=destination[0], name="output").count() == 1
    assert DatasetImportReceipt.objects.filter(dataset=destination[0]).count() == 2


@pytest.mark.parametrize(
    "extra",
    [
        {"select_all": True},
        {"span_ids": [str(i) for i in range(201)]},
        {"span_ids": [], "session_ids": [str(uuid4())]},
    ],
)
def test_sync_contract_requires_bounded_explicit_selection(
    destination, observe_project, extra
):
    serializer = AddToExistingDatasetObserveSerializer(
        data={
            "dataset_id": str(destination[0].id),
            "project": str(observe_project.id),
            "bulk_sync": True,
            "span_ids": ["a"],
            "mapping_config": [{"col_name": "input", "span_field": "input"}],
            **extra,
        }
    )
    assert not serializer.is_valid()
