"""Pure unit tests for Track E dataset export, optimization, delete, switcher,
splits, and version-changes fixes (no database or Docker required)."""

from __future__ import annotations

import csv
import io
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.db.models import Count, Q
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
)
from model_hub.services import dataset_csv_export, dataset_service
from model_hub.services.dataset_csv_export import (
    MAX_EXPORT_FILENAME_STEM,
    _format_csv_cell_value,
    export_filename,
    ordered_export_columns_with_types,
    stream_dataset_csv_chunks,
)
from model_hub.signals import _cascade_soft_delete_dataset_experiments
from model_hub.views.dataset_optimization import DatasetOptimizationViewSet
from model_hub.views.dataset_splits import DatasetSplitExportView
from model_hub.views.dataset_version_changes import DatasetVersionChangesView
from model_hub.views.develop_dataset import (
    DownloadDatasetView,
    GetDatasetsNamesView,
)


def test_export_filename_sanitizes_dots_quotes_control_chars_and_caps_length():
    assert export_filename("Streaming Export") == "Streaming Export.csv"
    assert (
        export_filename("report\r\nX-Injected: 1/bad") == "reportX-Injected: 1_bad.csv"
    )
    assert export_filename(None) == "dataset.csv"
    assert export_filename(" \r\n\t ") == "dataset.csv"
    assert export_filename("...") == "dataset.csv"
    assert export_filename(".env") == "env.csv"
    assert export_filename('evil"; x\\y/z') == "evil_; x_y_z.csv"

    long_name = export_filename("a" * 300)
    assert long_name.endswith(".csv")
    assert len(long_name) == MAX_EXPORT_FILENAME_STEM + len(".csv")


def test_format_csv_cell_value_blanks_errors_formats_persona_and_sanitizes():
    assert (
        _format_csv_cell_value(
            "Traceback: sensitive error",
            cell_status=CellStatus.ERROR.value,
            is_persona=False,
            sanitize_cells=True,
        )
        == ""
    )
    assert (
        _format_csv_cell_value(
            "{'name': 'Alex', 'age': 30}",
            cell_status=CellStatus.PASS.value,
            is_persona=True,
            sanitize_cells=True,
        )
        == '{"name": "Alex", "age": 30}'
    )
    assert (
        _format_csv_cell_value(
            "{not valid python",
            cell_status=CellStatus.PASS.value,
            is_persona=True,
            sanitize_cells=True,
        )
        == "{not valid python"
    )
    assert (
        _format_csv_cell_value(
            "=HYPERLINK('http://evil')",
            cell_status=CellStatus.PASS.value,
            is_persona=False,
            sanitize_cells=True,
        )
        == "'=HYPERLINK('http://evil')"
    )
    assert (
        _format_csv_cell_value(
            "=HYPERLINK('http://evil')",
            cell_status=CellStatus.PASS.value,
            is_persona=False,
            sanitize_cells=False,
        )
        == "=HYPERLINK('http://evil')"
    )
    assert (
        _format_csv_cell_value(
            "-0.5",
            cell_status=CellStatus.PASS.value,
            is_persona=False,
            sanitize_cells=True,
        )
        == "-0.5"
    )


