"""Unit tests for Track D (Dataset Grid, Cell Editors, Row/Column CRUD)."""

import io
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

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

        results = SQLQueryHandler.search_cells_by_text("aba", "ds-1")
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
        assert SQLQueryHandler.search_cells_by_text("", "ds-1") == []
        assert called is False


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
            "_dataset_sort_value_0",
            "_dataset_sort_value_1",
        ]
        assert len(order_by_calls) == 1
        assert len(order_by_calls[0]) == 3
        assert order_by_calls[0][-1] == "id"


class TestCrossTenantDatasetScoping:
    def _authed_request(self, method, path, data=None):
        factory = APIRequestFactory()
        req = getattr(factory, method)(path, data or {}, format="json")
        user = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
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
        req = factory.post(
            "/add_rows/",
            {"rows": [{"cells": [{"column_name": "count", "value": "abc"}]}]},
            format="json",
        )
        user = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
        force_authenticate(req, user=user)
        req.organization = SimpleNamespace(id=dataset.organization_id)
        req.workspace = SimpleNamespace(id=uuid.uuid4())

        resp = views.AddDataRowsView.as_view()(req, dataset_id=str(dataset.id))
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid integer" in str(resp.data)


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

    def _put(self, payload, dataset_id):
        factory = APIRequestFactory()
        req = factory.put("/update_row/", payload, format="json")
        user = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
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
