"""Unit tests for preserving native JSON containers during dataset cell import."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from model_hub.models.choices import DataTypeChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.datasets.create import file_upload
from model_hub.views.datasets.create.file_upload import (
    handle_columns_bulk,
    normalize_cell_value,
)
from model_hub.views.dynamic_columns import ExtractJsonColumnView


@pytest.mark.unit
class TestNormalizeCellValueJsonContainers:
    def test_preserves_nested_array_and_unicode_as_valid_json(self):
        raw = ["雪", True, False, None, {"count": 7}]

        result = normalize_cell_value(raw, data_type=DataTypeChoices.ARRAY.value)

        assert result == '["雪", true, false, null, {"count": 7}]'
        assert json.loads(result) == raw

    def test_preserves_nested_object_and_empty_containers(self):
        obj = {"nested": [1, True, None], "label": "ok"}

        assert (
            json.loads(normalize_cell_value(obj, data_type=DataTypeChoices.JSON.value))
            == obj
        )
        assert normalize_cell_value([], data_type=DataTypeChoices.ARRAY.value) == "[]"
        assert normalize_cell_value({}, data_type=DataTypeChoices.JSON.value) == "{}"

    def test_rejects_non_finite_float_inside_json_container(self):
        with pytest.raises(ValueError, match="NaN|Out of range"):
            normalize_cell_value(
                {"bad": float("nan")}, data_type=DataTypeChoices.JSON.value
            )

        with pytest.raises(ValueError, match="Infinity|Out of range"):
            normalize_cell_value([float("inf")], data_type=DataTypeChoices.ARRAY.value)

    def test_leaves_plain_strings_numbers_and_non_json_columns_unchanged(self):
        assert (
            normalize_cell_value('{"a": 1}', data_type=DataTypeChoices.JSON.value)
            == '{"a": 1}'
        )
        assert normalize_cell_value("", data_type=DataTypeChoices.JSON.value) is None
        assert normalize_cell_value(None, data_type=DataTypeChoices.ARRAY.value) is None
        assert normalize_cell_value(42, data_type=DataTypeChoices.TEXT.value) == "42"
        assert (
            normalize_cell_value({"k": "v"}, data_type=DataTypeChoices.TEXT.value)
            == "{'k': 'v'}"
        )


@pytest.mark.unit
class TestExtractJsonColumnStrictJson:
    def test_extracts_key_from_strict_json_cell_with_bool_and_null(self):
        cell = SimpleNamespace(
            value=normalize_cell_value(
                {"active": True, "missing": None, "nested": {"ok": False}},
                data_type=DataTypeChoices.JSON.value,
            )
        )
        view = ExtractJsonColumnView()

        assert view._process_cell(cell, "active") == "true"
        assert view._process_cell(cell, "nested.ok") == "false"

    def test_extracts_key_from_legacy_python_repr_cell(self):
        cell = SimpleNamespace(value="{'active': True, 'missing': None}")
        view = ExtractJsonColumnView()

        assert view._process_cell(cell, "active") == "true"


@pytest.mark.django_db
class TestHandleColumnsBulkJsonContainers:
    def test_stores_strict_json_and_marks_non_finite_column_partial(
        self, organization, workspace, monkeypatch
    ):
        # Keep pytest-django's active test transaction connection open across
        # handle_columns_bulk's entry/finally connection-cleanup hooks.
        monkeypatch.setattr(file_upload, "close_old_connections", lambda: None)
        dataset = Dataset.objects.create(
            name="JSON Container Import",
            organization=organization,
            workspace=workspace,
        )
        json_col = Column.objects.create(
            dataset=dataset,
            name="payload",
            data_type=DataTypeChoices.JSON.value,
            source=SourceChoices.EXPERIMENT.value,
            status=StatusType.RUNNING.value,
        )
        array_col = Column.objects.create(
            dataset=dataset,
            name="items",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.EXPERIMENT.value,
            status=StatusType.RUNNING.value,
        )
        bad_json_col = Column.objects.create(
            dataset=dataset,
            name="bad_payload",
            data_type=DataTypeChoices.JSON.value,
            source=SourceChoices.EXPERIMENT.value,
            status=StatusType.RUNNING.value,
        )
        row = Row.objects.create(dataset=dataset, order=0)

        completed, errored = handle_columns_bulk(
            dataset.id,
            {
                "payload": {0: {"flag": True, "empty": None}},
                "items": {0: ["雪", False, None]},
                "bad_payload": {0: {"score": float("nan")}},
            },
            {
                "payload": json_col.id,
                "items": array_col.id,
                "bad_payload": bad_json_col.id,
            },
            {0: row.id},
        )

        assert completed == 2
        assert errored == 1

        json_cell = Cell.objects.get(column=json_col, row=row)
        array_cell = Cell.objects.get(column=array_col, row=row)
        assert json_cell.value == '{"flag": true, "empty": null}'
        assert json.loads(json_cell.value) == {"flag": True, "empty": None}
        assert array_cell.value == '["雪", false, null]'
        assert json.loads(array_cell.value) == ["雪", False, None]
        assert not Cell.objects.filter(column=bad_json_col, row=row).exists()

        json_col.refresh_from_db()
        array_col.refresh_from_db()
        bad_json_col.refresh_from_db()
        assert json_col.status == StatusType.COMPLETED.value
        assert array_col.status == StatusType.COMPLETED.value
        assert bad_json_col.status == StatusType.PARTIAL_EXTRACTED.value