def test_ordered_export_columns_ignores_malformed_uuids_and_excludes_exp_cols():
    valid_id = uuid.uuid4()
    fake_qs = MagicMock()
    fake_qs.annotate.return_value = fake_qs
    fake_qs.order_by.return_value = fake_qs
    fake_qs.exclude.return_value = fake_qs
    fake_qs.values_list.return_value = [
        (valid_id, "prompt", DataTypeChoices.TEXT.value)
    ]

    ds = SimpleNamespace(
        id=uuid.uuid4(),
        column_order=["not-a-uuid", None, str(valid_id)],
        source=DatasetSourceChoices.BUILD.value,
    )
    result = ordered_export_columns_with_types(ds, columns_qs=fake_qs)
    assert result == [(valid_id, "prompt", DataTypeChoices.TEXT.value)]
    fake_qs.annotate.assert_called_once()
    fake_qs.exclude.assert_called_once()

    # All-invalid column_order falls back to simple order_by("id")
    fake_qs_invalid = MagicMock()
    fake_qs_invalid.order_by.return_value = fake_qs_invalid
    fake_qs_invalid.values_list.return_value = []
    snap_ds = SimpleNamespace(
        id=uuid.uuid4(),
        column_order=["bad-uuid"],
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    ordered_export_columns_with_types(snap_ds, columns_qs=fake_qs_invalid)
    fake_qs_invalid.annotate.assert_not_called()
    fake_qs_invalid.order_by.assert_called_once_with("id")
    fake_qs_invalid.exclude.assert_not_called()


def test_stream_dataset_csv_uses_shown_rows_and_formats_cells():
    col_text = uuid.uuid4()
    col_persona = uuid.uuid4()
    row_id = uuid.uuid4()

    row_qs = MagicMock()
    row_qs.order_by.return_value = row_qs
    row_qs.values_list.return_value = [(row_id, 0)]

    cell_qs = MagicMock()
    cell_qs.values_list.return_value = [
        (row_id, col_text, "=SUM(A1)", CellStatus.PASS.value),
        (row_id, col_persona, "{'role': 'buyer'}", CellStatus.PASS.value),
    ]

    shown_calls = []

    def fake_shown_rows(qs):
        shown_calls.append(qs)
        return row_qs

    ds = SimpleNamespace(id=uuid.uuid4())
    with (
        patch.object(dataset_csv_export, "shown_rows", side_effect=fake_shown_rows),
        patch.object(dataset_csv_export.Row.objects, "filter", return_value=row_qs),
        patch.object(dataset_csv_export.Cell.objects, "filter", return_value=cell_qs),
    ):
        chunks = list(
            stream_dataset_csv_chunks(
                ds,
                [(col_text, "=formula_hdr"), (col_persona, "persona")],
                chunk_size=10,
                sanitize_cells=True,
                persona_column_ids={col_persona},
            )
        )

    assert len(shown_calls) == 1
    parsed = list(csv.reader(io.StringIO(b"".join(chunks).decode("utf-8"))))
    assert parsed == [
        ["'=formula_hdr", "persona"],
        ["'=SUM(A1)", '{"role": "buyer"}'],
    ]


def test_download_dataset_view_sanitizes_web_but_keeps_exact_for_api_key():
    factory = APIRequestFactory()
    ds = SimpleNamespace(
        id=uuid.uuid4(),
        name="my-ds",
        organization_id=uuid.uuid4(),
    )
    user = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
    col_persona = uuid.uuid4()
    specs = [(col_persona, "profile", DataTypeChoices.PERSONA.value)]

    for has_api_key, expected_sanitize in [(False, True), (True, False)]:
        req = factory.get(f"/model-hub/develops/{ds.id}/download_dataset/")
        force_authenticate(req, user=user)
        if has_api_key:
            req.org_api_key = SimpleNamespace(type="org", id=uuid.uuid4())

        captured = {}

        def fake_stream(dataset, columns, *, _cap=captured, **kwargs):
            _cap["columns"] = columns
            _cap.update(kwargs)
            return iter((b"profile\n",))

        with (
            patch(
                "model_hub.views.develop_dataset._request_dataset_queryset",
                return_value=MagicMock(),
            ),
            patch(
                "model_hub.views.develop_dataset.get_object_or_404",
                return_value=ds,
            ),
            patch(
                "model_hub.services.dataset_csv_export.ordered_export_columns_with_types",
                return_value=specs,
            ),
            patch(
                "model_hub.services.dataset_csv_export.stream_dataset_csv_chunks",
                side_effect=fake_stream,
            ),
            patch(
                "accounts.stream_access.stream_while_member",
                side_effect=lambda chunks, *_a, **_kw: chunks,
            ),
        ):
            resp = DownloadDatasetView.as_view()(req, dataset_id=ds.id)

        assert resp.status_code == 200
        assert captured["sanitize_cells"] is expected_sanitize
        assert captured["persona_column_ids"] == frozenset({col_persona})


def test_dataset_split_export_filters_columns_and_blanks_error_cells():
    factory = APIRequestFactory()
    ds_id = uuid.uuid4()
    split_id = uuid.uuid4()
    row_id = uuid.uuid4()
    col_a = uuid.uuid4()
    col_b = uuid.uuid4()
    user = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)

    req = factory.get(
        f"/model-hub/datasets/{ds_id}/splits/export/",
        {"split_id": str(split_id)},
    )
    force_authenticate(req, user=user)

    ds = SimpleNamespace(id=ds_id, source=DatasetSourceChoices.BUILD.value)
    split_obj = SimpleNamespace(
        id=split_id, name="train", color="info", description="", row_count=1
    )

    rows_qs = MagicMock()
    rows_qs.filter.return_value = rows_qs
    rows_qs.order_by.return_value = rows_qs
    rows_qs.values_list.return_value = [row_id]

    cells_qs = MagicMock()
    cells_values = MagicMock()
    cells_values.iterator.return_value = iter(
        [
            (row_id, col_a, "good answer", CellStatus.PASS.value),
            (row_id, col_b, "ERROR: stack trace", CellStatus.ERROR.value),
        ]
    )
    cells_qs.values_list.return_value = cells_values

    with (
        patch("model_hub.views.dataset_splits.transaction.atomic"),
        patch("model_hub.views.dataset_splits.scoped_dataset", return_value=ds),
        patch(
            "model_hub.views.dataset_splits.get_object_or_404",
            return_value=split_obj,
        ),
        patch("model_hub.views.dataset_splits.live_rows", return_value=rows_qs),
        patch("model_hub.views.dataset_splits.shown_rows", return_value=rows_qs),
        patch("model_hub.views.dataset_splits.memberships", return_value=MagicMock()),
        patch(
            "model_hub.views.dataset_splits.Column.no_workspace_objects.filter",
            return_value=MagicMock(),
        ),
        patch(
            "model_hub.views.dataset_splits.ordered_export_columns",
            return_value=[(col_a, "question"), (col_b, "notes")],
        ) as mock_ordered,
        patch(
            "model_hub.views.dataset_splits.Cell.no_workspace_objects.filter",
            return_value=cells_qs,
        ),
        patch(
            "model_hub.views.dataset_splits.DatasetSplit.objects.filter",
            return_value=MagicMock(),
        ),
        patch(
            "model_hub.views.dataset_splits.split_result",
            return_value={
                "id": str(split_id),
                "name": "train",
                "color": "info",
                "description": "",
                "row_count": 1,
            },
        ),
    ):
        resp = DatasetSplitExportView.as_view()(req, dataset_id=ds_id)

    assert resp.status_code == 200, getattr(resp, "data", resp.content)
    mock_ordered.assert_called_once()
    assert resp.data["result"]["rows"] == [
        {
            "row_id": str(row_id),
            "fields": {"question": "good answer", "notes": ""},
        }
    ]


