"""Dataset import refusal bodies and the mapping check that marks one (no database)."""

import pandas as pd
import pytest

from model_hub.services import file_import_column_roles as roles
from model_hub.views.utils import dataset_import_refusals as refusals
from tfc.utils.general_methods import GeneralMethods

LEGACY_KEYS = ("status", "type", "code", "detail", "message", "result")


@pytest.mark.parametrize(
    ("response", "legacy_message", "kind", "code"),
    [
        (
            lambda: refusals.unsupported_file_refusal("Unsupported file format"),
            "Unsupported file format",
            "input",
            "DATASET_IMPORT_UNSUPPORTED_FILE",
        ),
        (
            lambda: refusals.too_large_refusal("File size exceeds the 25 MB limit", 25),
            "File size exceeds the 25 MB limit",
            "limit",
            "DATASET_IMPORT_TOO_LARGE",
        ),
        (
            lambda: refusals.mapping_invalid_refusal("Keep at least one column."),
            "Keep at least one column.",
            "input",
            "DATASET_IMPORT_MAPPING_INVALID",
        ),
    ],
)
def test_refusal_keeps_the_legacy_400_body_and_adds_the_envelope(
    response, legacy_message, kind, code
):
    result = response()

    legacy = GeneralMethods().bad_request(legacy_message).data
    assert result.status_code == 400
    assert {key: result.data[key] for key in LEGACY_KEYS} == {
        key: legacy[key] for key in LEGACY_KEYS
    }
    assert set(result.data) == set(legacy) | {"error"}
    error = result.data["error"]
    assert set(error) == {"type", "kind", "code", "cause", "next"}
    assert (error["type"], error["kind"], error["code"]) == ("refusal", kind, code)
    assert error["cause"] and error["next"]


def test_supported_file_check_matches_the_reader():
    assert refusals.is_supported_import_file("Data.CSV")
    assert refusals.is_supported_import_file("rows.jsonl")
    assert not refusals.is_supported_import_file("rows.txt")
    assert not refusals.is_supported_import_file("")


@pytest.mark.parametrize(
    "mapping",
    [{"missing": "input"}, {"a": "ignore", "b": "split"}],
)
def test_mapping_that_does_not_fit_the_file_raises_the_mapping_error(mapping):
    frame = pd.DataFrame({"a": ["x"], "b": ["y"]})

    with pytest.raises(roles.ColumnRolesMappingError):
        roles.plan_column_roles(frame, mapping)


def test_row_value_errors_are_not_mapping_errors():
    frame = pd.DataFrame({"a": ["x"], "s": ["Not A Split!"]})

    with pytest.raises(ValueError) as caught:
        roles.plan_column_roles(frame, {"s": "split"})
    assert not isinstance(caught.value, roles.ColumnRolesMappingError)
