import json

import pytest

from model_hub.models.choices import DataTypeChoices
from model_hub.views.develop_dataset import (
    _is_active_file_import_status,
    _serialize_cell_value,
)


@pytest.mark.parametrize("status", ["queued", "processing", "creating_cells"])
def test_active_file_import_statuses_report_processing(status):
    assert _is_active_file_import_status({"file_processing_status": status}) is True


@pytest.mark.parametrize(
    "config",
    [
        {"file_processing_status": "completed"},
        {"file_processing_status": "failed"},
        {"file_processing_status": ""},
        {},
        None,
    ],
)
def test_completed_or_absent_import_status_not_processing(config):
    assert _is_active_file_import_status(config) is False


def test_serialize_cell_value_encodes_native_json_object_and_array_without_double_encoding():
    encoded_obj = _serialize_cell_value(DataTypeChoices.JSON.value, {"ok": True})
    assert encoded_obj == '{"ok": true}'
    assert json.loads(encoded_obj) == {"ok": True}

    encoded_arr = _serialize_cell_value(DataTypeChoices.ARRAY.value, ["alpha", "beta"])
    assert encoded_arr == '["alpha", "beta"]'
    assert json.loads(encoded_arr) == ["alpha", "beta"]

    # Existing JSON string inputs are preserved without double-encoding.
    existing_json = '{"ok": true}'
    assert (
        _serialize_cell_value(DataTypeChoices.JSON.value, existing_json)
        == existing_json
    )
    existing_arr = '["alpha"]'
    assert (
        _serialize_cell_value(DataTypeChoices.ARRAY.value, existing_arr) == existing_arr
    )

    # Non-JSON/array column types pass through untouched.
    assert _serialize_cell_value(DataTypeChoices.TEXT.value, "hello") == "hello"