def test_optimization_create_starts_workflow_after_transaction_commits():
    events: list[str] = []

    class TrackingAtomic:
        def __enter__(self):
            events.append("atomic_enter")
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            events.append("atomic_exit")
            return False

    run_instance = MagicMock(id=uuid.uuid4())
    serializer = MagicMock()
    serializer.is_valid.return_value = True
    serializer.instance = run_instance
    serializer.data = {"id": str(run_instance.id), "status": "pending"}

    viewset = DatasetOptimizationViewSet()
    viewset.action = "create"
    viewset.get_serializer = MagicMock(return_value=serializer)
    viewset.perform_create = MagicMock(
        side_effect=lambda _s: events.append("perform_create")
    )

    req = SimpleNamespace(
        data={"optimizer_algorithm": "gepa"},
        organization=SimpleNamespace(id=uuid.uuid4()),
    )

    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            return_value=TrackingAtomic(),
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
            side_effect=lambda _id: events.append("create_steps"),
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=lambda _id: events.append("start_workflow"),
        ),
    ):
        resp = viewset.create(req)

    assert resp.status_code == 201
    assert events == [
        "atomic_enter",
        "perform_create",
        "create_steps",
        "atomic_exit",
        "start_workflow",
    ]

    # When workflow start fails after commit, run is marked failed and 400 returned.
    events.clear()
    run_instance.mark_as_failed.reset_mock()
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            return_value=TrackingAtomic(),
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
            side_effect=lambda _id: events.append("create_steps"),
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=RuntimeError("temporal down"),
        ),
    ):
        fail_resp = viewset.create(req)

    assert fail_resp.status_code == 400
    assert events == [
        "atomic_enter",
        "perform_create",
        "create_steps",
        "atomic_exit",
    ]
    run_instance.mark_as_failed.assert_called_once()


