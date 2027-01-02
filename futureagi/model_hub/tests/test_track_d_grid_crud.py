"""Unit tests for Track D (Dataset Grid, Cell Editors, Row/Column CRUD)."""

import io
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.http import Http404
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.services.dataset_schema import _edited_value
from model_hub.services.dataset_validators import (
    NON_EDITABLE_SOURCE_TYPES,
    validate_and_convert_cell_value,
    validate_column_is_editable,
)
from model_hub.utils.dataset_search import search_cells_by_text
from model_hub.utils.file_reader import FileProcessor
from model_hub.utils.SQL_queries import SQLQueryHandler
from model_hub.views import develop_dataset as views


class TestSearchCellsByTextNoDDL:
    def test_uses_pure_select_without_ddl_and_computes_overlapping_indices(
        self, monkeypatch
    ):
        executed = []

        def fake_execute(query, params=None, fetch_results=True):
            executed.append((query, params, fetch_results))
            return [
                ("cell-1", "ababa"),
                ("cell-2", "Hello HELLO"),
            ]

        monkeypatch.setattr(SQLQueryHandler, "execute_query", fake_execute)

        results = search_cells_by_text("aba", "ds-1")
        assert len(executed) == 1
        sql, params, fetch_results = executed[0]
        assert "CREATE OR REPLACE FUNCTION" not in sql.upper()
        assert "get_substring_positions" not in sql.lower()
        assert "ILIKE %s" in sql
        assert fetch_results is True
        assert params == ("%aba%", "ds-1")
        assert results == [
            ("cell-1", True, [[0, 3], [2, 5]]),
            ("cell-2", True, []),
        ]

    def test_empty_search_key_short_circuits_without_query(self, monkeypatch):
        called = False

        def fail_execute(*args, **kwargs):
            nonlocal called
            called = True
            return []

        monkeypatch.setattr(SQLQueryHandler, "execute_query", fail_execute)
        assert search_cells_by_text("", "ds-1") == []
        assert called is False

    def test_unicode_lowercase_length_expansion_preserves_original_offsets(
        self, monkeypatch
    ):
        # Turkish dotted capital 'İ' (U+0130, 1 char) lowercases to 'i\u0307' (2 chars).
        # The match for "abc" in "İabc" must still map to original indices [1, 4].
        monkeypatch.setattr(
            SQLQueryHandler,
            "execute_query",
            lambda query, params=None, fetch_results=True: [("cell-tr", "İabc")],
        )
        results = search_cells_by_text("abc", "ds-1")
        assert results == [("cell-tr", True, [[1, 4]])]


class TestJsonImportHeaderDeduplication:
    def test_json_array_deduplicates_whitespace_colliding_headers(self):
        buf = io.BytesIO(b'[{"a": 1, " a ": 2}]')
        buf.name = "dupes.json"
        df, err = FileProcessor.process_file(buf)
        assert err is None
        assert len(df.columns) == 2
        stripped = [c.strip() for c in df.columns]
        assert len(set(stripped)) == 2

    def test_jsonl_deduplicates_whitespace_colliding_headers(self):
        buf = io.BytesIO(b'{"a": 1, " a ": 2}\n{"a": 3, " a ": 4}\n')
        buf.name = "dupes.jsonl"
        df, err = FileProcessor.process_file(buf)
        assert err is None
        assert len(df.columns) == 2
        stripped = [c.strip() for c in df.columns]
        assert len(set(stripped)) == 2

    def test_single_record_json_object_deduplicates_headers(self):
        buf = io.BytesIO(b'{"a": 1, " a ": 2}')
        buf.name = "single.json"
        df, err = FileProcessor.process_file(buf)
        assert err is None
        assert len(df.columns) == 2
        stripped = [c.strip() for c in df.columns]
        assert len(set(stripped)) == 2


