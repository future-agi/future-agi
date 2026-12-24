"""Tests for JSON extraction handling of true/false/null and missing keys."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.services.extract_json_cell import extract_json_value


class TestExtractJsonValuePure:
    """Pure unit tests for extract_json_value (no database required)."""

    def test_parses_json_true_false_and_null(self):
        raw = '{"a": true, "b": null, "flag": false}'
        assert extract_json_value(raw, "a") == "true"
        assert extract_json_value(raw, "flag") == "false"
        assert extract_json_value(raw, "b") is None

    def test_missing_key_returns_empty_cell_without_error(self):
        raw = '{"a": true, "b": null}'
        assert extract_json_value(raw, "c") is None
        assert extract_json_value(raw, "c.nested") is None
        assert extract_json_value(raw, "b.nested") is None

    def test_nested_keys_and_scalars(self):
        raw = '{"nested": {"key": "value0", "count": 42, "ok": true, "empty": null}}'
        assert extract_json_value(raw, "nested.key") == "value0"
        assert extract_json_value(raw, "nested.count") == "42"
        assert extract_json_value(raw, "nested.ok") == "true"
        assert extract_json_value(raw, "nested.empty") is None
        assert extract_json_value(raw, "nested.missing") is None

    def test_legacy_python_literal_fallback(self):
        raw = "{'a': True, 'b': None, 'f': False, 'name': 'User0'}"
        assert extract_json_value(raw, "a") == "true"
        assert extract_json_value(raw, "f") == "false"
        assert extract_json_value(raw, "b") is None
        assert extract_json_value(raw, "name") == "User0"
        assert extract_json_value(raw, "missing") is None

    def test_empty_input_returns_none(self):
        assert extract_json_value(None, "a") is None
        assert extract_json_value("", "a") is None

    def test_invalid_json_raises_value_error(self):
        with pytest.raises(ValueError, match="Invalid data format"):
            extract_json_value("not valid json", "a")

    def test_non_dict_parent_raises_value_error(self):
        with pytest.raises(ValueError, match="parent value is not a valid JSON object"):
            extract_json_value('{"a": 123}', "a.b")


@pytest.mark.django_db
class TestExtractJsonColumnViewProcessCell:
    """View-level tests for ExtractJsonColumnView._process_cell."""

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_dynamic_columns_extracts_json_booleans_null_and_missing_key(
        self, _mock_close
    ):
        from model_hub.views.dynamic_columns import ExtractJsonColumnView

        view = ExtractJsonColumnView()
        cell = SimpleNamespace(value='{"a": true, "b": null, "flag": false}')
        assert view._process_cell(cell, "a") == "true"
        assert view._process_cell(cell, "flag") == "false"
        assert view._process_cell(cell, "b") is None
        assert view._process_cell(cell, "c") is None

    @patch("model_hub.views.develop_dataset.close_old_connections")
    def test_develop_dataset_extracts_json_booleans_null_and_missing_key(
        self, _mock_close
    ):
        from model_hub.views.develop_dataset import ExtractJsonColumnView

        view = ExtractJsonColumnView()
        cell = SimpleNamespace(value='{"a": true, "b": null, "flag": false}')
        assert view._process_cell(cell, "a") == "true"
        assert view._process_cell(cell, "flag") == "false"
        assert view._process_cell(cell, "b") is None
        assert view._process_cell(cell, "c") is None