def test_optimization_list_queryset_filters_deleted_trials_in_count():
    viewset = DatasetOptimizationViewSet()
    viewset.action = "list"
    org = SimpleNamespace(id=uuid.uuid4())
    viewset.request = SimpleNamespace(
        organization=org,
        workspace=SimpleNamespace(id=uuid.uuid4(), is_default=False, organization=org),
        query_params={},
    )

    fake_qs = MagicMock()
    fake_qs.select_related.return_value = fake_qs
    fake_qs.filter.return_value = fake_qs
    fake_qs.order_by.return_value = fake_qs
    fake_qs.annotate.return_value = fake_qs

    with patch(
        "model_hub.views.dataset_optimization.OptimizeDataset.no_workspace_objects",
        fake_qs,
    ):
        viewset.get_queryset()

    fake_qs.annotate.assert_called_once()
    trial_count_expr = fake_qs.annotate.call_args.kwargs["trial_count"]
    assert isinstance(trial_count_expr, Count)
    assert trial_count_expr.filter == Q(trials__deleted=False)


def test_delete_datasets_service_cascades_experiments_inside_atomic():
    ds_id = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4())
    fake_ds = SimpleNamespace(id=ds_id, name="Test DS")
    fake_qs = MagicMock()
    fake_qs.__iter__.return_value = iter([fake_ds])

    events: list[str] = []

    class TrackingAtomic:
        def __enter__(self):
            events.append("atomic_enter")
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            events.append("atomic_exit")
            return False

    with (
        patch("django.db.transaction.atomic", return_value=TrackingAtomic()),
        patch(
            "model_hub.models.develop_dataset.Dataset.objects.filter",
            return_value=fake_qs,
        ),
        patch(
            "model_hub.signals._cascade_soft_delete_dataset_experiments",
            side_effect=lambda ds: events.append(f"cascade:{ds.id}"),
        ) as mock_cascade,
        patch.object(
            dataset_service,
            "bulk_soft_delete",
            side_effect=lambda _qs: events.append("bulk_soft_delete") or 1,
        ),
    ):
        res = dataset_service.delete_datasets(
            dataset_ids=[str(ds_id)], organization=org
        )

    assert res == {"deleted": 1, "names": ["Test DS"]}
    mock_cascade.assert_called_once_with(fake_ds)
    assert events == [
        "atomic_enter",
        f"cascade:{ds_id}",
        "bulk_soft_delete",
        "atomic_exit",
    ]


def test_cascade_signal_logs_exact_updated_experiment_count():
    fake_ds = SimpleNamespace(id=uuid.uuid4())
    fake_exp = SimpleNamespace(id=uuid.uuid4(), snapshot_dataset_id=None)

    fake_exps_qs = MagicMock()
    fake_exps_qs.__iter__.return_value = iter([fake_exp])
    fake_exps_qs.update.return_value = 3
    fake_exps_qs.count.return_value = 0  # Post-update count would be 0

    fake_edts_qs = MagicMock()
    fake_edts_qs.values_list.return_value = []

    with (
        patch(
            "model_hub.models.experiments.ExperimentsTable.all_objects.filter",
            return_value=fake_exps_qs,
        ),
        patch(
            "model_hub.models.experiments.ExperimentDatasetTable.all_objects.filter",
            return_value=fake_edts_qs,
        ),
        patch(
            "model_hub.models.experiments.ExperimentPromptConfig.all_objects.filter",
            return_value=MagicMock(),
        ),
        patch(
            "model_hub.models.experiments.ExperimentAgentConfig.all_objects.filter",
            return_value=MagicMock(),
        ),
        patch("model_hub.signals.logger.info") as mock_log,
    ):
        _cascade_soft_delete_dataset_experiments(fake_ds)

    mock_log.assert_called_once_with(
        "dataset_soft_delete_cascaded",
        dataset_id=str(fake_ds.id),
        experiments_deleted=3,
    )