class TestDatasetSchemaEditedValue:
    def test_preserves_falsy_values(self):
        assert _edited_value(0, "integer") == "0"
        assert _edited_value(0.0, "float") == "0.0"
        assert _edited_value(False, "boolean") == "false"
        assert _edited_value(True, "boolean") == "true"
        assert _edited_value("  TrUe ", "boolean") == "true"
        assert _edited_value("  FaLsE ", "boolean") == "false"
        assert _edited_value([], "array") == "[]"
        assert _edited_value({}, "json") == "{}"

    def test_serializes_native_json_and_array_containers_as_valid_json(self):
        assert _edited_value({"ok": True, "city": "東京"}, "json") == (
            '{"ok": true, "city": "東京"}'
        )
        assert _edited_value(["東京", True, None], "array") == '["東京", true, null]'

    def test_empty_values_become_none(self):
        assert _edited_value(None, "text") is None
        assert _edited_value("", "text") is None
        assert _edited_value("   ", "integer") is None


class TestValidatorEdgeCases:
    def test_datetime_non_string_rejected_cleanly(self):
        val, err = validate_and_convert_cell_value(
            12345, DataTypeChoices.DATETIME.value
        )
        assert val is None
        assert err is not None and "Invalid datetime" in err

    def test_overflow_float_and_int_rejected(self):
        assert validate_and_convert_cell_value(float("inf"), "float")[1] is not None
        assert validate_and_convert_cell_value(float("nan"), "float")[1] is not None
        assert validate_and_convert_cell_value(float("inf"), "integer")[1] is not None
        assert validate_and_convert_cell_value(3.5, "integer")[1] is not None
        assert validate_and_convert_cell_value(3.0, "integer") == ("3", None)

    def test_native_json_and_array_enforce_max_length(self):
        oversized_dict = {"k": "a" * 100_010}
        oversized_list = ["a" * 100_005]
        val_d, err_d = validate_and_convert_cell_value(oversized_dict, "json")
        assert val_d is None and err_d is not None and "maximum length" in err_d
        val_l, err_l = validate_and_convert_cell_value(oversized_list, "array")
        assert val_l is None and err_l is not None and "maximum length" in err_l

    def test_compact_valid_json_and_array_length_measured_as_stored(self):
        # 80,001-char compact "[1,1,...,1]" would expand to ~120,000 chars if
        # re-dumped with default ", " separators; strictly valid JSON strings
        # are stored verbatim so 80,001 chars must pass and 100,001 must fail.
        compact_80k_arr = "[" + ",".join(["1"] * 40_000) + "]"
        assert len(compact_80k_arr) == 80_001
        val_ok, err_ok = validate_and_convert_cell_value(compact_80k_arr, "array")
        assert err_ok is None
        assert val_ok == compact_80k_arr

        val_json_ok, err_json_ok = validate_and_convert_cell_value(
            compact_80k_arr, "json"
        )
        assert err_json_ok is None
        assert val_json_ok == compact_80k_arr

        compact_over_100k_arr = "[" + ",".join(["1"] * 50_000) + "]"
        assert len(compact_over_100k_arr) == 100_001
        val_bad, err_bad = validate_and_convert_cell_value(
            compact_over_100k_arr, "array"
        )
        assert val_bad is None and err_bad is not None and "maximum length" in err_bad
        val_json_bad, err_json_bad = validate_and_convert_cell_value(
            compact_over_100k_arr, "json"
        )
        assert (
            val_json_bad is None
            and err_json_bad is not None
            and "maximum length" in err_json_bad
        )

    def test_all_computed_sources_non_editable(self):
        for source in (
            "optimisation",
            "optimisation_evaluation",
            "vector_db",
            "experiment",
            "experiment_evaluation",
            "expression",
        ):
            assert source in NON_EDITABLE_SOURCE_TYPES
            ok, err = validate_column_is_editable(
                SimpleNamespace(source=source, name=f"col_{source}")
            )
            assert ok is False
            assert err


