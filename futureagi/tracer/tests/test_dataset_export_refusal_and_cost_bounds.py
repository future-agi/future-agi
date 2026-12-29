"""Regression tests for dataset export refusal ownership/locking and cost estimate bounds."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock

from temporalio.exceptions import ApplicationError

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from tracer.services import dataset_export_scope as export_scope
from tracer.services.clickhouse.v2.span_reader import ConflictingSpanOwnerError
from tracer.utils import otel
from tracer.views import dataset as dataset_views


def test_create_new_columns_and_cells_flag_export_created_columns():
    """Export-created columns carry created_by_export=True; pre-existing ones carry False."""
    existing_col = SimpleNamespace(id=uuid.uuid4(), name="existing_col")
    created_col = SimpleNamespace(id=uuid.uuid4(), name="new_col")
    dataset = Dataset(id=uuid.uuid4(), column_order=[], column_config={})

    def _get_col(name, dataset, deleted):
        if name == "existing_col":
            return existing_col
        raise dataset_views.Column.DoesNotExist

    with (
        mock.patch.object(dataset, "save"),
        mock.patch.object(dataset_views.Column.objects, "get", side_effect=_get_col),
        mock.patch.object(
            dataset_views.Column.objects,
            "bulk_create",
            return_value=[created_col],
        ),
    ):
        mapping = dataset_views.create_new_columns(
            dataset,
            [
                {
                    "col_name": "existing_col",
                    "span_field": "input",
                    "data_type": "text",
                },
                {"col_name": "new_col", "span_field": "output", "data_type": "text"},
            ],
        )

    by_name = {item["column"].name: item for item in mapping}
    assert by_name["existing_col"]["created_by_export"] is False
    assert by_name["new_col"]["created_by_export"] is True

    dispatched: list[list[dict]] = []

    def _capture_submit(batch, dataset_id, column_span_mapping_data, **_kwargs):
        dispatched.append(column_span_mapping_data)

    with mock.patch.object(
        dataset_views, "_submit_or_run_sync", side_effect=_capture_submit
    ):
        dataset_views.create_new_cells(
            [str(uuid.uuid4())],
            dataset,
            mapping,
            project_id=str(uuid.uuid4()),
            org_id=str(uuid.uuid4()),
            scope={"version": 1},
        )

    assert len(dispatched) == 1
    sent_by_name = {item["column_name"]: item for item in dispatched[0]}
    assert sent_by_name["existing_col"]["created_by_export"] is False
    assert sent_by_name["new_col"]["created_by_export"] is True


def test_mark_refused_export_columns_failed_marks_created_only_under_dataset_lock():
    """Refused multi-chunk exports mark only created_by_export=True columns Failed under FOR NO KEY UPDATE."""
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    created_col_id = uuid.uuid4()
    existing_col_id = uuid.uuid4()

    events: list[str] = []
    captured_filter_args: list[tuple] = []
    captured_filter_kwargs: list[dict] = []

    class _FakeAtomic:
        def __enter__(self):
            events.append("atomic_enter")
            return self

        def __exit__(self, *args):
            events.append("atomic_exit")
            return False

    fake_ds_qs = mock.MagicMock()

    def _select_for_update(**kwargs):
        assert kwargs == {"no_key": True}
        events.append("dataset_lock")
        return fake_ds_qs

    fake_ds_qs.select_for_update.side_effect = _select_for_update
    fake_ds_qs.filter.return_value.values.return_value = [{"pk": dataset_id}]

    fake_col_qs = mock.MagicMock()

    def _col_filter(*args, **kwargs):
        events.append("column_filter")
        captured_filter_args.append(args)
        captured_filter_kwargs.append(kwargs)
        return fake_col_qs

    def _col_update(**kwargs):
        events.append("column_update")
        assert kwargs == {"status": StatusType.FAILED.value}
        return 1

    fake_col_qs.filter.side_effect = _col_filter
    fake_col_qs.update.side_effect = _col_update

    with (
        mock.patch.object(
            export_scope.transaction, "atomic", return_value=_FakeAtomic()
        ),
        mock.patch.object(
            export_scope.Dataset.no_workspace_objects,
            "using",
            return_value=fake_ds_qs,
        ),
        mock.patch.object(
            export_scope.Column.no_workspace_objects,
            "using",
            return_value=fake_col_qs,
        ),
    ):
        marked = export_scope.mark_refused_export_columns_failed(
            [
                {
                    "column_id": str(created_col_id),
                    "span_field": "output",
                    "created_by_export": True,
                },
                {
                    "column_id": str(existing_col_id),
                    "span_field": "input",
                    "created_by_export": False,
                },
            ],
            dataset_id=str(dataset_id),
            org_id=str(org_id),
        )

    assert marked == 1
    # Must lock the dataset row inside atomic() BEFORE filtering/updating columns.
    assert events == [
        "atomic_enter",
        "dataset_lock",
        "column_filter",
        "column_update",
        "atomic_exit",
    ]
    # No ~Exists(holds_a_row) filter when created_by_export flags are present so
    # columns filled by chunk 1 are still marked Failed; existing columns excluded.
    assert captured_filter_args == [()]
    assert captured_filter_kwargs[0]["pk__in"] == {created_col_id}
    assert captured_filter_kwargs[0]["dataset_id"] == dataset_id
    assert captured_filter_kwargs[0]["dataset__organization_id"] == org_id
    assert captured_filter_kwargs[0]["status"] == StatusType.COMPLETED.value


def test_conflicting_span_owner_error_is_non_retryable_export_refusal():
    """ConflictingSpanOwnerError must be treated as a non-retryable export refusal."""
    err = ConflictingSpanOwnerError("span belongs to another organization")
    dataset_id = uuid.uuid4()

    assert export_scope.is_export_refusal(err) is True

    failure = export_scope.refused_export_failure(
        err, dataset_id=str(dataset_id), columns_marked_failed=2
    )
    assert isinstance(failure, ApplicationError)
    assert failure.type == export_scope.DENIED_ERROR_TYPE
    assert failure.non_retryable is True
    assert failure.details[0]["reason"] == "conflicting_span_owner"
    assert failure.details[0]["dataset_id"] == str(dataset_id)
    assert failure.details[0]["columns_marked_failed"] == 2


def test_calculate_cost_from_tokens_rejects_negative_and_nonfinite_estimates():
    """Negative token counts, negative rates, and overflowing totals must return unavailable."""
    # Negative token count with positive sibling token count
    with mock.patch.object(
        otel,
        "_custom_model_pricing",
        return_value={"input_cost": 1.0, "output_cost": 1.0},
    ):
        assert (
            otel.calculate_cost_from_tokens(
                prompt_tokens=100,
                completion_tokens=-1000,
                model="custom-model",
                unavailable=None,
            )
            is None
        )

    # Negative custom pricing rate
    with mock.patch.object(
        otel,
        "_custom_model_pricing",
        return_value={"input_cost": -5.0, "output_cost": 0.0},
    ):
        assert (
            otel.calculate_cost_from_tokens(
                prompt_tokens=1000,
                completion_tokens=0,
                model="custom-model",
                unavailable=None,
            )
            is None
        )

    # Overflowing custom pricing -> inf must return unavailable
    with mock.patch.object(
        otel,
        "_custom_model_pricing",
        return_value={"input_cost": 1e308, "output_cost": 0.0},
    ):
        assert (
            otel.calculate_cost_from_tokens(
                prompt_tokens=10**20,
                completion_tokens=0,
                model="custom-model",
                unavailable=None,
            )
            is None
        )

    # Negative estimate from calculate_cost_with_availability -> unavailable
    attrs: dict = {"fi.span.kind": "LLM"}
    with mock.patch.object(otel, "calculate_cost_from_tokens", return_value=-0.25):
        cost, available = otel.calculate_cost_with_availability(
            attrs,
            10,
            10,
            "gpt-4o",
            project_type="observe",
        )
    assert (cost, available) == (0, False)