def test_get_datasets_names_applies_visible_datasets_excludes_scenarios_and_orders():
    factory = APIRequestFactory()
    user = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
    req = factory.get("/model-hub/develops/get-datasets-names/")
    force_authenticate(req, user=user)

    base_qs = MagicMock()
    base_qs.filter.return_value = base_qs

    visible_qs = MagicMock()
    visible_qs.exclude.return_value = visible_qs
    visible_qs.filter.return_value = visible_qs
    visible_qs.annotate.return_value = visible_qs
    visible_qs.select_related.return_value = visible_qs
    visible_qs.order_by.return_value = []

    with (
        patch(
            "model_hub.views.develop_dataset._request_dataset_queryset",
            return_value=base_qs,
        ),
        patch(
            "model_hub.services.dataset_permissions.visible_datasets",
            return_value=visible_qs,
        ) as mock_visible,
        patch(
            "model_hub.views.develop_dataset.shown_rows",
            side_effect=lambda qs: qs,
        ) as mock_shown,
    ):
        resp = GetDatasetsNamesView.as_view()(req)

    assert resp.status_code == 200
    mock_visible.assert_called_once()
    visible_qs.exclude.assert_any_call(scenarios__isnull=False)
    mock_shown.assert_called_once()
    visible_qs.order_by.assert_called_once_with("-updated_at", "name", "id")


def test_version_changes_parent_skips_soft_deleted_predecessors():
    v1 = SimpleNamespace(id=uuid.uuid4(), deleted=False)
    v2_deleted = SimpleNamespace(id=uuid.uuid4(), deleted=True)
    v3 = SimpleNamespace(id=uuid.uuid4(), deleted=False)

    view = DatasetVersionChangesView()
    deadline = MagicMock()

    qs = MagicMock()
    qs.filter.return_value = qs
    qs.select_related.return_value = qs
    qs.prefetch_related.return_value = qs
    qs.only.return_value = qs
    qs.first.return_value = v3

    req = SimpleNamespace(validated_query_data={"against": "parent"})

    with (
        patch(
            "model_hub.views.dataset_version_changes._scoped_version_queryset",
            return_value=qs,
        ),
        patch(
            "model_hub.views.dataset_version_changes.version_history",
            return_value=[v1, v2_deleted, v3],
        ),
        patch(
            "model_hub.views.dataset_version_changes.version_diff",
            return_value={"from": 1, "to": 3, "counts": {}, "rows": []},
        ) as mock_diff,
        patch(
            "model_hub.views.dataset_version_changes.assert_dataset_table_response_within_limits"
        ),
    ):
        resp = view._read(req, uuid.uuid4(), v3.id, deadline)

    assert resp.status_code == 200
    # Must compare v1 (index 0) -> v3 (index 2), skipping deleted v2 (index 1).
    assert mock_diff.call_args.args[1] == 0
    assert mock_diff.call_args.args[2] == 2

    # When all prior versions are deleted, baseline falls back to -1 (empty).
    v1_deleted = SimpleNamespace(id=uuid.uuid4(), deleted=True)
    with (
        patch(
            "model_hub.views.dataset_version_changes._scoped_version_queryset",
            return_value=qs,
        ),
        patch(
            "model_hub.views.dataset_version_changes.version_history",
            return_value=[v1_deleted, v2_deleted, v3],
        ),
        patch(
            "model_hub.views.dataset_version_changes.version_diff",
            return_value={"from": 0, "to": 3, "counts": {}, "rows": []},
        ) as mock_diff_empty,
        patch(
            "model_hub.views.dataset_version_changes.assert_dataset_table_response_within_limits"
        ),
    ):
        resp_empty = view._read(req, uuid.uuid4(), v3.id, deadline)

    assert resp_empty.status_code == 200
    assert mock_diff_empty.call_args.args[1] == -1
    assert mock_diff_empty.call_args.args[2] == 2