class TestMultiColumnSorting:
    def test_apply_sorting_uses_unique_annotations_and_single_order_by(
        self, monkeypatch
    ):
        annotations = []
        order_by_calls = []

        class FakeRows:
            def annotate(self, **kwargs):
                annotations.append(kwargs)
                return self

            def order_by(self, *args):
                order_by_calls.append(args)
                return self

        class FakeCells:
            def filter(self, **kwargs):
                return self

            def order_by(self, *args):
                return self

        fake_subquery = MagicMock()
        fake_subquery.__getitem__.return_value = MagicMock()
        monkeypatch.setattr(views, "sort_key_values", lambda cells, dt: fake_subquery)
        monkeypatch.setattr(views, "Subquery", lambda expr: ("SUBQUERY", expr))

        view = views.GetDatasetTableView()
        columns_map = {
            "col-1": SimpleNamespace(data_type="text"),
            "col-2": SimpleNamespace(data_type="integer"),
        }
        view._apply_sorting(
            FakeCells(),
            FakeRows(),
            [
                {"column_id": "col-1", "type": "ascending"},
                {"column_id": "col-2", "type": "descending"},
            ],
            [],
            columns_map,
        )

        assert [list(a.keys())[0] for a in annotations] == [
            "_dataset_sort_value",
            "_dataset_sort_value_1",
        ]
        assert len(order_by_calls) == 1
        assert len(order_by_calls[0]) == 3
        assert order_by_calls[0][-1] == "id"

    def test_get_row_data_view_sorted_adjacency_uses_matching_sort_annotations(
        self, monkeypatch
    ):
        """GetRowDataView must filter against `_dataset_sort_value` (never missing `_dataset_sort_value_0`)."""
        dataset = SimpleNamespace(
            id=uuid.uuid4(),
            pk=uuid.uuid4(),
            name="ds",
            organization_id=uuid.uuid4(),
            source="others",
        )
        col_a = SimpleNamespace(
            id=uuid.uuid4(),
            name="a",
            data_type=DataTypeChoices.TEXT.value,
            order=0,
            source=SourceChoices.OTHERS.value,
            source_id=None,
            is_visible=True,
            is_frozen=False,
            is_output=False,
            role=None,
            config={},
            average_score=None,
            status=None,
        )
        row_id = uuid.uuid4()
        current_row = SimpleNamespace(
            id=row_id,
            order=0,
            created_at=None,
            updated_at=None,
            _dataset_sort_value="alpha",
        )
        seen_filter_q = []

        class FakeDatasetQS:
            def filter(self, **kwargs):
                return self

            def first(self):
                return dataset

        class FakeRowsQS:
            def __init__(self, annotated_names=None):
                self.annotated_names = set(annotated_names or ())

            def annotate(self, **kwargs):
                return FakeRowsQS(self.annotated_names | set(kwargs.keys()))

            def alias(self, **kwargs):
                return self

            def exclude(self, *args, **kwargs):
                return self

            def order_by(self, *args):
                return self

            def filter(self, *args, **kwargs):
                if args:
                    seen_filter_q.append((set(self.annotated_names), args[0]))
                return self

            def first(self):
                return current_row

            def values_list(self, *args, **kwargs):
                return []

        class FakeCellsQS:
            def filter(self, *args, **kwargs):
                return self

            def order_by(self, *args):
                return self

            def select_related(self, *args):
                return self

            def __iter__(self):
                return iter([])

        class FakeColumnQS:
            def filter(self, **kwargs):
                return self

            def exclude(self, **kwargs):
                return self

            def order_by(self, *args):
                return [col_a]

        monkeypatch.setattr(
            views, "_request_dataset_queryset", lambda r: FakeDatasetQS()
        )
        monkeypatch.setattr(views, "_request_row_queryset", lambda r, ds: FakeRowsQS())
        monkeypatch.setattr(views, "_request_column_queryset", lambda r: FakeColumnQS())
        monkeypatch.setattr(
            views,
            "Cell",
            SimpleNamespace(no_workspace_objects=FakeCellsQS()),
        )
        fake_subquery = MagicMock()
        fake_subquery.__getitem__.return_value = MagicMock()
        monkeypatch.setattr(views, "sort_key_values", lambda cells, dt: fake_subquery)
        monkeypatch.setattr(views, "Subquery", lambda expr: ("SUBQUERY", expr))
        monkeypatch.setattr(
            views, "assert_dataset_table_cells_within_limits", lambda **kw: None
        )
        monkeypatch.setattr(views, "attach_row_meta", lambda *a, **kw: None)
        monkeypatch.setattr(
            views,
            "BoundedDatasetReadDeadline",
            SimpleNamespace(
                start=lambda: SimpleNamespace(
                    before_query=lambda: None, checkpoint=lambda: None
                )
            ),
        )
        monkeypatch.setattr(views.transaction, "atomic", lambda: nullcontext())

        factory = APIRequestFactory()
        req: Any = factory.post(
            "/get_row/",
            {
                "row_id": str(row_id),
                "sort": [
                    {"column_id": str(col_a.id), "type": "ascending"},
                ],
            },
            format="json",
        )
        user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        resp = views.GetRowDataView.as_view()(req, dataset_id=dataset.id)
        assert resp.status_code == status.HTTP_200_OK
        assert len(seen_filter_q) == 1
        annotated_names, q_expr = seen_filter_q[0]
        assert annotated_names == {"_dataset_sort_value"}
        q_str = str(q_expr)
        assert "_dataset_sort_value__gt" in q_str
        assert "_dataset_sort_value_0" not in q_str


