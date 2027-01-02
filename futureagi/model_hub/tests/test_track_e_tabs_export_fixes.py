"""Pure unit tests for Track E dataset export, optimization, delete, switcher,
splits, and version-changes fixes (no database or Docker required)."""

from __future__ import annotations

import csv
import io
import json
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

from django.db.models import Count, Q
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
)
from model_hub.models.dataset_optimization_step import DatasetOptimizationStep
from model_hub.models.develop_dataset import Dataset
from model_hub.models.optimize_dataset import OptimizeDataset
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


def _fake_dataset(**kwargs: Any) -> Dataset:
    return cast(Dataset, SimpleNamespace(**kwargs))


def test_export_filename_sanitizes_dots_quotes_control_chars_and_caps_length() -> None:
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


def test_format_csv_cell_value_preserves_error_values_formats_persona_and_sanitizes() -> (
    None
):
    media_url = "https://example.com/private.png"
    assert (
        _format_csv_cell_value(
            media_url,
            cell_status=CellStatus.ERROR.value,
            is_persona=False,
            sanitize_cells=True,
        )
        == media_url
    )
    assert (
        _format_csv_cell_value(
            media_url,
            cell_status=CellStatus.ERROR.value,
            is_persona=False,
            sanitize_cells=False,
        )
        == media_url
    )
    assert (
        _format_csv_cell_value(
            media_url,
            is_persona=False,
            sanitize_cells=True,
        )
        == media_url
    )
    assert (
        _format_csv_cell_value(
            None,
            cell_status=CellStatus.ERROR.value,
            is_persona=False,
            sanitize_cells=True,
        )
        == ""
    )
    assert (
        _format_csv_cell_value(
            None,
            cell_status=CellStatus.PASS.value,
            is_persona=False,
            sanitize_cells=False,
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


def test_persona_surrogate_json_and_legacy_literals_stream_without_truncation() -> None:
    # json.dumps with ensure_ascii=True emits UTF-16 surrogate escapes (\ud83d\ude80).
    surrogate_json = json.dumps({"name": "🚀", "city": "café"})
    assert "\\ud83d\\ude80" in surrogate_json
    formatted_json = _format_csv_cell_value(
        surrogate_json,
        cell_status=CellStatus.PASS.value,
        is_persona=True,
        sanitize_cells=True,
    )
    assert formatted_json == '{"name": "🚀", "city": "café"}'
    assert formatted_json.encode("utf-8")

    # Legacy Python literal with UTF-16 surrogate pair and lone surrogate codepoint.
    legacy_pair = "{'name': '\\ud83d\\ude80'}"
    assert (
        _format_csv_cell_value(
            legacy_pair,
            cell_status=CellStatus.PASS.value,
            is_persona=True,
            sanitize_cells=True,
        )
        == '{"name": "🚀"}'
    )
    lone_surrogate = "{'bad': '\\ud800'}"
    formatted_lone = _format_csv_cell_value(
        lone_surrogate,
        cell_status=CellStatus.PASS.value,
        is_persona=True,
        sanitize_cells=True,
    )
    assert formatted_lone == '{"bad": "\ufffd"}'
    assert formatted_lone.encode("utf-8")

    # Multi-batch streaming (chunk_size=1) with surrogate-escaped JSON AND
    # non-JSON-serializable Python literals (e.g. bytes values) must emit every
    # batch cleanly without raising TypeError/UnicodeEncodeError or truncating.
    col_persona = uuid.uuid4()
    row_1 = uuid.uuid4()
    row_2 = uuid.uuid4()
    row_3 = uuid.uuid4()
    row_4 = uuid.uuid4()
    row_5 = uuid.uuid4()
    bytes_literal = "{'name': b'Ada'}"
    row_batches = [
        [(row_1, 0)],
        [(row_2, 1)],
        [(row_3, 2)],
        [(row_4, 3)],
        [(row_5, 4)],
        [],
    ]
    cell_batches = [
        [(row_1, col_persona, "{'name': 'First'}")],
        [(row_2, col_persona, surrogate_json)],
        [(row_3, col_persona, lone_surrogate)],
        [(row_4, col_persona, bytes_literal)],
        [(row_5, col_persona, "{'name': 'AfterBytes'}")],
    ]
    row_iter = iter(row_batches)
    cell_iter = iter(cell_batches)

    def make_row_qs(*_args: Any, **_kwargs: Any) -> MagicMock:
        qs = MagicMock()
        qs.filter.return_value = qs
        qs.order_by.return_value = qs
        qs.values_list.return_value = next(row_iter)
        return qs

    def make_cell_qs(*_args: Any, **_kwargs: Any) -> MagicMock:
        qs = MagicMock()
        qs.values_list.return_value = next(cell_iter)
        return qs

    ds = _fake_dataset(id=uuid.uuid4())
    with (
        patch.object(dataset_csv_export, "shown_rows", side_effect=lambda qs: qs),
        patch.object(dataset_csv_export.Row.objects, "filter", side_effect=make_row_qs),
        patch.object(
            dataset_csv_export.Cell.objects, "filter", side_effect=make_cell_qs
        ),
    ):
        chunks = list(
            stream_dataset_csv_chunks(
                ds,
                [(col_persona, "persona")],
                chunk_size=1,
                sanitize_cells=True,
                persona_column_ids={col_persona},
            )
        )

    assert len(chunks) == 6  # header + 5 row batches
    parsed = list(csv.reader(io.StringIO(b"".join(chunks).decode("utf-8"))))
    assert parsed == [
        ["persona"],
        ['{"name": "First"}'],
        ['{"name": "🚀", "city": "café"}'],
        ['{"bad": "\ufffd"}'],
        ["{'name': b'Ada'}"],
        ['{"name": "AfterBytes"}'],
    ]


def test_ordered_export_columns_ignores_malformed_uuids_and_pushes_sql_limit() -> None:
    valid_id = uuid.uuid4()
    fake_qs = MagicMock()
    fake_qs.annotate.return_value = fake_qs
    fake_qs.order_by.return_value = fake_qs
    fake_qs.exclude.return_value = fake_qs
    sliced_qs = MagicMock()
    sliced_qs.values_list.return_value = [
        (valid_id, "prompt", DataTypeChoices.TEXT.value)
    ]
    fake_qs.__getitem__.return_value = sliced_qs

    ds = _fake_dataset(
        id=uuid.uuid4(),
        column_order=["not-a-uuid", None, str(valid_id)],
        source=DatasetSourceChoices.BUILD.value,
    )
    result = ordered_export_columns_with_types(ds, columns_qs=fake_qs, limit=201)
    assert result == [(valid_id, "prompt", DataTypeChoices.TEXT.value)]
    fake_qs.annotate.assert_called_once()
    fake_qs.exclude.assert_called_once()
    fake_qs.__getitem__.assert_called_once_with(slice(None, 201, None))
    sliced_qs.values_list.assert_called_once_with("id", "name", "data_type")

    # All-invalid column_order falls back to simple order_by("id")
    fake_qs_invalid = MagicMock()
    fake_qs_invalid.order_by.return_value = fake_qs_invalid
    fake_qs_invalid.values_list.return_value = []
    snap_ds = _fake_dataset(
        id=uuid.uuid4(),
        column_order=["bad-uuid"],
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    ordered_export_columns_with_types(snap_ds, columns_qs=fake_qs_invalid)
    fake_qs_invalid.annotate.assert_not_called()
    fake_qs_invalid.order_by.assert_called_once_with("id")
    fake_qs_invalid.exclude.assert_not_called()


def test_stream_dataset_csv_uses_shown_rows_and_formats_cells() -> None:
    col_text = uuid.uuid4()
    col_persona = uuid.uuid4()
    row_id = uuid.uuid4()

    row_qs = MagicMock()
    row_qs.order_by.return_value = row_qs
    row_qs.values_list.return_value = [(row_id, 0)]

    cell_qs = MagicMock()
    cell_qs.values_list.return_value = [
        (row_id, col_text, "=SUM(A1)"),
        (row_id, col_persona, "{'role': 'buyer'}"),
    ]

    shown_calls: list[Any] = []

    def fake_shown_rows(qs: Any) -> Any:
        shown_calls.append(qs)
        return row_qs

    ds = _fake_dataset(id=uuid.uuid4())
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


def test_interleaved_csv_streams_isolate_sanitize_and_persona_options() -> None:
    col_id = uuid.uuid4()
    ds_safe = _fake_dataset(id=uuid.uuid4())
    ds_exact = _fake_dataset(id=uuid.uuid4())
    row_s1, row_s2 = uuid.uuid4(), uuid.uuid4()
    row_e1, row_e2 = uuid.uuid4(), uuid.uuid4()

    row_batches_by_ds: dict[uuid.UUID, Any] = {
        ds_safe.id: iter([[(row_s1, 0)], [(row_s2, 1)], []]),
        ds_exact.id: iter([[(row_e1, 0)], [(row_e2, 1)], []]),
    }
    cells_by_row: dict[uuid.UUID, list[tuple[uuid.UUID, uuid.UUID, str]]] = {
        row_s1: [(row_s1, col_id, "=SUM(A1)")],
        row_s2: [(row_s2, col_id, "{'role': 'buyer'}")],
        row_e1: [(row_e1, col_id, "=SUM(A1)")],
        row_e2: [(row_e2, col_id, "{'role': 'buyer'}")],
    }

    def make_row_qs(*_args: Any, **kwargs: Any) -> MagicMock:
        qs = MagicMock()
        qs.filter.return_value = qs
        qs.order_by.return_value = qs
        qs.values_list.return_value = next(row_batches_by_ds[kwargs["dataset"].id])
        return qs

    def make_cell_qs(*_args: Any, **kwargs: Any) -> MagicMock:
        qs = MagicMock()
        row_ids = kwargs["row_id__in"]
        rows_out = [entry for rid in row_ids for entry in cells_by_row[rid]]
        qs.values_list.return_value = rows_out
        return qs

    with (
        patch.object(dataset_csv_export, "shown_rows", side_effect=lambda qs: qs),
        patch.object(dataset_csv_export.Row.objects, "filter", side_effect=make_row_qs),
        patch.object(
            dataset_csv_export.Cell.objects, "filter", side_effect=make_cell_qs
        ),
    ):
        gen_safe = stream_dataset_csv_chunks(
            ds_safe,
            [(col_id, "=col")],
            chunk_size=1,
            sanitize_cells=True,
            persona_column_ids={col_id},
        )
        gen_exact = stream_dataset_csv_chunks(
            ds_exact,
            [(col_id, "=col")],
            chunk_size=1,
            sanitize_cells=False,
            persona_column_ids=frozenset(),
        )

        safe_chunks: list[bytes] = []
        exact_chunks: list[bytes] = []
        for _ in range(3):
            safe_chunks.append(next(gen_safe))
            assert dataset_csv_export._export_format_options.get() == (
                True,
                frozenset(),
            )
            exact_chunks.append(next(gen_exact))
            assert dataset_csv_export._export_format_options.get() == (
                True,
                frozenset(),
            )

        assert list(gen_safe) == []
        assert list(gen_exact) == []

    safe_rows = list(csv.reader(io.StringIO(b"".join(safe_chunks).decode("utf-8"))))
    exact_rows = list(csv.reader(io.StringIO(b"".join(exact_chunks).decode("utf-8"))))
    assert safe_rows == [["'=col"], ["'=SUM(A1)"], ['{"role": "buyer"}']]
    assert exact_rows == [["=col"], ["=SUM(A1)"], ["{'role': 'buyer'}"]]


def test_download_dataset_view_sanitizes_web_but_keeps_exact_for_api_key() -> None:
    factory = APIRequestFactory()
    ds = _fake_dataset(
        id=uuid.uuid4(),
        name="my-ds",
        organization_id=uuid.uuid4(),
    )
    user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
    col_persona = uuid.uuid4()
    specs = [(col_persona, "profile", DataTypeChoices.PERSONA.value)]

    for has_api_key, expected_sanitize in [(False, True), (True, False)]:
        req: Any = factory.get(f"/model-hub/develops/{ds.id}/download_dataset/")
        force_authenticate(req, user=user)
        if has_api_key:
            req.org_api_key = SimpleNamespace(type="org", id=uuid.uuid4())

        captured: dict[str, Any] = {}

        def fake_stream(
            dataset: Any,
            columns: Any,
            *,
            _cap: dict[str, Any] = captured,
            **kwargs: Any,
        ) -> Any:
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
                "model_hub.services.dataset_csv_export._download_access_is_current",
                return_value=True,
            ),
            patch(
                "model_hub.services.dataset_csv_export.ordered_export_columns_with_types",
                return_value=specs,
            ),
            patch(
                "model_hub.services.dataset_csv_export.stream_dataset_csv_chunks",
                side_effect=fake_stream,
            ),
        ):
            resp = DownloadDatasetView.as_view()(req, dataset_id=ds.id)
            resp.close()

        assert resp.status_code == 200
        assert captured["sanitize_cells"] is expected_sanitize
        assert captured["persona_column_ids"] == frozenset({col_persona})


def test_download_dataset_view_preserves_error_media_link_for_browser_and_api_key() -> (
    None
):
    factory = APIRequestFactory()
    ds = _fake_dataset(
        id=uuid.uuid4(),
        name="media-ds",
        organization_id=uuid.uuid4(),
    )
    user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
    row_id = uuid.uuid4()
    col_image = uuid.uuid4()
    col_formula = uuid.uuid4()
    col_empty = uuid.uuid4()
    media_url = "https://example.com/private.png"
    specs = [
        (col_image, "image", DataTypeChoices.IMAGE.value),
        (col_formula, "formula", DataTypeChoices.TEXT.value),
        (col_empty, "empty", DataTypeChoices.TEXT.value),
    ]

    for has_api_key, expected_formula in [(False, "'=SUM(A1)"), (True, "=SUM(A1)")]:
        req: Any = factory.get(f"/model-hub/develops/{ds.id}/download_dataset/")
        force_authenticate(req, user=user)
        if has_api_key:
            req.org_api_key = SimpleNamespace(type="org", id=uuid.uuid4())

        row_qs = MagicMock()
        row_qs.order_by.return_value = row_qs
        row_qs.values_list.return_value = [(row_id, 0)]

        # Media cell stored with CellStatus.ERROR.value in DB still carries
        # its customer URL; export must neither filter out ERROR rows nor
        # blank their stored value, while value=None exports as "".
        cell_qs = MagicMock()
        cell_qs.values_list.return_value = [
            (row_id, col_image, media_url),
            (row_id, col_formula, "=SUM(A1)"),
            (row_id, col_empty, None),
        ]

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
                "model_hub.services.dataset_csv_export._download_access_is_current",
                return_value=True,
            ),
            patch(
                "model_hub.services.dataset_csv_export.ordered_export_columns_with_types",
                return_value=specs,
            ),
            patch.object(dataset_csv_export, "shown_rows", side_effect=lambda qs: qs),
            patch.object(dataset_csv_export.Row.objects, "filter", return_value=row_qs),
            patch.object(
                dataset_csv_export.Cell.objects, "filter", return_value=cell_qs
            ) as mock_cell_filter,
        ):
            resp = DownloadDatasetView.as_view()(req, dataset_id=ds.id)
            try:
                body = b"".join(resp.streaming_content).decode("utf-8")
            finally:
                resp.close()

        assert resp.status_code == 200
        mock_cell_filter.assert_called_once_with(
            row_id__in=[row_id],
            column_id__in=[col_image, col_formula, col_empty],
            deleted=False,
        )
        cell_qs.values_list.assert_called_once_with("row_id", "column_id", "value")
        parsed = list(csv.reader(io.StringIO(body)))
        assert parsed == [
            ["image", "formula", "empty"],
            [media_url, expected_formula, ""],
        ]


