"""Unit tests for preserving native JSON containers during dataset cell import."""

from __future__ import annotations

import json

import pytest

from model_hub.models.choices import DataTypeChoices
from model_hub.views.datasets.create.file_upload import normalize_cell_value


@pytest.mark.unit
class TestNormalizeCellValueJsonContainers:
    def test_preserves_nested_array_and_unicode_as_valid_json(self):
        raw = ["雪", True, False, None, {"count": 7}]

        result = normalize_cell_value(raw, data_type=DataTypeChoices.ARRAY.value)

        assert result == '["雪", true, false, null, {"count": 7}]'
        assert json.loads(result) == raw

    def test_preserves_nested_object_and_empty_containers(self):
        obj = {"nested": [1, True, None], "label": "ok"}

        assert json.loads(
            normalize_cell_value(obj, data_type=DataTypeChoices.JSON.value)
        ) == obj
        assert normalize_cell_value([], data_type=DataTypeChoices.ARRAY.value) == "[]"
        assert normalize_cell_value({}, data_type=DataTypeChoices.JSON.value) == "{}"

    def test_rejects_non_finite_float_inside_json_container(self):
        with pytest.raises(ValueError, match="NaN|Out of range"):
            normalize_cell_value(
                {"bad": float("nan")}, data_type=DataTypeChoices.JSON.value
            )

        with pytest.raises(ValueError, match="Infinity|Out of range"):
            normalize_cell_value(
                [float("inf")], data_type=DataTypeChoices.ARRAY.value
            )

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