class TestCrossTenantDatasetScoping:
    def _authed_request(self, method: str, path: str, data: Any = None) -> Any:
        factory = APIRequestFactory()
        req: Any = getattr(factory, method)(path, data or {}, format="json")
        user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        req.organization = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())
        req.workspace = SimpleNamespace(id=uuid.uuid4())
        return req

    def test_delete_column_scopes_before_source_mutations(self, monkeypatch):
        run_prompter_called = False

        class GuardRunPrompter:
            class objects:
                @staticmethod
                def filter(*args, **kwargs):
                    nonlocal run_prompter_called
                    run_prompter_called = True
                    raise AssertionError("Must not touch RunPrompter before scoping")

        scoped_qs = object()
        seen_qs = []

        def fake_get_object_or_404(qs, *args, **kwargs):
            seen_qs.append(qs)
            raise Http404("Not found")

        monkeypatch.setattr(views, "_request_dataset_queryset", lambda r: scoped_qs)
        monkeypatch.setattr(views, "get_object_or_404", fake_get_object_or_404)
        monkeypatch.setattr(views, "RunPrompter", GuardRunPrompter)

        req = self._authed_request("delete", "/delete_column/")
        resp = views.DeleteColumnView.as_view()(
            req, dataset_id=uuid.uuid4(), column_id=uuid.uuid4()
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert seen_qs == [scoped_qs]
        assert run_prompter_called is False

    def test_delete_row_and_add_empty_columns_and_behavior_use_scoped_queryset(
        self, monkeypatch
    ):
        scoped_qs = MagicMock()
        scoped_qs.select_for_update.return_value = scoped_qs
        seen = []

        def fake_get_404(qs, *args, **kwargs):
            seen.append(qs)
            raise Http404("Not found")

        monkeypatch.setattr(views, "_request_dataset_queryset", lambda r: scoped_qs)
        monkeypatch.setattr(views, "get_object_or_404", fake_get_404)
        monkeypatch.setattr(views.transaction, "atomic", lambda: nullcontext())

        # DeleteRowView
        req = self._authed_request(
            "delete", "/delete_row/", {"row_ids": [str(uuid.uuid4())]}
        )
        resp_del = views.DeleteRowView.as_view()(req, dataset_id=uuid.uuid4())
        assert resp_del.status_code == status.HTTP_404_NOT_FOUND

        # AddEmptyColumnsView
        req2 = self._authed_request("post", "/add_empty_cols/", {"num_cols": 1})
        resp2 = views.AddEmptyColumnsView.as_view()(req2, dataset_id=uuid.uuid4())
        assert resp2.status_code == status.HTTP_404_NOT_FOUND

        # AddEmptyRowsView
        req3 = self._authed_request("post", "/add_empty_rows/", {"num_rows": 1})
        resp3 = views.AddEmptyRowsView.as_view()(req3, dataset_id=uuid.uuid4())
        assert resp3.status_code == status.HTTP_404_NOT_FOUND

        # EditDatasetBehaviorView
        req4 = self._authed_request(
            "put", "/edit_behavior/", {"dataset_name": "renamed"}
        )
        resp4 = views.EditDatasetBehaviorView.as_view()(req4, dataset_id=uuid.uuid4())
        assert resp4.status_code == status.HTTP_404_NOT_FOUND

        # UpdateColumnNameView
        req5 = self._authed_request(
            "put", "/update_col_name/", {"new_column_name": "renamed"}
        )
        resp5 = views.UpdateColumnNameView.as_view()(
            req5, dataset_id=uuid.uuid4(), column_id=uuid.uuid4()
        )
        assert resp5.status_code == status.HTTP_404_NOT_FOUND

        assert len(seen) == 5
        assert all(q is scoped_qs for q in seen)

    def test_add_multiple_static_columns_rejects_invalid_type_and_long_name(
        self, monkeypatch
    ):
        monkeypatch.setattr(views.transaction, "atomic", lambda: nullcontext())
        req = self._authed_request(
            "post",
            "/add_multi/",
            {
                "columns": [
                    {"new_column_name": "valid", "column_type": "not_a_real_type"}
                ]
            },
        )
        resp = views.AddMultipleStaticColumnsView.as_view()(
            req, dataset_id=uuid.uuid4()
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        req2 = self._authed_request(
            "post",
            "/add_multi/",
            {
                "columns": [
                    {
                        "new_column_name": "a" * 256,
                        "column_type": DataTypeChoices.TEXT.value,
                    }
                ]
            },
        )
        resp2 = views.AddMultipleStaticColumnsView.as_view()(
            req2, dataset_id=uuid.uuid4()
        )
        assert resp2.status_code == status.HTTP_400_BAD_REQUEST


class TestAddDataRowsTypedValidation:
    def test_rejects_non_integer_value_pasted_into_integer_column(self, monkeypatch):
        dataset = SimpleNamespace(
            id=uuid.uuid4(), pk=uuid.uuid4(), organization_id=uuid.uuid4()
        )
        col_int = SimpleNamespace(
            id=uuid.uuid4(),
            name="count",
            data_type=DataTypeChoices.INTEGER.value,
            source=SourceChoices.OTHERS.value,
        )
        monkeypatch.setattr(views, "_request_dataset_queryset", lambda r: object())
        monkeypatch.setattr(views, "get_object_or_404", lambda *a, **kw: dataset)
        monkeypatch.setattr(
            views.AddDataRowsView,
            "_writable_columns",
            staticmethod(lambda ds: [col_int]),
        )
        monkeypatch.setattr(views, "added_rows_refusal", lambda *a, **kw: None)

        factory = APIRequestFactory()
        req: Any = factory.post(
            "/add_rows/",
            {"rows": [{"cells": [{"column_name": "count", "value": "abc"}]}]},
            format="json",
        )
        user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        req.organization = SimpleNamespace(id=dataset.organization_id)
        req.workspace = SimpleNamespace(id=uuid.uuid4())

        resp = views.AddDataRowsView.as_view()(req, dataset_id=str(dataset.id))
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid integer" in str(resp.data)

    def test_prepare_row_cells_preserves_json_precision_and_unicode(self):
        dataset = SimpleNamespace(
            id=uuid.uuid4(), pk=uuid.uuid4(), organization_id=uuid.uuid4()
        )
        col_json = SimpleNamespace(
            id=uuid.uuid4(),
            name="payload",
            data_type=DataTypeChoices.JSON.value,
            source=SourceChoices.OTHERS.value,
        )
        col_arr = SimpleNamespace(
            id=uuid.uuid4(),
            name="tags",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.OTHERS.value,
        )
        raw_json_str = '{"p": 0.1234567890123456789, "city": "東京"}'
        prepared = views.AddDataRowsView._prepare_row_cells(
            dataset,
            str(dataset.id),
            [col_json, col_arr],
            {
                "cells": [
                    {"column_name": "payload", "value": raw_json_str},
                    {"column_name": "tags", "value": ["東京", "大阪"]},
                ]
            },
        )
        by_col = {col.name: val for col, val, _info, _meta in prepared}
        assert by_col["payload"] == raw_json_str
        assert by_col["tags"] == '["東京", "大阪"]'

    def test_prepare_row_cells_repairs_invalid_repairable_json_and_array(self):
        dataset = SimpleNamespace(
            id=uuid.uuid4(), pk=uuid.uuid4(), organization_id=uuid.uuid4()
        )
        col_json = SimpleNamespace(
            id=uuid.uuid4(),
            name="payload",
            data_type=DataTypeChoices.JSON.value,
            source=SourceChoices.OTHERS.value,
        )
        col_arr = SimpleNamespace(
            id=uuid.uuid4(),
            name="tags",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.OTHERS.value,
        )
        prepared = views.AddDataRowsView._prepare_row_cells(
            dataset,
            str(dataset.id),
            [col_json, col_arr],
            {
                "cells": [
                    {"column_name": "payload", "value": '{"a":1,}'},
                    {"column_name": "tags", "value": "[1,]"},
                ]
            },
        )
        by_col = {col.name: val for col, val, _info, _meta in prepared}
        assert by_col["payload"] == '{"a": 1}'
        assert by_col["tags"] == "[1]"


class TestUpdateCellValueViewFalsyPreservation:
    @pytest.mark.parametrize(
        "data_type,new_value,expected_saved",
        [
            (DataTypeChoices.INTEGER.value, 0, "0"),
            (DataTypeChoices.FLOAT.value, 0.0, "0.0"),
            (DataTypeChoices.BOOLEAN.value, False, "false"),
            (DataTypeChoices.ARRAY.value, [], "[]"),
            (DataTypeChoices.JSON.value, {}, "{}"),
        ],
    )
    def test_preserves_falsy_values_instead_of_clearing(
        self, monkeypatch, data_type, new_value, expected_saved
    ):
        dataset_pk = uuid.uuid4()
        row_id = uuid.uuid4()
        column_id = uuid.uuid4()
        dataset = SimpleNamespace(
            id=dataset_pk, pk=dataset_pk, organization_id=uuid.uuid4()
        )
        column = SimpleNamespace(
            id=column_id,
            name="col",
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
        )
        saved = []

        class FakeCell:
            def __init__(self):
                self.id = uuid.uuid4()
                self.column = column
                self.dataset = dataset
                self.value = "old"
                self.value_infos = "{}"
                self.status = None
                self.column_metadata = {}

            def save(self):
                saved.append(self.value)

        cell = FakeCell()

        class FakeDatasetQS:
            def filter(self, **kwargs):
                return self

            def values_list(self, *args):
                return self

            def first(self):
                return (dataset_pk, dataset.organization_id)

        class FakeCellQS:
            def select_related(self, *args):
                return self

            def filter(self, *args, **kwargs):
                return self

            def order_by(self, *args):
                return [cell]

        monkeypatch.setattr(
            views, "_request_dataset_queryset", lambda r: FakeDatasetQS()
        )
        monkeypatch.setattr(
            views,
            "Cell",
            SimpleNamespace(objects=FakeCellQS()),
        )
        monkeypatch.setattr(views, "cell_edit_refusal", lambda *a, **kw: None)
        monkeypatch.setattr(views, "mark_dataset_updated", lambda pk: None)

        factory = APIRequestFactory()
        req: Any = factory.post(
            "/update_cell/",
            {
                "row_id": str(row_id),
                "column_id": str(column_id),
                "new_value": new_value,
            },
            format="json",
        )
        user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        resp = views.UpdateCellValueView.as_view()(req, dataset_id=dataset_pk)
        assert resp.status_code == status.HTTP_200_OK
        assert saved == [expected_saved]

    @pytest.mark.parametrize(
        "data_type,oversized_payload",
        [
            (DataTypeChoices.JSON.value, {"k": "a" * 100_010}),
            (DataTypeChoices.ARRAY.value, ["a" * 100_005]),
        ],
    )
    def test_rejects_oversized_native_json_and_array_containers(
        self, monkeypatch, data_type, oversized_payload
    ):
        dataset_pk = uuid.uuid4()
        row_id = uuid.uuid4()
        column_id = uuid.uuid4()
        dataset = SimpleNamespace(
            id=dataset_pk, pk=dataset_pk, organization_id=uuid.uuid4()
        )
        column = SimpleNamespace(
            id=column_id,
            name="col",
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
        )
        saved = []

        class FakeCell:
            def __init__(self):
                self.id = uuid.uuid4()
                self.column = column
                self.dataset = dataset
                self.value = "old"
                self.value_infos = "{}"
                self.status = None
                self.column_metadata = {}

            def save(self):
                saved.append(self.value)

        cell = FakeCell()

        class FakeDatasetQS:
            def filter(self, **kwargs):
                return self

            def values_list(self, *args):
                return self

            def first(self):
                return (dataset_pk, dataset.organization_id)

        class FakeCellQS:
            def select_related(self, *args):
                return self

            def filter(self, *args, **kwargs):
                return self

            def order_by(self, *args):
                return [cell]

        monkeypatch.setattr(
            views, "_request_dataset_queryset", lambda r: FakeDatasetQS()
        )
        monkeypatch.setattr(views, "Cell", SimpleNamespace(objects=FakeCellQS()))
        monkeypatch.setattr(views, "cell_edit_refusal", lambda *a, **kw: None)
        monkeypatch.setattr(views, "mark_dataset_updated", lambda pk: None)

        factory = APIRequestFactory()
        req: Any = factory.post(
            "/update_cell/",
            {
                "row_id": str(row_id),
                "column_id": str(column_id),
                "new_value": oversized_payload,
            },
            format="json",
        )
        user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        resp = views.UpdateCellValueView.as_view()(req, dataset_id=dataset_pk)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "maximum length" in str(resp.data)
        assert saved == []

    @pytest.mark.parametrize(
        "data_type",
        [DataTypeChoices.ARRAY.value, DataTypeChoices.JSON.value],
    )
    def test_accepts_compact_80k_json_string_without_separator_inflation(
        self, monkeypatch, data_type
    ):
        dataset_pk = uuid.uuid4()
        row_id = uuid.uuid4()
        column_id = uuid.uuid4()
        dataset = SimpleNamespace(
            id=dataset_pk, pk=dataset_pk, organization_id=uuid.uuid4()
        )
        column = SimpleNamespace(
            id=column_id,
            name="col",
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
        )
        saved = []

        class FakeCell:
            def __init__(self):
                self.id = uuid.uuid4()
                self.column = column
                self.dataset = dataset
                self.value = "old"
                self.value_infos = "{}"
                self.status = None
                self.column_metadata = {}

            def save(self):
                saved.append(self.value)

        cell = FakeCell()

        class FakeDatasetQS:
            def filter(self, **kwargs):
                return self

            def values_list(self, *args):
                return self

            def first(self):
                return (dataset_pk, dataset.organization_id)

        class FakeCellQS:
            def select_related(self, *args):
                return self

            def filter(self, *args, **kwargs):
                return self

            def order_by(self, *args):
                return [cell]

        monkeypatch.setattr(
            views, "_request_dataset_queryset", lambda r: FakeDatasetQS()
        )
        monkeypatch.setattr(views, "Cell", SimpleNamespace(objects=FakeCellQS()))
        monkeypatch.setattr(views, "cell_edit_refusal", lambda *a, **kw: None)
        monkeypatch.setattr(views, "mark_dataset_updated", lambda pk: None)

        compact_80k = "[" + ",".join(["1"] * 40_000) + "]"
        assert len(compact_80k) == 80_001

        factory = APIRequestFactory()
        req: Any = factory.post(
            "/update_cell/",
            {
                "row_id": str(row_id),
                "column_id": str(column_id),
                "new_value": compact_80k,
            },
            format="json",
        )
        user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        resp = views.UpdateCellValueView.as_view()(req, dataset_id=dataset_pk)
        assert resp.status_code == status.HTTP_200_OK
        assert saved == [compact_80k]


class TestUpdateRowViewSafety:
    def _setup_update_row(self, monkeypatch, columns, row, *, schema_refusal=None):
        dataset = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())
        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        monkeypatch.setattr(views, "_request_dataset_queryset", lambda r: ds_qs)

        col_qs = MagicMock()
        col_qs.exclude.return_value = columns
        monkeypatch.setattr(
            views,
            "Column",
            SimpleNamespace(objects=SimpleNamespace(filter=lambda **k: col_qs)),
        )

        class FakeRowModel:
            class DoesNotExist(Exception):
                pass

            class objects:
                @staticmethod
                def get(**kwargs):
                    if str(kwargs.get("id")) == str(row.id):
                        return row
                    raise FakeRowModel.DoesNotExist()

        monkeypatch.setattr(views, "Row", FakeRowModel)

        writes = []

        class FakeCellModel:
            class objects:
                @staticmethod
                def update_or_create(**kwargs):
                    writes.append(kwargs)
                    return (SimpleNamespace(), False)

        monkeypatch.setattr(views, "Cell", FakeCellModel)
        monkeypatch.setattr(views, "cell_edit_refusal", lambda *a, **kw: schema_refusal)
        monkeypatch.setattr(views.transaction, "atomic", lambda: nullcontext())
        marked = []
        monkeypatch.setattr(views, "mark_dataset_updated", lambda pk: marked.append(pk))
        return dataset, writes, marked

    def _put(self, payload: Any, dataset_id: Any) -> Any:
        factory = APIRequestFactory()
        req: Any = factory.put("/update_row/", payload, format="json")
        user: Any = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        return views.UpdateRowView.as_view()(req, dataset_id=dataset_id)

    def test_partial_update_preserves_omitted_columns_and_marks_updated(
        self, monkeypatch
    ):
        col_a = SimpleNamespace(
            id=uuid.uuid4(),
            name="a",
            data_type=DataTypeChoices.INTEGER.value,
            source=SourceChoices.OTHERS.value,
        )
        col_b = SimpleNamespace(
            id=uuid.uuid4(),
            name="b",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        row = SimpleNamespace(id=uuid.uuid4())
        dataset, writes, marked = self._setup_update_row(
            monkeypatch, [col_a, col_b], row
        )

        resp = self._put(
            {
                "rows": [
                    {"id": str(row.id), "cells": [{"column_name": "a", "value": 0}]}
                ]
            },
            dataset.id,
        )
        assert resp.status_code == status.HTTP_200_OK
        assert len(writes) == 1
        assert writes[0]["column"] is col_a
        assert writes[0]["deleted"] is False
        assert writes[0]["defaults"]["value"] == "0"
        assert marked == [dataset.pk]

    def test_rejects_non_editable_and_invalid_values_atomically(self, monkeypatch):
        col_edit = SimpleNamespace(
            id=uuid.uuid4(),
            name="num",
            data_type=DataTypeChoices.INTEGER.value,
            source=SourceChoices.OTHERS.value,
        )
        col_computed = SimpleNamespace(
            id=uuid.uuid4(),
            name="prompt_out",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )
        row = SimpleNamespace(id=uuid.uuid4())
        dataset, writes, marked = self._setup_update_row(
            monkeypatch, [col_edit, col_computed], row
        )

        # Computed column rejected with zero writes
        resp = self._put(
            {
                "rows": [
                    {
                        "id": str(row.id),
                        "cells": [
                            {"column_name": "num", "value": "5"},
                            {"column_name": "prompt_out", "value": "tamper"},
                        ],
                    }
                ]
            },
            dataset.id,
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert writes == []
        assert marked == []

        # Invalid integer rejected with zero writes
        resp2 = self._put(
            {
                "rows": [
                    {
                        "id": str(row.id),
                        "cells": [{"column_name": "num", "value": "12.5"}],
                    }
                ]
            },
            dataset.id,
        )
        assert resp2.status_code == status.HTTP_400_BAD_REQUEST
        assert writes == []
        assert marked == []

    def test_schema_refusal_blocks_write(self, monkeypatch):
        col = SimpleNamespace(
            id=uuid.uuid4(),
            name="a",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        row = SimpleNamespace(id=uuid.uuid4())
        refusal = Response({"status": False, "result": "Schema mismatch"}, status=400)
        dataset, writes, marked = self._setup_update_row(
            monkeypatch, [col], row, schema_refusal=refusal
        )

        resp = self._put(
            {
                "rows": [
                    {"id": str(row.id), "cells": [{"column_name": "a", "value": "bad"}]}
                ]
            },
            dataset.id,
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert writes == []
        assert marked == []

    def test_schema_refusal_receives_converted_json_string(self, monkeypatch):
        col = SimpleNamespace(
            id=uuid.uuid4(),
            name="meta",
            data_type=DataTypeChoices.JSON.value,
            source=SourceChoices.OTHERS.value,
        )
        row = SimpleNamespace(id=uuid.uuid4())
        dataset, writes, marked = self._setup_update_row(monkeypatch, [col], row)
        seen_values = []

        def capture_refusal(ds_id, r_id, c, val):
            seen_values.append(val)
            return None

        monkeypatch.setattr(views, "cell_edit_refusal", capture_refusal)
        resp = self._put(
            {
                "rows": [
                    {
                        "id": str(row.id),
                        "cells": [{"column_name": "meta", "value": {"a": 1}}],
                    }
                ]
            },
            dataset.id,
        )
        assert resp.status_code == status.HTTP_200_OK
        assert seen_values == ['{"a": 1}']
        assert len(writes) == 1
        assert marked == [dataset.pk]