def test_dataset_split_export_filters_columns_pushes_limit_and_preserves_values() -> (
    None
):
    factory = APIRequestFactory()
    ds_id = uuid.uuid4()
    split_id = uuid.uuid4()
    row_id = uuid.uuid4()
    col_a = uuid.uuid4()
    col_b = uuid.uuid4()
    col_c = uuid.uuid4()
    media_url = "https://example.com/private.png"
    user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)

    req: Any = factory.get(
        f"/model-hub/datasets/{ds_id}/splits/export/",
        {"split_id": str(split_id)},
    )
    force_authenticate(req, user=user)

    ds = _fake_dataset(id=ds_id, source=DatasetSourceChoices.BUILD.value)
    split_obj = SimpleNamespace(
        id=split_id, name="train", color="info", description="", row_count=1
    )

    rows_qs = MagicMock()
    rows_qs.filter.return_value = rows_qs
    rows_qs.order_by.return_value = rows_qs
    rows_qs.values_list.return_value = [row_id]

    cells_qs = MagicMock()
    cells_values = MagicMock()
    # Media cell stored with CellStatus.ERROR.value in DB still carries its
    # original link; split export must preserve it verbatim without filtering
    # or blanking on status.
    cells_values.iterator.return_value = iter(
        [
            (row_id, col_a, "good answer"),
            (row_id, col_b, media_url),
            (row_id, col_c, None),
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
            return_value=[(col_a, "question"), (col_b, "image"), (col_c, "empty")],
        ) as mock_ordered,
        patch(
            "model_hub.views.dataset_splits.Cell.no_workspace_objects.filter",
            return_value=cells_qs,
        ) as mock_cell_filter,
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
    assert mock_ordered.call_args.kwargs["limit"] == 201
    mock_cell_filter.assert_called_once_with(
        dataset=ds,
        row_id__in=[row_id],
        column_id__in={col_a: "question", col_b: "image", col_c: "empty"},
        deleted=False,
    )
    cells_qs.values_list.assert_called_once_with("row_id", "column_id", "value")
    assert resp.data["result"]["rows"] == [
        {
            "row_id": str(row_id),
            "fields": {
                "question": "good answer",
                "image": media_url,
                "empty": None,
            },
        }
    ]


def test_optimization_create_dispatch_commit_order_conditional_fail_and_lost_ack() -> (
    None
):
    events: list[str] = []

    class TrackingAtomic:
        def __enter__(self) -> TrackingAtomic:
            events.append("atomic_enter")
            return self

        def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
            events.append("atomic_exit")

    run_instance = MagicMock(spec=OptimizeDataset)
    run_instance.id = uuid.uuid4()
    serializer = MagicMock()
    serializer.is_valid.return_value = True
    serializer.instance = run_instance
    serializer.data = {"id": str(run_instance.id), "status": "pending"}

    viewset: Any = DatasetOptimizationViewSet()
    viewset.action = "create"
    viewset.get_serializer = MagicMock(return_value=serializer)
    viewset.perform_create = MagicMock(
        side_effect=lambda _s: events.append("perform_create")
    )

    req = cast(
        Request,
        SimpleNamespace(
            data={"optimizer_algorithm": "gepa"},
            organization=SimpleNamespace(id=uuid.uuid4()),
        ),
    )
    autocommit_conn = SimpleNamespace(
        in_atomic_block=False,
        settings_dict={"ATOMIC_REQUESTS": False},
    )

    # 1. Happy path: workflow starts strictly AFTER transaction.atomic() exits.
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            return_value=TrackingAtomic(),
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.get_connection",
            return_value=autocommit_conn,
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

    # 2. Dispatch failure while still PENDING: conditional update fails run + steps -> 503.
    events.clear()
    opt_qs = MagicMock()
    opt_qs.update.return_value = 1
    step_qs = MagicMock()
    step_qs.update.return_value = 4
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            return_value=TrackingAtomic(),
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.get_connection",
            return_value=autocommit_conn,
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
            side_effect=lambda _id: events.append("create_steps"),
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=RuntimeError("temporal down"),
        ),
        patch(
            "model_hub.views.dataset_optimization.OptimizeDataset.no_workspace_objects.filter",
            return_value=opt_qs,
        ) as mock_opt_filter,
        patch(
            "model_hub.views.dataset_optimization.DatasetOptimizationStep.no_workspace_objects.filter",
            return_value=step_qs,
        ) as mock_step_filter,
    ):
        fail_resp = viewset.create(req)

    assert fail_resp.status_code == 503
    assert (
        mock_opt_filter.call_args.kwargs["status"] == OptimizeDataset.StatusType.PENDING
    )
    assert opt_qs.update.call_args.kwargs["status"] == OptimizeDataset.StatusType.FAILED
    assert (
        mock_step_filter.call_args.kwargs["status"]
        == DatasetOptimizationStep.Status.PENDING
    )
    assert (
        step_qs.update.call_args.kwargs["status"]
        == DatasetOptimizationStep.Status.FAILED
    )

    # 3. Lost ack: worker already progressed run to RUNNING -> conditional update returns 0,
    #    steps are NOT clobbered, and create returns 201!
    lost_ack_qs = MagicMock()
    lost_ack_qs.update.return_value = 0
    lost_ack_qs.exists.return_value = True
    step_qs_untouched = MagicMock()
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            return_value=TrackingAtomic(),
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.get_connection",
            return_value=autocommit_conn,
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=TimeoutError("ack lost"),
        ),
        patch(
            "model_hub.views.dataset_optimization.OptimizeDataset.no_workspace_objects.filter",
            return_value=lost_ack_qs,
        ),
        patch(
            "model_hub.views.dataset_optimization.DatasetOptimizationStep.no_workspace_objects.filter",
            return_value=step_qs_untouched,
        ),
    ):
        lost_ack_resp = viewset.create(req)

    assert lost_ack_resp.status_code == 201
    step_qs_untouched.update.assert_not_called()

    # 4. Outer transaction.atomic() (even with ATOMIC_REQUESTS=False):
    #    - Rollback discards on_commit callback -> 0 Temporal dispatches.
    #    - Commit fires on_commit callback AFTER outer commit -> 1 dispatch.
    #    - Failure inside on_commit retries conditional cleanup and logs if exhausted.
    class FakeOuterAtomicConnection:
        def __init__(self) -> None:
            self.depth = 0
            self.settings_dict = {"ATOMIC_REQUESTS": False}
            self.callbacks: list[Any] = []

        @property
        def in_atomic_block(self) -> bool:
            return self.depth > 0

        def atomic(self) -> Any:
            conn = self

            class _Block:
                def __enter__(self) -> _Block:
                    conn.depth += 1
                    return self

                def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
                    conn.depth -= 1
                    if conn.depth == 0:
                        if exc_type is not None:
                            conn.callbacks.clear()
                        else:
                            queued = list(conn.callbacks)
                            conn.callbacks.clear()
                            for cb in queued:
                                cb()

            return _Block()

        def on_commit(self, cb: Any) -> None:
            if self.in_atomic_block:
                self.callbacks.append(cb)
            else:
                cb()

    # 4a. Outer atomic rolls back -> 0 dispatches!
    rollback_conn = FakeOuterAtomicConnection()
    dispatched_on_rollback: list[str] = []
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            side_effect=rollback_conn.atomic,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.get_connection",
            return_value=rollback_conn,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.on_commit",
            side_effect=rollback_conn.on_commit,
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=dispatched_on_rollback.append,
        ),
    ):
        try:
            with rollback_conn.atomic():
                rb_resp = viewset.create(req)
                assert rb_resp.status_code == 201
                assert dispatched_on_rollback == []
                raise RuntimeError("outer caller rolled back")
        except RuntimeError:
            pass
    assert dispatched_on_rollback == []

    # 4b. Outer atomic commits -> dispatches strictly after commit!
    commit_conn = FakeOuterAtomicConnection()
    dispatched_on_commit: list[str] = []
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            side_effect=commit_conn.atomic,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.get_connection",
            return_value=commit_conn,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.on_commit",
            side_effect=commit_conn.on_commit,
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=dispatched_on_commit.append,
        ),
    ):
        with commit_conn.atomic():
            cm_resp = viewset.create(req)
            assert cm_resp.status_code == 201
            assert dispatched_on_commit == []
    assert dispatched_on_commit == [str(run_instance.id)]

    # 4c. On-commit dispatch failure retries conditional mark-failed after transient DB error
    #     and emits a structured error log if all cleanup attempts fail.
    retry_conn = FakeOuterAtomicConnection()
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            side_effect=retry_conn.atomic,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.get_connection",
            return_value=retry_conn,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.on_commit",
            side_effect=retry_conn.on_commit,
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ),
        patch(
            "model_hub.views.dataset_optimization._mark_pending_dispatch_failed",
            side_effect=[RuntimeError("transient db error"), True],
        ) as mock_mark_retry,
        patch(
            "model_hub.views.dataset_optimization.close_old_connections",
        ) as mock_close_conns,
    ):
        with retry_conn.atomic():
            viewset.create(req)
    assert mock_mark_retry.call_count == 2
    mock_close_conns.assert_called_once()

    exhausted_conn = FakeOuterAtomicConnection()
    with (
        patch(
            "model_hub.views.dataset_optimization.transaction.atomic",
            side_effect=exhausted_conn.atomic,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.get_connection",
            return_value=exhausted_conn,
        ),
        patch(
            "model_hub.views.dataset_optimization.transaction.on_commit",
            side_effect=exhausted_conn.on_commit,
        ),
        patch(
            "model_hub.views.dataset_optimization.create_dataset_optimization_steps",
        ),
        patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ),
        patch(
            "model_hub.views.dataset_optimization._mark_pending_dispatch_failed",
            side_effect=RuntimeError("db persistently down"),
        ) as mock_mark_fail,
        patch(
            "model_hub.views.dataset_optimization.close_old_connections",
        ),
        patch("model_hub.views.dataset_optimization.logger.exception") as mock_err_log,
    ):
        with exhausted_conn.atomic():
            viewset.create(req)
    assert mock_mark_fail.call_count == 3
    assert any(
        call.args and call.args[0] == "dataset_optimization_mark_failed_error"
        for call in mock_err_log.call_args_list
    )


def test_optimization_list_queryset_filters_deleted_trials_in_count() -> None:
    viewset = DatasetOptimizationViewSet()
    viewset.action = "list"
    org = SimpleNamespace(id=uuid.uuid4())
    viewset.request = cast(
        Request,
        SimpleNamespace(
            organization=org,
            workspace=SimpleNamespace(
                id=uuid.uuid4(), is_default=False, organization=org
            ),
            query_params={},
        ),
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


def test_delete_datasets_service_cascades_experiments_inside_atomic() -> None:
    ds_id = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4())
    fake_ds = _fake_dataset(id=ds_id, name="Test DS")
    fake_qs = MagicMock()
    fake_qs.__iter__.return_value = iter([fake_ds])

    events: list[str] = []

    class TrackingAtomic:
        def __enter__(self) -> TrackingAtomic:
            events.append("atomic_enter")
            return self

        def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
            events.append("atomic_exit")

    def fake_bulk_soft_delete(_qs: Any) -> int:
        events.append("bulk_soft_delete")
        return 1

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
            side_effect=fake_bulk_soft_delete,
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


def test_cascade_signal_logs_exact_updated_experiment_count() -> None:
    fake_ds = _fake_dataset(id=uuid.uuid4())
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


def test_get_datasets_names_applies_visible_datasets_excludes_scenarios_and_orders() -> (
    None
):
    factory = APIRequestFactory()
    user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
    req: Any = factory.get("/model-hub/develops/get-datasets-names/")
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


def test_version_changes_parent_skips_soft_deleted_predecessors() -> None:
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

    req: Any = SimpleNamespace(validated_query_data={"against": "parent"})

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
